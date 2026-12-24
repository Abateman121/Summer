"""Pure functions for streaks, balances, and achievement badges.

Kept free of database and FastAPI imports so they're easy to unit-test.
"""
from __future__ import annotations

import os
from collections import Counter, defaultdict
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


def counted_points(c: models.ChoreCompletion) -> int:
    """The points that count toward badges, streaks and weekly totals: up to
    what the chore is worth. Points above that are bonus, only for spending."""
    points = c.points_earned or 0
    base = getattr(c, "base_points", None)
    return points if base is None else min(points, base)


def bonus_points(c: models.ChoreCompletion) -> int:
    return (c.points_earned or 0) - counted_points(c)


def _is_parent_points(c) -> bool:
    chore = getattr(c, "chore", None)
    return bool(getattr(chore, "is_system", False)) and chore.name == PARENT_POINTS_CHORE


def _done(
    completions: Iterable[models.ChoreCompletion],
) -> list[models.ChoreCompletion]:
    """Approved completions that actually earned points (bonus points alone don't count).

    A completion a parent adjusted down to 0 (or below) is not "a chore
    done": it must not keep a streak alive or count toward badges. Neither
    are points a parent added.
    """
    return [c for c in _approved_only(completions) if counted_points(c) > 0 and not _is_parent_points(c)]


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


# ---------------------------------------------------------------------------
# Badges (v0.11.0)
# ---------------------------------------------------------------------------
# Every badge pays a small reward when earned (harder = more). One-time
# badges are earned once; weekly ones (Champion / Reader of the Week) can be
# earned again every week, at the reset. Earned badges are stored by
# app/badges.py; this module only works out *when* each one was reached.
# Bonus points (badge rewards, riddles, extra from a parent) never count
# toward any badge, and only activity since the
# "badges since" date counts (a fresh start when this version went live).

BADGE_REWARD_CHORE = "Badge reward"  # hidden system chore the rewards are logged against

PARENT_POINTS_CHORE = "Points from a parent"  # same, for "Add points" on the parent page
OLD_PARENT_CHORE = "Parent Bonus Points"  # the ordinary chore used for that before v0.23.0
RIDDLE_BONUS_CHORE = "Riddle bonus"  # same, for the extra points of a solved riddle (app/riddles.py)

