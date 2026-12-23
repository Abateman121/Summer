"""Riddle notes: a home page note with a secret chore and a multiplier (v0.16.0).

A parent writes the riddle as the home page note and picks the chore it
points at. The first kid whose completion of that chore is approved solves
it: they get the Riddle Breaker badge and the extra points, logged as an
approved completion of the hidden system chore "Riddle bonus", and the note
gets "Solved" at the end. Undoing that chore takes all of it back.

The chore and multiplier are only ever shown to parents while the riddle is
open: never put them in a kid-facing page, the embed or the API.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from app import achievements, models, notify

log = logging.getLogger("summer.riddles")

NOTE_KEY = "home_banner"
BADGE_KEY = "riddle_breaker"
DEFAULT_MULTIPLIER = 3
MIN_MULTIPLIER, MAX_MULTIPLIER = 1.01, 10

OPEN, SOLVED, CLOSED = "open", "solved", "closed"

_SOLVED_MARK = "✅ Solved!"
_SOLVED_RE = re.compile(r"\s*✅ Solved!\s*$")
_MULTIPLIER_RE = re.compile(r"[0-9]{1,2}(\.[0-9]{0,2})?")


def parse_multiplier(raw: str) -> float:
    """The multiplier as typed: 2, 1.5 or 1.25. ValueError if it isn't one."""
    if not _MULTIPLIER_RE.fullmatch(raw) or not MIN_MULTIPLIER <= float(raw) <= MAX_MULTIPLIER:
        raise ValueError(raw)
    return float(raw)


