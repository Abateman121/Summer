"""SQLAlchemy models for the Choremeleon chore tracker.

Design note: `chore_completions.points_earned` and
`reward_redemptions.points_spent` are denormalized on purpose. They capture
the point value at the time of the event, so editing a chore's current point
value does not retroactively change history.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

from sqlalchemy import Boolean, Date, DateTime, Float, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Kid(Base):
    __tablename__ = "kids"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    color: Mapped[str] = mapped_column(String(7), default="#3b82f6")  # hex
    avatar_emoji: Mapped[str] = mapped_column(String(8), default="🙂")
    # Salted PBKDF2 hash (see auth.hash_secret), never the plain PIN.
    pin: Mapped[str | None] = mapped_column(String(128), nullable=True, default=None)
    # Savings goal: the reward this kid is saving up for (optional).
    goal_reward_id: Mapped[int | None] = mapped_column(
        ForeignKey("rewards.id", ondelete="SET NULL"), nullable=True, default=None
    )
    # Reading quizzes only pay points for books at this AR level or higher
    # (None = any level), e.g. 5.0 for a kid who reads at a 5th-8th grade level.
    quiz_min_level: Mapped[float | None] = mapped_column(Float, nullable=True, default=None)
    # Quiz points are multiplied by this (1 = full, 0.5 = half).
    quiz_multiplier: Mapped[float] = mapped_column(Float, default=1.0, nullable=False)
    # At most this many new quizzes per day or week ("day" / "week"); None = no limit.
    quiz_limit: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    quiz_limit_period: Mapped[str] = mapped_column(String(8), default="day", nullable=False)
    # At most this many quiz points a week count toward badges and the weekly
    # total; the rest is bonus, only for spending. None = all of them count.
    quiz_week_cap: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    # Payday (v0.13.0): what the parent pays for a week of must-dos (e.g. "$5"); blank = no Payday.
    payday_amount: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # E-reader (v0.15.0): whose Calibre tag lists this kid's books (blank = their own name),
    # and whether they may look in the book while taking its quiz.
    book_tag: Mapped[str | None] = mapped_column(String(64), nullable=True)
    quiz_open_book: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    goal_reward: Mapped["Reward | None"] = relationship(foreign_keys=[goal_reward_id])
    completions: Mapped[list["ChoreCompletion"]] = relationship(
        back_populates="kid", cascade="all, delete-orphan"
    )
    redemptions: Mapped[list["RewardRedemption"]] = relationship(
        back_populates="kid", cascade="all, delete-orphan"
    )
    deductions: Mapped[list["Deduction"]] = relationship(
        back_populates="kid", cascade="all, delete-orphan"
    )


class Category(Base):
    __tablename__ = "categories"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    emoji: Mapped[str] = mapped_column(String(8), default="⭐")

    chores: Mapped[list["Chore"]] = relationship(back_populates="category")


class Chore(Base):
    __tablename__ = "chores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    points: Mapped[int] = mapped_column(Integer, nullable=False, default=5)
    category_id: Mapped[int | None] = mapped_column(
        ForeignKey("categories.id", ondelete="SET NULL"), nullable=True
    )
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    # Daily chores can be logged once per kid per local day.
    is_daily: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Timed chores: the kid enters a start and end time at least this far apart
    # (see app/timed.py). None = no times needed.
    min_minutes: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Internal chores the app logs itself (e.g. "Reading quiz" points); hidden
    # from the chore lists and protected from edit/delete, since deleting a
    # chore deletes its completions.
    is_system: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    category: Mapped[Category | None] = relationship(back_populates="chores")
    completions: Mapped[list["ChoreCompletion"]] = relationship(
        back_populates="chore", cascade="all, delete-orphan"
    )


class Reward(Base):
    __tablename__ = "rewards"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    cost: Mapped[int] = mapped_column(Integer, nullable=False, default=20)
    emoji: Mapped[str] = mapped_column(String(8), default="🎁")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    redemptions: Mapped[list["RewardRedemption"]] = relationship(
        back_populates="reward", cascade="all, delete-orphan"
    )


# ChoreCompletion lifecycle. A kid-driven request lands in PENDING and
# doesn't count toward balance/streak until a parent approves it. The
# default is APPROVED so legacy rows (and parent-awarded points) don't
# need a separate state.
STATUS_PENDING = "pending"
STATUS_APPROVED = "approved"
STATUS_DENIED = "denied"
# A chore sent before the kid's must-dos were done; see required.release_waiting.
STATUS_WAITING = "waiting"
COMPLETION_STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_DENIED, STATUS_WAITING)


class ChoreCompletion(Base):
    __tablename__ = "chore_completions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kid_id: Mapped[int] = mapped_column(
        ForeignKey("kids.id", ondelete="CASCADE"), nullable=False, index=True
    )
    chore_id: Mapped[int] = mapped_column(
        ForeignKey("chores.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Captured at approval time (not request time) so a chore edit between
    # request and approval doesn't shift the value the kid sees. Nullable
    # so a pending request can be stored before the value is known.
    points_earned: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # What the chore itself is worth. Anything above it is bonus: it can be
    # spent but doesn't count toward badges, streaks or weekly totals (see
    # achievements.counted_points). None = from before v0.22.0, all counts.
    base_points: Mapped[int | None] = mapped_column(Integer, nullable=True)
    completed_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False, index=True
    )
    note: Mapped[str] = mapped_column(String(256), default="")
    status: Mapped[str] = mapped_column(
        String(16), default=STATUS_APPROVED, nullable=False, index=True
    )
    denial_reason: Mapped[str] = mapped_column(String(256), default="")
    # When the kid says they did it (UTC); only for chores with min_minutes.
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    kid: Mapped[Kid] = relationship(back_populates="completions")
    chore: Mapped[Chore] = relationship(back_populates="completions")


class RewardRedemption(Base):
    __tablename__ = "reward_redemptions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kid_id: Mapped[int] = mapped_column(
        ForeignKey("kids.id", ondelete="CASCADE"), nullable=False, index=True
    )
    reward_id: Mapped[int] = mapped_column(
        ForeignKey("rewards.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Captured at approval time (not request time) so a reward edit between
    # request and approval doesn't shift the value the kid sees. Nullable
    # so a pending request can be stored before the value is known.
    points_spent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    redeemed_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False, index=True
    )
    note: Mapped[str] = mapped_column(String(256), default="")
    # Mirrors ChoreCompletion: parent-initiated redemptions stay APPROVED
    # by default; kid-initiated requests land in PENDING until a parent
    # approves (sets points_spent) or denies.
    status: Mapped[str] = mapped_column(
        String(16), default=STATUS_APPROVED, nullable=False, index=True
    )
    denial_reason: Mapped[str] = mapped_column(String(256), default="")

    kid: Mapped[Kid] = relationship(back_populates="redemptions")
    reward: Mapped[Reward] = relationship(back_populates="redemptions")


class Deduction(Base):
    """A parent-driven point deduction for a negative behavior (fighting,
    missed routine, attitude, etc.). Always carries a negative `points`
    value so the existing balance math (sum of earned - sum of spent)
    works without a separate column — we just add deductions to the
    `spent` side of the ledger.

    Unlike ChoreCompletion and RewardRedemption, deductions are never
    `pending` — they're created directly by the parent and count
    immediately. The "category" field is a free-form text with a small
    set of suggestions surfaced in the UI (see `DEDUCTION_CATEGORY_SUGGESTIONS`
    in main.py); the schema does not constrain it so the parent can tag
    new kinds of behavior without a migration.
    """

    __tablename__ = "deductions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kid_id: Mapped[int] = mapped_column(
        ForeignKey("kids.id", ondelete="CASCADE"), nullable=False, index=True
    )
    # Always negative. We store the sign so a single SUM(points) gives
    # the lifetime deduction total without needing a separate column.
    points: Mapped[int] = mapped_column(Integer, nullable=False)
    category: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    reason: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, default=_utcnow, nullable=False, index=True
    )

    kid: Mapped[Kid] = relationship(back_populates="deductions")


API_SCOPE_READ = "read"
API_SCOPE_PARENT = "parent"


class ApiKey(Base):
    """A key for API access.

    `scope` is "read" (the stats/read endpoints, e.g. a Homepage widget;
    parents create these) or "parent" (everything the parent PIN allows;
    only the platform admin can create these).

    Only a SHA-256 hash of the key is stored; the plain key is shown once,
    at creation. `prefix` (the first characters of the key) is kept in
    clear so keys can be told apart in the list.
    """

    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    prefix: Mapped[str] = mapped_column(String(16), nullable=False)
    scope: Mapped[str] = mapped_column(String(16), default=API_SCOPE_READ, nullable=False)
    created_by_admin_id: Mapped[int | None] = mapped_column(
        ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True, default=None
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)


# ---------------------------------------------------------------------------
# Platform admin (Feature E) and outbound email (Feature C)
# ---------------------------------------------------------------------------
# These tables sit above the family data. They are kept out of the parent's
# database export (see main.parent_export_db) so a family backup never
# carries admin credentials or SMTP/Pushover secrets.


class AdminUser(Base):
    __tablename__ = "admin_users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    email: Mapped[str] = mapped_column(String(255), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)


class AdminPasswordResetToken(Base):
    __tablename__ = "admin_password_reset_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    admin_user_id: Mapped[int] = mapped_column(
        ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False
    )
    # SHA-256 of the token in the emailed link; the token itself is never stored.
    token_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    admin_user: Mapped[AdminUser] = relationship()


class GlobalSetting(Base):
    """App-wide key/value settings managed on the admin page."""

    __tablename__ = "global_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    setting_key: Mapped[str] = mapped_column(String(100), nullable=False, unique=True)
    setting_value: Mapped[str | None] = mapped_column(Text, nullable=True)
    description: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, onupdate=_utcnow, nullable=False)
    updated_by_admin_id: Mapped[int | None] = mapped_column(
        ForeignKey("admin_users.id"), nullable=True, default=None
    )


class EmailLog(Base):
    """One row per outbound email attempt (sent, skipped or failed)."""

    __tablename__ = "email_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False, index=True)
    recipient: Mapped[str] = mapped_column(String(255), nullable=False)
    subject: Mapped[str] = mapped_column(String(255), nullable=False)
    category: Mapped[str] = mapped_column(String(32), default="", nullable=False, index=True)
    # "sent", "skipped" (SMTP not configured) or "failed"
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    error: Mapped[str] = mapped_column(Text, default="", nullable=False)


# ---------------------------------------------------------------------------
# Reading quizzes (v0.7.0)
# ---------------------------------------------------------------------------
# Books come from the family's Calibre library; quizzes are imported with
# `python -m app import-quizzes <folder>` (see app/reading.py). A re-import
# with changed questions adds a new Quiz version instead of editing the old
# one, so past attempts keep pointing at the questions the kid really saw.


class Book(Base):
    __tablename__ = "books"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    calibre_id: Mapped[int | None] = mapped_column(Integer, nullable=True, unique=True)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    authors: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    series: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    series_index: Mapped[float | None] = mapped_column(Float, nullable=True)
    ar_level: Mapped[float | None] = mapped_column(Float, nullable=True)
    ar_points: Mapped[float | None] = mapped_column(Float, nullable=True)
    has_cover: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    quizzes: Mapped[list["Quiz"]] = relationship(back_populates="book", cascade="all, delete-orphan")


class Quiz(Base):
    __tablename__ = "quizzes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    book_id: Mapped[int] = mapped_column(ForeignKey("books.id", ondelete="CASCADE"), nullable=False, index=True)
    version: Mapped[int] = mapped_column(Integer, default=1, nullable=False)
    passing_pct: Mapped[int] = mapped_column(Integer, default=70, nullable=False)
    # Kids only see the newest active version of a book's quiz.
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    book: Mapped[Book] = relationship(back_populates="quizzes")
    questions: Mapped[list["QuizQuestion"]] = relationship(
        back_populates="quiz", cascade="all, delete-orphan", order_by="QuizQuestion.position"
    )


class QuizQuestion(Base):
    __tablename__ = "quiz_questions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    quiz_id: Mapped[int] = mapped_column(ForeignKey("quizzes.id", ondelete="CASCADE"), nullable=False, index=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    options_json: Mapped[str] = mapped_column(Text, nullable=False)  # JSON list of strings
    answer: Mapped[str] = mapped_column(Text, nullable=False)
    # The sentence from the book that proves the answer (see app/booksearch.py).
    quote: Mapped[str] = mapped_column(Text, default="", nullable=False)

    quiz: Mapped[Quiz] = relationship(back_populates="questions")

    @property
    def options(self) -> list[str]:
        return json.loads(self.options_json)


class QuizAttempt(Base):
    """One kid taking one quiz. Unfinished attempts resume where they left off.
    `current_question_id` can be an answered question the kid went back to.

    Timing is measured on the server: `shown_at` is when the current
    question (`current_question_id`) was first shown, so reloading the page
    doesn't restart the clock. The page reports every few seconds that it is
    on screen; `clock_*` adds that up for the current question, so the clock
    stops while the screen is off (see reading._clock_tick).
    """

    __tablename__ = "quiz_attempts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kid_id: Mapped[int] = mapped_column(ForeignKey("kids.id", ondelete="CASCADE"), nullable=False, index=True)
    quiz_id: Mapped[int] = mapped_column(ForeignKey("quizzes.id", ondelete="CASCADE"), nullable=False, index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False, index=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    current_question_id: Mapped[int | None] = mapped_column(Integer, nullable=True, default=None)
    shown_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    clock_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)
    clock_seconds: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    clock_book_seconds: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    clock_reports: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    correct: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    total: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True, default=None)
    # Sum of the per-question times (time spent on questions, not breaks).
    seconds: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    # Choremeleon points paid for this attempt (only the gain over the kid's
    # earlier attempts at the same book; see reading.award_points).
    points_awarded: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    # Time on questions the kid left with "Previous question" before answering:
    # JSON {question id: [seconds, book seconds, away seconds]}.
    parked_json: Mapped[str] = mapped_column(Text, default="{}", nullable=False)
    # Points waiting for the kid's must-do chores to be finished that day (v0.12.0).
    points_held: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)

    kid: Mapped[Kid] = relationship()
    quiz: Mapped[Quiz] = relationship()
    answers: Mapped[list["QuizAnswer"]] = relationship(
        back_populates="attempt", cascade="all, delete-orphan", order_by="QuizAnswer.id"
    )

    @property
    def percent(self) -> int:
        return round(100 * self.correct / self.total) if self.total else 0

    @property
    def book_seconds(self) -> float:
        return sum(a.book_seconds for a in self.answers)

    @property
    def away_seconds(self) -> float:
        return sum(a.away_seconds for a in self.answers)


class QuizAnswer(Base):
    __tablename__ = "quiz_answers"
    __table_args__ = (UniqueConstraint("attempt_id", "question_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempt_id: Mapped[int] = mapped_column(
        ForeignKey("quiz_attempts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    question_id: Mapped[int] = mapped_column(ForeignKey("quiz_questions.id", ondelete="CASCADE"), nullable=False)
    chosen: Mapped[str] = mapped_column(Text, nullable=False)
    is_correct: Mapped[bool] = mapped_column(Boolean, nullable=False)
    seconds: Mapped[float] = mapped_column(Float, nullable=False)
    # Part of `seconds` spent looking in the book, and time the screen was off or
    # another app was open (not in `seconds`).
    book_seconds: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    away_seconds: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    answered_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    attempt: Mapped[QuizAttempt] = relationship(back_populates="answers")
    question: Mapped[QuizQuestion] = relationship()


class ReadingPlace(Base):
    """Where a kid is in a book they read in the app (one row per kid and book)."""

    __tablename__ = "reading_places"
    __table_args__ = (UniqueConstraint("kid_id", "calibre_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kid_id: Mapped[int] = mapped_column(ForeignKey("kids.id", ondelete="CASCADE"), nullable=False, index=True)
    calibre_id: Mapped[int] = mapped_column(Integer, nullable=False)
    cfi: Mapped[str] = mapped_column(Text, default="", nullable=False)  # epub.js position
    percent: Mapped[float] = mapped_column(Float, default=0.0, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    kid: Mapped[Kid] = relationship()


FLAG_OPEN = "open"
FLAG_APPROVED = "approved"  # parent checked it: the question is fine
FLAG_CORRECTED = "corrected"  # parent fixed the question
FLAG_REASONS = {
    "no_right_answer": "None of the answers is right",
    "not_in_book": "This isn't in the book",
    "other": "Something else is wrong",
}


class QuizFlag(Base):
    """A kid's report that a quiz question is wrong, for a parent to review."""

    __tablename__ = "quiz_flags"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attempt_id: Mapped[int] = mapped_column(
        ForeignKey("quiz_attempts.id", ondelete="CASCADE"), nullable=False, index=True
    )
    question_id: Mapped[int] = mapped_column(
        ForeignKey("quiz_questions.id", ondelete="CASCADE"), nullable=False, index=True
    )
    kid_id: Mapped[int] = mapped_column(ForeignKey("kids.id", ondelete="CASCADE"), nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    note: Mapped[str] = mapped_column(String(256), default="", nullable=False)
    status: Mapped[str] = mapped_column(String(16), default=FLAG_OPEN, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True, default=None)

    attempt: Mapped[QuizAttempt] = relationship()
    question: Mapped[QuizQuestion] = relationship()
    kid: Mapped[Kid] = relationship()

    @property
    def reason_label(self) -> str:
        return FLAG_REASONS.get(self.reason, self.reason)


class KidBadge(Base):
    """A badge a kid has earned (v0.11.0). One-time badges have period "";
    weekly badges have the week's Monday ("2026-12-14") so they can be earned
    again each week; Riddle Breaker has "r<riddle id>". `points` is the reward paid (see app/badges.py)."""

    __tablename__ = "kid_badges"
    __table_args__ = (UniqueConstraint("kid_id", "badge_key", "period"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kid_id: Mapped[int] = mapped_column(ForeignKey("kids.id", ondelete="CASCADE"), nullable=False, index=True)
    badge_key: Mapped[str] = mapped_column(String(32), nullable=False)
    period: Mapped[str] = mapped_column(String(10), default="", nullable=False)
    earned_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    points: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    kid: Mapped[Kid] = relationship()


class Riddle(Base):
    """A home page note that hides a chore (v0.16.0, see app/riddles.py).

    status: open -> solved (first approved kid) -> closed (note replaced or
    removed). `completion_id` is the chore that solved it, `bonus_id` the
    completion that pays the extra points."""

    __tablename__ = "riddles"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    chore_id: Mapped[int] = mapped_column(ForeignKey("chores.id", ondelete="CASCADE"), nullable=False)
    multiplier: Mapped[float] = mapped_column(Float, nullable=False)
    status: Mapped[str] = mapped_column(String(8), default="open", nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    solved_at: Mapped[datetime | None] = mapped_column(DateTime)
    kid_id: Mapped[int | None] = mapped_column(ForeignKey("kids.id", ondelete="CASCADE"))
    completion_id: Mapped[int | None] = mapped_column(Integer, index=True)
    bonus_id: Mapped[int | None] = mapped_column(Integer)

    kid: Mapped[Kid | None] = relationship()


class RequiredChore(Base):
    """A must-do chore (v0.12.0): no points, but until all of a kid's must-dos
    for today are ticked, the kid can't earn points (see app/required.py)."""

    __tablename__ = "required_chores"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kid_id: Mapped[int] = mapped_column(ForeignKey("kids.id", ondelete="CASCADE"), nullable=False, index=True)
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    emoji: Mapped[str] = mapped_column(String(8), default="✅", nullable=False)
    # Weekdays it applies to, as digits Monday=0 .. Sunday=6 ("0123456" = every day).
    days: Mapped[str] = mapped_column(String(7), default="0123456", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    sort_order: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    kid: Mapped[Kid] = relationship()

    def applies_on(self, weekday: int) -> bool:
        return str(weekday) in (self.days or "")

    def due_on(self, day: date, change: str | None = None) -> bool:
        """Is it on the kid's list that day? `change` is the day's RequiredDayChange action, if any."""
        if change is not None:
            return change == DAY_ADD
        return self.is_active and self.applies_on(day.weekday())


DAY_ADD = "add"
DAY_SKIP = "skip"


class RequiredDayChange(Base):
    """A one-day change to the must-do schedule (v0.26.0): "add" puts a must-do on
    that day's list, "skip" takes it off. The weekly schedule isn't touched. A typed
    one-day must-do is a RequiredChore without weekdays plus an "add"."""

    __tablename__ = "required_day_changes"
    __table_args__ = (UniqueConstraint("required_chore_id", "day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    required_chore_id: Mapped[int] = mapped_column(
        ForeignKey("required_chores.id", ondelete="CASCADE"), nullable=False, index=True
    )
    day: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    action: Mapped[str] = mapped_column(String(8), nullable=False)


class RequiredCheck(Base):
    """A must-do chore ticked off for one (local) day."""

    __tablename__ = "required_checks"
    __table_args__ = (UniqueConstraint("required_chore_id", "day"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    required_chore_id: Mapped[int] = mapped_column(
        ForeignKey("required_chores.id", ondelete="CASCADE"), nullable=False, index=True
    )
    day: Mapped[date] = mapped_column(Date, nullable=False, index=True)
    checked_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)
    by_parent: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)


class PaydayWeek(Base):
    """Payday (v0.13.0): one settled week of must-dos for one kid.

    Settled after the week ends (see app/payday.py). `earned` when at most
    payday.ALLOWED_MISSES days had unfinished must-dos; the parent pays real
    money and marks it paid.
    """

    __tablename__ = "payday_weeks"
    __table_args__ = (UniqueConstraint("kid_id", "week"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    kid_id: Mapped[int] = mapped_column(ForeignKey("kids.id", ondelete="CASCADE"), nullable=False, index=True)
    week: Mapped[date] = mapped_column(Date, nullable=False)  # Monday
    amount: Mapped[str] = mapped_column(String(32), default="", nullable=False)
    days: Mapped[int] = mapped_column(Integer, default=0, nullable=False)  # days that had must-dos
    missed: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    earned: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    paid_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=_utcnow, nullable=False)

    kid: Mapped[Kid] = relationship()
