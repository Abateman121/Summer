"""Global settings, outbound email (Gmail SMTP) and Pushover alerts.

Settings live in the `global_settings` key/value table and are edited on
the admin page. SMTP_* environment variables, when set, win over the
stored values so a deploy can pin them.

Nothing here raises into a request: sends are logged (EmailLog for
email, the app log for Pushover) and report success as a bool. Callers
in request handlers run them as background tasks so a slow mail server
never delays a page.
"""
from __future__ import annotations

import json
import logging
import os
import smtplib
import ssl
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import achievements, models, timed
from app.database import SessionLocal

log = logging.getLogger("summer.notify")


# ---------------------------------------------------------------------------
# Settings
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SettingSpec:
    key: str
    default: str
    description: str
    secret: bool = False
    env: str | None = None  # environment variable that overrides the stored value


SETTINGS: list[SettingSpec] = [
    SettingSpec("smtp_host", "smtp.gmail.com", "SMTP server", env="SMTP_HOST"),
    SettingSpec("smtp_port", "587", "SMTP port (587 = STARTTLS)", env="SMTP_PORT"),
    SettingSpec("smtp_username", "", "SMTP username (your Gmail address)", env="SMTP_USERNAME"),
    SettingSpec("smtp_password", "", "SMTP password (Gmail app password)", secret=True, env="SMTP_PASSWORD"),
    SettingSpec("smtp_from", "", "From address (defaults to the username)", env="SMTP_FROM"),
    SettingSpec("smtp_use_tls", "true", "Use STARTTLS", env="SMTP_USE_TLS"),
    SettingSpec("alerts_enabled", "true", "Master switch for all request alerts"),
    SettingSpec("pushover_enabled", "false", "Pushover ping for each new kid request"),
    SettingSpec("pushover_user", "", "Pushover user key", secret=True),
    SettingSpec("pushover_token", "", "Pushover application token", secret=True),
    SettingSpec("digest_enabled", "false", "Daily email digest of pending requests"),
    SettingSpec("digest_time", "19:00", "Digest send time (24h, local)"),
    SettingSpec("digest_recipients", "", "Digest recipients (comma-separated emails)"),
    SettingSpec("app_base_url", "", "Public URL of this app, for links in emails"),
]
SETTINGS_BY_KEY = {s.key: s for s in SETTINGS}
SECRET_SETTING_KEYS = [s.key for s in SETTINGS if s.secret]

# Internal bookkeeping keys (not shown on the settings form)
_LAST_DIGEST_KEY = "last_digest_date"


def get_setting(db: Session, key: str) -> str:
    spec = SETTINGS_BY_KEY.get(key)
    if spec and spec.env and os.environ.get(spec.env):
        return os.environ[spec.env]
    row = db.execute(
        select(models.GlobalSetting).where(models.GlobalSetting.setting_key == key)
    ).scalar_one_or_none()
    if row is not None and row.setting_value is not None:
        return row.setting_value
    return spec.default if spec else ""


def get_bool(db: Session, key: str) -> bool:
    return get_setting(db, key).strip().lower() in ("true", "1", "yes", "on")


def set_setting(db: Session, key: str, value: str, admin_id: int | None = None) -> None:
    """Upsert one setting (caller commits)."""
    spec = SETTINGS_BY_KEY.get(key)
    row = db.execute(
        select(models.GlobalSetting).where(models.GlobalSetting.setting_key == key)
    ).scalar_one_or_none()
    if row is None:
        row = models.GlobalSetting(
            setting_key=key, description=spec.description if spec else key
        )
        db.add(row)
    row.setting_value = value
    row.updated_at = datetime.now(timezone.utc)
    row.updated_by_admin_id = admin_id


def env_locked(key: str) -> bool:
    """True when an environment variable overrides this setting."""
    spec = SETTINGS_BY_KEY.get(key)
    return bool(spec and spec.env and os.environ.get(spec.env))


def smtp_configured(db: Session) -> bool:
    return bool(get_setting(db, "smtp_host") and get_setting(db, "smtp_username") and get_setting(db, "smtp_password"))


# ---------------------------------------------------------------------------
# Email (Feature C)
# ---------------------------------------------------------------------------

