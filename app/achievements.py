"""Pure functions for streaks, balances, and achievement badges.

Kept free of database and FastAPI imports so they're easy to unit-test.
"""
from __future__ import annotations

import os
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Union
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app import models

# Some platforms (notably the stock Windows Python build) ship without the
# IANA tz database, so ZoneInfo lookup fails even for "UTC". We fall back to
# a stdlib `datetime.timezone.utc` in that case.
_TzLike = Union[ZoneInfo, timezone]


def _local_tz() -> _TzLike:
    """Resolve the local timezone from the TZ env var, falling back to UTC."""
    name = os.environ.get("TZ", "UTC")
    try:
        return ZoneInfo(name)
    except ZoneInfoNotFoundError:
        return timezone.utc


def to_local_date(dt: datetime) -> date:
    """Convert a datetime (UTC or otherwise) to a local calendar date."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_local_tz()).date()


def local_today() -> date:
    return datetime.now(_local_tz()).date()


def _approved_only(
    completions: Iterable[models.ChoreCompletion],
) -> list[models.ChoreCompletion]:
    """Drop pending/denied rows. Points only count once a parent approves."""
    return [c for c in completions if c.status == models.STATUS_APPROVED]


def _done(
    completions: Iterable[models.ChoreCompletion],
) -> list[models.ChoreCompletion]:
    """Approved completions that actually earned points.

    A completion a parent adjusted down to 0 (or below) is not "a chore
    done": it must not keep a streak alive or count toward badges.
    """
    return [c for c in _approved_only(completions) if (c.points_earned or 0) > 0]


def compute_balance(
    completions: Iterable[models.ChoreCompletion],
    redemptions: Iterable[models.RewardRedemption],
    deductions: Iterable[models.Deduction] | None = None,
) -> int:
    """Current balance = approved earned - approved spent + deductions.

    `deductions.points` is always negative or zero, so adding it subtracts.
    Pending and denied rows never count, whatever their stored value.
    """
    earned = sum(c.points_earned or 0 for c in _approved_only(completions))
    spent = sum(
        r.points_spent or 0
        for r in redemptions
        if r.status == models.STATUS_APPROVED
    )
    deducted = sum(d.points for d in (deductions or []))
    return earned - spent + deducted


def compute_lifetime_earned(completions: Iterable[models.ChoreCompletion]) -> int:
    return sum(c.points_earned or 0 for c in _approved_only(completions))


def compute_lifetime_deducted(deductions: Iterable[models.Deduction]) -> int:
    """Total points deducted (negative or zero)."""
    return sum(d.points for d in deductions)


def streak_from_days(days: set[date], today: date | None = None) -> int:
    """Consecutive days ending today or yesterday that appear in `days`.

    The streak is "still alive" if there's a chore today or yesterday; it
    only resets to 0 once a full day is missed.
    """
    if not days:
        return 0
    if today is None:
        today = local_today()
    if today in days:
        cursor = today
    elif today - timedelta(days=1) in days:
        cursor = today - timedelta(days=1)
    else:
        return 0
    streak = 0
    while cursor in days:
        streak += 1
        cursor -= timedelta(days=1)
    return streak


def done_days(completions: Iterable[models.ChoreCompletion]) -> set[date]:
    """Local calendar days with at least one chore done."""
    return {to_local_date(c.completed_at) for c in _done(completions)}


def compute_streak(
    completions: Iterable[models.ChoreCompletion],
    today: date | None = None,
) -> int:
    """Current streak in days (see `streak_from_days`)."""
    return streak_from_days(done_days(completions), today)


def longest_streak_reached(days: set[date], length: int) -> date | None:
    """The first day on which a run of `length` consecutive days was completed.

    Returns None if no run that long has ever happened. Used for badges
    that stay earned after the streak ends.
    """
    run = 0
    prev: date | None = None
    for d in sorted(days):
        run = run + 1 if prev is not None and d - prev == timedelta(days=1) else 1
        if run >= length:
            return d
        prev = d
    return None


@dataclass(frozen=True)
class Badge:
    key: str
    name: str
    emoji: str
    description: str
    earned: bool
    earned_at: datetime | None


# The set of badges the app tracks. Order = display order.
BADGES: list[dict] = [
    {
        "key": "first_steps",
        "name": "First Steps",
        "emoji": "🎉",
        "description": "Completed your very first chore.",
    },
    {
        "key": "half_century",
        "name": "Half Century",
        "emoji": "💵",
        "description": "Earned 50 lifetime points.",
    },
    {
        "key": "century_club",
        "name": "Century Club",
        "emoji": "💯",
        "description": "Earned 100 lifetime points.",
    },
    {
        "key": "superstar",
        "name": "Superstar",
        "emoji": "🌟",
        "description": "Earned 500 lifetime points.",
    },
    {
        "key": "week_warrior",
        "name": "Week Warrior",
        "emoji": "🔥",
        "description": "Hit a 7-day completion streak.",
    },
    {
        "key": "chore_champion",
        "name": "Chore Champion",
        "emoji": "🏆",
        "description": "Completed 10 chores in a single day.",
    },
    {
        "key": "big_spender",
        "name": "Big Spender",
        "emoji": "🎁",
        "description": "Redeemed your first reward.",
    },
]

_POINT_THRESHOLDS = {"half_century": 50, "century_club": 100, "superstar": 500}


def compute_badges(
    completions: Iterable[models.ChoreCompletion],
    redemptions: Iterable[models.RewardRedemption],
) -> list[Badge]:
    """Return the full badge list with earned / earned_at populated.

    Badges stay earned once earned. `earned_at` is the moment the badge
    was actually reached: the completion that crossed a point threshold,
    the chore that finished the 7th day in a row, the 10th chore of a day.
    """
    approved = sorted(_approved_only(completions), key=lambda c: c.completed_at)
    done = [c for c in approved if (c.points_earned or 0) > 0]

    # When each point threshold was crossed (running total of approved points)
    crossed: dict[str, datetime] = {}
    running = 0
    for c in approved:
        running += c.points_earned or 0
        for key, need in _POINT_THRESHOLDS.items():
            if key not in crossed and running >= need:
                crossed[key] = c.completed_at

    # Week Warrior: the first chore on the day a 7-day run was completed
    week_warrior_at = None
    run_day = longest_streak_reached({to_local_date(c.completed_at) for c in done}, 7)
    if run_day is not None:
        week_warrior_at = next(c.completed_at for c in done if to_local_date(c.completed_at) == run_day)

    # Chore Champion: the 10th chore on the first day with 10
    champion_at = None
    per_day: Counter[date] = Counter()
    for c in done:
        d = to_local_date(c.completed_at)
        per_day[d] += 1
        if per_day[d] == 10:
            champion_at = c.completed_at
            break

    first_redemption_at = min(
        (r.redeemed_at for r in redemptions if r.status == models.STATUS_APPROVED),
        default=None,
    )

    earned_at: dict[str, datetime | None] = {
        "first_steps": done[0].completed_at if done else None,
        "half_century": crossed.get("half_century"),
        "century_club": crossed.get("century_club"),
        "superstar": crossed.get("superstar"),
        "week_warrior": week_warrior_at,
        "chore_champion": champion_at,
        "big_spender": first_redemption_at,
    }
    return [
        Badge(
            key=spec["key"],
            name=spec["name"],
            emoji=spec["emoji"],
            description=spec["description"],
            earned=earned_at[spec["key"]] is not None,
            earned_at=earned_at[spec["key"]],
        )
        for spec in BADGES
    ]


def start_of_week(d: date | None = None) -> date:
    """Return Monday of the week containing d, in the local timezone."""
    if d is None:
        d = local_today()
    return d - timedelta(days=d.weekday())


def day_bounds(d: date | None = None) -> tuple[datetime, datetime]:
    """Return (local midnight, next local midnight) for day d, as UTC."""
    if d is None:
        d = local_today()
    start_local = datetime.combine(d, datetime.min.time(), tzinfo=_local_tz())
    end_local = datetime.combine(d + timedelta(days=1), datetime.min.time(), tzinfo=_local_tz())
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)


def week_bounds(d: date | None = None) -> tuple[datetime, datetime]:
    """Return (start_of_week_midnight, end_of_week_midnight) as UTC datetimes."""
    if d is None:
        d = local_today()
    start_local = datetime.combine(
        start_of_week(d), datetime.min.time(), tzinfo=_local_tz()
    )
    end_local = start_local + timedelta(days=7)
    return start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)
