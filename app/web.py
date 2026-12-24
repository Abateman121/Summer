"""Shared web helpers: the Jinja2 environment, rendering and redirects.

Lives outside main.py so route modules (main.py, admin.py) can share one
template environment without importing each other.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

from fastapi import Request, status
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app import achievements
from app.auth import ADMIN_SESSION_KEY, is_authenticated, require_kid_pin

APP_VERSION = "0.27.1"

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
TEMPLATES_DIR = BASE_DIR / "templates"

templates = Jinja2Templates(directory=str(TEMPLATES_DIR))


def _fmt_time(dt: datetime) -> str:
    """Format hour:minute AM/PM portably (`%-I` isn't available on Windows)."""
    raw = dt.strftime("%I:%M %p").lstrip("0")
    return raw or "12:00 AM"


def _fmt_day(d) -> str:  # noqa: ANN001 - accepts date or datetime
    """Format 'Mon DD' (no zero-pad) portably across platforms."""
    return f"{d.strftime('%b')} {int(d.strftime('%d'))}"


def humanize(dt: datetime) -> str:
    """Format a stored (UTC) datetime for the UI, e.g. 'Today 3:42 PM'.

    Uses the app's TZ setting, the same zone streaks and weeks use.
    """
    tz = achievements._local_tz()
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    local = dt.astimezone(tz)
    now = datetime.now(tz)
    if local.date() == now.date():
        return f"Today {_fmt_time(local)}"
    if local.date() == (now - timedelta(days=1)).date():
        return f"Yesterday {_fmt_time(local)}"
    if (now - local).days < 7:
        return f"{local.strftime('%a')} {_fmt_time(local)}"
    return _fmt_day(local)


def timespan(completion) -> str:  # noqa: ANN001 - a ChoreCompletion
    """'3:10 PM – 3:35 PM (25 min)' for a chore with times, else ''."""
    if not completion.started_at or not completion.ended_at:
        return ""
    tz = achievements._local_tz()
    start, end = (achievements._utc(t) for t in (completion.started_at, completion.ended_at))
    minutes = int((end - start).total_seconds() // 60)
    return f"{_fmt_time(start.astimezone(tz))} – {_fmt_time(end.astimezone(tz))} ({minutes} min)"


def week_label(now: datetime | None = None) -> str:
    if now is None:
        now = datetime.now(achievements._local_tz())
    monday = now - timedelta(days=now.weekday())
    return f"Week of {_fmt_day(monday)}, {monday.year}"


templates.env.filters["humantime"] = humanize
templates.env.filters["timespan"] = timespan
templates.env.globals["week_label"] = week_label
templates.env.globals["app_version"] = APP_VERSION
templates.env.globals["kid_pin_required"] = require_kid_pin()


def render(request: Request, template_name: str, **context) -> HTMLResponse:
    """Render a template with the standard context (auth state, flashes)."""
    base = {
        "is_parent": is_authenticated(request),
        "is_admin": bool(request.session.get(ADMIN_SESSION_KEY)),
        "admin_setup_needed": getattr(request.app.state, "admin_setup_needed", False),
        "msg": request.query_params.get("msg"),
        "error": request.query_params.get("error"),
    }
    base.update(context)
    return templates.TemplateResponse(request, template_name, base)


def redirect(path: str, msg: str | None = None, error: str | None = None) -> RedirectResponse:
    # urlencode so "+", "&", "#" and "%" in names/messages survive the trip
    qs = {k: v for k, v in (("msg", msg), ("error", error)) if v}
    if qs:
        sep = "&" if "?" in path else "?"
        path = f"{path}{sep}{urlencode(qs)}"
    return RedirectResponse(url=path, status_code=status.HTTP_303_SEE_OTHER)


def base_url(request: Request) -> str:
    """The URL the browser used to reach the app (fallback for email links)."""
    return str(request.base_url).rstrip("/")
