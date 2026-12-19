"""Unit tests for the pure badge / streak / balance logic (app/achievements.py)."""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app import achievements as a
from app import models

APPROVED, PENDING, DENIED = models.STATUS_APPROVED, models.STATUS_PENDING, models.STATUS_DENIED


@pytest.fixture(autouse=True)
def _utc(monkeypatch):
    monkeypatch.setenv("TZ", "UTC")


def at(day: int, hour: int = 12) -> datetime:
    """A UTC datetime on 2026-06-<day>."""
    return datetime(2026, 6, day, hour, tzinfo=timezone.utc)


def chore(day: int, points: int = 10, status: str = APPROVED, hour: int = 12):
    return SimpleNamespace(completed_at=at(day, hour), points_earned=points, status=status)


def reward(day: int, cost: int = 20, status: str = APPROVED):
    return SimpleNamespace(redeemed_at=at(day), points_spent=cost, status=status)


def deduction(points: int):
    return SimpleNamespace(points=points)


# --- balance ----------------------------------------------------------------


def test_balance_counts_only_approved_rows():
    completions = [chore(1, 30), chore(2, 99, PENDING), chore(3, 50, DENIED)]
    # A pending/denied redemption with a stale non-zero value must not count
    redemptions = [reward(4, 10), reward(5, 40, PENDING), reward(6, 40, DENIED)]
    assert a.compute_balance(completions, redemptions, [deduction(-5)]) == 30 - 10 - 5


def test_balance_without_deductions():
    assert a.compute_balance([chore(1, 12)], []) == 12


# --- streaks ----------------------------------------------------------------


def test_streak_alive_from_today_or_yesterday():
    days = {date(2026, 6, d) for d in (3, 4, 5)}
    assert a.streak_from_days(days, today=date(2026, 6, 5)) == 3
    assert a.streak_from_days(days, today=date(2026, 6, 6)) == 3
    assert a.streak_from_days(days, today=date(2026, 6, 7)) == 0


def test_zero_point_completion_does_not_keep_streak():
    completions = [chore(4), chore(5, points=0)]  # day 5 adjusted down to 0
    assert a.compute_streak(completions, today=date(2026, 6, 5)) == 1


def test_longest_streak_reached_returns_day_run_completed():
    days = {date(2026, 6, d) for d in (1, 2, 4, 5, 6, 7, 8, 9, 10, 11)}
    assert a.longest_streak_reached(days, 7) == date(2026, 6, 10)
    assert a.longest_streak_reached(days, 9) is None


# --- badges -----------------------------------------------------------------


def badges(completions, redemptions=()):
    return {b.key: b for b in a.compute_badges(completions, list(redemptions))}


def test_big_spender_needs_an_approved_redemption():
    assert not badges([chore(1)], [reward(2, status=PENDING), reward(3, status=DENIED)])["big_spender"].earned
    b = badges([chore(1)], [reward(5, status=DENIED), reward(4)])["big_spender"]
    assert b.earned and b.earned_at == at(4)


def test_week_warrior_stays_earned_after_streak_breaks():
    completions = [chore(d) for d in range(1, 8)]  # June 1-7, nothing since
    b = badges(completions)["week_warrior"]
    assert b.earned
    assert b.earned_at == at(7)


def test_threshold_badges_use_the_crossing_completion():
    completions = [chore(1, 30), chore(2, 30), chore(3, 50)]  # 30, 60, 110
    b = badges(completions)
    assert b["first_steps"].earned_at == at(1)
    assert b["half_century"].earned_at == at(2)
    assert b["century_club"].earned_at == at(3)
    assert not b["superstar"].earned


def test_unapproved_and_zero_point_rows_never_earn_badges():
    b = badges([chore(1, 500, PENDING), chore(2, 0)])
    assert not b["first_steps"].earned
    assert not b["half_century"].earned


def test_chore_champion_is_the_tenth_chore_of_a_day():
    completions = [chore(2, hour=h) for h in range(8, 18)]  # 10 chores on June 2
    b = badges(completions)["chore_champion"]
    assert b.earned and b.earned_at == at(2, 17)
    assert not badges([chore(2, hour=h) for h in range(8, 17)])["chore_champion"].earned


# --- time helpers -----------------------------------------------------------


def test_week_and_day_bounds_follow_tz(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    start, end = a.week_bounds(date(2026, 6, 10))  # a Wednesday
    assert start == datetime(2026, 6, 8, 7, tzinfo=timezone.utc)  # Monday 00:00 PDT
    assert end - start == timedelta(days=7)
    d_start, d_end = a.day_bounds(date(2026, 6, 10))
    assert d_start == datetime(2026, 6, 10, 7, tzinfo=timezone.utc)
    assert d_end - d_start == timedelta(days=1)
