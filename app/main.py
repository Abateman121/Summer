"""FastAPI application: family routes, middleware, and startup hooks.

Family-facing routes (kids, parent PIN area, public API) live here; the
platform admin lives in app/admin.py and shares templates via app/web.py.
Sections below:
  1. App setup (middleware, static, templates)
  2. Startup / shutdown
  3. Helpers (balance/leaderboard computations over a Session)
  4. Public routes
  5. Auth routes (login / logout)
  6. Parent routes (quick actions + CRUD)
"""
from __future__ import annotations

import base64
import csv
import hashlib
import io
import logging
import os
import re
import secrets
import sqlite3
import tempfile
import zipfile
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from typing import Annotated, Optional
from urllib.parse import parse_qs, urlencode, urlsplit

from fastapi import BackgroundTasks, Depends, FastAPI, Form, HTTPException, Request, status
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.openapi.docs import get_swagger_ui_html
from fastapi.staticfiles import StaticFiles
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, selectinload
from starlette.background import BackgroundTask
from starlette.middleware.sessions import SessionMiddleware

from app import achievements, admin, ereader, logfile, models, notify, payday, reading, required, riddles, timed
from app import badges as badge_awards
from app.auth import (
    SESSION_EPOCH_SETTING,
    SESSION_KEY,
    api_key_from_request,
    clear_failed_attempts,
    generate_api_key,
    hash_api_key,
    hash_secret,
    is_authenticated,
    lock_keys,
    lockout_remaining,
    parent_pin,
    parent_stamp,
    pin_matches,
    record_failed_attempt,
    require_https,
    require_kid_pin,
    session_secret,
    set_session_epoch,
    valid_kid_pin,
    verify_secret,
)
from app.database import SessionLocal, get_db, init_db, sqlite_path
from app.seed import seed_if_empty
from app.web import APP_VERSION, STATIC_DIR, base_url, templates
from app.web import redirect as _redirect
from app.web import render as _render

log = logging.getLogger("summer")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"))
# Also write the log to a rotating file beside the database (survives redeploys).
logfile.setup(str(sqlite_path()) if sqlite_path() else None)


# ---------------------------------------------------------------------------
# 2. Startup / shutdown
# ---------------------------------------------------------------------------


@asynccontextmanager
async def lifespan(app: FastAPI):
    fresh = init_db()
    db = SessionLocal()
    try:
        seed_if_empty(db)
        set_session_epoch(notify.get_setting(db, SESSION_EPOCH_SETTING))
        badge_awards.sync_all(db)  # first start of v0.11.0 sets the badge fresh-start date
        no_admin = admin.admin_count(db) == 0
        notify.prune_email_log(db)
    finally:
        db.close()
    # Fresh installs are gated to /setup-admin until an admin exists;
    # upgraded installs only get a banner on /parent (see admin.py).
    app.state.admin_setup_needed = no_admin
    app.state.admin_setup_gate = fresh and no_admin
    scheduler = notify.DigestScheduler()
    scheduler.start()
    log.info("Choremeleon is ready.")
    yield
    scheduler.stop()


# ---------------------------------------------------------------------------
# 1. App setup
# ---------------------------------------------------------------------------

# The API docs are only for a logged-in parent (see /docs below), not public.
app = FastAPI(title="Choremeleon", version=APP_VERSION, lifespan=lifespan,
              docs_url=None, redoc_url=None, openapi_url=None)

_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}
# Only the app's own script files run, so code that ends up in a chore name or
# note does nothing. Inline styles stay allowed: kid colors and progress bars
# use them. The e-reader and /docs send their own policy.
_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data:; object-src 'none'; base-uri 'self'; form-action 'self'"
)
# Pages may only be framed by the app itself (clickjacking); /embed/* are
# read-only cards made for dashboards (Homepage), so they may be framed anywhere.
_NO_FRAMING = {
    "X-Frame-Options": "SAMEORIGIN",
    "Content-Security-Policy": _CSP + "; frame-ancestors 'self'",
    "Cross-Origin-Opener-Policy": "same-origin",
}
# Dashboards load these from their own address.
_SHARED_PATHS = ("/embed/", "/static/icons/")


@app.middleware("http")
async def security_headers(request: Request, call_next):
    response = await call_next(request)
    for name, value in _SECURITY_HEADERS.items():
        response.headers.setdefault(name, value)
    if request.url.path.startswith("/embed/"):
        response.headers.setdefault("Content-Security-Policy", _CSP)
    else:
        for name, value in _NO_FRAMING.items():
            response.headers.setdefault(name, value)
    if not request.url.path.startswith(_SHARED_PATHS):
        response.headers.setdefault("Cross-Origin-Resource-Policy", "same-origin")
    return response


@app.exception_handler(OverflowError)
async def _overflow_is_not_found(request: Request, exc: OverflowError):  # noqa: ARG001
    """An ID too big for SQLite (e.g. /kid/99999999999999999999) is simply unknown."""
    return PlainTextResponse("Not found", status_code=status.HTTP_404_NOT_FOUND)


@app.middleware("http")
async def admin_setup_gate(request: Request, call_next):
    if getattr(request.app.state, "admin_setup_needed", False):
        # An admin may have been created from the CLI since startup.
        db = SessionLocal()
        try:
            request.app.state.admin_setup_needed = admin.admin_count(db) == 0
        finally:
            db.close()
    blocked = admin.admin_gate(request)
    if blocked is not None:
        return blocked
    response = await call_next(request)
    if getattr(request.state, "api_parent", False) and response.status_code == status.HTTP_303_SEE_OTHER:
        return _redirect_as_json(response.headers.get("location", ""))
    return response


def _redirect_as_json(location: str) -> JSONResponse:
    """Turn a parent route's redirect + flash message into a JSON answer.

    Parent routes answer browsers with 303 + ?msg= / ?error=. When the
    caller used a full-access API key, it gets
    {"ok", "message", "error", "location"} instead (400 when there's an error).
    """
    parts = urlsplit(location)
    query = parse_qs(parts.query)
    error = query.get("error", [None])[0]
    message = query.get("msg", [None])[0]
    return JSONResponse(
        {"ok": error is None, "message": message, "error": error, "location": parts.path},
        status_code=status.HTTP_400_BAD_REQUEST if error else status.HTTP_200_OK,
    )


