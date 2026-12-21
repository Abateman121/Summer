"""Authentication helpers: parent PIN, kid PINs, admin passwords, API keys.

The parent area uses a single shared PIN stored in the PARENT_PIN env var.
After the parent enters it on /login, a session flag is set that
`main._require_parent_or_redirect` checks on every parent route. The
platform admin (see app/admin.py) has its own email + password accounts.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import threading
import time
from datetime import timedelta

from fastapi import Request

SESSION_KEY = "parent_authenticated"
ADMIN_SESSION_KEY = "admin_user_id"
ADMIN_STAMP_KEY = "admin_stamp"
# Bumped by "Log out all devices" (GlobalSetting, loaded at startup) so every
# existing parent and admin session stops working at once.
SESSION_EPOCH_SETTING = "session_epoch"
_session_epoch = "0"
SESSION_MAX_AGE_SECONDS = int(timedelta(days=7).total_seconds())

_INSECURE_SECRET = "dev-only-insecure-secret"


def parent_pin() -> str:
    """Return the configured parent PIN, with a sane dev default."""
    return os.environ.get("PARENT_PIN", "1234")


def session_secret() -> str:
    """Return the secret used to sign the session cookie.

    Raises ValueError in production if using the insecure default,
    since that would allow session tampering.
    """
    secret = os.environ.get("SESSION_SECRET", _INSECURE_SECRET)
    if secret == _INSECURE_SECRET:
        env = os.environ.get("ENVIRONMENT", "").lower()
        if env in ("production", "prod", "live"):
            raise ValueError(
                "SESSION_SECRET is set to the insecure default. "
                "Set a long random string (32+ chars) in your .env file."
            )
        # Dev/test: loud warning
        logging.getLogger("summer").warning(
            "SESSION_SECRET is not set; using insecure default. Set it in .env."
        )
    return secret


def require_https() -> bool:
    """Whether to enforce HTTPS on session cookies.

    Set FORCE_HTTPS=true in .env when behind a reverse proxy (Traefik,
    Cloudflare Tunnel, etc.) that terminates TLS and forwards X-Forwarded-Proto.
    """
    return os.environ.get("FORCE_HTTPS", "false").lower() in ("true", "1", "yes")


def set_session_epoch(value: str) -> None:
    global _session_epoch
    _session_epoch = value or "0"


def _stamp(*parts: str) -> str:
    """HMAC of `parts` with the session secret and the current epoch.

    Sessions are signed cookies, so the server can't delete one. Instead the
    session holds a stamp of what it was issued for (the parent PIN, an
    admin's password hash): when the PIN or password changes, or the parent
    logs out every device, the expected stamp changes and old cookies (even
    copied ones) stop working.
    """
    msg = "\x00".join((_session_epoch, *parts)).encode("utf-8")
    return hmac.new(session_secret().encode("utf-8"), msg, hashlib.sha256).hexdigest()[:32]


def parent_stamp() -> str:
    return _stamp("parent", parent_pin())


def admin_stamp(admin_id: int, password_hash: str) -> str:
    return _stamp("admin", str(admin_id), password_hash)


def is_authenticated(request: Request) -> bool:
    given = request.session.get(SESSION_KEY)
    return isinstance(given, str) and hmac.compare_digest(given, parent_stamp())


# ---------------------------------------------------------------------------
# Rate limiting
# ---------------------------------------------------------------------------

# In-memory store of failed attempts: key -> (count, first_failure_time).
# Keys are "login:<client ip>" for the parent PIN, "kid:<kid id>" for kid
# PINs and "admin:<client ip>" for admin logins. Module-level (not
# request.state, which is per request) so it really persists between
# attempts. Per-process: fine for the single uvicorn process this app runs
# as; it resets on restart, which is acceptable for a brute-force deterrent.
#
# Behind a reverse proxy the client IP is only real when uvicorn trusts the
# proxy's X-Forwarded-For (FORWARDED_ALLOW_IPS=<proxy ip>); otherwise every
# visitor shares the proxy's IP and one key.
#
# "<prefix>:internet" keys (see `lock_keys`) count failures from every
# non-private address together, with a bigger budget and a longer window,
# so many IPs can't brute-force a short PIN 5 tries at a time. LAN clients
# never use them, so an attack from outside can't lock the family out at home.
_MAX_ATTEMPTS = 5
_LOCKOUT_SECONDS = 300  # 5 minutes
_INTERNET_MAX_ATTEMPTS = 20
_INTERNET_LOCKOUT_SECONDS = 3600  # 1 hour
_attempts: dict[str, tuple[int, float]] = {}
_attempts_lock = threading.Lock()


def client_ip(request: Request) -> str:
    return request.client.host if request.client else "unknown"


def is_internet_ip(ip: str) -> bool:
    """True for a public address (not LAN, loopback, Docker or Tailscale)."""
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    return addr.is_global and addr not in ipaddress.ip_network("100.64.0.0/10")


def lock_keys(request: Request, prefix: str) -> list[str]:
    """The lockout keys a login attempt counts against: its IP, plus the
    shared internet budget when it comes from a public address."""
    ip = client_ip(request)
    keys = [f"{prefix}:{ip}"]
    if is_internet_ip(ip):
        keys.append(f"{prefix}:internet")
    return keys


def _limits(key: str) -> tuple[int, int]:
    if key.endswith(":internet"):
        return _INTERNET_MAX_ATTEMPTS, _INTERNET_LOCKOUT_SECONDS
    return _MAX_ATTEMPTS, _LOCKOUT_SECONDS


def lockout_remaining(*keys: str) -> int:
    """Seconds left on the longest lockout among `keys`, or 0 if it may try again."""
    now = time.time()
    longest = 0
    for key in keys:
        max_attempts, window = _limits(key)
        with _attempts_lock:
            count, first_failure = _attempts.get(key, (0, 0.0))
            if count and now - first_failure > window:
                # Window expired; forget it
                _attempts.pop(key, None)
                continue
        if count >= max_attempts:
            longest = max(longest, max(1, int(window - (now - first_failure))))
    return longest


def record_failed_attempt(*keys: str) -> None:
    """Count a wrong PIN/password for these keys (call after a failed check)."""
    now = time.time()
    for key in keys:
        max_attempts, window = _limits(key)
        with _attempts_lock:
            # Drop expired entries so the dict can't grow without bound
            for k in [k for k, (_, t) in _attempts.items() if now - t > _limits(k)[1]]:
                del _attempts[k]
            count, first_failure = _attempts.get(key, (0, now))
            count += 1
            _attempts[key] = (count, first_failure)
        if count == max_attempts:
            logging.getLogger("summer").warning(
                "Attempts locked out for %s after %d failures (%d seconds).",
                key, count, window,
            )


def clear_failed_attempts(key: str) -> None:
    """Forget failures for this key (call after a correct PIN).

    Only pass the per-IP key: the shared internet budget must not be reset
    by one successful login."""
    with _attempts_lock:
        _attempts.pop(key, None)


def pin_matches(given: str, expected: str) -> bool:
    """Constant-time comparison of a typed PIN with the plain parent PIN."""
    return hmac.compare_digest(given.strip().encode("utf-8"), expected.encode("utf-8"))


# ---------------------------------------------------------------------------
# Secret hashing (kid PINs, admin passwords)
# ---------------------------------------------------------------------------

# Stored format: "pbkdf2_sha256$<iterations>$<salt hex>$<hash hex>". Stdlib
# only, so no new dependency. Kid PINs are short, so the hash mainly keeps
# them out of a copied database file; the per-kid lockout is what stops
# guessing.
_HASH_SCHEME = "pbkdf2_sha256"
PIN_ITERATIONS = 200_000
PASSWORD_ITERATIONS = 600_000


def hash_secret(secret: str, iterations: int = PIN_ITERATIONS) -> str:
    salt = os.urandom(16)
    digest = hashlib.pbkdf2_hmac("sha256", secret.encode("utf-8"), salt, iterations)
    return f"{_HASH_SCHEME}${iterations}${salt.hex()}${digest.hex()}"


def hash_password(password: str) -> str:
    return hash_secret(password, PASSWORD_ITERATIONS)


def is_hashed(value: str | None) -> bool:
    return bool(value) and value.startswith(_HASH_SCHEME + "$")


def verify_secret(given: str, stored: str | None) -> bool:
    """Check a typed secret against a stored hash (constant time)."""
    if not is_hashed(stored):
        return False
    try:
        _, iterations, salt_hex, digest_hex = stored.split("$")
        digest = hashlib.pbkdf2_hmac(
            "sha256", given.strip().encode("utf-8"), bytes.fromhex(salt_hex), int(iterations)
        )
    except ValueError:
        return False
    return hmac.compare_digest(digest.hex(), digest_hex)


def valid_kid_pin(pin: str) -> bool:
    """Kid PINs are 4-12 digits."""
    return pin.isdigit() and 4 <= len(pin) <= 12


# ---------------------------------------------------------------------------
# Kid PIN (per-kid, for kid-facing submissions accountability)
# ---------------------------------------------------------------------------


def require_kid_pin() -> bool:
    """Whether kid PIN is required for chore/reward submissions.

    Set KID_PIN_REQUIRED=true in .env to enable. When enabled, each kid
    must have their own PIN set by a parent on the Manage Kids page.
    """
    return os.environ.get("KID_PIN_REQUIRED", "false").lower() in ("true", "1", "yes")


# ---------------------------------------------------------------------------
# API keys (read-only JSON API, e.g. for dashboard widgets)
# ---------------------------------------------------------------------------

# New keys start with "cm_"; older "smr_" keys keep working (lookup is by hash).
API_KEY_PREFIX = "cm_"


def generate_api_key() -> str:
    """Return a new random API key. Only its hash is ever stored."""
    return API_KEY_PREFIX + secrets.token_urlsafe(32)


def hash_api_key(key: str) -> str:
    """SHA-256 hex digest of a key.

    A plain hash (no salt / slow KDF) is fine here: keys are 256-bit
    random values, not human-chosen passwords, so they can't be guessed
    from the hash.
    """
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def generate_token() -> str:
    """Random URL-safe token (password reset links)."""
    return secrets.token_urlsafe(32)


def api_key_from_request(request: Request) -> str | None:
    """Read the key from `X-API-Key` or `Authorization: Bearer <key>`.

    Query-string keys are deliberately not accepted: URLs end up in
    proxy and browser logs.
    """
    key = request.headers.get("x-api-key")
    if key:
        return key.strip()
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return None
