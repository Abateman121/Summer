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

SINCE = at(1, 0)


def system(name: str):
    return SimpleNamespace(is_system=True, name=name)


def quiz_pts(day: int, points: int, hour: int = 12):
    return SimpleNamespace(completed_at=at(day, hour), points_earned=points, status=APPROVED, chore=system("Reading quiz"))


def badge_reward(day: int, points: int):
    return SimpleNamespace(completed_at=at(day), points_earned=points, status=APPROVED, chore=system(a.BADGE_REWARD_CHORE))


def earned(completions, redemptions=(), quizzes=(), since=SINCE):
    return a.badge_earn_times(completions, list(redemptions), list(quizzes), since)


def test_every_badge_has_a_reward_and_harder_pays_more():
    assert len(a.BADGES) == 41 and all(b["points"] > 0 for b in a.BADGES if not b.get("repeat"))
    for group in (a._POINT_BADGES, a._CHORE_BADGES, a._STREAK_BADGES, a._BOOK_BADGES):
        pts = [a.BADGES_BY_KEY[k]["points"] for k, _ in group]
        assert pts == sorted(pts) and len(set(pts)) == len(pts)


def test_eagle_eye_needs_a_flag_that_led_to_a_fix():
    assert "eagle_eye" not in earned([chore(1)])
    times = a.badge_earn_times([], [], [], at(3), catches=[at(1), at(6), at(5)])
    assert times["eagle_eye"] == at(5)  # the first one since badges started


def test_big_spender_needs_an_approved_redemption():
    assert "big_spender" not in earned([chore(1)], [reward(2, status=PENDING), reward(3, status=DENIED)])
    assert earned([chore(1)], [reward(5, status=DENIED), reward(4)])["big_spender"] == at(4)


def test_streak_badges_stay_earned_after_streak_breaks():
    e = earned([chore(d) for d in range(1, 8)])  # June 1-7, nothing since
    assert e["warming_up"] == at(3) and e["week_warrior"] == at(7) and "unstoppable" not in e


def test_point_thresholds_use_the_crossing_completion():
    e = earned([chore(1, 30), chore(2, 30), chore(3, 50)])  # 30, 60, 110
    assert e["first_steps"] == at(1) and e["half_century"] == at(2) and e["century_club"] == at(3)
    assert "rocket" not in e and "hot_week" in e  # 110 points in one week


def test_unapproved_and_zero_point_rows_never_earn_badges():
    e = earned([chore(1, 500, PENDING), chore(2, 0)])
    assert "first_steps" not in e and "half_century" not in e


def test_busy_day_badges():
    e = earned([chore(2, hour=h) for h in range(8, 18)])  # 10 chores on June 2
    assert e["busy_bee"] == at(2, 12) and e["chore_champion"] == at(2, 17)
    assert "chore_champion" not in earned([chore(2, hour=h) for h in range(8, 17)])


def test_fresh_start_ignores_activity_before_since():
    old = [chore(1, 100), chore(2, 100)]
    assert earned(old, since=at(3)) == {}
    assert earned(old + [chore(4, 60)], since=at(3))["half_century"] == at(4)


def test_quiz_points_count_as_points_not_chores_and_rewards_count_for_nothing():
    e = earned([quiz_pts(1, 60), badge_reward(2, 500)])
    assert e["half_century"] == at(1)
    assert "first_steps" not in e and "superstar" not in e  # no real chore; reward points ignored


def test_reading_badges():
    q = [a.QuizPass(at(1), 1, 80, True), a.QuizPass(at(2), 1, 100, True), a.QuizPass(at(3), 2, 40, False)]
    q += [a.QuizPass(at(4 + i), 10 + i, 70, True) for i in range(4)]  # books 1, 10-13 = 5 books
    e = earned([], quizzes=q)
    assert e["bookworm"] == at(1) and e["perfect_score"] == at(2) and e["book_stack"] == at(7)
    assert "brainiac" not in e


def test_weekly_points_and_winners():
    rows = [chore(1, 30), quiz_pts(2, 8), badge_reward(3, 10), chore(9, 50)]  # June 1-7 is Mon-Sun 2026
    start, end = a.week_bounds(date(2026, 6, 1))
    assert a.week_points(rows, start, end, SINCE) == 38
    assert a.week_points(rows, start, end, SINCE, quiz_only=True) == 8
    assert a.weekly_winners({1: 38, 2: 38, 3: 5}) == [1, 2]
    assert a.weekly_winners({1: 0, 2: 0}) == []


# --- time helpers -----------------------------------------------------------


