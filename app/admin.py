"""Platform admin (Feature E): setup, login, settings, email tools.

The admin sits above the family: it manages app-wide settings (SMTP,
Pushover, alerts), sends test emails, reads the email log and manages
other admin accounts. The parent PIN area stays the family's concern.

Setup paths (see CLAUDE.md, Feature E):
  * Fresh install: every page redirects to /setup-admin until the first
    admin exists (`app.state.admin_setup_needed` + `admin_gate`).
  * Upgrade from a pre-admin version: a banner on /parent links to
    /setup-admin, and `python -m app create-admin` works from the CLI.
In both cases /setup-admin requires the parent PIN session, so a kid on
the LAN can't claim the admin account.
"""
from __future__ import annotations

import hmac
import re
from datetime import datetime, timedelta, timezone
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app import models, notify
from app.auth import (
    ADMIN_SESSION_KEY,
    ADMIN_STAMP_KEY,
    admin_stamp,
    clear_failed_attempts,
    client_ip,
    generate_api_key,
    generate_token,
    hash_api_key,
    hash_password,
    is_authenticated,
    lock_keys,
    lockout_remaining,
    record_failed_attempt,
    verify_secret,
)
from app.database import get_db
from app.web import base_url, redirect, render

router = APIRouter()

RESET_TOKEN_LIFETIME = timedelta(hours=1)
MIN_PASSWORD_LENGTH = 10
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def admin_count(db: Session) -> int:
    return db.execute(
        select(func.count(models.AdminUser.id)).where(models.AdminUser.is_active.is_(True))
    ).scalar_one()


def _password_problem(password: str, confirm: str) -> str | None:
    if len(password) < MIN_PASSWORD_LENGTH:
        return f"Password must be at least {MIN_PASSWORD_LENGTH} characters."
    if password != confirm:
        return "The two passwords don't match."
    return None


def create_admin(db: Session, email: str, password: str) -> models.AdminUser:
    admin = models.AdminUser(email=email.strip().lower(), password_hash=hash_password(password))
    db.add(admin)
    db.commit()
    return admin


def find_admin(db: Session, email: str) -> models.AdminUser | None:
    return db.execute(
        select(models.AdminUser).where(models.AdminUser.email == email.strip().lower())
    ).scalar_one_or_none()


def current_admin(request: Request, db: Session = Depends(get_db)) -> models.AdminUser:
    """Dependency: the logged-in admin, or a redirect to /admin/login."""
    admin_id = request.session.get(ADMIN_SESSION_KEY)
    admin = db.get(models.AdminUser, admin_id) if admin_id else None
    stamp = request.session.get(ADMIN_STAMP_KEY)
    if (admin is None or not admin.is_active or not isinstance(stamp, str)
            or not hmac.compare_digest(stamp, admin_stamp(admin.id, admin.password_hash))):
        # Unknown admin, or the password changed / "log out all devices" since sign-in
        request.session.pop(ADMIN_SESSION_KEY, None)
        request.session.pop(ADMIN_STAMP_KEY, None)
        raise HTTPException(status_code=status.HTTP_303_SEE_OTHER, headers={"Location": "/admin/login"})
    return admin


# ---------------------------------------------------------------------------
# First admin setup
# ---------------------------------------------------------------------------


@router.get("/setup-admin", response_class=HTMLResponse)
def setup_admin_form(request: Request, db: Session = Depends(get_db)):
    if admin_count(db):
        return redirect("/admin/login", msg="An admin account already exists.")
    if not is_authenticated(request):
        return redirect("/login?next=/setup-admin", msg="Enter the parent PIN first, then create the admin account.")
    return render(request, "admin_setup.html")