def total_points(points: int, multiplier: float) -> int:
    """What solving pays in all: whole points, half rounds up, always at least
    1 extra (app.js shows the same sum). Counts in hundredths to stay exact."""
    if points <= 0:
        return 0
    return max(points + 1, (points * round(multiplier * 100) + 50) // 100)


def current(db: Session) -> models.Riddle | None:
    """The riddle belonging to the note on the home page (open or solved)."""
    return db.execute(
        select(models.Riddle).where(models.Riddle.status.in_((OPEN, SOLVED))).order_by(models.Riddle.id.desc())
    ).scalars().first()


def open_riddle(db: Session) -> models.Riddle | None:
    riddle = current(db)
    return riddle if riddle is not None and riddle.status == OPEN else None


def save_note(db: Session, text: str, chore: models.Chore | None, multiplier: float) -> None:
    """Store the note and its riddle (caller commits).

    An open riddle is edited in place; without a chore, or with an empty
    note, the riddle ends unsolved.
    """
    riddle = current(db)
    if text and chore is not None:
        text = _SOLVED_RE.sub("", text)
        if riddle is None or riddle.status != OPEN:
            close(db)
            riddle = models.Riddle(status=OPEN)
            db.add(riddle)
        riddle.chore_id = chore.id
        riddle.multiplier = multiplier
    elif riddle is not None and not (riddle.status == SOLVED and _SOLVED_RE.search(text)):
        close(db)
    notify.set_setting(db, NOTE_KEY, text)


def close(db: Session, chore_id: int | None = None) -> None:
    """End the note's riddle; with `chore_id`, only an open one for that chore."""
    stmt = update(models.Riddle).where(models.Riddle.status.in_((OPEN, SOLVED)))
    if chore_id is not None:
        stmt = stmt.where(models.Riddle.status == OPEN, models.Riddle.chore_id == chore_id)
    db.execute(stmt.values(status=CLOSED))


def _bonus_chore(db: Session) -> models.Chore:
    chore = db.execute(
        select(models.Chore).where(
            models.Chore.is_system.is_(True), models.Chore.name == achievements.RIDDLE_BONUS_CHORE
        )
    ).scalars().first()
    if chore is None:
        chore = models.Chore(
            name=achievements.RIDDLE_BONUS_CHORE, description="Extra points for solving a riddle (added by the app).",
            points=0, is_active=False, is_system=True,
        )
        db.add(chore)
        db.flush()
    return chore


def solve(db: Session, completion: models.ChoreCompletion) -> models.Riddle | None:
    """Pay the riddle if this approved completion is its answer (caller commits)."""
    riddle = open_riddle(db)
    points = completion.points_earned or 0
    if riddle is None or riddle.chore_id != completion.chore_id or points <= 0:
        return None
    db.flush()
    # Only the first approval gets it, even if two arrive together.
    won = db.execute(
        update(models.Riddle).where(models.Riddle.id == riddle.id, models.Riddle.status == OPEN)
        .values(status=SOLVED)
    )
    if won.rowcount != 1:
        return None
    when = completion.completed_at
    spec = achievements.BADGES_BY_KEY[BADGE_KEY]
    bonus = models.ChoreCompletion(
        kid_id=completion.kid_id, chore_id=_bonus_chore(db).id,
        points_earned=total_points(points, riddle.multiplier) - points, base_points=0, completed_at=when,
        note=f"{spec['emoji']} {completion.chore.name} ×{riddle.multiplier:g}"[:256],
        status=models.STATUS_APPROVED,
    )
    db.add(bonus)
    db.add(models.KidBadge(
        kid_id=completion.kid_id, badge_key=BADGE_KEY, period=_period(riddle), earned_at=when, points=0,
    ))
    db.flush()
    riddle.kid_id = completion.kid_id
    riddle.completion_id = completion.id
    riddle.bonus_id = bonus.id
    riddle.solved_at = datetime.now(timezone.utc)
    note = _SOLVED_RE.sub("", notify.get_setting(db, NOTE_KEY)).rstrip()
    notify.set_setting(db, NOTE_KEY, f"{note}\n\n{_SOLVED_MARK}")
    log.info("kid %s solved riddle %s (+%s)", completion.kid_id, riddle.id, bonus.points_earned)
    return riddle


def _period(riddle: models.Riddle) -> str:
    return f"r{riddle.id}"


def _solved_by(db: Session, completion: models.ChoreCompletion) -> models.Riddle | None:
    return db.execute(
        select(models.Riddle).where(models.Riddle.completion_id == completion.id)
    ).scalars().first()


def bonus_points(db: Session, riddle: models.Riddle) -> int:
    bonus = db.get(models.ChoreCompletion, riddle.bonus_id) if riddle.bonus_id else None
    return (bonus.points_earned or 0) if bonus is not None else 0


def adjust(db: Session, completion: models.ChoreCompletion) -> None:
    """Keep the bonus in step when a parent changes the chore's points."""
    riddle = _solved_by(db, completion)
    bonus = db.get(models.ChoreCompletion, riddle.bonus_id) if riddle and riddle.bonus_id else None
    if bonus is not None and bonus.status == models.STATUS_APPROVED:
        points = max(0, completion.points_earned or 0)
        bonus.points_earned = total_points(points, riddle.multiplier) - points


def undo(db: Session, completion: models.ChoreCompletion) -> bool:
    """Take the badge and bonus back; reopen the riddle if its note is still up."""
    riddle = _solved_by(db, completion)
    if riddle is None:
        return False
    bonus = db.get(models.ChoreCompletion, riddle.bonus_id) if riddle.bonus_id else None
    if bonus is not None:
        bonus.status = models.STATUS_DENIED
        bonus.denial_reason = "Undone by parent"
        bonus.points_earned = 0
    db.execute(delete(models.KidBadge).where(
        models.KidBadge.kid_id == completion.kid_id, models.KidBadge.badge_key == BADGE_KEY,
        models.KidBadge.period == _period(riddle),
    ))
    riddle.kid_id = riddle.completion_id = riddle.bonus_id = riddle.solved_at = None
    if riddle.status == SOLVED:
        riddle.status = OPEN
        notify.set_setting(db, NOTE_KEY, _SOLVED_RE.sub("", notify.get_setting(db, NOTE_KEY)))
    return True