def test_week_and_day_bounds_follow_tz(monkeypatch):
    monkeypatch.setenv("TZ", "America/Los_Angeles")
    start, end = a.week_bounds(date(2026, 6, 10))  # a Wednesday
    assert start == datetime(2026, 6, 8, 7, tzinfo=timezone.utc)  # Monday 00:00 PDT
    assert end - start == timedelta(days=7)
    d_start, d_end = a.day_bounds(date(2026, 6, 10))
    assert d_start == datetime(2026, 6, 10, 7, tzinfo=timezone.utc)
    assert d_end - d_start == timedelta(days=1)


def test_reading_badges_first_tries_series_and_busy_days():
    from datetime import datetime, timezone

    from app.achievements import QuizPass, badge_earn_times

    def quiz(day, book, percent=100, series="", points=1.0, hour=20):
        return QuizPass(datetime(2026, 11, day, hour, tzinfo=timezone.utc), book, percent, percent >= 60, series, points)

    def keys(*quizzes, since=datetime(2026, 11, 1, tzinfo=timezone.utc)):
        return set(badge_earn_times([], [], quizzes, since))

    # 100% on a retake is Perfect Score but not Bullseye, also when the first try is older than the start date.
    assert keys(quiz(3, 1, 90), quiz(4, 1)) == {"bookworm", "perfect_score"}
    assert "bullseye" not in keys(quiz(3, 1, 90), quiz(4, 1), since=datetime(2026, 11, 4, tzinfo=timezone.utc))
    assert "bullseye" in keys(quiz(3, 1))
    # Nov 2-8 2026 is one week (Monday to Sunday).
    three = [quiz(2, 1), quiz(4, 2), quiz(8, 3)]
    assert {"hat_trick", "page_turner"} <= keys(*three) and "double_feature" not in keys(*three)
    assert "page_turner" not in keys(quiz(2, 1), quiz(4, 2), quiz(9, 3))
    assert "double_feature" in keys(quiz(2, 1, 70), quiz(2, 2, 70, hour=21))
    assert "double_feature" not in keys(quiz(2, 1, 70), quiz(2, 1, 80, hour=21))  # same book twice
    assert "series_star" in keys(*[quiz(d, d, 70, "Wings of Fire") for d in (2, 12, 22)])
    assert "series_star" not in keys(*[quiz(d, d, 70) for d in (2, 12, 22)])
    assert "big_book_boss" in keys(quiz(2, 1, 60, points=15)) and "big_book_boss" not in keys(quiz(2, 1, 50, points=20))
    five = [quiz(d, d, 70) for d in range(1, 6)]
    assert "on_a_roll" in keys(*five)
    assert "on_a_roll" not in keys(*five[:3], quiz(4, 9, 20, hour=1), *five[3:])
    assert "mastermind" in keys(*[quiz(d, d) for d in range(1, 11)])


def test_badge_progress_shows_steps_so_far():
    from datetime import datetime, timedelta, timezone

    from app.achievements import QuizPass, badge_earn_times

    now = datetime.now(timezone.utc)
    quizzes = [QuizPass(now - timedelta(days=30 * i), i, 100, True, "Hatchet" if i < 2 else "", 1.0) for i in range(4)]
    progress = {}
    badge_earn_times([], [], quizzes, now - timedelta(days=200), progress)
    assert progress["book_stack"] == (4, 5) and progress["brainiac"] == (4, 10)
    assert progress["hat_trick"] == (3, 3) and progress["on_a_roll"] == (4, 5) and progress["series_star"] == (2, 3)
    assert progress["double_feature"] == (1, 2) and progress["page_turner"] == (1, 3)
    assert progress["whirlwind"] == (0, 200) and progress["week_warrior"] == (0, 7)
    assert not {"bookworm", "bullseye", "big_book_boss", "champion_of_week", "riddle_breaker"} & set(progress)


def test_deductions_lower_points_badges():
    from datetime import datetime, timedelta, timezone

    from app.achievements import badge_earn_times

    now = datetime.now(timezone.utc)
    rows = [models.ChoreCompletion(points_earned=60, status="approved", completed_at=now - timedelta(seconds=s)) for s in (3, 1)]
    minus = [models.Deduction(points=-30, created_at=now - timedelta(seconds=2))]
    progress = {}
    earned = badge_earn_times(rows, [], [], now - timedelta(days=30), progress, minus)
    assert "half_century" in earned and "hot_week" not in earned
    assert progress["hot_week"] == (90, 100)
    assert "hot_week" in badge_earn_times(rows, [], [], now - timedelta(days=30))