class SecureCookieOnHttps:
    """Mark the session cookie Secure whenever the request came in over HTTPS.

    With FORWARDED_ALLOW_IPS set to the reverse proxy, uvicorn takes the
    scheme from its X-Forwarded-Proto, so visitors on the public https URL
    get a Secure cookie while LAN devices on plain http (the kids' tablet)
    keep working. FORCE_HTTPS=true still makes it Secure everywhere.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope.get("scheme") != "https":
            return await self.app(scope, receive, send)

        async def send_secure(message):
            if message["type"] == "http.response.start":
                headers = []
                for name, value in message.get("headers", []):
                    if name.lower() == b"set-cookie" and value.startswith(b"session=") \
                            and b"; secure" not in value.lower():
                        value += b"; secure"
                    headers.append((name, value))
                message["headers"] = headers
            await send(message)

        return await self.app(scope, receive, send_secure)


# SessionMiddleware signs the cookie using SESSION_SECRET. Added after the
# @app.middleware functions so it runs before them (outer) and the setup
# gate can read the session. FORCE_HTTPS=true makes the cookie Secure even
# on plain http; SecureCookieOnHttps (outermost) does it for https requests.
app.add_middleware(
    SessionMiddleware,
    secret_key=session_secret(),
    max_age=60 * 60 * 24 * 7,  # 1 week
    same_site="lax",
    https_only=require_https(),
)
app.add_middleware(SecureCookieOnHttps)

app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
app.include_router(admin.router)
app.include_router(reading.router)
app.include_router(ereader.router)
app.include_router(required.router)


def _utcnow() -> datetime:
    """Return the current UTC time. Used for stamping approval timestamps."""
    return datetime.now(timezone.utc)


# Curated emoji set the parent can pick from for a kid's avatar. Roughly
# grouped: mammals, bears, misc animals, mythical / dinos, sea / bugs, fun.
# The first entry is the default for new kids (matches the existing seed).
KID_AVATAR_CHOICES: list[str] = [
    "🦊", "🦁", "🐯", "🐰", "🐱", "🐶", "🐕", "🐩",
    "🐼", "🐨", "🐻", "🐻‍❄️",
    "🐸", "🐵", "🐮", "🐷", "🦉", "🐢",
    "🦄", "🐲", "🐉", "🦖", "🦕",
    "🐬", "🐳", "🦋", "🐝", "🐙",
    "⚡", "🌈", "🚀", "🤖",
]
templates.env.globals["kid_avatars"] = KID_AVATAR_CHOICES

# Curated emoji set for chore category icons. Roughly grouped by area so the
# picker feels organized: misc / default, rooms, food/kitchen, cleaning,
# outdoors, animals, school, sports, more misc. The first entry ("⭐") is
# the default for new categories and matches the existing seed.
CATEGORY_EMOJI_CHOICES: list[str] = [
    # Default / misc
    "⭐", "🌟", "✨", "💫", "❤️", "🔔", "🎁", "🏆",
    # Rooms
    "🛏️", "🛋️", "🚪", "🪟", "🪑", "🚽", "🛁", "🚿",
    # Kitchen / food
    "🍳", "🥣", "🍽️", "🥄", "🍴", "🧽", "🧊",
    # Cleaning / laundry
    "🧹", "🧼", "🧴", "🧺", "🗑️",
    # Outdoors / garden
    "🌳", "🌲", "🌱", "🌻", "🌷", "🌿", "🍂", "⛲",
    # Animals / pets
    "🐶", "🐱", "🐰", "🐹", "🐠", "🐦", "🐢", "🐾",
    # School / learning
    "📚", "✏️", "📝", "🎒", "📖", "🎨", "🎵", "🧮",
    # Sports / active
    "⚽", "🏀", "🚴", "🏊", "🎮", "🎲", "🪀", "🛹",
]
templates.env.globals["category_emojis"] = CATEGORY_EMOJI_CHOICES

# Curated emoji set for reward icons. Roughly grouped: food/treats,
# activities, outings, toys/objects, misc/bonus. The first entry ("🎁")
# matches the seed's default and is the suggested default for new rewards.
REWARD_EMOJI_CHOICES: list[str] = [
    # Food / treats
    "🎁", "🍦", "🍕", "🍔", "🍫", "🍩", "🍪", "🍿",
    "🎂", "🍰", "🍭", "🍬", "🧃", "🥤", "🍓", "🌮",
    # Activities
    "🎮", "🎲", "🪀", "🎨", "🎵", "🎬", "📺", "🎳",
    # Outings
    "🎢", "🎡", "🎠", "🏖️", "⛺", "🎿", "🚴", "🏊",
    "🏕️", "🌙",  # sleepover / late night
    # Toys / objects
    "🧸", "🎈", "🪁", "🏆", "🛹", "📚", "🎟️", "💰",
    "📱",  # screen time
    # Misc / bonus
    "⭐", "🌟", "✨", "💫", "❤️", "🔔", "🎉", "🎊",
]
templates.env.globals["reward_emojis"] = REWARD_EMOJI_CHOICES

# Suggested categories for the deduction form. The schema is a free-form
# text field on Deduction.category so the parent can tag new behavior
# types without a migration — the suggestions are just datalist entries
# in the input for the common cases.
DEDUCTION_CATEGORY_SUGGESTIONS: list[str] = [
    "Behavior",
    "Missed routine",
    "Attitude",
    "Talking back",
    "Fighting",
    "Other",
]
templates.env.globals["deduction_categories"] = DEDUCTION_CATEGORY_SUGGESTIONS

_HEX_COLOR = re.compile(r"^#[0-9a-fA-F]{6}$")


@app.get("/healthz", response_class=PlainTextResponse, include_in_schema=False)
def healthz() -> str:
    return "ok"


# ---------------------------------------------------------------------------
# 3. Helpers (per-request DB queries)
# ---------------------------------------------------------------------------


def _sum_by_kid(db: Session, column, kid_col, *where) -> dict[int, int]:
    q = select(kid_col, func.coalesce(func.sum(column), 0)).group_by(kid_col)
    for cond in where:
        q = q.where(cond)
    return dict(db.execute(q).all())


# SQL twin of achievements.counted_points: points up to the chore's own value.
_COUNTED = func.min(
    func.coalesce(models.ChoreCompletion.points_earned, 0),
    func.coalesce(models.ChoreCompletion.base_points, models.ChoreCompletion.points_earned, 0),
)


# Entries for points a parent gave: they count in full.
_PARENT_POINTS = (achievements.PARENT_POINTS_CHORE, achievements.OLD_PARENT_CHORE)


def _base_points(chore: models.Chore, given: int, count_extra: bool) -> int:
    """What a chore's completion may count for; the rest is bonus. The parent
    can let extra points count too."""
    return given if count_extra else chore.points


def _bonus_msg(c: models.ChoreCompletion) -> str:
    bonus = achievements.bonus_points(c)
    return f" {bonus} of them are bonus: they can be spent but don't count toward badges or the week." if bonus else ""


def _kid_balances(db: Session, kid_id: int | None = None) -> dict[int, int]:
    """Return {kid_id: current_balance} (all kids, or just `kid_id`).

    Only approved completions and redemptions count — pending requests
    haven't been awarded/spent yet, and denied rows never count.
    Deductions (always negative) are added, which subtracts them.
    """
    C, R, D = models.ChoreCompletion, models.RewardRedemption, models.Deduction
    only = (lambda col: [col == kid_id]) if kid_id is not None else (lambda col: [])
    earned = _sum_by_kid(db, C.points_earned, C.kid_id, C.status == models.STATUS_APPROVED, *only(C.kid_id))
    spent = _sum_by_kid(db, R.points_spent, R.kid_id, R.status == models.STATUS_APPROVED, *only(R.kid_id))
    deducted = _sum_by_kid(db, D.points, D.kid_id, *only(D.kid_id))
    balances: dict[int, int] = defaultdict(int)
    for k, v in earned.items():
        balances[k] += v
    for k, v in spent.items():
        balances[k] -= v
    for k, v in deducted.items():
        balances[k] += v
    return dict(balances)


def _kid_balance(db: Session, kid_id: int) -> int:
    """One kid's current balance. Every balance check must use this so
    deductions are never left out."""
    return _kid_balances(db, kid_id).get(kid_id, 0)


def _weekly_totals(db: Session, day: date | None = None) -> dict[str, dict[int, int]]:
    """The week's (Mon-Sun, local; this week unless `day` falls in another)
    approved earned / bonus / spent and deductions per kid.

    `earned` leaves out bonus points (they don't count toward the week).
    `deducted` values are negative or zero.
    """
    start, end = achievements.week_bounds(day)
    C, R, D = models.ChoreCompletion, models.RewardRedemption, models.Deduction
    in_week = (C.status == models.STATUS_APPROVED, C.completed_at >= start, C.completed_at < end)
    return {
        "earned": _sum_by_kid(db, _COUNTED, C.kid_id, *in_week),
        "bonus": _sum_by_kid(db, func.coalesce(C.points_earned, 0) - _COUNTED, C.kid_id, *in_week),
        "spent": _sum_by_kid(
            db, R.points_spent, R.kid_id,
            R.status == models.STATUS_APPROVED, R.redeemed_at >= start, R.redeemed_at < end,
        ),
        "deducted": _sum_by_kid(db, D.points, D.kid_id, D.created_at >= start, D.created_at < end),
    }


def _leaderboard(db: Session) -> list[dict]:
    """Return kids ranked by this week's score (Mon-Sun, local time).

    Score = approved chore points earned this week (no bonus points) + this
    week's deductions (which are negative), so behavior deductions cost rank.
    The ranking resets every Monday; spending points never lowers a
    kid's rank. Kids with the same score share a rank (1, 1, 3), and
    medals only go to kids whose score is above 0. Each row also carries
    the week's earned / spent / deducted so the cards show the same
    numbers the ranking uses, plus the kid's savings goal.
    """
    kids = db.execute(
        select(models.Kid).options(selectinload(models.Kid.goal_reward)).order_by(models.Kid.name)
    ).scalars().all()
    balances = _kid_balances(db)
    week = _weekly_totals(db)
    earned, spent, deducted = week["earned"], week["spent"], week["deducted"]

    result = []
    for kid, points, rank, medal in _rank_kids(kids, lambda k: earned.get(k, 0) + deducted.get(k, 0)):
        balance = balances.get(kid.id, 0)
        result.append(
            {
                "kid": kid,
                "balance": balance,
                "weekly": points,
                "weekly_earned": earned.get(kid.id, 0),
                "weekly_bonus": week["bonus"].get(kid.id, 0),
                "weekly_spent": spent.get(kid.id, 0),
                "weekly_deducted": deducted.get(kid.id, 0),
                "goal": _goal_progress(kid, balance),
                "rank": rank,
                "medal": medal,
            }
        )
    return result


def _all_time_leaderboard(db: Session) -> list[dict]:
    """Return kids ranked by all-time score: every approved chore point
    ever earned (no bonus points) + all deductions. Same rule as the weekly board without
    the week window, so spending points never lowers a kid's rank."""
    C, D = models.ChoreCompletion, models.Deduction
    kids = db.execute(
        select(models.Kid).options(selectinload(models.Kid.goal_reward)).order_by(models.Kid.name)
    ).scalars().all()
    balances = _kid_balances(db)
    earned = _sum_by_kid(db, _COUNTED, C.kid_id, C.status == models.STATUS_APPROVED)
    deducted = _sum_by_kid(db, D.points, D.kid_id)
    return [
        {
            "kid": kid,
            "points": points,
            "balance": balances.get(kid.id, 0),
            "goal": _goal_progress(kid, balances.get(kid.id, 0)),
            "rank": rank,
            "medal": medal,
        }
        for kid, points, rank, medal in _rank_kids(kids, lambda k: earned.get(k, 0) + deducted.get(k, 0))
    ]


def _week_results(db: Session, week: date) -> list[dict]:
    """A finished (or the current) week's board for the parent History page:
    the same ranking as the home leaderboard, plus that week's weekly
    badges and Payday result per kid."""
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    totals = _weekly_totals(db, week)
    earned, spent, deducted = totals["earned"], totals["spent"], totals["deducted"]
    badges: dict[int, list[dict]] = defaultdict(list)
    for b in db.execute(select(models.KidBadge).where(models.KidBadge.period == week.isoformat())).scalars():
        spec = achievements.BADGES_BY_KEY.get(b.badge_key)
        if spec:
            badges[b.kid_id].append(spec)
    paydays = {
        p.kid_id: p for p in db.execute(select(models.PaydayWeek).where(models.PaydayWeek.week == week)).scalars()
    }
    return [
        {
            "kid": kid,
            "points": points,
            "earned": earned.get(kid.id, 0),
            "bonus": totals["bonus"].get(kid.id, 0),
            "spent": spent.get(kid.id, 0),
            "deducted": deducted.get(kid.id, 0),
            "badges": badges.get(kid.id, []),
            "payday": paydays.get(kid.id),
            "rank": rank,
            "medal": medal,
        }
        for kid, points, rank, medal in _rank_kids(kids, lambda k: earned.get(k, 0) + deducted.get(k, 0))
    ]


def _rank_kids(kids, score) -> list[tuple]:
    """Sort kids by score(kid_id), highest first, as (kid, points, rank, medal).

    Kids with the same score share a rank (1, 1, 3); medals only go to
    kids whose score is above 0.
    """
    ranked = sorted(kids, key=lambda k: (-score(k.id), k.name.lower()))
    medals = {1: "🥇", 2: "🥈", 3: "🥉"}
    result = []
    rank = 0
    prev_score = None
    for idx, kid in enumerate(ranked):
        points = score(kid.id)
        if points != prev_score:
            rank = idx + 1
            prev_score = points
        result.append((kid, points, rank, medals.get(rank) if points > 0 else None))
    return result


def _goal_progress(kid: models.Kid, balance: int) -> dict | None:
    """Savings-goal progress for a kid, or None if no (active) goal is pinned."""
    reward = kid.goal_reward
    if reward is None or not reward.is_active:
        return None
    cost = max(reward.cost, 1)
    return {
        "reward": reward,
        "have": max(balance, 0),
        "cost": cost,
        "percent": max(0, min(100, int(balance * 100 / cost))),
        "remaining": max(cost - balance, 0),
    }


def _kid_pin_error(kid: models.Kid, given: str) -> str | None:
    """Check a kid's PIN when KID_PIN_REQUIRED is on.

    Returns an error message for the kid, or None if they may proceed.
    Wrong PINs count toward a per-kid lockout so siblings can't guess.
    """
    if not require_kid_pin():
        return None
    if not kid.pin:
        return "Your PIN hasn't been set up. Ask a parent to assign you one."
    key = f"kid:{kid.id}"
    wait = lockout_remaining(key)
    if wait:
        return f"Too many wrong PINs. Try again in {wait // 60 + 1} min, or ask a parent."
    if not verify_secret(given, kid.pin):
        record_failed_attempt(key)
        return "Wrong PIN. Ask a parent if you forgot it."
    clear_failed_attempts(key)
    return None


def _daily_done_today(db: Session, kid_id: int) -> set[int]:
    """IDs of daily chores this kid already logged today (saved, pending or approved)."""
    start, end = achievements.day_bounds()
    C = models.ChoreCompletion
    return set(
        db.execute(
            select(C.chore_id)
            .join(models.Chore, models.Chore.id == C.chore_id)
            .where(C.kid_id == kid_id)
            .where(models.Chore.is_daily.is_(True))
            .where(C.status.in_((models.STATUS_WAITING, models.STATUS_PENDING, models.STATUS_APPROVED)))
            .where(C.completed_at >= start, C.completed_at < end)
        ).scalars().all()
    )


def _active_chores(db: Session) -> list[models.Chore]:
    return list(
        db.execute(
            select(models.Chore)
            .options(selectinload(models.Chore.category))
            .where(models.Chore.is_active.is_(True))
            .order_by(models.Chore.name)
        ).scalars().all()
    )


def _active_rewards(db: Session) -> list[models.Reward]:
    return list(
        db.execute(
            select(models.Reward).where(models.Reward.is_active.is_(True)).order_by(models.Reward.cost)
        ).scalars().all()
    )


def _alert(background: BackgroundTasks, request: Request, kid: models.Kid, what: str, kind: str) -> None:
    """Queue the pending-request alert (Pushover) after the response is sent."""
    background.add_task(notify.alert_new_request, kid.name, what, kind, base_url(request))


# ---------------------------------------------------------------------------
# 4. Public routes
# ---------------------------------------------------------------------------


@app.get("/", response_class=HTMLResponse)
def home(request: Request, db: Session = Depends(get_db), board: str = "week") -> HTMLResponse:
    """Home page. `?board=all` swaps the weekly top 3 for the all-time one
    (the leaderboard heading links back and forth); kid cards stay weekly."""
    all_time = board == "all"
    return _render(
        request,
        "index.html",
        leaderboard=_leaderboard(db),
        home_banner=notify.get_setting(db, riddles.NOTE_KEY),
        riddle=riddles.current(db),
        must_do_status=required.status(db, list(db.execute(select(models.Kid.id)).scalars())),
        all_time=all_time,
        top=_all_time_leaderboard(db) if all_time else None,
    )


@app.get("/embed/kids", response_class=HTMLResponse)
def embed_kids(
    request: Request, db: Session = Depends(get_db), theme: str = "light", refresh: int = 60, board: str = "week"
) -> HTMLResponse:
    """Bare kid cards for a dashboard iframe (e.g. Homepage).

    Same public data as the home page, so no key is needed.
    `?theme=dark` matches dark dashboards; `?refresh=` is the reload
    interval in seconds (clamped to 15 s - 1 h); `?board=all` ranks the
    cards by all-time score (a link in the frame swaps back and forth).
    """
    all_time = board == "all"
    return _render(
        request,
        "embed_kids.html",
        leaderboard=_all_time_leaderboard(db) if all_time else _leaderboard(db),
        must_do_status=required.status(db, list(db.execute(select(models.Kid.id)).scalars())),
        cards_all_time=all_time,
        theme="dark" if theme == "dark" else "light",
        refresh=min(max(refresh, 15), 3600),
    )


_HISTORY_LIMIT = 200


@app.get("/kid/{kid_id}", response_class=HTMLResponse)
def kid_detail(kid_id: int, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    kid = db.execute(
        select(models.Kid).options(selectinload(models.Kid.goal_reward)).where(models.Kid.id == kid_id)
    ).scalar_one_or_none()
    if kid is None:
        raise HTTPException(status_code=404, detail="Kid not found")
    badge_awards.sync_all(db)  # pay any badge just reached before the balance is read

    # One load of the kid's full history (with chore/reward rows preloaded);
    # balance, streak, badges, this-week totals and the timeline all use it.
    completions = db.execute(
        select(models.ChoreCompletion)
        .options(selectinload(models.ChoreCompletion.chore))
        .where(models.ChoreCompletion.kid_id == kid_id)
        .order_by(models.ChoreCompletion.completed_at.desc())
    ).scalars().all()
    redemptions = db.execute(
        select(models.RewardRedemption)
        .options(selectinload(models.RewardRedemption.reward))
        .where(models.RewardRedemption.kid_id == kid_id)
        .order_by(models.RewardRedemption.redeemed_at.desc())
    ).scalars().all()
    deductions = db.execute(
        select(models.Deduction)
        .where(models.Deduction.kid_id == kid_id)
        .order_by(models.Deduction.created_at.desc())
    ).scalars().all()

    balance = achievements.compute_balance(completions, redemptions, deductions)
    days = achievements.done_days(completions)
    streak = achievements.streak_from_days(days)
    badges = badge_awards.badge_board(db, kid)

    week_start, week_end = achievements.week_bounds()

    def in_week(dt: datetime) -> bool:
        return week_start <= (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)) < week_end

    done_this_week = [c for c in completions if c.status == models.STATUS_APPROVED and in_week(c.completed_at)]
    this_week = {
        "earned": sum(achievements.counted_points(c) for c in done_this_week),
        "bonus": sum(achievements.bonus_points(c) for c in done_this_week),
        "spent": sum(r.points_spent or 0 for r in redemptions
                     if r.status == models.STATUS_APPROVED and in_week(r.redeemed_at)),
        "deducted": sum(d.points for d in deductions if in_week(d.created_at)),
    }
    this_week["net"] = this_week["earned"] + this_week["bonus"] - this_week["spent"] + this_week["deducted"]

    point_history = []
    for c in completions[:_HISTORY_LIMIT]:
        point_history.append({
            "date": c.completed_at,
            "description": c.chore.name if c.chore else "Unknown chore",
            "points": c.points_earned or 0,
            "points_type": "earned" if (c.points_earned or 0) > 0 else "spent",
            "bonus": achievements.bonus_points(c) if c.status == models.STATUS_APPROVED else 0,
            "status": c.status,
            "note": c.note,
            "times": templates.env.filters["timespan"](c),
            "type": "chore",
            "denial_reason": c.denial_reason,
            "chore": c.chore,
        })
    for r in redemptions[:_HISTORY_LIMIT]:
        point_history.append({
            "date": r.redeemed_at,
            "description": r.reward.name if r.reward else "Unknown reward",
            "points": -(r.points_spent or 0),
            "points_type": "spent",
            "status": r.status,
            "note": r.note,
            "type": "reward",
            "denial_reason": r.denial_reason,
            "reward": r.reward,
        })
    for d in deductions[:_HISTORY_LIMIT]:
        point_history.append({
            "date": d.created_at,
            "description": d.category or "Behavior",
            "points": d.points,
            "points_type": "spent",
            "status": "approved",  # deductions count immediately
            "note": d.reason,
            "type": "deduction",
            "denial_reason": "",
            "deduction": d,
        })
    point_history.sort(key=lambda x: x["date"], reverse=True)

    active_rewards = _active_rewards(db)
    return _render(
        request,
        "kid.html",
        kid=kid,
        point_history=point_history,
        balance=balance,
        streak=streak,
        badges=badges,
        must_dos=required.todays_list(db, kid.id),
        waiting_chores=required.waiting_chores(db, kid.id),
        payday_status=payday.kid_progress(db, kid),
        lifetime_earned=achievements.compute_lifetime_earned(completions),
        this_week=this_week,
        goal=_goal_progress(kid, balance),
        active_chores=_active_chores(db),
        done_today=_daily_done_today(db, kid.id),
        active_rewards=active_rewards,
        # What the kid typed, when a timed chore was sent back (see kid_request_chore).
        draft={k: request.query_params.get(k, "") for k in ("chore_id", "start_time", "end_time", "note", "fix")},
    )


@app.post("/kid/{kid_id}/goal")
def kid_set_goal(
    kid_id: int,
    reward_id: Annotated[int, Form()] = 0,
    kid_pin: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Kid-facing: pin a reward as the savings goal (0 clears it).

    Needs the kid's PIN when KID_PIN_REQUIRED is on, like every other kid action.
    """
    kid = db.get(models.Kid, kid_id)
    if kid is None:
        return _redirect("/", error="Unknown kid.")
    pin_error = _kid_pin_error(kid, kid_pin)
    if pin_error:
        return _redirect(f"/kid/{kid_id}", error=pin_error)
    if reward_id:
        reward = db.get(models.Reward, reward_id)
        if reward is None or not reward.is_active:
            return _redirect(f"/kid/{kid_id}", error="That reward isn't available right now.")
        kid.goal_reward_id = reward.id
        db.commit()
        return _redirect(f"/kid/{kid_id}", msg=f"🎯 Saving up for {reward.emoji} {reward.name}!")
    kid.goal_reward_id = None
    db.commit()
    return _redirect(f"/kid/{kid_id}", msg="Goal cleared.")


@app.get("/chores", response_class=HTMLResponse)
def chore_list(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    categories = db.execute(select(models.Category).order_by(models.Category.name)).scalars().all()
    grouped: dict[int | None, list[models.Chore]] = defaultdict(list)
    for chore in _active_chores(db):
        grouped[chore.category_id].append(chore)
    return _render(request, "chores.html", categories=categories, grouped_chores=grouped)


@app.get("/rewards", response_class=HTMLResponse)
def rewards_catalog(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    """Public kid-facing rewards catalog. Printable via the in-page button."""
    return _render(request, "rewards_public.html", rewards=_active_rewards(db))


@app.get("/print", response_class=HTMLResponse)
def printable_summary(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    week = _weekly_totals(db)
    week_start_utc, week_end_utc = achievements.week_bounds()

    # This-week activity per kid, oldest first
    this_week_completions: dict[int, list[models.ChoreCompletion]] = defaultdict(list)
    for c in db.execute(
        select(models.ChoreCompletion)
        .options(selectinload(models.ChoreCompletion.chore))
        .where(models.ChoreCompletion.completed_at >= week_start_utc)
        .where(models.ChoreCompletion.completed_at < week_end_utc)
        .where(models.ChoreCompletion.status == models.STATUS_APPROVED)
        .order_by(models.ChoreCompletion.completed_at.asc())
    ).scalars():
        this_week_completions[c.kid_id].append(c)

    this_week_redemptions: dict[int, list[models.RewardRedemption]] = defaultdict(list)
    for r in db.execute(
        select(models.RewardRedemption)
        .options(selectinload(models.RewardRedemption.reward))
        .where(models.RewardRedemption.redeemed_at >= week_start_utc)
        .where(models.RewardRedemption.redeemed_at < week_end_utc)
        .where(models.RewardRedemption.status == models.STATUS_APPROVED)
        .order_by(models.RewardRedemption.redeemed_at.asc())
    ).scalars():
        this_week_redemptions[r.kid_id].append(r)

    this_week_deductions: dict[int, list[models.Deduction]] = defaultdict(list)
    for d in db.execute(
        select(models.Deduction)
        .where(models.Deduction.created_at >= week_start_utc)
        .where(models.Deduction.created_at < week_end_utc)
        .order_by(models.Deduction.created_at.asc())
    ).scalars():
        this_week_deductions[d.kid_id].append(d)

    return _render(
        request,
        "print.html",
        kids=kids,
        balances=_kid_balances(db),
        weekly_earned=week["earned"],
        weekly_bonus=week["bonus"],
        weekly_spent=week["spent"],
        weekly_deducted=week["deducted"],
        this_week_completions=this_week_completions,
        this_week_redemptions=this_week_redemptions,
        this_week_deductions=this_week_deductions,
    )


# ---------------------------------------------------------------------------
# 5. Auth routes
# ---------------------------------------------------------------------------


def _safe_next(next_path: str) -> str:
    """Only allow local paths as a post-login target (no open redirect)."""
    if next_path.startswith("/") and not next_path.startswith("//") and "\\" not in next_path:
        return next_path
    return "/parent"


@app.get("/login", response_class=HTMLResponse)
def login_form(request: Request, next: str = "/parent") -> HTMLResponse:  # noqa: A002 - query name
    return _render(request, "login.html", next=_safe_next(next))


@app.post("/login")
def login_submit(
    request: Request,
    pin: Annotated[str, Form()],
    next: Annotated[str, Form()] = "/parent",  # noqa: A002 - form field name
) -> RedirectResponse:
    keys = lock_keys(request, "login")
    wait = lockout_remaining(*keys)
    if wait:
        return _redirect("/login", error=f"Too many wrong PINs. Try again in {wait // 60 + 1} min.")

    if not pin_matches(pin, parent_pin()):
        record_failed_attempt(*keys)
        return _redirect("/login", error="Wrong PIN — try again.")

    clear_failed_attempts(keys[0])
    request.session[SESSION_KEY] = parent_stamp()
    return _redirect(_safe_next(next), msg="Welcome back, parent!")


@app.post("/logout")
def logout(request: Request) -> RedirectResponse:
    """POST only, so another site can't log the parent out with a link."""
    request.session.pop(SESSION_KEY, None)
    return _redirect("/", msg="Logged out.")


# ---------------------------------------------------------------------------
# 6. Parent routes
# ---------------------------------------------------------------------------


# Writing last_used_at on every call would mean a DB write every few
# seconds from a dashboard; once a minute is plenty for "is this key used?".
_API_KEY_TOUCH_INTERVAL = timedelta(minutes=1)


def _lookup_api_key(request: Request, db: Session) -> models.ApiKey:
    """The API key row for this request, or a 401."""
    key = api_key_from_request(request)
    row = None
    if key:
        row = db.execute(
            select(models.ApiKey).where(models.ApiKey.key_hash == hash_api_key(key))
        ).scalar_one_or_none()
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid API key. Send it as 'X-API-Key: <key>' or 'Authorization: Bearer <key>'.",
        )
    now = _utcnow()
    last = row.last_used_at
    if last is not None and last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    if last is None or now - last > _API_KEY_TOUCH_INTERVAL:
        row.last_used_at = now
        db.commit()
    return row


def _require_parent_or_redirect(request: Request, db: Session = Depends(get_db)) -> None:
    """Gate for every parent route: the parent PIN session, or a full-access key.

    Browsers without a session are sent to /login. A request carrying an
    API key is never redirected: a full-access ("parent" scope) key gets
    in exactly like the PIN session (so every parent action is available
    to the API, including future ones), a read-only key gets 403 and a bad
    key 401. With a key, the route's redirect is answered as JSON (see
    `_redirect_as_json`).
    """
    if is_authenticated(request):
        return
    if api_key_from_request(request) is not None:
        row = _lookup_api_key(request, db)
        if row.scope != models.API_SCOPE_PARENT:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This API key is read-only. Parent actions need a full-access key, created by the admin on /admin.",
            )
        request.state.api_parent = True
        return
    raise HTTPException(
        status_code=status.HTTP_303_SEE_OTHER,
        headers={"Location": "/login"},
    )


