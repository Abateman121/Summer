"""Must-do chores (v0.12.0): the everyday chores a kid has to finish before
they can earn points that day.

A parent sets, per kid, which must-dos apply on which weekdays (no points).
The kid ticks them off on their page. Until every must-do for today is
ticked ("the gate"), chores the kid sends are saved as `waiting` and reading
quiz points are held. When the last must-do is ticked that same day, saved
chores go to the parent for approval (see release_waiting) and held quiz
points are paid (see reading.release_held_points). Days without must-dos have
no gate, and parent awards are never blocked.

Kid routes live on `router`; parent routes on `parent_router`, which main.py
includes behind the parent gate.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy import select, update
from sqlalchemy.orm import Session, selectinload

from app import achievements, models, notify, payday, timed
from app.database import get_db
from app.web import base_url, redirect, render, templates

router = APIRouter()
parent_router = APIRouter()

# Shown in the kid's history when a saved chore runs out at the end of the day.
MISSED_REASON = "Must-dos weren't finished that day"

WEEKDAYS = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]

# Emoji choices for must-dos, roughly grouped: bedroom, kitchen, cleaning, laundry,
# trash, pets, outside, hygiene, school, music / sports, money and misc.
MUST_DO_EMOJIS: list[str] = [
    "🛏️", "🧸", "🚪",
    "🍽️", "🥣", "🧽", "🍳", "🥪",
    "🧹", "✨", "🧴", "🏠", "💧",
    "🧺", "👕", "🧦", "👟",
    "🗑️", "♻️",
    "🐶", "🐕", "💩", "🐱", "🐟", "🐾",
    "🌱", "🌻", "🍂", "🚗",
    "🦷", "🛁", "🧼", "💇",
    "📚", "📖", "✏️", "📝", "🎒", "🇪🇸", "🗣️", "🧮",
    "🎹", "🎻", "⚽", "🏃", "🚲",
    "💰", "📅", "⭐", "✅",
]
templates.env.globals["must_do_emojis"] = MUST_DO_EMOJIS


def today() -> date:
    return achievements.local_today()


def todays_list(db: Session, kid_id: int, day: date | None = None) -> list[tuple[models.RequiredChore, bool]]:
    """(must-do, ticked?) for every active must-do that applies to the kid on `day`."""
    day = day or today()
    chores = db.execute(
        select(models.RequiredChore)
        .where(models.RequiredChore.kid_id == kid_id, models.RequiredChore.is_active.is_(True))
        .order_by(models.RequiredChore.sort_order, models.RequiredChore.id)
    ).scalars().all()
    chores = [c for c in chores if c.applies_on(day.weekday())]
    if not chores:
        return []
    ticked = set(db.execute(
        select(models.RequiredCheck.required_chore_id).where(
            models.RequiredCheck.day == day,
            models.RequiredCheck.required_chore_id.in_([c.id for c in chores]),
        )
    ).scalars())
    return [(c, c.id in ticked) for c in chores]


def still_to_do(db: Session, kid_id: int) -> list[models.RequiredChore]:
    return [c for c, done in todays_list(db, kid_id) if not done]


def gate_open(db: Session, kid_id: int) -> bool:
    """True when the kid may earn points today (all of today's must-dos ticked)."""
    return not still_to_do(db, kid_id)


def waiting_message(db: Session, kid: models.Kid, chore_name: str) -> str:
    left = still_to_do(db, kid.id)
    names = ", ".join(f"{c.emoji} {c.name}" for c in left)
    return f"⏳ '{chore_name}' is saved. Finish your must-dos today and it goes to your parent. Still to do: {names}"


def waiting_chores(db: Session, kid_id: int) -> list[models.ChoreCompletion]:
    """Chores the kid sent today that wait for the must-dos."""
    C = models.ChoreCompletion
    return list(db.execute(
        select(C).options(selectinload(C.chore))
        .where(C.kid_id == kid_id, C.status == models.STATUS_WAITING, C.completed_at >= achievements.day_bounds()[0])
        .order_by(C.completed_at)
    ).scalars())


def release_waiting(db: Session, kid_id: int | None = None) -> list[tuple[str, str, str]]:
    """Send saved chores to the parent once the kid's must-dos are done.

    Saved chores from an earlier day are denied instead. Returns (kid name,
    chore name, text for the parent's alert) for each chore released, so the
    caller can alert the parent.
    Commits. Each row is claimed with a conditional update, so a kid's tick
    and the background check can't both release (and alert) the same chore.
    """
    C = models.ChoreCompletion
    start, _ = achievements.day_bounds()
    query = select(C).options(selectinload(C.chore), selectinload(C.kid)).where(C.status == models.STATUS_WAITING)
    if kid_id is not None:
        query = query.where(C.kid_id == kid_id)
    released = []
    for c in db.execute(query.order_by(C.completed_at)).scalars().all():
        if achievements._utc(c.completed_at) < start:
            values = {"status": models.STATUS_DENIED, "denial_reason": MISSED_REASON}
        elif gate_open(db, c.kid_id):
            values = {"status": models.STATUS_PENDING}
        else:
            continue
        names = (c.kid.name, c.chore.name, timed.describe(db, c))
        claimed = db.execute(update(C).where(C.id == c.id, C.status == models.STATUS_WAITING).values(**values))
        if claimed.rowcount and values["status"] == models.STATUS_PENDING:
            released.append(names)
    db.commit()
    return released


def week_from_query(value: str) -> date:
    """Monday of the week containing `value` (YYYY-MM-DD); this week if it's empty, invalid or past next week."""
    this_week = achievements.start_of_week(today())
    try:
        week = achievements.start_of_week(date.fromisoformat(value))
    except (ValueError, OverflowError):
        return this_week
    return min(week, this_week + timedelta(days=7))


def week_calendar(db: Session, kids: list[models.Kid], week: date) -> list[dict]:
    """Mon-Sun of the week starting `week`, for the parent calendar.

    Each day: {date, name, is_today, kids: [{kid, items: [(must-do, state)], done}]} with
    state done / missed (day is over) / left (today) / later. Uses today's schedule, and
    like Payday a must-do counts from the day it was created; ticked ones always show.
    """
    now = today()
    days = [week + timedelta(days=i) for i in range(7)]
    chores = db.execute(
        select(models.RequiredChore).order_by(models.RequiredChore.sort_order, models.RequiredChore.id)
    ).scalars().all()
    ticked = {(c, d) for c, d in db.execute(
        select(models.RequiredCheck.required_chore_id, models.RequiredCheck.day)
        .where(models.RequiredCheck.day.between(days[0], days[-1]))
    )}
    with_chores = {c.kid_id for c in chores if c.is_active or any((c.id, d) in ticked for d in days)}
    out = []
    for day in days:
        rows = []
        for kid in kids:
            if kid.id not in with_chores:
                continue
            items = []
            for c in chores:
                if c.kid_id != kid.id:
                    continue
                if (c.id, day) in ticked:
                    items.append((c, "done"))
                elif c.is_active and c.applies_on(day.weekday()) and achievements.to_local_date(c.created_at) <= day:
                    items.append((c, "missed" if day < now else "left" if day == now else "later"))
            rows.append({"kid": kid, "items": items, "done": sum(1 for _, s in items if s == "done")})
        out.append({"date": day, "name": WEEKDAYS[day.weekday()], "is_today": day == now, "kids": rows})
    return out


def status(db: Session, kid_ids: list[int]) -> dict[int, dict]:
    """kid_id -> {done, total, left: [must-dos still to do], items: [(must-do, ticked?)]} for today, only for
    kids with must-dos today. Used by the kid cards (home page and /embed/kids)."""
    out = {}
    for kid_id in kid_ids:
        items = todays_list(db, kid_id)
        if items:
            out[kid_id] = {"done": sum(1 for _, d in items if d), "total": len(items),
                           "left": [c for c, d in items if not d], "items": items}
    return out


def progress(db: Session, kid_ids: list[int]) -> dict[int, tuple[int, int]]:
    """kid_id -> (ticked, total) for today, only for kids with must-dos today."""
    out = {}
    for kid_id in kid_ids:
        items = todays_list(db, kid_id)
        if items:
            out[kid_id] = (sum(1 for _, done in items if done), len(items))
    return out


def tick(db: Session, chore: models.RequiredChore, by_parent: bool = False) -> bool:
    """Tick a must-do for today. Returns False if it was already ticked. Caller commits."""
    day = today()
    exists = db.execute(select(models.RequiredCheck.id).where(
        models.RequiredCheck.required_chore_id == chore.id, models.RequiredCheck.day == day
    )).first()
    if exists:
        return False
    db.add(models.RequiredCheck(required_chore_id=chore.id, day=day, by_parent=by_parent))
    db.flush()
    return True


def _after_ticks(db: Session, kid: models.Kid, background: BackgroundTasks, request: Request) -> str:
    """Once the gate opens, pay held quiz points and send saved chores to the
    parent. Returns a message for the kid."""
    if not gate_open(db, kid.id):
        return ""
    from app import badges, reading  # local import: reading imports this module

    paid = reading.release_held_points(db, kid)
    db.commit()
    badges.sync_all(db)
    extra = f" Your held quiz points (+{paid}) were added." if paid else ""
    sent = release_waiting(db, kid.id)
    for kid_name, _, what in sent:
        background.add_task(notify.alert_new_request, kid_name, what, "chore", base_url(request))
    if sent:
        extra += f" Sent for approval: {', '.join(name for _, name, _ in sent)}."
    return f"🎉 All must-dos done! You can earn points today.{extra}"


# ---------------------------------------------------------------------------
# Kid route
# ---------------------------------------------------------------------------


@router.post("/kid/{kid_id}/must-do")
def kid_tick_must_dos(
    kid_id: int,
    request: Request,
    background: BackgroundTasks,
    required_ids: Annotated[list[int], Form()] = [],  # noqa: B006 - FastAPI form list
    kid_pin: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """The kid ticks one or more of today's must-dos (PIN when kid PINs are required)."""
    from app.main import _kid_pin_error  # local import: main includes this router

    kid = db.get(models.Kid, kid_id)
    if kid is None:
        return redirect("/", error="Unknown kid.")
    back = f"/kid/{kid_id}"
    if not required_ids:
        return redirect(back, error="Tick at least one must-do you finished.")
    problem = _kid_pin_error(kid, kid_pin)
    if problem:
        return redirect(back, error=problem)
    todays = {c.id: c for c, _ in todays_list(db, kid.id)}
    ticked = []
    for rid in required_ids:
        chore = todays.get(rid)
        if chore is not None and tick(db, chore):
            ticked.append(f"{chore.emoji} {chore.name}")
    db.commit()
    if not ticked:
        return redirect(back, error="Those must-dos were already ticked.")
    done_msg = _after_ticks(db, kid, background, request)
    left = still_to_do(db, kid.id)
    if not left:
        # The kid just finished the day (parent ticks never alert)
        done = [f"{c.emoji} {c.name}" for c, _ in todays_list(db, kid.id)]
        background.add_task(notify.alert_must_dos_done, kid.name, done, base_url(request))
    else:
        background.add_task(
            notify.alert_must_dos_ticked, kid.name, ticked, [f"{c.emoji} {c.name}" for c in left], base_url(request)
        )
    if done_msg:
        return redirect(back, msg=done_msg)
    return redirect(back, msg=f"👍 Nice! {len(left)} must-do{'s' if len(left) != 1 else ''} left today.")


# ---------------------------------------------------------------------------
# Parent routes (included in main.py behind the parent gate)
# ---------------------------------------------------------------------------


def _days_from_form(days: list[str]) -> str:
    return "".join(sorted({d for d in days if d in "0123456" and len(d) == 1}))


@parent_router.get("/parent/must-dos", response_class=HTMLResponse)
def parent_must_dos(request: Request, week: str = "", db: Session = Depends(get_db)) -> HTMLResponse:
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    chores = db.execute(
        select(models.RequiredChore).options(selectinload(models.RequiredChore.kid))
        .order_by(models.RequiredChore.kid_id, models.RequiredChore.sort_order, models.RequiredChore.id)
    ).scalars().all()
    today_status = {k.id: todays_list(db, k.id) for k in kids}
    cal_week = week_from_query(week)
    this_week = achievements.start_of_week(today())
    payday_now = {k.id: payday.kid_progress(db, k) for k in kids}
    return render(
        request, "parent_must_dos.html",
        kids=kids, chores=chores, today_status=today_status, weekdays=WEEKDAYS,
        today_name=WEEKDAYS[today().weekday()],
        calendar=week_calendar(db, kids, cal_week), cal_week=cal_week, cal_is_current=cal_week == this_week,
        cal_prev=cal_week - timedelta(days=7) if cal_week > date(2000, 1, 3) else None,
        cal_next=cal_week + timedelta(days=7) if cal_week <= this_week else None,
        payday_now=payday_now, payday_history=payday.history(db), payday_allowed=payday.ALLOWED_MISSES,
    )


@parent_router.post("/parent/must-dos/add")
def parent_must_dos_add(
    name: Annotated[str, Form()],
    kid_ids: Annotated[list[int], Form()] = [],  # noqa: B006
    days: Annotated[list[str], Form()] = [],  # noqa: B006
    emoji: Annotated[str, Form()] = "✅",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    name = name.strip()[:128]
    day_str = _days_from_form(days)
    if not name or not kid_ids or not day_str:
        return redirect("/parent/must-dos", error="Give it a name, pick at least one kid and one day.")
    kids = [db.get(models.Kid, k) for k in kid_ids]
    for kid in filter(None, kids):
        db.add(models.RequiredChore(kid_id=kid.id, name=name, emoji=(emoji.strip() or "✅")[:8], days=day_str))
    db.commit()
    who = ", ".join(k.name for k in kids if k)
    return redirect("/parent/must-dos", msg=f"Added must-do '{name}' for {who}.")


@parent_router.post("/parent/must-dos/{chore_id}/edit")
def parent_must_dos_edit(
    chore_id: int,
    name: Annotated[str, Form()],
    days: Annotated[list[str], Form()] = [],  # noqa: B006
    emoji: Annotated[str, Form()] = "✅",
    is_active: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    chore = db.get(models.RequiredChore, chore_id)
    day_str = _days_from_form(days)
    if chore is None:
        return redirect("/parent/must-dos", error="Must-do not found.")
    if not name.strip() or not day_str:
        return redirect("/parent/must-dos", error="A must-do needs a name and at least one day.")
    chore.name = name.strip()[:128]
    chore.emoji = (emoji.strip() or "✅")[:8]
    chore.days = day_str
    chore.is_active = is_active == "on"
    db.commit()
    return redirect("/parent/must-dos", msg=f"Updated '{chore.name}'.")


@parent_router.post("/parent/must-dos/{chore_id}/delete")
def parent_must_dos_delete(chore_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    chore = db.get(models.RequiredChore, chore_id)
    if chore is None:
        return redirect("/parent/must-dos", error="Must-do not found.")
    db.delete(chore)
    db.commit()
    return redirect("/parent/must-dos", msg=f"Removed must-do '{chore.name}'.")


@parent_router.post("/parent/must-dos/{chore_id}/toggle")
def parent_must_dos_toggle(
    chore_id: int, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)
) -> RedirectResponse:
    """Parent ticks (or unticks) a must-do for today on the kid's behalf."""
    chore = db.get(models.RequiredChore, chore_id)
    if chore is None:
        return redirect("/parent/must-dos", error="Must-do not found.")
    check = db.execute(select(models.RequiredCheck).where(
        models.RequiredCheck.required_chore_id == chore.id, models.RequiredCheck.day == today()
    )).scalars().first()
    if check is not None:
        db.delete(check)
        db.commit()
        return redirect("/parent/must-dos", msg=f"Unticked '{chore.name}' for {chore.kid.name}.")
    tick(db, chore, by_parent=True)
    db.commit()
    msg = _after_ticks(db, chore.kid, background, request) or f"Ticked '{chore.name}' for {chore.kid.name}."
    return redirect("/parent/must-dos", msg=msg)
