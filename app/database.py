"""SQLAlchemy engine, session factory, and dependency for FastAPI routes."""
from __future__ import annotations

import logging
import os
from collections.abc import Generator
from pathlib import Path

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

log = logging.getLogger("summer.db")

# Default to a local file inside ./data. The Docker compose file pins this to
# a fixed path inside the container, and bind-mounts ./data from the host so
# the SQLite file survives container restarts.
_DATA_DIR = Path(__file__).resolve().parent.parent / "data"
# Older checkouts used data/summer.db; keep using it if it's there.
_DEFAULT_DB_PATH = (
    _DATA_DIR / "summer.db"
    if (_DATA_DIR / "summer.db").exists() and not (_DATA_DIR / "choremeleon.db").exists()
    else _DATA_DIR / "choremeleon.db"
)
_DEFAULT_DB_URL = f"sqlite:///{_DEFAULT_DB_PATH}"

DATABASE_URL = os.environ.get("DATABASE_URL", _DEFAULT_DB_URL)

# SQLite needs check_same_thread=False when used across the async event loop
_connect_args = {"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {}

engine = create_engine(DATABASE_URL, connect_args=_connect_args, future=True)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False, future=True)


class Base(DeclarativeBase):
    """Declarative base for all ORM models."""


def get_db() -> Generator[Session, None, None]:
    """FastAPI dependency that yields a request-scoped database session."""
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()


def sqlite_path() -> Path | None:
    """Filesystem path of the SQLite database, or None for other engines."""
    if not DATABASE_URL.startswith("sqlite:///"):
        return None
    return Path(DATABASE_URL.replace("sqlite:///", "", 1))


def init_db() -> bool:
    """Create all tables, then apply pending light migrations.

    Returns True when this was a brand-new database (no tables before),
    which the admin setup gate uses to tell fresh installs from upgrades.
    """
    path = sqlite_path()
    if path is not None:
        path.parent.mkdir(parents=True, exist_ok=True)

    # Import models so they register with the metadata before create_all
    from app import models  # noqa: F401 - registers the tables

    fresh = not inspect(engine).get_table_names()
    Base.metadata.create_all(bind=engine)
    _run_light_migrations()
    _hash_plain_kid_pins()
    return fresh