EMAIL_CATEGORIES = ("test", "reset", "alert", "digest", "invite")


def send_email(recipient: str, subject: str, body: str, category: str = "") -> bool:
    """Send one plain-text email and log the attempt. Never raises.

    Opens its own DB session so it can run as a background task after the
    request's session is closed. When SMTP isn't configured the message is
    logged as "skipped" instead of sent (dev / not set up yet).
    """
    db = SessionLocal()
    try:
        status, error = "sent", ""
        if not smtp_configured(db):
            status, error = "skipped", "SMTP is not configured"
            log.info("email skipped (no SMTP): [%s] %s -> %s", category, subject, recipient)
        else:
            try:
                _smtp_send(db, recipient, subject, body)
                log.info("email sent: [%s] %s -> %s", category, subject, recipient)
            except Exception as exc:  # noqa: BLE001 - any SMTP/network error is a failed send
                status, error = "failed", f"{type(exc).__name__}: {exc}"
                log.warning("email failed: [%s] %s -> %s: %s", category, subject, recipient, error)
        db.add(
            models.EmailLog(
                recipient=recipient[:255],
                subject=subject[:255],
                category=category[:32],
                status=status,
                error=error[:2000],
            )
        )
        db.commit()
        return status == "sent"
    finally:
        db.close()


def _smtp_send(db: Session, recipient: str, subject: str, body: str) -> None:
    host = get_setting(db, "smtp_host")
    port = int(get_setting(db, "smtp_port") or 587)
    username = get_setting(db, "smtp_username")
    password = get_setting(db, "smtp_password")
    sender = get_setting(db, "smtp_from") or username

    msg = EmailMessage()
    msg["From"] = f"Choremeleon <{sender}>"
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)

    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=20, context=context) as smtp:
            smtp.login(username, password)
            smtp.send_message(msg)
        return
    with smtplib.SMTP(host, port, timeout=20) as smtp:
        if get_bool(db, "smtp_use_tls"):
            smtp.starttls(context=context)
        smtp.login(username, password)
        smtp.send_message(msg)


# ---------------------------------------------------------------------------
# Pushover
# ---------------------------------------------------------------------------

_PUSHOVER_URL = "https://api.pushover.net/1/messages.json"