@app.get("/openapi.json", include_in_schema=False, dependencies=[Depends(_require_parent_or_redirect)])
def openapi_schema() -> JSONResponse:
    """API schema, for a logged-in parent (or a full-access key) only."""
    return JSONResponse(app.openapi())


@app.get("/docs", include_in_schema=False, dependencies=[Depends(_require_parent_or_redirect)])
def api_docs() -> HTMLResponse:
    """Interactive API docs, for a logged-in parent only."""
    page = get_swagger_ui_html(openapi_url="/openapi.json", title="Choremeleon API",
                               swagger_favicon_url="/static/icons/favicon-32.png")
    # Swagger UI comes from a CDN and starts with one inline script, allowed by its hash.
    inline = re.search(rb"<script>(.*?)</script>", page.body, re.S).group(1)
    digest = base64.b64encode(hashlib.sha256(inline).digest()).decode()
    page.headers["Content-Security-Policy"] = (
        f"default-src 'self'; script-src https://cdn.jsdelivr.net 'sha256-{digest}'; "
        "style-src https://cdn.jsdelivr.net 'unsafe-inline'; img-src 'self' data:; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'self'"
    )
    return page


@app.post("/parent/logout-everywhere", dependencies=[Depends(_require_parent_or_redirect)])
def logout_everywhere(request: Request, db: Session = Depends(get_db)) -> RedirectResponse:
    """Invalidate every parent and admin session (e.g. a lost phone or a
    copied cookie); this device has to log in again too."""
    epoch = secrets.token_hex(8)
    notify.set_setting(db, SESSION_EPOCH_SETTING, epoch)
    db.commit()
    set_session_epoch(epoch)
    request.session.clear()
    return _redirect("/login", msg="Logged out on every device. Enter the PIN to log back in.")