# (table, column, column DDL) added after the first release. create_all()
# only creates missing tables, never missing columns, so live databases get
# these via ALTER TABLE.
_ADDED_COLUMNS: list[tuple[str, str, str]] = [
    # pending-approval workflow for chore completions and reward redemptions
    ("chore_completions", "status", "VARCHAR(16) NOT NULL DEFAULT 'approved'"),
    ("chore_completions", "denial_reason", "VARCHAR(256) NOT NULL DEFAULT ''"),
    ("reward_redemptions", "status", "VARCHAR(16) NOT NULL DEFAULT 'approved'"),
    ("reward_redemptions", "denial_reason", "VARCHAR(256) NOT NULL DEFAULT ''"),
    # per-kid PIN (v0.1.8)
    ("kids", "pin", "VARCHAR(128)"),
    # savings goal and daily chores (v0.3.0)
    ("kids", "goal_reward_id", "INTEGER REFERENCES rewards(id) ON DELETE SET NULL"),
    ("chores", "is_daily", "BOOLEAN NOT NULL DEFAULT 0"),
    # API key scopes (v0.3.1): existing keys stay read-only
    ("api_keys", "scope", "VARCHAR(16) NOT NULL DEFAULT 'read'"),
    ("api_keys", "created_by_admin_id", "INTEGER REFERENCES admin_users(id) ON DELETE SET NULL"),
    # reading quiz points (v0.8.0)
    ("chores", "is_system", "BOOLEAN NOT NULL DEFAULT 0"),
    ("quiz_attempts", "points_awarded", "INTEGER NOT NULL DEFAULT 0"),
    # per-kid minimum AR level for quiz points (v0.9.0)
    ("kids", "quiz_min_level", "FLOAT"),
    # per-kid quiz multiplier and limits (v0.10.0)
    ("kids", "quiz_multiplier", "FLOAT NOT NULL DEFAULT 1.0"),
    ("kids", "quiz_limit", "INTEGER"),
    ("kids", "quiz_limit_period", "VARCHAR(8) NOT NULL DEFAULT 'day'"),
    # must-do chores hold quiz points (v0.12.0)
    ("quiz_attempts", "points_held", "BOOLEAN NOT NULL DEFAULT 0"),
    # Payday amount per kid (v0.13.0)
    ("kids", "payday_amount", "VARCHAR(32)"),
    # e-reader and a quiz clock that pauses (v0.15.0)
    ("kids", "book_tag", "VARCHAR(64)"),
    ("kids", "quiz_open_book", "BOOLEAN NOT NULL DEFAULT 0"),
    ("quiz_attempts", "clock_at", "DATETIME"),
    ("quiz_attempts", "clock_seconds", "FLOAT NOT NULL DEFAULT 0"),
    ("quiz_attempts", "clock_book_seconds", "FLOAT NOT NULL DEFAULT 0"),
    ("quiz_attempts", "clock_reports", "INTEGER NOT NULL DEFAULT 0"),
    ("quiz_answers", "book_seconds", "FLOAT NOT NULL DEFAULT 0"),
    ("quiz_answers", "away_seconds", "FLOAT NOT NULL DEFAULT 0"),
    # chores with a minimum time (v0.19.0)
    ("chores", "min_minutes", "INTEGER"),
    ("chore_completions", "started_at", "DATETIME"),
    ("chore_completions", "ended_at", "DATETIME"),
    # the sentence in the book that proves a quiz answer (v0.20.0)
    ("quiz_questions", "quote", "TEXT NOT NULL DEFAULT ''"),
    # "Previous question" in a quiz (v0.21.0)
    ("quiz_attempts", "parked_json", "TEXT NOT NULL DEFAULT '{}'"),
    # bonus points don't count toward badges or weekly totals (v0.22.0)
    ("chores", "is_award", "BOOLEAN NOT NULL DEFAULT 0"),
    ("chore_completions", "base_points", "INTEGER"),
    # weekly limit on quiz points that count (v0.24.0)
    ("kids", "quiz_week_cap", "INTEGER"),
]

_ADDED_INDEXES: list[str] = [
    "CREATE INDEX IF NOT EXISTS ix_chore_completions_status ON chore_completions (status)",
    "CREATE INDEX IF NOT EXISTS ix_reward_redemptions_status ON reward_redemptions (status)",
    "CREATE UNIQUE INDEX IF NOT EXISTS ix_global_settings_key ON global_settings (setting_key)",
]


def _run_light_migrations() -> None:
    """Add any missing columns and indexes. Safe to run on every start.

    Columns are checked first, so a real failure (disk full, locked
    database) raises instead of being mistaken for "already applied".
    """
    insp = inspect(engine)
    with engine.begin() as conn:
        for table, column, ddl in _ADDED_COLUMNS:
            existing = {c["name"] for c in insp.get_columns(table)}
            if column not in existing:
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
                log.info("migration applied: %s.%s", table, column)
                if (table, column) == ("chores", "is_award"):
                    conn.execute(text("UPDATE chores SET is_award = 1 WHERE name = 'Parent Bonus Points'"))
        # v0.23.0: the parent page has "Add points" now, so the "Parent Bonus
        # Points" chore is hidden. Its old entries stay as they are.
        conn.execute(text("UPDATE chores SET is_system = 1, is_active = 0, is_award = 0 WHERE is_award = 1"))
        for stmt in _ADDED_INDEXES:
            conn.execute(text(stmt))


def _hash_plain_kid_pins() -> None:
    """Replace any plain-text kid PINs (pre-v0.3.0) with salted hashes."""
    from app.auth import hash_secret, is_hashed

    with engine.begin() as conn:
        rows = conn.execute(text("SELECT id, pin FROM kids WHERE pin IS NOT NULL AND pin != ''")).all()
        converted = 0
        for kid_id, pin in rows:
            if not is_hashed(pin):
                conn.execute(
                    text("UPDATE kids SET pin = :h WHERE id = :id"),
                    {"h": hash_secret(pin.strip()), "id": kid_id},
                )
                converted += 1
        if converted:
            log.info("hashed %d plain-text kid PIN(s)", converted)