BADGES: list[dict] = [
    # Lifetime points (chores + reading quizzes)
    {"key": "half_century", "name": "Half Century", "emoji": "💵", "points": 2, "description": "Earn 50 points."},
    {"key": "century_club", "name": "Century Club", "emoji": "💯", "points": 3, "description": "Earn 100 points."},
    {"key": "rocket", "name": "Rocket", "emoji": "🚀", "points": 5, "description": "Earn 250 points."},
    {"key": "superstar", "name": "Superstar", "emoji": "🌟", "points": 8, "description": "Earn 500 points."},
    {"key": "diamond", "name": "Diamond", "emoji": "💎", "points": 12, "description": "Earn 1,000 points."},
    {"key": "royalty", "name": "Royalty", "emoji": "👑", "points": 20, "description": "Earn 2,500 points."},
    {"key": "legend", "name": "Legend", "emoji": "🏰", "points": 30, "description": "Earn 5,000 points."},
    # Chores done
    {"key": "first_steps", "name": "First Steps", "emoji": "🎉", "points": 1, "description": "Finish your first chore."},
    {"key": "helper", "name": "Helper", "emoji": "🧹", "points": 2, "description": "Finish 10 chores."},
    {"key": "hard_worker", "name": "Hard Worker", "emoji": "🛠️", "points": 3, "description": "Finish 25 chores."},
    {"key": "workhorse", "name": "Workhorse", "emoji": "💪", "points": 5, "description": "Finish 50 chores."},
    {"key": "machine", "name": "Machine", "emoji": "🦾", "points": 10, "description": "Finish 100 chores."},
    {"key": "hall_of_fame", "name": "Hall of Fame", "emoji": "🏅", "points": 20, "description": "Finish 250 chores."},
    # Streaks (days in a row with a chore)
    {"key": "warming_up", "name": "Warming Up", "emoji": "🔥", "points": 3, "description": "Do chores 3 days in a row."},
    {"key": "week_warrior", "name": "Week Warrior", "emoji": "🔥", "points": 8, "description": "Do chores 7 days in a row."},
    {"key": "unstoppable", "name": "Unstoppable", "emoji": "☄️", "points": 15, "description": "Do chores 14 days in a row."},
    {"key": "iron_will", "name": "Iron Will", "emoji": "🌋", "points": 30, "description": "Do chores 30 days in a row."},
    # Big days and weeks
    {"key": "busy_bee", "name": "Busy Bee", "emoji": "⚡", "points": 3, "description": "Finish 5 chores in one day."},
    {"key": "chore_champion", "name": "Chore Champion", "emoji": "🏆", "points": 10, "description": "Finish 10 chores in one day."},
    {"key": "hot_week", "name": "Hot Week", "emoji": "📈", "points": 5, "description": "Earn 100 points in one week (bonus points don't count)."},
    {"key": "whirlwind", "name": "Whirlwind", "emoji": "🌪️", "points": 12, "description": "Earn 200 points in one week (bonus points don't count)."},
    # Reading quizzes
    {"key": "bookworm", "name": "Bookworm", "emoji": "📖", "points": 2, "description": "Pass your first reading quiz."},
    {"key": "perfect_score", "name": "Perfect Score", "emoji": "🎯", "points": 3, "description": "Get 100% on a reading quiz."},
    {"key": "book_stack", "name": "Book Stack", "emoji": "📚", "points": 5, "description": "Pass quizzes on 5 books."},
    {"key": "brainiac", "name": "Brainiac", "emoji": "🧠", "points": 10, "description": "Pass quizzes on 10 books."},
    {"key": "wise_owl", "name": "Wise Owl", "emoji": "🦉", "points": 20, "description": "Pass quizzes on 25 books."},
    {"key": "library_legend", "name": "Library Legend", "emoji": "🏛️", "points": 30, "description": "Pass quizzes on 50 books."},
    {"key": "bookasaurus", "name": "Bookasaurus", "emoji": "🦕", "points": 50, "description": "Pass quizzes on 100 books."},
    {"key": "double_feature", "name": "Double Feature", "emoji": "🍿", "points": 3, "description": "Pass quizzes on 2 books in one day."},
    {"key": "page_turner", "name": "Page Turner", "emoji": "📑", "points": 5, "description": "Pass quizzes on 3 books in one week."},
    {"key": "series_star", "name": "Series Star", "emoji": "🧩", "points": 8, "description": "Pass quizzes on 3 books from the same series."},
    {"key": "big_book_boss", "name": "Big Book Boss", "emoji": "🐘", "points": 10,
     "description": "Pass the quiz on a really long book (15 AR points or more)."},
    # First tries only: a retake of the same book doesn't count
    {"key": "bullseye", "name": "Bullseye", "emoji": "🏹", "points": 5, "description": "Get 100% on your first try at a quiz."},
    {"key": "hat_trick", "name": "Hat Trick", "emoji": "🎩", "points": 10, "description": "Get 100% on the first try on 3 books."},
    {"key": "mastermind", "name": "Mastermind", "emoji": "🐲", "points": 25, "description": "Get 100% on the first try on 10 books."},
    {"key": "on_a_roll", "name": "On a Roll", "emoji": "🎳", "points": 10, "description": "Pass 5 books in a row on the first try."},
    {"key": "eagle_eye", "name": "Eagle Eye", "emoji": "🔎", "points": 5,
     "description": "Find a real mistake in a reading quiz: flag a question and a parent fixes it."},
    # Other
    {"key": "big_spender", "name": "Big Spender", "emoji": "🎁", "points": 2, "description": "Redeem your first reward."},
    # Earned again for every riddle; the reward is the multiplied chore (app/riddles.py)
    {"key": "riddle_breaker", "name": "Riddle Breaker", "emoji": "🗝️", "points": 0, "repeat": True,
     "description": "Be the first to solve a riddle and do its secret chore."},
    # Weekly: earned again every week, when the week resets
    {"key": "champion_of_week", "name": "Champion of the Week", "emoji": "🥇", "points": 10, "weekly": True,
     "description": "First on the weekly leaderboard, after deductions (ties all win)."},
    {"key": "reader_of_week", "name": "Reader of the Week", "emoji": "📘", "points": 5, "weekly": True,
     "description": "Most reading quiz points in a week (ties all win)."},
]
BADGES_BY_KEY = {b["key"]: b for b in BADGES}