@router.post("/setup-admin")
def setup_admin_submit(
    request: Request,
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
    confirm: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    if admin_count(db):
        return redirect("/admin/login", msg="An admin account already exists.")
    if not is_authenticated(request):
        return redirect("/login?next=/setup-admin")
    if not _EMAIL_RE.match(email.strip()):
        return redirect("/setup-admin", error="Enter a valid email address.")
    problem = _password_problem(password, confirm)
    if problem:
        return redirect("/setup-admin", error=problem)
    admin = create_admin(db, email, password)
    request.app.state.admin_setup_needed = False
    request.session[ADMIN_SESSION_KEY] = admin.id
    request.session[ADMIN_STAMP_KEY] = admin_stamp(admin.id, admin.password_hash)
    return redirect("/admin", msg="Admin account created. You're signed in.")


# ---------------------------------------------------------------------------
# Login / logout / password reset
# ---------------------------------------------------------------------------


@router.get("/admin/login", response_class=HTMLResponse)
def admin_login_form(request: Request, db: Session = Depends(get_db)):
    if not admin_count(db):
        return redirect("/setup-admin")
    return render(request, "admin_login.html")


@router.post("/admin/login")
def admin_login_submit(
    request: Request,
    email: Annotated[str, Form()],
    password: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    keys = lock_keys(request, "admin")
    wait = lockout_remaining(*keys)
    if wait:
        return redirect("/admin/login", error=f"Too many failed sign-ins. Try again in {wait // 60 + 1} min.")
    admin = find_admin(db, email)
    if admin is None or not admin.is_active or not verify_secret(password, admin.password_hash):
        record_failed_attempt(*keys)
        return redirect("/admin/login", error="Wrong email or password.")
    clear_failed_attempts(keys[0])
    admin.last_login_at = _utcnow()
    db.commit()
    request.session[ADMIN_SESSION_KEY] = admin.id
    request.session[ADMIN_STAMP_KEY] = admin_stamp(admin.id, admin.password_hash)
    return redirect("/admin", msg="Signed in.")


@router.post("/admin/logout")
def admin_logout(request: Request):
    request.session.pop(ADMIN_SESSION_KEY, None)
    request.session.pop(ADMIN_STAMP_KEY, None)
    return redirect("/", msg="Signed out of admin.")


def _issue_reset(db: Session, admin: models.AdminUser, link_base: str, background: BackgroundTasks) -> None:
    token = generate_token()
    db.add(
        models.AdminPasswordResetToken(
            admin_user_id=admin.id,
            token_hash=hash_api_key(token),
            expires_at=_utcnow() + RESET_TOKEN_LIFETIME,
        )
    )
    db.commit()
    link = f"{link_base}/admin/reset/{token}"
    body = (
        "Someone asked to reset the Choremeleon admin password for this address.\n\n"
        f"Open this link within an hour to choose a new password:\n{link}\n\n"
        "If this wasn't you, ignore this email; nothing changes."
    )
    background.add_task(notify.send_email, admin.email, "Choremeleon admin password reset", body, "reset")


def _link_base(request: Request, db: Session) -> str:
    return (notify.get_setting(db, "app_base_url") or base_url(request)).rstrip("/")


@router.get("/admin/forgot", response_class=HTMLResponse)
def admin_forgot_form(request: Request):
    return render(request, "admin_forgot.html")


@router.post("/admin/forgot")
def admin_forgot_submit(
    request: Request,
    background: BackgroundTasks,
    email: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    key = f"admin-reset:{client_ip(request)}"
    if lockout_remaining(key):
        return redirect("/admin/login", msg="If that address has an admin account, a reset link is on its way.")
    record_failed_attempt(key)  # counts every request: max 5 reset emails per 5 min per IP
    admin = find_admin(db, email)
    if admin is not None and admin.is_active:
        _issue_reset(db, admin, _link_base(request, db), background)
    # Same answer either way, so the form can't be used to find admin emails.
    return redirect("/admin/login", msg="If that address has an admin account, a reset link is on its way.")


def _valid_reset_token(db: Session, token: str) -> models.AdminPasswordResetToken | None:
    row = db.execute(
        select(models.AdminPasswordResetToken).where(
            models.AdminPasswordResetToken.token_hash == hash_api_key(token)
        )
    ).scalar_one_or_none()
    if row is None or row.used_at is not None or _aware(row.expires_at) < _utcnow():
        return None
    return row


@router.get("/admin/reset/{token}", response_class=HTMLResponse)
def admin_reset_form(token: str, request: Request, db: Session = Depends(get_db)):
    if _valid_reset_token(db, token) is None:
        return redirect("/admin/forgot", error="That reset link has expired or was already used.")
    response = render(request, "admin_reset.html", token=token)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.post("/admin/reset/{token}")
def admin_reset_submit(
    token: str,
    request: Request,
    password: Annotated[str, Form()],
    confirm: Annotated[str, Form()],
    db: Session = Depends(get_db),
):
    row = _valid_reset_token(db, token)
    if row is None:
        return redirect("/admin/forgot", error="That reset link has expired or was already used.")
    problem = _password_problem(password, confirm)
    if problem:
        return redirect(f"/admin/reset/{token}", error=problem)
    row.used_at = _utcnow()
    row.admin_user.password_hash = hash_password(password)
    db.commit()
    request.session.pop(ADMIN_SESSION_KEY, None)
    return redirect("/admin/login", msg="Password changed. Sign in with the new one.")


# ---------------------------------------------------------------------------
# Admin dashboard
# ---------------------------------------------------------------------------


@router.get("/admin", response_class=HTMLResponse)
def admin_dashboard(
    request: Request,
    category: str = "",
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    return _dashboard(request, admin, db, category=category)


def _dashboard(
    request: Request,
    admin: models.AdminUser,
    db: Session,
    category: str = "",
    new_key: str | None = None,
    new_key_name: str = "",
) -> HTMLResponse:
    settings = []
    for spec in notify.SETTINGS:
        value = notify.get_setting(db, spec.key)
        settings.append(
            {
                "spec": spec,
                # Secrets are never sent back to the browser, only whether one is set.
                "value": "" if spec.secret else value,
                "is_set": bool(value),
                "locked": notify.env_locked(spec.key),
            }
        )
    admins = db.execute(select(models.AdminUser).order_by(models.AdminUser.email)).scalars().all()
    pending, _ = notify.build_digest(db)
    return render(
        request,
        "admin.html",
        admin=admin,
        admins=admins,
        settings=settings,
        smtp_ready=notify.smtp_configured(db),
        email_log=notify.recent_email_log(db, category=category),
        log_category=category,
        email_categories=notify.EMAIL_CATEGORIES,
        pending_count=pending,
        api_keys=db.execute(select(models.ApiKey).order_by(models.ApiKey.created_at.desc())).scalars().all(),
        new_key=new_key,
        new_key_name=new_key_name,
    )


# ---------------------------------------------------------------------------
# API keys (the admin manages all of them; only the admin can create
# full-access "parent" keys, parents create read-only keys on /parent/api-keys)
# ---------------------------------------------------------------------------


@router.post("/admin/api-keys/add", response_class=HTMLResponse)
def admin_api_key_add(
    request: Request,
    name: Annotated[str, Form()],
    scope: Annotated[str, Form()] = models.API_SCOPE_PARENT,
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    name = name.strip()
    if not name:
        return redirect("/admin", error="Give the key a name, e.g. Home Assistant.")
    if scope not in (models.API_SCOPE_PARENT, models.API_SCOPE_READ):
        return redirect("/admin", error="Unknown key type.")
    key = generate_api_key()
    db.add(models.ApiKey(
        name=name[:64], key_hash=hash_api_key(key), prefix=key[:8], scope=scope, created_by_admin_id=admin.id,
    ))
    db.commit()
    # Rendered directly (not a redirect) so the key never lands in a URL.
    response = _dashboard(request, admin, db, new_key=key, new_key_name=name)
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/admin/api-keys/{key_id}/delete")
def admin_api_key_delete(
    key_id: int,
    admin: models.AdminUser = Depends(current_admin),  # noqa: ARG001
    db: Session = Depends(get_db),
):
    key = db.get(models.ApiKey, key_id)
    if key is None:
        return redirect("/admin", error="Key not found.")
    name = key.name
    db.delete(key)
    db.commit()
    return redirect("/admin", msg=f"Revoked key '{name}'. Anything using it stops working now.")


_BOOL_SETTINGS = {"smtp_use_tls", "alerts_enabled", "pushover_enabled", "digest_enabled"}


@router.post("/admin/settings")
async def admin_settings_save(
    request: Request,
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    form = await request.form()
    for spec in notify.SETTINGS:
        if notify.env_locked(spec.key):
            continue
        if spec.key in _BOOL_SETTINGS:
            notify.set_setting(db, spec.key, "true" if form.get(spec.key) == "on" else "false", admin.id)
            continue
        raw = str(form.get(spec.key, "")).strip()
        if spec.secret:
            if form.get(f"clear_{spec.key}") == "on":
                notify.set_setting(db, spec.key, "", admin.id)
            elif raw:  # blank keeps the stored secret
                notify.set_setting(db, spec.key, raw, admin.id)
            continue
        if spec.key == "smtp_port" and raw and not raw.isdigit():
            return redirect("/admin", error="SMTP port must be a number.")
        if spec.key == "digest_time" and raw and not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", raw):
            return redirect("/admin", error="Digest time must look like 19:00.")
        notify.set_setting(db, spec.key, raw, admin.id)
    db.commit()
    return redirect("/admin", msg="Settings saved.")


@router.post("/admin/test-email")
def admin_test_email(
    background: BackgroundTasks,
    recipient: Annotated[str, Form()],
    admin: models.AdminUser = Depends(current_admin),
):
    if not _EMAIL_RE.match(recipient.strip()):
        return redirect("/admin", error="Enter a valid email address.")
    body = (
        "This is a test email from Choremeleon.\n\n"
        f"Sent by admin {admin.email} at {datetime.now(timezone.utc):%Y-%m-%d %H:%M} UTC.\n"
        "If you can read this, outbound email works."
    )
    background.add_task(notify.send_email, recipient.strip(), "Choremeleon test email", body, "test")
    return redirect("/admin", msg=f"Test email queued to {recipient.strip()}. Check the log below in a few seconds.")


@router.post("/admin/test-pushover")
def admin_test_pushover(admin: models.AdminUser = Depends(current_admin)):
    ok = notify.send_pushover("Choremeleon test", f"Test notification from admin {admin.email}.")
    if ok:
        return redirect("/admin", msg="Pushover test sent.")
    return redirect("/admin", error="Pushover test failed. Check the user key and app token.")


@router.post("/admin/digest-now")
def admin_digest_now(admin: models.AdminUser = Depends(current_admin)):  # noqa: ARG001
    count, sent = notify.send_digest_now()
    if not count:
        return redirect("/admin", msg="Nothing is pending, so no digest was sent.")
    return redirect("/admin", msg=f"Digest of {count} pending request(s) sent to {sent} recipient(s).")


@router.post("/admin/password")
def admin_change_password(
    request: Request,
    current: Annotated[str, Form()],
    password: Annotated[str, Form()],
    confirm: Annotated[str, Form()],
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    if not verify_secret(current, admin.password_hash):
        return redirect("/admin", error="Current password is wrong.")
    problem = _password_problem(password, confirm)
    if problem:
        return redirect("/admin", error=problem)
    admin.password_hash = hash_password(password)
    db.commit()
    # Other devices signed in as this admin are signed out; this one stays in.
    request.session[ADMIN_STAMP_KEY] = admin_stamp(admin.id, admin.password_hash)
    return redirect("/admin", msg="Password changed. Other devices were signed out.")


@router.post("/admin/admins/add")
def admin_add_admin(
    request: Request,
    background: BackgroundTasks,
    email: Annotated[str, Form()],
    admin: models.AdminUser = Depends(current_admin),  # noqa: ARG001
    db: Session = Depends(get_db),
):
    email = email.strip().lower()
    if not _EMAIL_RE.match(email):
        return redirect("/admin", error="Enter a valid email address.")
    if find_admin(db, email):
        return redirect("/admin", error="That address is already an admin.")
    # Random unusable password; the new admin sets their own via the emailed link.
    new_admin = create_admin(db, email, generate_token())
    _issue_reset(db, new_admin, _link_base(request, db), background)
    return redirect("/admin", msg=f"Added {email}. A link to set their password was emailed (valid 1 hour).")


@router.post("/admin/admins/{admin_id}/reset")
def admin_send_reset(
    admin_id: int,
    request: Request,
    background: BackgroundTasks,
    admin: models.AdminUser = Depends(current_admin),  # noqa: ARG001
    db: Session = Depends(get_db),
):
    target = db.get(models.AdminUser, admin_id)
    if target is None:
        return redirect("/admin", error="Admin not found.")
    _issue_reset(db, target, _link_base(request, db), background)
    return redirect("/admin", msg=f"Password reset link emailed to {target.email}.")


@router.post("/admin/admins/{admin_id}/toggle")
def admin_toggle_admin(
    admin_id: int,
    admin: models.AdminUser = Depends(current_admin),
    db: Session = Depends(get_db),
):
    target = db.get(models.AdminUser, admin_id)
    if target is None:
        return redirect("/admin", error="Admin not found.")
    if target.id == admin.id:
        return redirect("/admin", error="You can't deactivate your own account.")
    target.is_active = not target.is_active
    db.commit()
    return redirect("/admin", msg=f"{target.email} is now {'active' if target.is_active else 'deactivated'}.")


# ---------------------------------------------------------------------------
# Setup gate (fresh installs only)
# ---------------------------------------------------------------------------

_GATE_ALLOWED_PREFIXES = ("/setup-admin", "/login", "/static", "/healthz", "/manifest.webmanifest", "/admin/login")


def admin_gate(request: Request) -> RedirectResponse | None:
    """On a fresh install, send every page to /setup-admin until an admin exists."""
    if not getattr(request.app.state, "admin_setup_gate", False):
        return None
    if not request.app.state.admin_setup_needed:
        return None
    if request.url.path.startswith(_GATE_ALLOWED_PREFIXES):
        return None
    return RedirectResponse("/setup-admin", status_code=status.HTTP_303_SEE_OTHER)