@app.get("/parent", response_class=HTMLResponse, dependencies=[Depends(_require_parent_or_redirect)])
def parent_dashboard(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    pending_completions = db.execute(
        select(models.ChoreCompletion)
        .options(selectinload(models.ChoreCompletion.kid), selectinload(models.ChoreCompletion.chore))
        .where(models.ChoreCompletion.status == models.STATUS_PENDING)
        .order_by(models.ChoreCompletion.completed_at.asc())
    ).scalars().all()
    pending_redemptions = db.execute(
        select(models.RewardRedemption)
        .options(selectinload(models.RewardRedemption.kid), selectinload(models.RewardRedemption.reward))
        .where(models.RewardRedemption.status == models.STATUS_PENDING)
        .order_by(models.RewardRedemption.redeemed_at.asc())
    ).scalars().all()
    riddle = riddles.open_riddle(db)
    return _render(
        request,
        "parent.html",
        kids=kids,
        active_chores=_active_chores(db),
        active_rewards=_active_rewards(db),
        balances=_kid_balances(db),
        pending_completions=pending_completions,
        overlaps=timed.overlaps(db, pending_completions),
        pending_redemptions=pending_redemptions,
        home_banner=notify.get_setting(db, riddles.NOTE_KEY),
        riddle=riddle,
        riddle_total=riddles.total_points,
        # Oldest first, so the first to send the answer is the one to approve.
        riddle_first=next((c.id for c in pending_completions if riddle and c.chore_id == riddle.chore_id), None),
        riddle_limits=(riddles.MIN_MULTIPLIER, riddles.MAX_MULTIPLIER, riddles.DEFAULT_MULTIPLIER),
    )


@app.post("/parent/banner", dependencies=[Depends(_require_parent_or_redirect)])
def parent_banner(
    banner: Annotated[str, Form()] = "",
    clear: Annotated[str, Form()] = "",
    riddle_chore_id: Annotated[str, Form()] = "",
    riddle_multiplier: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Set or clear the note shown on the home page above the leaderboard.

    With a chore picked, the note is a riddle (see app/riddles.py).
    """
    text = "" if clear else banner.strip()[:500]
    chore, multiplier = None, riddles.DEFAULT_MULTIPLIER
    if text and riddle_chore_id.strip():
        try:
            chore = db.get(models.Chore, int(riddle_chore_id))
        except ValueError:
            chore = None
        if chore is None or not chore.is_active or chore.is_system:
            return _redirect("/parent", error="That chore isn't available right now.")
        try:
            multiplier = riddles.parse_multiplier(riddle_multiplier.strip() or str(multiplier))
        except ValueError:
            return _redirect(
                "/parent",
                error=f"The riddle's multiplier must be more than 1 and at most {riddles.MAX_MULTIPLIER}, like 2, 1.5 or 1.25.",
            )
    riddles.save_note(db, text, chore, multiplier)
    db.commit()
    if chore is not None:
        return _redirect(
            "/parent",
            msg=f"🗝️ Riddle set: '{chore.name}' is worth {riddles.total_points(chore.points, multiplier)} points to the first who solves it.",
        )
    return _redirect("/parent", msg="Home page note updated." if text else "Home page note removed.")


def _riddle_msg(db: Session, riddle: models.Riddle | None) -> str:
    if riddle is None:
        return ""
    return f" 🗝️ Riddle solved: +{riddles.bonus_points(db, riddle)} bonus points and the Riddle Breaker badge!"


def _daily_block(db: Session, kid: models.Kid, chore: models.Chore) -> str | None:
    """Error text if this daily chore was already logged by this kid today."""
    if chore.is_daily and chore.id in _daily_done_today(db, kid.id):
        return f"'{chore.name}' is a daily chore and {kid.name} already logged it today."
    return None


@app.post("/parent/complete-chore", dependencies=[Depends(_require_parent_or_redirect)])
def parent_complete_chore(
    request: Request,
    kid_id: Annotated[int, Form()],
    chore_id: Annotated[int, Form()],
    note: Annotated[str, Form()] = "",
    points_override: Annotated[str, Form()] = "",
    count_extra: Annotated[Optional[str], Form()] = None,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Parent marks a chore complete for a kid (no kid request involved).

    `points_override` lets the parent award a different point value at
    the moment of completion (e.g. "Sam pulled 25 weeds, give them 25
    instead of 15"). Falls back to the chore's `points` when blank, and
    is clamped to >= 0. The actual amount is recorded on the completion
    row so future chore edits don't rewrite history.

    `points_override` is taken as a string so an empty field is treated
    as "use the chore's default" rather than a FastAPI 422.

    Daily chores already logged today are refused unless the parent gives
    an explicit points override (a deliberate extra award).
    """
    chore = db.get(models.Chore, chore_id)
    kid = db.get(models.Kid, kid_id)
    if not chore or not chore.is_active:
        return _redirect("/parent", error="That chore isn't available right now.")
    if not kid:
        return _redirect("/parent", error="Unknown kid.")
    override_val: Optional[int]
    if points_override.strip() == "":
        override_val = None
    else:
        try:
            override_val = int(points_override)
        except ValueError:
            return _redirect(
                "/parent",
                error="Points override must be a whole number, or blank.",
            )
    if override_val is None:
        blocked = _daily_block(db, kid, chore)
        if blocked:
            return _redirect("/parent", error=blocked + " Enter a points override to award it again anyway.")
    actual_points = (
        max(0, override_val) if override_val is not None else chore.points
    )
    completion = models.ChoreCompletion(
        kid_id=kid.id,
        chore_id=chore.id,
        points_earned=actual_points,
        base_points=_base_points(chore, actual_points, count_extra == "on"),
        completed_at=_utcnow(),
        note=note.strip(),
        status=models.STATUS_APPROVED,
    )
    db.add(completion)
    db.flush()
    riddle = riddles.solve(db, completion)
    db.commit()
    msg = f"🎉 {kid.name} earned {actual_points} points for '{chore.name}'!" + _bonus_msg(completion) + _riddle_msg(db, riddle)
    if override_val is not None and override_val != chore.points:
        msg += f" (override; default was {chore.points})"
    return _redirect("/parent", msg=msg)


@app.post("/parent/undo-completion/{completion_id}", dependencies=[Depends(_require_parent_or_redirect)])
def parent_undo_completion(completion_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    """Undo a chore completion that was already approved (or awarded directly
    by the parent). Marks the row as `denied` with a reason so the audit
    trail is preserved — we don't delete the row, the kid's history stays
    intact and the balance/lifetime recompute correctly without it.

    Only approved completions can be undone. Pending requests should be
    denied (which keeps the same row) rather than undone, and denied
    rows have nothing to undo.
    """
    c = db.get(models.ChoreCompletion, completion_id)
    if not c:
        return _redirect("/parent/history", error="That entry is gone.")
    if c.status != models.STATUS_APPROVED:
        return _redirect(
            "/parent/history",
            error="Only approved completions can be undone.",
        )
    chore = db.get(models.Chore, c.chore_id)
    chore_name = chore.name if chore else "(deleted chore)"
    c.status = models.STATUS_DENIED
    c.denial_reason = "Undone by parent"
    c.points_earned = 0
    riddle_undone = riddles.undo(db, c)
    db.commit()
    return _redirect(
        "/parent/history",
        msg=f"↩️ Undid '{chore_name}' — points removed from {c.kid.name}."
        + (" The riddle bonus and badge are gone too." if riddle_undone else ""),
    )


@app.post("/parent/undo-redemption/{redemption_id}", dependencies=[Depends(_require_parent_or_redirect)])
def parent_undo_redemption(redemption_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    """Undo a reward redemption (approved or pending).

    Like chore undo, the row is kept and marked `denied` ("Undone by
    parent") with points_spent=0, so the audit trail survives and the
    balance is restored. Denied redemptions have nothing to undo.
    """
    r = db.get(models.RewardRedemption, redemption_id)
    if not r:
        return _redirect("/parent/history", error="That entry is gone.")
    if r.status == models.STATUS_DENIED:
        return _redirect(
            "/parent/history",
            error="That redemption is already undone.",
        )
    reward = db.get(models.Reward, r.reward_id)
    reward_name = reward.name if reward else "(deleted reward)"
    kid_name = r.kid.name
    was_pending = r.status == models.STATUS_PENDING
    restored = r.points_spent or 0
    r.status = models.STATUS_DENIED
    r.denial_reason = "Undone by parent"
    r.points_spent = 0
    db.commit()
    if was_pending:
        return _redirect(
            "/parent/history",
            msg=f"↩️ Undid pending redemption of '{reward_name}' for {kid_name}.",
        )
    return _redirect(
        "/parent/history",
        msg=(
            f"↩️ Undid redemption of '{reward_name}' — "
            f"{restored} points restored to {kid_name}."
        ),
    )


@app.post("/parent/redeem", dependencies=[Depends(_require_parent_or_redirect)])
def parent_redeem(
    request: Request,
    kid_id: Annotated[int, Form()],
    reward_id: Annotated[int, Form()],
    note: Annotated[str, Form()] = "",
    cost_override: Annotated[Optional[int], Form()] = None,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Redeem a reward for a kid.

    `cost_override` lets a parent discount or adjust the redemption cost
    at the moment of redemption (e.g. "this ice cream is on sale, charge
    20 instead of 30"). The actual amount charged is recorded on the
    redemption row so future reward-cost edits don't rewrite history.
    Falls back to `reward.cost` when not provided.
    """
    reward = db.get(models.Reward, reward_id)
    kid = db.get(models.Kid, kid_id)
    if not reward or not reward.is_active:
        return _redirect("/parent", error="That reward isn't available right now.")
    if not kid:
        return _redirect("/parent", error="Unknown kid.")

    # Use the override if provided, otherwise the reward's default cost.
    # The override is clamped to at least 1 (no negative or zero redemptions)
    # and at most the kid's current balance (can't spend more than they have).
    effective_cost = cost_override if cost_override is not None else reward.cost
    effective_cost = max(1, effective_cost)

    # Check balance first (including deductions)
    balance = _kid_balance(db, kid.id)
    if balance < effective_cost:
        return _redirect(
            "/parent",
            error=(
                f"❌ {kid.name} only has {balance} points — "
                f"needs {effective_cost} for '{reward.name}'."
            ),
        )
    db.add(
        models.RewardRedemption(
            kid_id=kid.id,
            reward_id=reward.id,
            points_spent=effective_cost,
            note=note.strip(),
        )
    )
    db.commit()
    if cost_override is not None and cost_override != reward.cost:
        msg = (
            f"🎁 {kid.name} redeemed '{reward.name}' for {effective_cost} points "
            f"(override; default was {reward.cost})!"
        )
    else:
        msg = f"🎁 {kid.name} redeemed '{reward.name}' for {effective_cost} points!"
    return _redirect("/parent", msg=msg)


# ----- Chore approval workflow -----


@app.post("/kid/{kid_id}/request-chore")
def kid_request_chore(
    request: Request,
    background: BackgroundTasks,
    kid_id: int,
    chore_id: Annotated[int, Form()],
    note: Annotated[str, Form()] = "",
    kid_pin: Annotated[str, Form()] = "",
    start_time: Annotated[str, Form()] = "",
    end_time: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Kid-facing: log a pending chore completion for a parent to approve.

    If KID_PIN_REQUIRED is set, the kid must enter their personal PIN.
    The completion lands with `status='pending'` and `points_earned=0`, or
    `status='waiting'` while today's must-dos aren't done.
    A parent then approves from `/parent`, where they can also override
    the chore's default points to reward extra effort.

    A chore with `min_minutes` needs a start and end time (app/timed.py). Bad
    or too short times send the kid back with a popup and what they typed.
    """
    kid = db.get(models.Kid, kid_id)
    if not kid:
        return _redirect("/", error="Unknown kid.")

    chore = db.get(models.Chore, chore_id)
    draft = {"chore_id": chore_id, "start_time": start_time[:5], "end_time": end_time[:5], "note": note.strip()[:256]}
    pin_error = _kid_pin_error(kid, kid_pin)
    if pin_error:
        path = f"/kid/{kid_id}"
        if chore and chore.min_minutes:
            path += f"?{urlencode(draft)}"
        return _redirect(path, error=pin_error)

    if not chore or not chore.is_active:
        return _redirect(
            f"/kid/{kid_id}", error="That chore isn't available right now."
        )
    if chore.is_daily and chore.id in _daily_done_today(db, kid.id):
        return _redirect(f"/kid/{kid_id}", error=f"You already did '{chore.name}' today. It's a daily chore!")
    ready = required.gate_open(db, kid.id)
    if not ready and any(c.chore_id == chore.id for c in required.waiting_chores(db, kid.id)):
        return _redirect(
            f"/kid/{kid_id}?held=1", error=f"'{chore.name}' is already saved. Finish your must-dos to send it."
        )
    start = end = None
    if chore.min_minutes:
        start, end = timed.parse_clock(start_time), timed.parse_clock(end_time)
        fix = timed.problem(chore, start, end)
        if fix:
            return _redirect(f"/kid/{kid_id}?{urlencode({**draft, 'fix': fix})}")
    completion = models.ChoreCompletion(
        kid_id=kid.id,
        chore_id=chore.id,
        points_earned=0,  # real value is captured on approval
        note=note.strip(),
        status=models.STATUS_PENDING if ready else models.STATUS_WAITING,
        started_at=start,
        ended_at=end,
    )
    db.add(completion)
    db.commit()
    if not ready:
        return _redirect(f"/kid/{kid_id}?held=1", msg=required.waiting_message(db, kid, chore.name))
    _alert(background, request, kid, timed.describe(db, completion), "chore")
    return _redirect(
        f"/kid/{kid_id}",
        msg=f"⏳ '{chore.name}' sent to a parent for approval!",
    )


@app.post("/kid/{kid_id}/request-reward")
def kid_request_reward(
    request: Request,
    background: BackgroundTasks,
    kid_id: int,
    reward_id: Annotated[int, Form()],
    note: Annotated[str, Form()] = "",
    kid_pin: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Kid-facing: log a pending reward redemption for a parent to approve.

    If KID_PIN_REQUIRED is set, the kid must enter their personal PIN.
    The redemption lands with `status='pending'` and `points_spent=0`
    (the real cost is captured on approval). A parent then approves
    from `/parent`, where the balance is re-checked.

    We don't block at request time even if the kid doesn't have enough
    points — the parent might choose to be generous, or the kid might
    earn more before the parent reviews. The parent dashboard shows the
    kid's current balance so they can decide.
    """
    kid = db.get(models.Kid, kid_id)
    if not kid:
        return _redirect("/", error="Unknown kid.")

    pin_error = _kid_pin_error(kid, kid_pin)
    if pin_error:
        return _redirect(f"/kid/{kid_id}", error=pin_error)

    reward = db.get(models.Reward, reward_id)
    if not reward or not reward.is_active:
        return _redirect(
            f"/kid/{kid_id}", error="That reward isn't available right now."
        )
    db.add(
        models.RewardRedemption(
            kid_id=kid.id,
            reward_id=reward.id,
            points_spent=0,  # real cost is captured on approval
            note=note.strip(),
            status=models.STATUS_PENDING,
        )
    )
    db.commit()
    _alert(background, request, kid, reward.name, "reward")
    return _redirect(
        f"/kid/{kid_id}",
        msg=f"⏳ '{reward.name}' sent to a parent for approval!",
    )


@app.post(
    "/parent/approve-completion/{completion_id}",
    dependencies=[Depends(_require_parent_or_redirect)],
)
def parent_approve_completion(
    completion_id: int,
    points_override: Annotated[str, Form()] = "",
    count_extra: Annotated[Optional[str], Form()] = None,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Approve a pending chore request. Captures the awarded point value
    into the completion row (so future chore edits don't rewrite history)
    and stamps the approval as the completion time.

    `points_override` lets the parent award a different point value at
    approval time (e.g. "they pulled 25 weeds, give them 25 instead of
    15"). Falls back to the chore's `points` when blank, and is clamped
    to >= 0. Taken as a string so an empty field means "use default"
    rather than a FastAPI 422.
    """
    c = db.get(models.ChoreCompletion, completion_id)
    if not c:
        return _redirect("/parent", error="That request is gone.")
    if c.status != models.STATUS_PENDING:
        return _redirect("/parent", error="Already handled.")
    chore = db.get(models.Chore, c.chore_id)
    if not chore:
        return _redirect("/parent", error="That chore is gone.")
    override_val: Optional[int]
    if points_override.strip() == "":
        override_val = None
    else:
        try:
            override_val = int(points_override)
        except ValueError:
            return _redirect(
                "/parent",
                error="Points override must be a whole number, or blank.",
            )
    actual_points = (
        max(0, override_val) if override_val is not None else chore.points
    )
    c.status = models.STATUS_APPROVED
    c.points_earned = actual_points
    c.base_points = _base_points(chore, actual_points, count_extra == "on")
    c.completed_at = _utcnow()
    c.denial_reason = ""
    riddle = riddles.solve(db, c)
    db.commit()
    msg = f"🎉 {c.kid.name} earned {actual_points} points for '{chore.name}'!" + _bonus_msg(c) + _riddle_msg(db, riddle)
    if override_val is not None and override_val != chore.points:
        msg += f" (override; default was {chore.points})"
    return _redirect("/parent", msg=msg)


@app.post(
    "/parent/deny-completion/{completion_id}",
    dependencies=[Depends(_require_parent_or_redirect)],
)
def parent_deny_completion(
    completion_id: int,
    reason: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Deny a pending chore request. Stores the reason so the kid sees
    feedback on their timeline.
    """
    c = db.get(models.ChoreCompletion, completion_id)
    if not c:
        return _redirect("/parent", error="That request is gone.")
    if c.status != models.STATUS_PENDING:
        return _redirect("/parent", error="Already handled.")
    c.status = models.STATUS_DENIED
    c.denial_reason = reason.strip()
    c.points_earned = 0
    db.commit()
    return _redirect(
        "/parent",
        msg=f"Marked '{c.chore.name}' as not done.",
    )


# ----- Reward redemption request workflow (kid-initiated) -----


@app.get("/reward/{reward_id}", response_class=HTMLResponse)
def kid_redeem_form(
    reward_id: int,
    request: Request,
    db: Session = Depends(get_db),
) -> HTMLResponse:
    """Public kid-facing redemption form for a single reward.

    No PIN required — kids are the intended users. Since /rewards is
    public (no kid context), the form has a kid picker; the kid's
    balance is shown per-kid via a small inline update (see
    `data-show-balance` in reward.html). The actual cost is captured
    at parent-approval time, so reward edits between request and
    approval don't change what the kid sees here.
    """
    reward = db.get(models.Reward, reward_id)
    if not reward or not reward.is_active:
        raise HTTPException(status_code=404, detail="Reward not found")
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    balances = _kid_balances(db)
    return _render(request, "reward.html",
        reward=reward,
        kids=kids,
        balances=balances,
    )


@app.post("/reward/{reward_id}/request")
def kid_request_redemption(
    request: Request,
    background: BackgroundTasks,
    reward_id: int,
    kid_id: Annotated[int, Form()],
    note: Annotated[str, Form()] = "",
    kid_pin: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Kid-facing: log a pending reward redemption for a parent to approve.

    If KID_PIN_REQUIRED is set, the kid must enter their personal PIN.
    The redemption lands with `status='pending'` and `points_spent=0`
    (the real cost is captured on approval). A parent then approves
    from `/parent`, where the balance is re-checked.

    We don't block at request time even if the kid doesn't have enough
    points — the parent might choose to be generous, or the kid might
    earn more before the parent reviews. The parent dashboard shows the
    kid's current balance so they can decide.
    """
    kid = db.get(models.Kid, kid_id)
    if not kid:
        return _redirect("/rewards", error="Unknown kid.")

    pin_error = _kid_pin_error(kid, kid_pin)
    if pin_error:
        return _redirect(f"/reward/{reward_id}", error=pin_error)

    reward = db.get(models.Reward, reward_id)
    if not reward or not reward.is_active:
        return _redirect("/rewards", error="That reward isn't available right now.")
    db.add(
        models.RewardRedemption(
            kid_id=kid.id,
            reward_id=reward.id,
            points_spent=0,  # real cost is captured on approval
            note=note.strip(),
            status=models.STATUS_PENDING,
        )
    )
    db.commit()
    _alert(background, request, kid, reward.name, "reward")
    return _redirect(
        f"/kid/{kid.id}",
        msg=f"⏳ '{reward.name}' sent to a parent for approval!",
    )


@app.post(
    "/parent/approve-redemption/{redemption_id}",
    dependencies=[Depends(_require_parent_or_redirect)],
)
def parent_approve_redemption(redemption_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    """Approve a pending reward redemption. Captures the cost into the
    row (so future reward edits don't rewrite history) and stamps the
    approval as the redemption time. Re-checks the kid's current
    balance so an over-redemption can't sneak through.
    """
    r = db.get(models.RewardRedemption, redemption_id)
    if not r:
        return _redirect("/parent", error="That request is gone.")
    if r.status != models.STATUS_PENDING:
        return _redirect("/parent", error="Already handled.")
    reward = db.get(models.Reward, r.reward_id)
    if not reward:
        return _redirect("/parent", error="That reward is gone.")
    # Re-compute the kid's balance from the current state. Pending
    # redemptions are NOT subtracted yet, so the parent can approve
    # them in any order as long as each fits. Deductions count.
    balance = _kid_balance(db, r.kid_id)
    if balance < reward.cost:
        return _redirect(
            "/parent",
            error=(
                f"❌ {r.kid.name} only has {balance} points — "
                f"needs {reward.cost} for '{reward.name}'."
            ),
        )
    r.status = models.STATUS_APPROVED
    r.points_spent = reward.cost
    r.redeemed_at = _utcnow()
    r.denial_reason = ""
    db.commit()
    return _redirect(
        "/parent",
        msg=f"🎁 {r.kid.name} redeemed '{reward.name}' for {reward.cost} points!",
    )


@app.post(
    "/parent/deny-redemption/{redemption_id}",
    dependencies=[Depends(_require_parent_or_redirect)],
)
def parent_deny_redemption(
    redemption_id: int,
    reason: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Deny a pending reward redemption. Stores the reason so the kid
    sees feedback on their timeline.
    """
    r = db.get(models.RewardRedemption, redemption_id)
    if not r:
        return _redirect("/parent", error="That request is gone.")
    if r.status != models.STATUS_PENDING:
        return _redirect("/parent", error="Already handled.")
    r.status = models.STATUS_DENIED
    r.denial_reason = reason.strip()
    r.points_spent = 0
    db.commit()
    return _redirect(
        "/parent",
        msg=f"Marked '{r.reward.name}' redemption as not done.",
    )


# ----- Points a parent adds (not for a chore) -----


def _parent_points_chore(db: Session) -> models.Chore:
    chore = db.execute(
        select(models.Chore).where(
            models.Chore.is_system.is_(True), models.Chore.name == achievements.PARENT_POINTS_CHORE
        )
    ).scalars().first()
    if chore is None:
        chore = models.Chore(
            name=achievements.PARENT_POINTS_CHORE, description="Points added by a parent (logged by the app).",
            points=0, is_active=False, is_system=True,
        )
        db.add(chore)
        db.flush()
    return chore


@app.post("/parent/points/add", dependencies=[Depends(_require_parent_or_redirect)])
def parent_points_add(
    kid_id: Annotated[int, Form()],
    points: Annotated[str, Form()],
    reason: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Add points to a kid, the opposite of a deduction. They count toward the
    week and the points badges, but not as a chore done (chore badges, streaks)."""
    kid = db.get(models.Kid, kid_id)
    if not kid:
        return _redirect("/parent", error="Unknown kid.")
    try:
        given = int(points)
    except ValueError:
        return _redirect("/parent", error="Points must be a whole number.")
    if given <= 0:
        return _redirect("/parent", error="Enter at least 1 point. To take points away, use Deduct points.")
    db.add(
        models.ChoreCompletion(
            kid_id=kid.id, chore_id=_parent_points_chore(db).id, points_earned=given, base_points=given,
            completed_at=_utcnow(), note=reason.strip()[:256], status=models.STATUS_APPROVED,
        )
    )
    db.commit()
    return _redirect("/parent", msg=f"➕ Added {given} points for {kid.name}.")


# ----- Deductions for negative behaviors -----


@app.post("/parent/deductions/add", dependencies=[Depends(_require_parent_or_redirect)])
def parent_deductions_add(
    kid_id: Annotated[int, Form()],
    points: Annotated[str, Form()],
    category: Annotated[str, Form()] = "",
    reason: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Deduct points from a kid for a negative behavior (fighting,
    missed routine, etc.). The form takes a positive number and we
    negate it before storing; the schema allows any signed integer so
    the parent can also enter a negative number directly if they
    prefer.

    Deductions are parent-driven and auto-count — no approval workflow.
    They show up in the kid's timeline and on /parent/history, and the
    balance math sums their (always-negative) `points` automatically.
    """
    kid = db.get(models.Kid, kid_id)
    if not kid:
        return _redirect("/parent", error="Unknown kid.")
    try:
        raw = int(points)
    except ValueError:
        return _redirect(
            "/parent", error="Points must be a whole number."
        )
    if raw == 0:
        return _redirect("/parent", error="Deduction must be non-zero.")
    # Normalize: a positive input is "deduct N points" (store as -N).
    # A negative input is accepted as-is (in case the parent types -10).
    actual = -abs(raw)
    db.add(
        models.Deduction(
            kid_id=kid.id,
            points=actual,
            category=category.strip(),
            reason=reason.strip(),
        )
    )
    db.commit()
    cat = category.strip() or "behavior"
    return _redirect(
        "/parent",
        msg=f"➖ Deducted {abs(actual)} points from {kid.name} ({cat}).",
    )


@app.post(
    "/parent/deductions/{deduction_id}/delete",
    dependencies=[Depends(_require_parent_or_redirect)],
)
def parent_deductions_delete(deduction_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    """Delete a deduction row (e.g. the parent made a mistake). The
    kid's balance recomputes on next read.
    """
    d = db.get(models.Deduction, deduction_id)
    if not d:
        return _redirect("/parent/history", error="That entry is gone.")
    kid_name = d.kid.name
    magnitude = abs(d.points)
    db.delete(d)
    db.commit()
    return _redirect(
        "/parent/history",
        msg=f"↩️ Removed deduction — {magnitude} points back to {kid_name}.",
    )


# ----- Adjust already-approved chore completion point values -----


@app.post(
    "/parent/adjust-completion/{completion_id}",
    dependencies=[Depends(_require_parent_or_redirect)],
)
def parent_adjust_completion(
    completion_id: int,
    new_points: Annotated[str, Form()] = "",
    count_extra: Annotated[Optional[str], Form()] = None,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Adjust the point value of an already-approved chore completion
    in place. The denormalized `points_earned` is the source of truth —
    the balance / lifetime / streak recompute correctly because they
    sum the stored value. Any signed integer is accepted (positive,
    negative, or zero) per Feature D.1.

    Only approved completions can be adjusted. Pending rows are still
    being decided and should be approved/denied, not edited. Denied
    rows have nothing to adjust.
    """
    c = db.get(models.ChoreCompletion, completion_id)
    if not c:
        return _redirect("/parent/history", error="That entry is gone.")
    if c.status != models.STATUS_APPROVED:
        return _redirect(
            "/parent/history",
            error="Only approved completions can be adjusted.",
        )
    try:
        new_val = int(new_points)
    except ValueError:
        return _redirect(
            "/parent/history",
            error="New points must be a whole number.",
        )
    old_val = c.points_earned or 0
    old_counted = achievements.counted_points(c)
    c.points_earned = new_val
    if count_extra == "on" or c.chore.name in _PARENT_POINTS:
        c.base_points = new_val
    elif c.base_points is None:  # from before bonus points were kept apart: only the raise is bonus
        c.base_points = old_val
    riddles.adjust(db, c)
    db.commit()
    diff = new_val - old_val
    if diff == 0 and achievements.counted_points(c) != old_counted:
        return _redirect("/parent/history", msg=f"All {new_val} points for '{c.chore.name}' count now.")
    if diff == 0:
        return _redirect(
            "/parent/history",
            msg=f"No change to '{c.chore.name}' ({new_val} pts).",
        )
    direction = "increased" if diff > 0 else "decreased"
    return _redirect(
        "/parent/history",
        msg=(
            f"✏️ {c.kid.name}'s '{c.chore.name}' {direction} from "
            f"{old_val} to {new_val} pts ({'+' if diff > 0 else ''}{diff})."
            + _bonus_msg(c)
        ),
    )


@app.get("/parent/history", response_class=HTMLResponse, dependencies=[Depends(_require_parent_or_redirect)])
def parent_history(request: Request, week: str = "", db: Session = Depends(get_db)) -> HTMLResponse:
    this_week = achievements.start_of_week()
    try:
        shown = achievements.start_of_week(date.fromisoformat(week)) if week else this_week - timedelta(days=7)
    except ValueError:
        shown = this_week - timedelta(days=7)
    shown = min(shown, this_week)
    parent_points = select(models.Chore.id).where(
        models.Chore.is_system.is_(True), models.Chore.name.in_(_PARENT_POINTS)
    )
    completions = db.execute(
        select(models.ChoreCompletion)
        .options(selectinload(models.ChoreCompletion.chore))
        .where(models.ChoreCompletion.chore_id.not_in(parent_points))
        .order_by(models.ChoreCompletion.completed_at.desc())
        .limit(_HISTORY_LIMIT)
    ).scalars().all()
    additions = db.execute(
        select(models.ChoreCompletion)
        .where(models.ChoreCompletion.chore_id.in_(parent_points))
        .order_by(models.ChoreCompletion.completed_at.desc())
        .limit(_HISTORY_LIMIT)
    ).scalars().all()
    redemptions = db.execute(
        select(models.RewardRedemption)
        .options(selectinload(models.RewardRedemption.reward))
        .order_by(models.RewardRedemption.redeemed_at.desc())
        .limit(_HISTORY_LIMIT)
    ).scalars().all()
    deductions = db.execute(
        select(models.Deduction)
        .order_by(models.Deduction.created_at.desc())
        .limit(_HISTORY_LIMIT)
    ).scalars().all()
    kids = {k.id: k for k in db.execute(select(models.Kid)).scalars().all()}
    return _render(request, "history.html", overlaps=timed.overlaps(db, completions),
        completions=completions,
        additions=additions,
        redemptions=redemptions,
        deductions=deductions,
        kids=kids,
        week_results=_week_results(db, shown),
        week_shown=shown,
        week_is_current=shown == this_week,
        week_prev=shown - timedelta(days=7),
        week_next=shown + timedelta(days=7) if shown < this_week else None,
    )


# ----- Kids CRUD -----


@app.get("/parent/kids", response_class=HTMLResponse, dependencies=[Depends(_require_parent_or_redirect)])
def parent_kids(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    balances = _kid_balances(db)
    return _render(request, "kids.html", kids=kids, balances=balances, book_tags=ereader.library_tags())


@app.post("/parent/kids/add", dependencies=[Depends(_require_parent_or_redirect)])
def parent_kids_add(
    request: Request,
    name: Annotated[str, Form()],
    color: Annotated[str, Form()] = "#3b82f6",
    avatar_emoji: Annotated[str, Form()] = "🙂",
    pin: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    name = name.strip()
    if not name:
        return _redirect("/parent/kids", error="Kid name is required.")
    if not _HEX_COLOR.match(color):
        return _redirect("/parent/kids", error="Pick a colour from the colour picker.")
    pin = pin.strip()
    if pin and not valid_kid_pin(pin):
        return _redirect("/parent/kids", error="A kid PIN must be 4-12 digits.")
    kid_pin = hash_secret(pin) if pin else None
    db.add(models.Kid(
        name=name[:64],
        color=color,
        avatar_emoji=avatar_emoji or "🙂",
        pin=kid_pin,
    ))
    db.commit()
    return _redirect("/parent/kids", msg=f"Added {name}{' with PIN' if kid_pin else ''}!")


@app.post("/parent/kids/{kid_id}/edit", dependencies=[Depends(_require_parent_or_redirect)])
def parent_kids_edit(
    kid_id: int,
    name: Annotated[str, Form()],
    color: Annotated[str, Form()],
    avatar_emoji: Annotated[str, Form()],
    pin: Annotated[str, Form()] = "",
    clear_pin: Annotated[str, Form()] = "",
    quiz_min_level: Annotated[str, Form()] = "",
    quiz_multiplier: Annotated[str, Form()] = "1",
    quiz_limit: Annotated[str, Form()] = "",
    quiz_limit_period: Annotated[str, Form()] = "day",
    quiz_week_cap: Annotated[str, Form()] = "",
    payday_amount: Annotated[str, Form()] = "",
    book_tag: Annotated[str, Form()] = "",
    quiz_open_book: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    kid = db.get(models.Kid, kid_id)
    if not kid:
        return _redirect("/parent/kids", error="Kid not found.")
    try:
        min_level = float(quiz_min_level) if quiz_min_level.strip() else None
    except ValueError:
        return _redirect("/parent/kids", error="The quiz points level must be a number like 5 or 4.5.")
    if min_level is not None and not 0 <= min_level <= 15:
        return _redirect("/parent/kids", error="The quiz points level must be between 0 and 15.")
    try:
        multiplier = float(quiz_multiplier) if quiz_multiplier.strip() else 1.0
        limit = int(quiz_limit) if quiz_limit.strip() else None
        week_cap = int(quiz_week_cap) if quiz_week_cap.strip() else None
    except ValueError:
        return _redirect("/parent/kids", error="The points multiplier must be a number like 1 or 0.5, and the quiz limits whole numbers.")
    if not 0 <= multiplier <= 10:
        return _redirect("/parent/kids", error="The points multiplier must be between 0 and 10.")
    if limit is not None and limit < 1:
        return _redirect("/parent/kids", error="The quiz limit must be 1 or more (leave it blank for no limit).")
    if week_cap is not None and week_cap < 0:
        return _redirect("/parent/kids", error="The quiz points that count per week can't be negative (leave it blank for all).")
    pin = pin.strip()
    if pin and clear_pin != "yes" and not valid_kid_pin(pin):
        return _redirect("/parent/kids", error="A kid PIN must be 4-12 digits.")
    if color and not _HEX_COLOR.match(color):
        return _redirect("/parent/kids", error="Pick a colour from the colour picker.")
    kid.name = name.strip()[:64] or kid.name
    kid.color = color or kid.color
    kid.avatar_emoji = avatar_emoji or kid.avatar_emoji
    kid.quiz_min_level = min_level
    kid.quiz_multiplier = multiplier
    kid.quiz_limit = limit
    kid.quiz_week_cap = week_cap
    kid.quiz_limit_period = "week" if quiz_limit_period == "week" else "day"
    kid.payday_amount = payday_amount.strip()[:32] or None
    kid.book_tag = book_tag.strip()[:64] or None
    kid.quiz_open_book = quiz_open_book == "yes"
    # Update PIN: clear if checkbox set, else set if provided, else keep
    if clear_pin == "yes":
        kid.pin = None
    elif pin:
        kid.pin = hash_secret(pin)
    # (if pin is blank and clear_pin not yes, keep existing PIN)
    db.commit()
    return _redirect("/parent/kids", msg=f"Updated {kid.name}.")


def _delete_kid_rows(db: Session, kid_id: int) -> None:
    """Delete everything that belongs to a kid.

    SQLite doesn't enforce the foreign keys here and reuses IDs, so rows
    left behind (quizzes, badges, places in books) would show up for the
    next kid added.
    """
    attempts = select(models.QuizAttempt.id).where(models.QuizAttempt.kid_id == kid_id)
    db.execute(delete(models.QuizAnswer).where(models.QuizAnswer.attempt_id.in_(attempts)))
    for table in reversed(models.Base.metadata.sorted_tables):
        if "kid_id" in table.c:
            db.execute(table.delete().where(table.c.kid_id == kid_id))


@app.post("/parent/kids/{kid_id}/delete", dependencies=[Depends(_require_parent_or_redirect)])
def parent_kids_delete(kid_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    kid = db.get(models.Kid, kid_id)
    if not kid:
        return _redirect("/parent/kids", error="Kid not found.")
    name = kid.name
    _delete_kid_rows(db, kid_id)
    db.delete(kid)
    db.commit()
    return _redirect("/parent/kids", msg=f"Removed {name}.")


# ----- Chores CRUD -----

_MIN_MINUTES_ERROR = f"Minimum minutes must be a whole number from 1 to {timed.MAX_MINUTES}, or blank."


@app.get("/parent/chores", response_class=HTMLResponse, dependencies=[Depends(_require_parent_or_redirect)])
def parent_chores(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    chores = (
        db.execute(
            select(models.Chore)
            .options(selectinload(models.Chore.category))
            .where(models.Chore.is_system.is_(False))  # e.g. the app's "Reading quiz" chore
            .order_by(models.Chore.name)
        )
        .scalars()
        .all()
    )
    categories = (
        db.execute(select(models.Category).order_by(models.Category.name)).scalars().all()
    )
    return _render(request, "chores_manage.html", chores=chores, categories=categories)


@app.post("/parent/chores/add", dependencies=[Depends(_require_parent_or_redirect)])
def parent_chores_add(
    name: Annotated[str, Form()],
    points: Annotated[int, Form()],
    description: Annotated[str, Form()] = "",
    category_id: Annotated[int, Form()] = 0,
    is_daily: Annotated[Optional[str], Form()] = None,
    min_minutes: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    name = name.strip()
    if not name:
        return _redirect("/parent/chores", error="Chore name is required.")
    try:
        minutes = timed.parse_minutes(min_minutes)
    except ValueError:
        return _redirect("/parent/chores", error=_MIN_MINUTES_ERROR)
    db.add(
        models.Chore(
            name=name,
            points=max(1, points),
            description=description.strip(),
            category_id=category_id or None,
            is_active=True,
            is_daily=is_daily == "on",
            min_minutes=minutes,
        )
    )
    db.commit()
    return _redirect("/parent/chores", msg=f"Added chore '{name}'.")


@app.post("/parent/chores/{chore_id}/edit", dependencies=[Depends(_require_parent_or_redirect)])
def parent_chores_edit(
    chore_id: int,
    name: Annotated[str, Form()],
    points: Annotated[int, Form()],
    category_id: Annotated[int, Form()],
    description: Annotated[str, Form()] = "",
    is_active: Annotated[Optional[str], Form()] = None,
    is_daily: Annotated[Optional[str], Form()] = None,
    min_minutes: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    chore = db.get(models.Chore, chore_id)
    if not chore or chore.is_system:
        return _redirect("/parent/chores", error="Chore not found.")
    try:
        minutes = timed.parse_minutes(min_minutes)
    except ValueError:
        return _redirect("/parent/chores", error=_MIN_MINUTES_ERROR)
    chore.name = name.strip() or chore.name
    chore.points = max(1, points)
    chore.description = description.strip()
    chore.category_id = category_id or None
    chore.is_active = is_active == "on"
    chore.is_daily = is_daily == "on"
    chore.min_minutes = minutes
    db.commit()
    return _redirect("/parent/chores", msg=f"Updated '{chore.name}'.")


@app.post("/parent/chores/{chore_id}/delete", dependencies=[Depends(_require_parent_or_redirect)])
def parent_chores_delete(chore_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    chore = db.get(models.Chore, chore_id)
    if not chore:
        return _redirect("/parent/chores", error="Chore not found.")
    # Deleting would cascade to its completions, wiping that history
    # and the points earned from it. Only allow it for unused chores.
    used = db.execute(
        select(func.count(models.ChoreCompletion.id)).where(models.ChoreCompletion.chore_id == chore_id)
    ).scalar_one()
    if used:
        return _redirect(
            "/parent/chores",
            error=(
                f"'{chore.name}' has {used} entr{'y' if used == 1 else 'ies'} in history, so it can't be "
                "deleted without erasing those points. Untick Active to hide it instead."
            ),
        )
    name = chore.name
    riddles.close(db, chore_id)
    db.delete(chore)
    db.commit()
    return _redirect("/parent/chores", msg=f"Removed chore '{name}'.")


# ----- Rewards CRUD -----


@app.get("/parent/rewards", response_class=HTMLResponse, dependencies=[Depends(_require_parent_or_redirect)])
def parent_rewards(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    rewards = (
        db.execute(select(models.Reward).order_by(models.Reward.cost))
        .scalars()
        .all()
    )
    return _render(request, "rewards.html", rewards=rewards)


@app.post("/parent/rewards/add", dependencies=[Depends(_require_parent_or_redirect)])
def parent_rewards_add(
    name: Annotated[str, Form()],
    cost: Annotated[int, Form()],
    description: Annotated[str, Form()] = "",
    emoji: Annotated[str, Form()] = "🎁",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    name = name.strip()
    if not name:
        return _redirect("/parent/rewards", error="Reward name is required.")
    db.add(
        models.Reward(
            name=name,
            cost=max(1, cost),
            description=description.strip(),
            emoji=emoji or "🎁",
            is_active=True,
        )
    )
    db.commit()
    return _redirect("/parent/rewards", msg=f"Added reward '{name}'.")


@app.post("/parent/rewards/{reward_id}/edit", dependencies=[Depends(_require_parent_or_redirect)])
def parent_rewards_edit(
    reward_id: int,
    name: Annotated[str, Form()],
    cost: Annotated[int, Form()],
    emoji: Annotated[str, Form()],
    description: Annotated[str, Form()] = "",
    is_active: Annotated[Optional[str], Form()] = None,
    db: Session = Depends(get_db),
) -> RedirectResponse:
    reward = db.get(models.Reward, reward_id)
    if not reward:
        return _redirect("/parent/rewards", error="Reward not found.")
    reward.name = name.strip() or reward.name
    reward.cost = max(1, cost)
    reward.description = description.strip()
    reward.emoji = emoji or "🎁"
    reward.is_active = is_active == "on"
    db.commit()
    return _redirect("/parent/rewards", msg=f"Updated '{reward.name}'.")


@app.post("/parent/rewards/{reward_id}/delete", dependencies=[Depends(_require_parent_or_redirect)])
def parent_rewards_delete(reward_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    reward = db.get(models.Reward, reward_id)
    if not reward:
        return _redirect("/parent/rewards", error="Reward not found.")
    # Deleting would cascade to its redemptions, wiping that history
    # and refunding the points spent. Only allow it for unused rewards.
    used = db.execute(
        select(func.count(models.RewardRedemption.id)).where(models.RewardRedemption.reward_id == reward_id)
    ).scalar_one()
    if used:
        return _redirect(
            "/parent/rewards",
            error=(
                f"'{reward.name}' has {used} redemption{'' if used == 1 else 's'} in history, so it can't be "
                "deleted without refunding those points. Untick Active to hide it instead."
            ),
        )
    name = reward.name
    for kid in db.execute(select(models.Kid).where(models.Kid.goal_reward_id == reward_id)).scalars():
        kid.goal_reward_id = None
    db.delete(reward)
    db.commit()
    return _redirect("/parent/rewards", msg=f"Removed reward '{name}'.")


# ----- Categories CRUD -----


@app.get("/parent/categories", response_class=HTMLResponse, dependencies=[Depends(_require_parent_or_redirect)])
def parent_categories(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    categories = db.execute(
        select(models.Category).order_by(models.Category.name)
    ).scalars().all()
    # Count chores per category so the admin can see which are in use
    chore_counts = dict(
        db.execute(
            select(models.Chore.category_id, func.count(models.Chore.id))
            .group_by(models.Chore.category_id)
        ).all()
    )
    return _render(request, "categories.html",
        categories=categories,
        chore_counts=chore_counts,
    )


@app.post("/parent/categories/add", dependencies=[Depends(_require_parent_or_redirect)])
def parent_categories_add(
    name: Annotated[str, Form()],
    emoji: Annotated[str, Form()] = "⭐",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    name = name.strip()
    if not name:
        return _redirect("/parent/categories", error="Category name is required.")
    try:
        db.add(models.Category(name=name, emoji=emoji or "⭐"))
        db.commit()
    except IntegrityError:
        db.rollback()
        return _redirect(
            "/parent/categories",
            error=f"A category named '{name}' already exists.",
        )
    return _redirect("/parent/categories", msg=f"Added category '{name}'.")


@app.post("/parent/categories/{category_id}/edit", dependencies=[Depends(_require_parent_or_redirect)])
def parent_categories_edit(
    category_id: int,
    name: Annotated[str, Form()],
    emoji: Annotated[str, Form()],
    db: Session = Depends(get_db),
) -> RedirectResponse:
    cat = db.get(models.Category, category_id)
    if not cat:
        return _redirect("/parent/categories", error="Category not found.")
    cat.name = name.strip() or cat.name
    cat.emoji = emoji or cat.emoji
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        return _redirect(
            "/parent/categories",
            error=f"A category named '{name}' already exists.",
        )
    return _redirect("/parent/categories", msg=f"Updated '{cat.name}'.")


@app.post("/parent/categories/{category_id}/delete", dependencies=[Depends(_require_parent_or_redirect)])
def parent_categories_delete(category_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    cat = db.get(models.Category, category_id)
    if not cat:
        return _redirect("/parent/categories", error="Category not found.")
    in_use = (
        db.execute(
            select(func.count(models.Chore.id))
            .where(models.Chore.category_id == category_id)
        ).scalar_one()
    )
    if in_use > 0:
        return _redirect(
            "/parent/categories",
            error=(
                f"'{cat.name}' is used by {in_use} chore(s) — "
                "reassign or delete those first."
            ),
        )
    name = cat.name
    db.delete(cat)
    db.commit()
    return _redirect("/parent/categories", msg=f"Removed '{name}'.")


# ---------------------------------------------------------------------------
# API keys (parent-managed) and the read-only JSON API
# ---------------------------------------------------------------------------


def _api_keys_page(request: Request, db: Session, new_key: str | None = None, new_key_name: str = "") -> HTMLResponse:
    keys = db.execute(select(models.ApiKey).order_by(models.ApiKey.created_at.desc())).scalars().all()
    return _render(request, "api_keys.html", keys=keys, new_key=new_key, new_key_name=new_key_name)


@app.get("/parent/api-keys", response_class=HTMLResponse, dependencies=[Depends(_require_parent_or_redirect)])
def parent_api_keys(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    return _api_keys_page(request, db)


@app.post("/parent/api-keys/add", response_class=HTMLResponse, dependencies=[Depends(_require_parent_or_redirect)])
def parent_api_keys_add(
    request: Request,
    name: Annotated[str, Form()],
    db: Session = Depends(get_db),
) -> HTMLResponse:
    name = name.strip()
    if not name:
        return _redirect("/parent/api-keys", error="Give the key a name, e.g. Homepage.")
    key = generate_api_key()
    db.add(models.ApiKey(name=name[:64], key_hash=hash_api_key(key), prefix=key[:8]))
    db.commit()
    # Rendered directly (not a redirect) so the key never lands in a URL.
    # This is the only time the plain key is ever shown.
    response = _api_keys_page(request, db, new_key=key, new_key_name=name)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.post("/parent/api-keys/{key_id}/delete", dependencies=[Depends(_require_parent_or_redirect)])
def parent_api_keys_delete(key_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    key = db.get(models.ApiKey, key_id)
    if not key:
        return _redirect("/parent/api-keys", error="Key not found.")
    if key.scope == models.API_SCOPE_PARENT:
        return _redirect("/parent/api-keys", error="Full-access keys are managed by the admin on /admin.")
    name = key.name
    db.delete(key)
    db.commit()
    return _redirect("/parent/api-keys", msg=f"Revoked key '{name}'.")


def _require_api_key(request: Request, db: Session = Depends(get_db)) -> models.ApiKey:
    """FastAPI dependency: 401 unless the request carries a valid API key (any scope)."""
    return _lookup_api_key(request, db)


@app.get("/api/v1/stats", dependencies=[Depends(_require_api_key)])
def api_stats(db: Session = Depends(get_db)) -> JSONResponse:
    """Read-only summary for dashboards (e.g. a Homepage customapi widget).

    Flat totals first (easy to map), then a per-kid list ordered like the
    leaderboard.
    """
    today_start, _ = achievements.day_bounds()
    week_start, week_end = achievements.week_bounds()

    def _approved_points_since(start: datetime, end: datetime | None = None) -> dict[int, int]:
        q = (
            select(models.ChoreCompletion.kid_id, func.coalesce(func.sum(_COUNTED), 0))
            .where(models.ChoreCompletion.status == models.STATUS_APPROVED)
            .where(models.ChoreCompletion.completed_at >= start)
        )
        if end is not None:
            q = q.where(models.ChoreCompletion.completed_at < end)
        return dict(db.execute(q.group_by(models.ChoreCompletion.kid_id)).all())

    points_today = _approved_points_since(today_start)
    points_week = _approved_points_since(week_start, week_end)
    chores_today = db.execute(
        select(func.count(models.ChoreCompletion.id))
        .where(models.ChoreCompletion.status == models.STATUS_APPROVED)
        .where(models.ChoreCompletion.completed_at >= today_start)
    ).scalar_one()
    pending_chores = db.execute(
        select(func.count(models.ChoreCompletion.id)).where(models.ChoreCompletion.status == models.STATUS_PENDING)
    ).scalar_one()
    pending_rewards = db.execute(
        select(func.count(models.RewardRedemption.id)).where(models.RewardRedemption.status == models.STATUS_PENDING)
    ).scalar_one()

    # Streaks from one query of (kid, time) for approved, point-earning rows
    days_by_kid: dict[int, set] = defaultdict(set)
    for kid_id, completed_at in db.execute(
        select(models.ChoreCompletion.kid_id, models.ChoreCompletion.completed_at)
        .join(models.Chore)
        .where(models.ChoreCompletion.status == models.STATUS_APPROVED)
        .where(_COUNTED > 0)
        .where(~(models.Chore.is_system & (models.Chore.name == achievements.PARENT_POINTS_CHORE)))
    ).all():
        days_by_kid[kid_id].add(achievements.to_local_date(completed_at))

    kids = []
    for row in _leaderboard(db):
        kid = row["kid"]
        kids.append(
            {
                "id": kid.id,
                "name": kid.name,
                "avatar": kid.avatar_emoji,
                "color": kid.color,
                "balance": row["balance"],
                "rank": row["rank"],
                "streak": achievements.streak_from_days(days_by_kid[kid.id]),
                "points_today": points_today.get(kid.id, 0),
                "points_week": points_week.get(kid.id, 0),
                "bonus_week": row["weekly_bonus"],
                "deducted_week": row["weekly_deducted"],
                "score_week": row["weekly"],
            }
        )

    return JSONResponse(
        {
            "kids": len(kids),
            "pending": pending_chores + pending_rewards,
            "pending_chores": pending_chores,
            "pending_rewards": pending_rewards,
            "chores_today": chores_today,
            "points_today": sum(points_today.values()),
            "points_week": sum(points_week.values()),
            "total_balance": sum(k["balance"] for k in kids),
            "leaderboard": kids,
            "version": app.version,
        }
    )


# ----- JSON read endpoints (any valid API key) -----
#
# Write actions don't have separate API routes: a full-access ("parent")
# key may call every /parent/... and /kid/... form route directly (form
# fields, JSON answer). These GETs give scripts the IDs those routes need.


def _iso_utc(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    return (dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)).isoformat()


@app.get("/api/v1/whoami")
def api_whoami(key: models.ApiKey = Depends(_require_api_key)) -> JSONResponse:
    return JSONResponse({"name": key.name, "prefix": key.prefix, "scope": key.scope, "version": app.version})


@app.get("/api/v1/kids", dependencies=[Depends(_require_api_key)])
def api_kids(db: Session = Depends(get_db)) -> JSONResponse:
    balances = _kid_balances(db)
    week = _weekly_totals(db)
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    return JSONResponse([
        {
            "id": k.id, "name": k.name, "avatar": k.avatar_emoji, "color": k.color,
            "balance": balances.get(k.id, 0), "has_pin": bool(k.pin),
            "goal_reward_id": k.goal_reward_id,
            "week": {"earned": week["earned"].get(k.id, 0), "spent": week["spent"].get(k.id, 0),
                     "deducted": week["deducted"].get(k.id, 0)},
        }
        for k in kids
    ])


@app.get("/api/v1/chores", dependencies=[Depends(_require_api_key)])
def api_chores(include_inactive: bool = False, db: Session = Depends(get_db)) -> JSONResponse:
    q = select(models.Chore).options(selectinload(models.Chore.category)).order_by(models.Chore.name)
    if not include_inactive:
        q = q.where(models.Chore.is_active.is_(True))
    return JSONResponse([
        {"id": c.id, "name": c.name, "points": c.points, "description": c.description,
         "category_id": c.category_id, "category": c.category.name if c.category else None,
         "daily": c.is_daily, "active": c.is_active, "min_minutes": c.min_minutes}
        for c in db.execute(q).scalars()
    ])


@app.get("/api/v1/rewards", dependencies=[Depends(_require_api_key)])
def api_rewards(include_inactive: bool = False, db: Session = Depends(get_db)) -> JSONResponse:
    q = select(models.Reward).order_by(models.Reward.cost)
    if not include_inactive:
        q = q.where(models.Reward.is_active.is_(True))
    return JSONResponse([
        {"id": r.id, "name": r.name, "cost": r.cost, "emoji": r.emoji, "description": r.description,
         "active": r.is_active}
        for r in db.execute(q).scalars()
    ])


@app.get("/api/v1/categories", dependencies=[Depends(_require_api_key)])
def api_categories(db: Session = Depends(get_db)) -> JSONResponse:
    return JSONResponse([
        {"id": c.id, "name": c.name, "emoji": c.emoji}
        for c in db.execute(select(models.Category).order_by(models.Category.name)).scalars()
    ])


def _completion_json(c: models.ChoreCompletion) -> dict:
    return {"id": c.id, "kid_id": c.kid_id, "kid": c.kid.name if c.kid else None, "chore_id": c.chore_id,
            "chore": c.chore.name if c.chore else None, "points": c.points_earned or 0,
            "bonus_points": achievements.bonus_points(c),
            "status": c.status, "note": c.note, "denial_reason": c.denial_reason,
            "time": _iso_utc(c.completed_at),
            "started_at": _iso_utc(c.started_at) if c.started_at else None,
            "ended_at": _iso_utc(c.ended_at) if c.ended_at else None}


def _redemption_json(r: models.RewardRedemption) -> dict:
    return {"id": r.id, "kid_id": r.kid_id, "kid": r.kid.name if r.kid else None, "reward_id": r.reward_id,
            "reward": r.reward.name if r.reward else None, "cost": r.reward.cost if r.reward else None,
            "points": r.points_spent or 0, "status": r.status, "note": r.note,
            "denial_reason": r.denial_reason, "time": _iso_utc(r.redeemed_at)}


@app.get("/api/v1/pending", dependencies=[Depends(_require_api_key)])
def api_pending(db: Session = Depends(get_db)) -> JSONResponse:
    C, R = models.ChoreCompletion, models.RewardRedemption
    chores = db.execute(
        select(C).options(selectinload(C.kid), selectinload(C.chore))
        .where(C.status == models.STATUS_PENDING).order_by(C.completed_at)
    ).scalars().all()
    rewards = db.execute(
        select(R).options(selectinload(R.kid), selectinload(R.reward))
        .where(R.status == models.STATUS_PENDING).order_by(R.redeemed_at)
    ).scalars().all()
    return JSONResponse({"chores": [_completion_json(c) for c in chores],
                         "rewards": [_redemption_json(r) for r in rewards]})


@app.get("/api/v1/history", dependencies=[Depends(_require_api_key)])
def api_history(kid_id: int | None = None, limit: int = 50, db: Session = Depends(get_db)) -> JSONResponse:
    """Newest first; `limit` per list (1-500), optionally for one kid."""
    limit = min(max(limit, 1), 500)
    C, R, D = models.ChoreCompletion, models.RewardRedemption, models.Deduction
    qc = select(C).options(selectinload(C.kid), selectinload(C.chore)).order_by(C.completed_at.desc()).limit(limit)
    qr = select(R).options(selectinload(R.kid), selectinload(R.reward)).order_by(R.redeemed_at.desc()).limit(limit)
    qd = select(D).options(selectinload(D.kid)).order_by(D.created_at.desc()).limit(limit)
    if kid_id is not None:
        qc, qr, qd = qc.where(C.kid_id == kid_id), qr.where(R.kid_id == kid_id), qd.where(D.kid_id == kid_id)
    return JSONResponse({
        "completions": [_completion_json(c) for c in db.execute(qc).scalars()],
        "redemptions": [_redemption_json(r) for r in db.execute(qr).scalars()],
        "deductions": [
            {"id": d.id, "kid_id": d.kid_id, "kid": d.kid.name if d.kid else None, "points": d.points,
             "category": d.category, "reason": d.reason, "time": _iso_utc(d.created_at)}
            for d in db.execute(qd).scalars()
        ],
    })


# ---------------------------------------------------------------------------
# Backup and export (parent)
# ---------------------------------------------------------------------------


def _stamp() -> str:
    return datetime.now(achievements._local_tz()).strftime("%Y%m%d-%H%M")


@app.get("/parent/export/db", dependencies=[Depends(_require_parent_or_redirect)])
def parent_export_db() -> Response:
    """Download a consistent copy of the database.

    Uses SQLite's online backup (safe while the app is running), then
    strips platform-admin data from the copy: admin accounts, reset
    tokens, SMTP/Pushover secrets and the email log. A family backup
    never carries admin credentials.
    """
    src_path = sqlite_path()
    if src_path is None or not src_path.exists():
        return _redirect("/parent", error="Database download only works with the SQLite database.")
    fd, tmp_name = tempfile.mkstemp(prefix="choremeleon-export-", suffix=".db")
    os.close(fd)
    src = sqlite3.connect(str(src_path))
    dst = sqlite3.connect(tmp_name)
    try:
        src.backup(dst)
        for table in ("admin_password_reset_tokens", "admin_users", "email_log"):
            dst.execute(f"DELETE FROM {table}")  # noqa: S608 - fixed table names
        dst.execute(
            "DELETE FROM global_settings WHERE setting_key IN (%s)"
            % ",".join("?" for _ in notify.SECRET_SETTING_KEYS),
            notify.SECRET_SETTING_KEYS,
        )
        dst.execute("UPDATE global_settings SET updated_by_admin_id = NULL")
        dst.commit()
        dst.execute("VACUUM")  # really drop the deleted pages from the file
    finally:
        dst.close()
        src.close()
    return FileResponse(
        tmp_name,
        media_type="application/vnd.sqlite3",
        filename=f"choremeleon-backup-{_stamp()}.db",
        background=BackgroundTask(os.remove, tmp_name),
        headers={"Cache-Control": "no-store"},
    )


def _csv_bytes(header: list[str], rows) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(header)
    writer.writerows(rows)
    return buf.getvalue().encode("utf-8-sig")  # BOM so Excel opens UTF-8 (emoji) correctly


def _iso(dt: datetime | None) -> str:
    if dt is None:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(achievements._local_tz()).strftime("%Y-%m-%d %H:%M")


@app.get("/parent/export/csv", dependencies=[Depends(_require_parent_or_redirect)])
def parent_export_csv(db: Session = Depends(get_db)) -> Response:
    """Download a ZIP of CSV files (one per table), times in local time."""
    kids = {k.id: k.name for k in db.execute(select(models.Kid)).scalars()}
    chores = db.execute(select(models.Chore).options(selectinload(models.Chore.category))).scalars().all()
    rewards = db.execute(select(models.Reward)).scalars().all()
    chore_names = {c.id: c.name for c in chores}
    reward_names = {r.id: r.name for r in rewards}
    balances = _kid_balances(db)
    files = {
        "kids.csv": _csv_bytes(
            ["id", "name", "avatar", "color", "balance", "has_pin", "goal_reward"],
            [
                [k.id, k.name, k.avatar_emoji, k.color, balances.get(k.id, 0), "yes" if k.pin else "no",
                 reward_names.get(k.goal_reward_id, "")]
                for k in db.execute(select(models.Kid).order_by(models.Kid.name)).scalars()
            ],
        ),
        "chores.csv": _csv_bytes(
            ["id", "name", "points", "category", "daily", "active", "description", "min_minutes"],
            [[c.id, c.name, c.points, c.category.name if c.category else "", c.is_daily, c.is_active, c.description,
              c.min_minutes or ""]
             for c in chores],
        ),
        "rewards.csv": _csv_bytes(
            ["id", "name", "cost", "emoji", "active", "description"],
            [[r.id, r.name, r.cost, r.emoji, r.is_active, r.description] for r in rewards],
        ),
        "chore_completions.csv": _csv_bytes(
            ["id", "time", "kid", "chore", "points", "status", "note", "denial_reason", "started", "ended", "bonus_points"],
            [[c.id, _iso(c.completed_at), kids.get(c.kid_id, ""), chore_names.get(c.chore_id, ""),
              c.points_earned or 0, c.status, c.note, c.denial_reason,
              _iso(c.started_at) if c.started_at else "", _iso(c.ended_at) if c.ended_at else "",
              achievements.bonus_points(c)]
             for c in db.execute(select(models.ChoreCompletion).order_by(models.ChoreCompletion.completed_at)).scalars()],
        ),
        "reward_redemptions.csv": _csv_bytes(
            ["id", "time", "kid", "reward", "points", "status", "note", "denial_reason"],
            [[r.id, _iso(r.redeemed_at), kids.get(r.kid_id, ""), reward_names.get(r.reward_id, ""),
              r.points_spent or 0, r.status, r.note, r.denial_reason]
             for r in db.execute(select(models.RewardRedemption).order_by(models.RewardRedemption.redeemed_at)).scalars()],
        ),
        "deductions.csv": _csv_bytes(
            ["id", "time", "kid", "points", "category", "reason"],
            [[d.id, _iso(d.created_at), kids.get(d.kid_id, ""), d.points, d.category, d.reason]
             for d in db.execute(select(models.Deduction).order_by(models.Deduction.created_at)).scalars()],
        ),
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return Response(
        buf.getvalue(),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="choremeleon-export-{_stamp()}.zip"',
            "Cache-Control": "no-store",
        },
    )


# ---------------------------------------------------------------------------
# PWA manifest
# ---------------------------------------------------------------------------


@app.get("/manifest.webmanifest", include_in_schema=False)
def pwa_manifest() -> JSONResponse:
    return JSONResponse(
        {
            "name": "Choremeleon",
            "short_name": "Choremeleon",
            "start_url": "/",
            "display": "standalone",
            "orientation": "portrait",
            "background_color": "#1e0b3a",
            "theme_color": "#4c1d95",
            "icons": [
                {
                    "src": "/static/icons/icon-192.png",
                    "sizes": "192x192",
                    "type": "image/png",
                },
                {
                    "src": "/static/icons/icon-512.png",
                    "sizes": "512x512",
                    "type": "image/png",
                    "purpose": "any",
                },
            ],
        }
    )


# Reading-quiz parent pages (app/reading.py) sit behind the same gate as
# every other parent route.
app.include_router(reading.parent_router, dependencies=[Depends(_require_parent_or_redirect)])
app.include_router(required.parent_router, dependencies=[Depends(_require_parent_or_redirect)])
app.include_router(payday.parent_router, dependencies=[Depends(_require_parent_or_redirect)])
