"""Chores with a minimum time (`Chore.min_minutes`).

The kid enters when they started and stopped, today, as local "HH:MM" clock
times. A request with bad times or too few minutes is refused; one whose times
overlap another chore of the same kid is only flagged for the parent.
app.js repeats the checks in `problem` for instant feedback; keep them alike.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app import achievements, models
from app.web import timespan

MAX_MINUTES = 600
# The kid's device clock may run a little ahead of the server's.
_CLOCK_GRACE = timedelta(minutes=2)


def parse_minutes(raw: str) -> int | None:
    """The parent's "Minimum minutes" field; blank means no times needed."""
    if not raw.strip():
        return None
    minutes = int(raw)
    if not 1 <= minutes <= MAX_MINUTES:
        raise ValueError(raw)
    return minutes


def parse_clock(raw: str) -> datetime | None:
    """Today's local "HH:MM" as UTC, or None when missing or not a time."""
    try:
        clock = datetime.strptime(raw.strip()[:5], "%H:%M").time()
    except ValueError:
        return None
    local = datetime.combine(achievements.local_today(), clock, tzinfo=achievements._local_tz())
    return local.astimezone(timezone.utc)


def problem(chore: models.Chore, start: datetime | None, end: datetime | None) -> str | None:
    """What the kid has to fix before this chore can be sent, or None."""
    if start is None and end is None:
        return "Fill in the start time and the end time."
    if start is None:
        return "Fill in the start time."
    if end is None:
        return "Fill in the end time."
    if end <= start:
        return "The end time has to be after the start time. Check AM and PM."
    if end > datetime.now(timezone.utc) + _CLOCK_GRACE:
        return "The end time hasn't happened yet. Check AM and PM."
    minutes = int((end - start).total_seconds() // 60)
    if minutes < chore.min_minutes:
        return (f"That's only {minutes} minute{'' if minutes == 1 else 's'}. This chore needs at least "
                f"{chore.min_minutes}, so {chore.min_minutes - minutes} more to go.")
    return None


def overlaps(db: Session, completions: list[models.ChoreCompletion]) -> dict[int, str]:
    """completion id -> the same kid's other chores done at the same time, as text."""
    C = models.ChoreCompletion
    timed = [c for c in completions if c.started_at and c.ended_at and c.status != models.STATUS_DENIED]
    if not timed:
        return {}
    others = db.execute(
        select(C).options(selectinload(C.chore)).where(
            C.kid_id.in_({c.kid_id for c in timed}),
            C.status != models.STATUS_DENIED,
            C.started_at < max(c.ended_at for c in timed),
            C.ended_at > min(c.started_at for c in timed),
        ).order_by(C.started_at)
    ).scalars().all()
    out = {}
    for c in timed:
        hits = [o for o in others if o.id != c.id and o.kid_id == c.kid_id
                and o.started_at < c.ended_at and o.ended_at > c.started_at]
        if hits:
            out[c.id] = ", ".join(f"{o.chore.name} {timespan(o)}" for o in hits)
    return out


def describe(db: Session, c: models.ChoreCompletion) -> str:
    """The chore for a parent alert, with its times and any overlap."""
    if not c.started_at:
        return c.chore.name
    text = f"{c.chore.name}, {timespan(c)}"
    clash = overlaps(db, [c]).get(c.id)
    return f"{text}. ⚠️ Same time as {clash}" if clash else text
