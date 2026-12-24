"""Payday (v0.13.0): a weekly allowance for doing must-dos.

The parent sets a Payday amount per kid (real money, e.g. "$5"; Choremeleon
pays no points for it). A day "misses" when it had must-dos that weren't all
ticked that day. After each week (Mon-Sun) ends, every kid with a Payday
amount gets a PaydayWeek row: earned when at most ALLOWED_MISSES days missed.
The parent gets one Pushover alert per week and marks earned weeks paid on
/parent/must-dos.

Tracking starts on the Monday after Payday first runs (setting
`payday_since`), so weeks from before the feature existed aren't judged.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends
from fastapi.responses import RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import achievements, models, notify
from app.database import get_db
from app.web import redirect

ALLOWED_MISSES = 1
SINCE_KEY = "payday_since"
SETTLED_KEY = "payday_settled"

parent_router = APIRouter()


def since(db: Session) -> date:
    """First day Payday counts. Set on first use to the next Monday (today if it is Monday)."""
    value = notify.get_setting(db, SINCE_KEY)
    if value:
        return date.fromisoformat(value)
    today = achievements.local_today()
    start = today if today.weekday() == 0 else achievements.start_of_week(today) + timedelta(days=7)
    notify.set_setting(db, SINCE_KEY, start.isoformat())
    db.commit()
    return start


def day_changes(db: Session, first: date, last: date) -> dict[tuple[int, date], str]:
    """One-day must-do changes: (must-do id, day) -> "add" / "skip"."""
    D = models.RequiredDayChange
    return {(c, d): a for c, d, a in db.execute(
        select(D.required_chore_id, D.day, D.action).where(D.day.between(first, last)))}


def _day_missed(db: Session, chores: list[models.RequiredChore], day: date) -> bool | None:
    """True if the day had must-dos that weren't all ticked, None if it had none.

    A must-do counts from the day it was created, or on any day it was ticked
    (a parent can back-fill days from before it existed). One-day changes count.
    """
    changes = day_changes(db, day, day)
    todays = [c for c in chores if c.due_on(day, changes.get((c.id, day)))]
    if not todays:
        return None
    ticked = set(db.execute(select(models.RequiredCheck.required_chore_id).where(
        models.RequiredCheck.day == day,
        models.RequiredCheck.required_chore_id.in_([c.id for c in todays]),
    )).scalars())
    due = [c for c in todays if c.id in ticked or achievements.to_local_date(c.created_at) <= day]
    if not due:
        return None
    return any(c.id not in ticked for c in due)


def week_status(db: Session, kid_id: int, week: date, start: date | None = None) -> dict:
    """Must-do days for one kid in the week starting Monday `week`, up to yesterday.

    Returns {days, missed, earned} where `earned` means "still on track"
    for the current week. Today isn't judged until it's over.
    """
    start = start or since(db)
    today = achievements.local_today()
    chores = db.execute(select(models.RequiredChore).where(models.RequiredChore.kid_id == kid_id)).scalars().all()
    days = missed = 0
    for i in range(7):
        day = week + timedelta(days=i)
        if day < start or day >= today:
            continue
        result = _day_missed(db, chores, day)
        if result is None:
            continue
        days += 1
        missed += result
    return {"days": days, "missed": missed, "earned": missed <= ALLOWED_MISSES}


def kid_progress(db: Session, kid: models.Kid) -> dict | None:
    """This week's Payday status for the kid page and parent page (None = no Payday)."""
    if not (kid.payday_amount or "").strip():
        return None
    start = since(db)
    week = achievements.start_of_week()
    status = week_status(db, kid.id, week, start)
    status.update(amount=kid.payday_amount, allowed=ALLOWED_MISSES,
                  starts=start if start > achievements.local_today() else None)
    return status


def settle(db: Session) -> list[models.PaydayWeek]:
    """Record every finished week since Payday started; alert the parent once per week."""
    start = since(db)
    settled = notify.get_setting(db, SETTLED_KEY)
    week = achievements.start_of_week(start)
    this_week = achievements.start_of_week()
    kids = [k for k in db.execute(select(models.Kid).order_by(models.Kid.name)).scalars()
            if (k.payday_amount or "").strip()]
    if not kids:
        return []  # nothing to judge yet; keep the weeks open until an amount is set
    new: list[models.PaydayWeek] = []
    while week < this_week:
        if not settled or week.isoformat() > settled:
            rows = []
            for kid in kids:
                exists = db.execute(select(models.PaydayWeek.id).where(
                    models.PaydayWeek.kid_id == kid.id, models.PaydayWeek.week == week)).first()
                if exists:
                    continue
                s = week_status(db, kid.id, week, start)
                row = models.PaydayWeek(kid_id=kid.id, week=week, amount=kid.payday_amount.strip(),
                                        days=s["days"], missed=s["missed"], earned=s["earned"])
                db.add(row)
                rows.append((kid, row))
            notify.set_setting(db, SETTLED_KEY, week.isoformat())
            db.commit()
            if rows:
                _alert(db, week, rows)
            new.extend(r for _, r in rows)
        week += timedelta(days=7)
    return new


def _alert(db: Session, week: date, rows: list[tuple[models.Kid, models.PaydayWeek]]) -> None:
    if not notify.get_bool(db, "alerts_enabled") or not notify.get_bool(db, "pushover_enabled"):
        return
    lines = []
    for kid, r in rows:
        if r.earned:
            note = "all must-dos done" if not r.missed else f"{r.missed} day missed"
            lines.append(f"✅ {kid.name} earned {r.amount} ({note})")
        else:
            lines.append(f"❌ {kid.name} missed Payday ({r.missed} days with must-dos left)")
    link = notify.get_setting(db, "app_base_url").rstrip("/")
    notify.send_pushover(
        f"Choremeleon Payday (week of {week:%b %-d})",
        "\n".join(lines),
        url=f"{link}/parent/must-dos#payday" if link else "",
    )


def history(db: Session, limit: int = 20) -> list[models.PaydayWeek]:
    return list(db.execute(
        select(models.PaydayWeek).order_by(models.PaydayWeek.week.desc(), models.PaydayWeek.kid_id).limit(limit)
    ).scalars())


@parent_router.post("/parent/payday/{row_id}/paid")
def parent_payday_paid(row_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    """Mark an earned Payday as paid (or undo it)."""
    row = db.get(models.PaydayWeek, row_id)
    if row is None:
        return redirect("/parent/must-dos", error="Payday week not found.")
    row.paid_at = None if row.paid_at else datetime.now(timezone.utc).replace(tzinfo=None)
    db.commit()
    state = "paid" if row.paid_at else "not paid"
    return redirect("/parent/must-dos", msg=f"Marked {row.kid.name}'s Payday ({row.amount}) as {state}.")