def send_pushover(title: str, message: str, url: str = "") -> bool:
    """Send one Pushover notification if it's enabled. Never raises."""
    db = SessionLocal()
    try:
        user = get_setting(db, "pushover_user")
        token = get_setting(db, "pushover_token")
    finally:
        db.close()
    if not (user and token):
        log.info("pushover skipped (not configured): %s", title)
        return False
    data = {"token": token, "user": user, "title": title[:250], "message": message[:1024]}
    if url:
        data["url"] = url
        data["url_title"] = "Open Choremeleon"
    try:
        req = urllib.request.Request(
            _PUSHOVER_URL, data=urllib.parse.urlencode(data).encode(), method="POST"
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            ok = json.loads(resp.read() or b"{}").get("status") == 1
    except Exception as exc:  # noqa: BLE001
        log.warning("pushover failed: %s", exc)
        return False
    log.info("pushover %s: %s", "sent" if ok else "rejected", title)
    return ok


# ---------------------------------------------------------------------------
# Pending-request alerts
# ---------------------------------------------------------------------------


def alert_new_request(kid_name: str, what: str, kind: str, base_url: str = "") -> None:
    """Background task: tell the parent a kid submitted a request.

    `kind` is "chore" or "reward". Respects the master switch and the
    Pushover toggle; the email side is the daily digest, not per request.
    """
    db = SessionLocal()
    try:
        if not get_bool(db, "alerts_enabled") or not get_bool(db, "pushover_enabled"):
            return
        link = (get_setting(db, "app_base_url") or base_url).rstrip("/")
    finally:
        db.close()
    verb = "finished a chore" if kind == "chore" else "wants a reward"
    send_pushover(
        f"Choremeleon: {kid_name} {verb}",
        f"{kid_name}: {what} — waiting for approval.",
        url=f"{link}/parent" if link else "",
    )


def alert_must_dos_done(kid_name: str, done: list[str], base_url: str = "") -> None:
    """Background task: a kid just ticked the last of today's must-dos."""
    db = SessionLocal()
    try:
        if not get_bool(db, "alerts_enabled") or not get_bool(db, "pushover_enabled"):
            return
        link = (get_setting(db, "app_base_url") or base_url).rstrip("/")
    finally:
        db.close()
    send_pushover(
        f"Choremeleon: {kid_name} finished today's must-dos ({len(done)}/{len(done)})",
        "\n".join(f"✅ {name}" for name in done),
        url=f"{link}/parent/must-dos" if link else "",
    )


def alert_must_dos_ticked(kid_name: str, ticked: list[str], left: list[str], base_url: str = "") -> None:
    """Background task: a kid ticked some must-dos, with more still to do today."""
    db = SessionLocal()
    try:
        if not get_bool(db, "alerts_enabled") or not get_bool(db, "pushover_enabled"):
            return
        link = (get_setting(db, "app_base_url") or base_url).rstrip("/")
    finally:
        db.close()
    send_pushover(
        f"Choremeleon: {kid_name} ticked {len(ticked)} must-do{'s' if len(ticked) != 1 else ''} ({len(left)} left)",
        "\n".join([f"✅ {name}" for name in ticked] + [f"⬜ {name}" for name in left]),
        url=f"{link}/parent/must-dos" if link else "",
    )


def alert_quiz_done(
    kid_name: str, book: str, score: str, passed: bool, points: str, took: str, base_url: str = ""
) -> None:
    """Background task: a kid finished a reading quiz (passed or not)."""
    db = SessionLocal()
    try:
        if not get_bool(db, "alerts_enabled") or not get_bool(db, "pushover_enabled"):
            return
        link = (get_setting(db, "app_base_url") or base_url).rstrip("/")
    finally:
        db.close()
    send_pushover(
        f"Choremeleon: {kid_name} {'passed' if passed else 'did not pass'} a reading quiz",
        f"📖 {book}\nScore: {score}\n{points}\nTime: {took}",
        url=f"{link}/parent/reading" if link else "",
    )


def alert_quiz_flag(
    kid_name: str, book: str, prompt: str, reason: str, note: str, flag_id: int, base_url: str = ""
) -> None:
    """Background task: a kid flagged a reading-quiz question as wrong."""
    db = SessionLocal()
    try:
        if not get_bool(db, "alerts_enabled") or not get_bool(db, "pushover_enabled"):
            return
        link = (get_setting(db, "app_base_url") or base_url).rstrip("/")
    finally:
        db.close()
    message = f"{book}\n“{prompt}”\n{reason}" + (f": {note}" if note else "")
    send_pushover(
        f"Choremeleon: {kid_name} flagged a quiz question",
        message,
        url=f"{link}/parent/reading/flag/{flag_id}" if link else "",
    )


def build_digest(db: Session) -> tuple[int, str]:
    """Return (number of pending requests, plain-text digest body)."""
    chores = db.execute(
        select(models.ChoreCompletion)
        .where(models.ChoreCompletion.status == models.STATUS_PENDING)
        .order_by(models.ChoreCompletion.completed_at)
    ).scalars().all()
    rewards = db.execute(
        select(models.RewardRedemption)
        .where(models.RewardRedemption.status == models.STATUS_PENDING)
        .order_by(models.RewardRedemption.redeemed_at)
    ).scalars().all()
    lines = []
    if chores:
        lines.append(f"Chores waiting for approval ({len(chores)}):")
        lines += [f"  - {c.kid.name}: {timed.describe(db, c)}" + (f' ("{c.note}")' if c.note else "") for c in chores]
    if rewards:
        if lines:
            lines.append("")
        lines.append(f"Reward requests ({len(rewards)}):")
        lines += [f"  - {r.kid.name}: {r.reward.name} ({r.reward.cost} pts)" for r in rewards]
    link = get_setting(db, "app_base_url").rstrip("/")
    if link:
        lines += ["", f"Approve them at {link}/parent"]
    return len(chores) + len(rewards), "\n".join(lines)


def send_digest_now() -> tuple[int, int]:
    """Send the digest to every recipient. Returns (pending count, emails sent)."""
    db = SessionLocal()
    try:
        count, body = build_digest(db)
        recipients = [r.strip() for r in get_setting(db, "digest_recipients").split(",") if r.strip()]
    finally:
        db.close()
    if not count:
        return 0, 0
    subject = f"Choremeleon: {count} request{'s' if count != 1 else ''} waiting for approval"
    sent = sum(send_email(r, subject, body, category="digest") for r in recipients)
    return count, sent


def _digest_due(db: Session, now_local: datetime) -> bool:
    if not (get_bool(db, "alerts_enabled") and get_bool(db, "digest_enabled")):
        return False
    try:
        hh, mm = (int(x) for x in get_setting(db, "digest_time").split(":", 1))
    except ValueError:
        return False
    if (now_local.hour, now_local.minute) < (hh, mm):
        return False
    row = db.execute(
        select(models.GlobalSetting).where(models.GlobalSetting.setting_key == _LAST_DIGEST_KEY)
    ).scalar_one_or_none()
    return not (row and row.setting_value == now_local.date().isoformat())


def _mark_digest_done(db: Session, day: str) -> None:
    row = db.execute(
        select(models.GlobalSetting).where(models.GlobalSetting.setting_key == _LAST_DIGEST_KEY)
    ).scalar_one_or_none()
    if row is None:
        db.add(models.GlobalSetting(setting_key=_LAST_DIGEST_KEY, setting_value=day, description="internal"))
    else:
        row.setting_value = day
    db.commit()


def digest_tick() -> None:
    """Send today's digest if it's due. Called once a minute."""
    now_local = datetime.now(achievements._local_tz())
    db = SessionLocal()
    try:
        if not _digest_due(db, now_local):
            return
        # Mark first so a slow or failing send can't repeat every minute.
        _mark_digest_done(db, now_local.date().isoformat())
    finally:
        db.close()
    count, sent = send_digest_now()
    log.info("daily digest: %d pending, %d email(s) sent", count, sent)


class DigestScheduler:
    """Tiny once-a-minute background thread (single-process app)."""

    def __init__(self, interval: float = 60.0) -> None:
        self._stop = threading.Event()
        self._interval = interval
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="choremeleon-digest", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def _run(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                digest_tick()
            except Exception:  # noqa: BLE001 - keep the scheduler alive
                log.exception("digest tick failed")
            try:
                badge_tick()
            except Exception:  # noqa: BLE001 - keep the scheduler alive
                log.exception("badge tick failed")
            try:
                waiting_tick()
            except Exception:  # noqa: BLE001 - keep the scheduler alive
                log.exception("waiting chores tick failed")


def badge_tick() -> None:
    """Award due badges and settle Payday (both right after the week resets)."""
    from app import badges, payday  # local import: both import this module

    db = SessionLocal()
    try:
        badges.sync_all(db)
        payday.settle(db)
    finally:
        db.close()


def waiting_tick() -> None:
    """Drop saved chores from earlier days, and release any whose must-dos are
    done some other way (e.g. a parent removed the last one)."""
    from app import required  # local import: required imports this module

    db = SessionLocal()
    try:
        released = required.release_waiting(db)
    finally:
        db.close()
    for kid_name, _, what in released:
        alert_new_request(kid_name, what, "chore")


def recent_email_log(db: Session, category: str = "", limit: int = 100) -> list[models.EmailLog]:
    q = select(models.EmailLog).order_by(models.EmailLog.created_at.desc()).limit(limit)
    if category:
        q = q.where(models.EmailLog.category == category)
    return list(db.execute(q).scalars().all())


def prune_email_log(db: Session, keep_days: int = 180) -> None:
    cutoff = datetime.now(timezone.utc) - timedelta(days=keep_days)
    db.query(models.EmailLog).filter(models.EmailLog.created_at < cutoff).delete()
    db.commit()


# Exposed for the admin page
__all__ = [
    "SETTINGS", "SECRET_SETTING_KEYS", "EMAIL_CATEGORIES", "get_setting", "get_bool",
    "set_setting", "env_locked", "smtp_configured", "send_email", "send_pushover",
    "alert_new_request", "build_digest", "send_digest_now", "digest_tick",
    "DigestScheduler", "recent_email_log", "prune_email_log",
]