_POINT_BADGES = [("half_century", 50), ("century_club", 100), ("rocket", 250), ("superstar", 500),
                 ("diamond", 1000), ("royalty", 2500), ("legend", 5000)]
_CHORE_BADGES = [("first_steps", 1), ("helper", 10), ("hard_worker", 25), ("workhorse", 50),
                 ("machine", 100), ("hall_of_fame", 250)]
_STREAK_BADGES = [("warming_up", 3), ("week_warrior", 7), ("unstoppable", 14), ("iron_will", 30)]
_DAY_BADGES = [("busy_bee", 5), ("chore_champion", 10)]
_WEEK_BADGES = [("hot_week", 100), ("whirlwind", 200)]
_BOOK_BADGES = [("book_stack", 5), ("brainiac", 10), ("wise_owl", 25), ("library_legend", 50), ("bookasaurus", 100)]
_FIRST_TRY_BADGES = [("bullseye", 1), ("hat_trick", 3), ("mastermind", 10)]
_BIG_BOOK = 15  # AR points


@dataclass(frozen=True)
class QuizPass:
    """A finished reading quiz, as badges see it."""

    finished_at: datetime
    book_id: int
    percent: int
    passed: bool
    series: str = ""
    ar_points: float = 0.0


def _utc(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _kind(c) -> str:
    """'chore' (a real chore), 'quiz' (reading quiz points), 'riddle' (riddle
    bonus), 'parent' (points a parent added) or 'reward' (badge reward)."""
    chore = getattr(c, "chore", None)
    if chore is None or not getattr(chore, "is_system", False):
        return "chore"
    return {
        BADGE_REWARD_CHORE: "reward", RIDDLE_BONUS_CHORE: "riddle", PARENT_POINTS_CHORE: "parent",
        OLD_PARENT_CHORE: "chore",  # those entries counted as chores, and keep doing so
    }.get(chore.name, "quiz")


def badge_earn_times(
    completions: Iterable,
    redemptions: Iterable,
    quizzes: Iterable[QuizPass],
    since: datetime,
    progress: dict[str, tuple[int, int]] | None = None,
    deductions: Iterable[models.Deduction] = (),
    catches: Iterable[datetime] = (),
) -> dict[str, datetime]:
    """When each one-time badge was first reached: {key: datetime}.

    Counts only approved rows at or after `since`. Points come from chores
    and reading quizzes; chores done, streaks and busy days only from real
    chores (approved, more than 0 points); bonus points count for nothing.
    `deductions` lower the running and weekly points (a badge already reached
    stays earned).
    `catches` are the times a parent corrected a quiz question the kid flagged.

    `progress`, when given, is filled with {key: (have, need)} as of now for
    the badges that take more than one step.
    """
    since = _utc(since)
    rows = sorted(
        (c for c in _approved_only(completions) if _utc(c.completed_at) >= since and _kind(c) != "reward"),
        key=lambda c: _utc(c.completed_at),
    )
    earned: dict[str, datetime] = {}

    def hit(key: str, when: datetime) -> None:
        earned.setdefault(key, _utc(when))

    running = 0
    done = 0
    per_day: Counter[date] = Counter()
    per_week: Counter[date] = Counter()
    minus = sorted(((_utc(d.created_at), d.points) for d in deductions), reverse=True)

    def deduct(until: datetime | None = None) -> None:
        nonlocal running
        while minus and (until is None or minus[-1][0] <= until):
            when, points = minus.pop()
            running += points
            per_week[start_of_week(to_local_date(when))] += points

    for c in rows:
        when = _utc(c.completed_at)
        deduct(until=when)
        pts = counted_points(c)
        running += pts
        for key, need in _POINT_BADGES:
            if running >= need:
                hit(key, when)
        week = start_of_week(to_local_date(when))
        per_week[week] += pts
        for key, need in _WEEK_BADGES:
            if per_week[week] >= need:
                hit(key, when)
        if _kind(c) == "chore" and pts > 0:
            done += 1
            for key, need in _CHORE_BADGES:
                if done >= need:
                    hit(key, when)
            day = to_local_date(when)
            per_day[day] += 1
            for key, need in _DAY_BADGES:
                if per_day[day] >= need:
                    hit(key, when)

    deduct()

    real = [c for c in rows if _kind(c) == "chore" and counted_points(c) > 0]
    days = {to_local_date(_utc(c.completed_at)) for c in real}
    for key, length in _STREAK_BADGES:
        day = longest_streak_reached(days, length)
        if day is not None:
            hit(key, next(_utc(c.completed_at) for c in real if to_local_date(_utc(c.completed_at)) == day))

    books: set[int] = set()
    tried: set[int] = set()  # including tries from before `since`
    perfect = in_a_row = 0
    books_on: dict[tuple, set[int]] = defaultdict(set)  # by day, week and series
    for q in sorted(quizzes, key=lambda q: _utc(q.finished_at)):
        first_try = q.book_id not in tried
        tried.add(q.book_id)
        if _utc(q.finished_at) < since:
            continue
        if first_try:
            in_a_row = in_a_row + 1 if q.passed else 0
            if in_a_row >= 5:
                hit("on_a_roll", q.finished_at)
        if not q.passed:
            continue
        hit("bookworm", q.finished_at)
        if first_try and q.percent >= 100:
            perfect += 1
            for key, need in _FIRST_TRY_BADGES:
                if perfect >= need:
                    hit(key, q.finished_at)
        if q.ar_points >= _BIG_BOOK:
            hit("big_book_boss", q.finished_at)
        day = to_local_date(_utc(q.finished_at))
        for key, group, need in (("double_feature", ("day", day), 2), ("page_turner", ("week", start_of_week(day)), 3),
                                 ("series_star", ("series", q.series), 3)):
            if group == ("series", ""):
                continue
            books_on[group].add(q.book_id)
            if len(books_on[group]) >= need:
                hit(key, q.finished_at)
        if q.percent >= 100:
            hit("perfect_score", q.finished_at)
        books.add(q.book_id)
        for key, need in _BOOK_BADGES:
            if len(books) >= need:
                hit(key, q.finished_at)

    first_reward = min(
        (_utc(r.redeemed_at) for r in redemptions if r.status == models.STATUS_APPROVED and _utc(r.redeemed_at) >= since),
        default=None,
    )
    if first_reward is not None:
        hit("big_spender", first_reward)

    first_catch = min((_utc(t) for t in catches if _utc(t) >= since), default=None)
    if first_catch is not None:
        hit("eagle_eye", first_catch)

    if progress is not None:
        today = local_today()
        week = start_of_week(today)
        for steps, have in (
            (_POINT_BADGES, running), (_CHORE_BADGES, done), (_STREAK_BADGES, streak_from_days(days, today)),
            (_DAY_BADGES, per_day[today]), (_WEEK_BADGES, per_week[week]), (_BOOK_BADGES, len(books)),
            (_FIRST_TRY_BADGES, perfect), ([("on_a_roll", 5)], in_a_row),
            ([("double_feature", 2)], len(books_on[("day", today)])),
            ([("page_turner", 3)], len(books_on[("week", week)])),
            ([("series_star", 3)], max((len(b) for g, b in books_on.items() if g[0] == "series"), default=0)),
        ):
            for key, need in steps:
                if need > 1:
                    progress[key] = (min(max(have, 0), need), need)
    return earned


def week_points(completions: Iterable, week_start: datetime, week_end: datetime, since: datetime,
                quiz_only: bool = False) -> int:
    """A kid's points in [week_start, week_end) for the weekly badges (no badge rewards)."""
    lo = max(_utc(week_start), _utc(since))
    return sum(
        counted_points(c)
        for c in _approved_only(completions)
        if lo <= _utc(c.completed_at) < _utc(week_end)
        and _kind(c) != "reward" and (not quiz_only or _kind(c) == "quiz")
    )


def week_score(completions: Iterable, deductions: Iterable[models.Deduction],
               week_start: datetime, week_end: datetime) -> int:
    """The weekly leaderboard's score: points that count plus deductions (negative)."""
    lo, hi = _utc(week_start), _utc(week_end)
    return sum(counted_points(c) for c in _approved_only(completions) if lo <= _utc(c.completed_at) < hi) + sum(
        d.points for d in deductions if lo <= _utc(d.created_at) < hi)


def weekly_winners(totals: dict[int, int]) -> list[int]:
    """Kids with the most points (ties all win); nobody when the best is 0."""
    best = max(totals.values(), default=0)
    return sorted(k for k, v in totals.items() if v == best) if best > 0 else []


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
