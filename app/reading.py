"""Reading quizzes: kids browse books, take a quiz with their PIN, parents
see scores and times.

Kid routes live on `router`; parent routes on `parent_router`, which
main.py includes behind `_require_parent_or_redirect` (same gate as every
other parent page). Quizzes and covers come in through
`python -m app import-quizzes <folder>` (see `import_folder`).

Timing is measured on the server: an attempt remembers which question is
on screen and when it was first shown, so a reload doesn't restart the
clock and a kid can't fake a time. The page reports while it is on screen,
so the clock pauses when the iPad's screen is off; that time is kept apart
as "away".

Points: a quiz is worth the book's AR points x 10, halved for books at AR
level 5 and up (at least 5). A score of 100% pays all of it, 80-99% pays
80%, 60-79% pays 60%, below 60% nothing (60% is also the pass mark). A kid
with a quiz points level (Kid.quiz_min_level) earns nothing for books below
it. Each book pays once per kid: a better retake
only pays the difference. Points are logged as approved completions of a
hidden system chore, so balances, leaderboards and history need no changes.
"""
from __future__ import annotations

import json
import shutil
import time
from collections.abc import Iterable
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session, selectinload

from app import achievements, badges, booksearch, models, notify, required
from app.auth import clear_failed_attempts, lockout_remaining, record_failed_attempt, verify_secret
from app.database import _DATA_DIR, get_db, sqlite_path
from app.web import base_url, redirect, render

router = APIRouter()
parent_router = APIRouter()

READER_KEY = "reader"
READER_SECONDS = 30 * 60  # a picked reader is remembered this long after their last quiz step
PASS_PCT = 60  # also the lowest score that earns points; replaces the per-quiz passing_pct
MIN_QUIZ_POINTS = 5
HALF_POINTS_LEVEL = 5.0  # books at this AR level and up pay half points
QUIZ_CHORE_NAME = "Reading quiz"
CLOCK_GAP_MAX = 25  # seconds; the page reports every 10, a longer silence means it wasn't on screen


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime) -> datetime:
    """SQLite hands back naive datetimes; they are stored as UTC."""
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def covers_dir() -> Path:
    path = sqlite_path()
    return (path.parent if path else _DATA_DIR) / "covers"


# ---------------------------------------------------------------------------
# Who is reading (session)
# ---------------------------------------------------------------------------


def current_reader(request: Request, db: Session) -> models.Kid | None:
    data = request.session.get(READER_KEY)
    if not data or time.time() - data.get("at", 0) > READER_SECONDS:
        request.session.pop(READER_KEY, None)
        return None
    return db.get(models.Kid, data.get("kid"))


def _set_reader(request: Request, kid_id: int) -> None:
    request.session[READER_KEY] = {"kid": kid_id, "at": time.time()}


def _quiz_pin_error(kid: models.Kid, given: str) -> str | None:
    """Quizzes always need the kid's PIN (unlike chores, where it's optional)."""
    if not kid.pin:
        return f"{kid.name} doesn't have a PIN yet. Ask a parent to set one."
    key = f"kid:{kid.id}"
    wait = lockout_remaining(key)
    if wait:
        return f"Too many wrong PINs. Try again in {wait // 60 + 1} min, or ask a parent."
    if not verify_secret(given, kid.pin):
        record_failed_attempt(key)
        return "Wrong PIN. Try again!"
    clear_failed_attempts(key)
    return None


# ---------------------------------------------------------------------------
# Queries
# ---------------------------------------------------------------------------


def _latest_quizzes(db: Session) -> dict[int, models.Quiz]:
    """book_id -> newest active quiz, for books that have one."""
    rows = db.execute(
        select(models.Quiz).where(models.Quiz.is_active.is_(True)).order_by(models.Quiz.version)
    ).scalars().all()
    return {q.book_id: q for q in rows}


def _best_by_book(db: Session, kid_id: int) -> dict[int, models.QuizAttempt]:
    """book_id -> this kid's best finished attempt (any quiz version)."""
    rows = db.execute(
        select(models.QuizAttempt)
        .options(selectinload(models.QuizAttempt.quiz))
        .where(models.QuizAttempt.kid_id == kid_id, models.QuizAttempt.finished_at.is_not(None))
    ).scalars().all()
    best: dict[int, models.QuizAttempt] = {}
    for a in rows:
        cur = best.get(a.quiz.book_id)
        if cur is None or (a.passed, a.percent) > (cur.passed, cur.percent):
            best[a.quiz.book_id] = a
    return best


def _level_band(level: float | None) -> str:
    return f"{int(level)}.x" if level is not None else "?"


def fmt_seconds(seconds: float | None) -> str:
    s = int(round(seconds or 0))
    if s < 60:
        return f"{s}s"
    m, s = divmod(s, 60)
    if m < 60:
        return f"{m}m {s:02d}s"
    h, m = divmod(m, 60)
    return f"{h}h {m:02d}m"


# ---------------------------------------------------------------------------
# Points
# ---------------------------------------------------------------------------


def quiz_points(book: models.Book, kid: models.Kid | None = None) -> int:
    """Full points for a book's quiz: AR points x 10 (halved from AR level 5),
    at least 5. 0 if the book is below the kid's quiz points level."""
    if not earns_points(book, kid):
        return 0
    raw = (book.ar_points or 0) * 10
    if book.ar_level is not None and book.ar_level >= HALF_POINTS_LEVEL:
        raw /= 2
    full = max(MIN_QUIZ_POINTS, round(raw))
    mult = kid.quiz_multiplier if kid is not None and kid.quiz_multiplier is not None else 1.0
    return round(full * mult)


def quiz_limit_status(db: Session, kid: models.Kid) -> dict | None:
    """How many new quizzes the kid may still start today / this week.

    None when the kid has no limit. Every started attempt counts (retakes
    too); resuming an unfinished one doesn't start a new attempt.
    """
    if not kid.quiz_limit:
        return None
    week = kid.quiz_limit_period == "week"
    start, end = achievements.week_bounds() if week else achievements.day_bounds()
    used = db.execute(
        select(func.count(models.QuizAttempt.id)).where(
            models.QuizAttempt.kid_id == kid.id, models.QuizAttempt.started_at >= start,
            models.QuizAttempt.started_at < end,
        )
    ).scalar_one()
    left = max(0, kid.quiz_limit - used)
    period = "this week" if week else "today"
    again = "on Monday" if week else "tomorrow"
    noun = "quiz" if kid.quiz_limit == 1 else "quizzes"
    message = (
        f"{kid.name} has used all {kid.quiz_limit} {noun} for {period}. Come back {again}!" if left == 0
        else f"{left} of {kid.quiz_limit} {noun} left {period}."
    )
    return {"used": used, "left": left, "limit": kid.quiz_limit, "message": message}


def earns_points(book: models.Book, kid: models.Kid | None) -> bool:
    """Whether this kid earns points for this book (see Kid.quiz_min_level)."""
    if kid is None or kid.quiz_min_level is None:
        return True
    return book.ar_level is not None and book.ar_level >= kid.quiz_min_level


def score_factor(percent: int) -> float:
    if percent >= 100:
        return 1.0
    if percent >= 80:
        return 0.8
    if percent >= PASS_PCT:
        return 0.6
    return 0.0


def points_for(book: models.Book, percent: int, kid: models.Kid | None = None) -> int:
    return round(quiz_points(book, kid) * score_factor(percent))


def release_held_points(db: Session, kid: models.Kid) -> int:
    """Pay quiz points held today while the kid's must-dos weren't done.

    Only attempts finished today count; held points from an earlier day
    are dropped. Returns the points paid. The caller commits.
    """
    start, end = achievements.day_bounds()
    held = db.execute(
        select(models.QuizAttempt)
        .where(models.QuizAttempt.kid_id == kid.id, models.QuizAttempt.points_held.is_(True))
        .order_by(models.QuizAttempt.finished_at)
    ).scalars().all()
    paid = 0
    for attempt in held:
        attempt.points_held = False
        if attempt.finished_at is not None and start <= achievements._utc(attempt.finished_at) < end:
            paid += award_points(db, attempt)
    db.flush()
    return paid


def quiz_chore(db: Session) -> models.Chore:
    """The hidden system chore that reading-quiz points are logged against."""
    chore = db.execute(
        select(models.Chore).where(models.Chore.is_system.is_(True), models.Chore.name == QUIZ_CHORE_NAME)
    ).scalars().first()
    if chore is None:
        chore = models.Chore(
            name=QUIZ_CHORE_NAME, description="Points for passing reading quizzes (added by the app).",
            points=0, is_active=False, is_system=True,
        )
        db.add(chore)
        db.flush()
    return chore


def quiz_cap_status(db: Session, kid: models.Kid) -> dict | None:
    """How many of this week's quiz points count so far, for a kid with a weekly cap."""
    if kid.quiz_week_cap is None:
        return None
    start, end = achievements.week_bounds()
    C = models.ChoreCompletion
    rows = db.execute(
        select(C).where(
            C.kid_id == kid.id, C.chore_id == quiz_chore(db).id, C.status == models.STATUS_APPROVED,
            C.completed_at >= start, C.completed_at < end,
        )
    ).scalars()
    used = sum(achievements.counted_points(c) for c in rows)
    cap = kid.quiz_week_cap
    left = max(0, cap - used)
    message = (
        f"{min(used, cap)} of {cap} quiz points count toward your badges and rank this week. "
        + ("New ones are bonus points: yours to spend!" if not left else "After that they are bonus points to spend.")
    )
    return {"left": left, "message": message}


def award_points(db: Session, attempt: models.QuizAttempt) -> int:
    """Pay this attempt's points, minus what the kid already got for this book.

    Never takes points away. Returns the points paid now (0 if none). The
    caller commits.
    """
    book = attempt.quiz.book
    paid = db.execute(
        select(func.coalesce(func.sum(models.QuizAttempt.points_awarded), 0))
        .join(models.Quiz)
        .where(models.QuizAttempt.kid_id == attempt.kid_id, models.Quiz.book_id == book.id)
    ).scalar_one()
    gain = points_for(book, attempt.percent, attempt.kid) - paid
    if gain <= 0:
        return 0
    attempt.points_awarded += gain
    cap = quiz_cap_status(db, attempt.kid)
    counted = gain if cap is None else min(gain, cap["left"])
    db.add(models.ChoreCompletion(
        kid_id=attempt.kid_id, chore_id=quiz_chore(db).id, points_earned=gain, base_points=counted,
        note=f"📖 {book.title}: {attempt.percent}%"[:256], status=models.STATUS_APPROVED,
    ))
    db.flush()  # the session doesn't autoflush; the next award must see this one
    return gain


# ---------------------------------------------------------------------------
# Kid routes
# ---------------------------------------------------------------------------


@router.get("/reading", response_class=HTMLResponse)
def reading_home(request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    quizzes = _latest_quizzes(db)
    books = db.execute(
        select(models.Book).where(models.Book.id.in_(quizzes.keys()))
    ).scalars().all()
    books = sorted(books, key=lambda b: (b.title.lower().removeprefix("the ")))
    reader = current_reader(request, db)
    best = _best_by_book(db, reader.id) if reader else {}
    bands = sorted({_level_band(b.ar_level) for b in books}, key=lambda s: (s == "?", s))
    return render(
        request,
        "reading.html",
        books=books,
        quizzes=quizzes,
        reader=reader,
        best=best,
        bands=bands,
        level_band=_level_band,
        nonfiction={i for i, b in ereader.library().items() if b.get("nonfiction")},
        has_library=bool(ereader.library()),
    )


@router.get("/reading/switch")
def reading_switch(request: Request, next: str = "/reading") -> RedirectResponse:  # noqa: A002
    request.session.pop(READER_KEY, None)
    return redirect(next if next.startswith("/reading") else "/reading")


@router.get("/reading/cover/{book_id}")
def reading_cover(book_id: int) -> Response:
    path = covers_dir() / f"{book_id}.jpg"
    if path.is_file():
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
    return Response(status_code=404)


@router.get("/reading/book/{book_id}", response_class=HTMLResponse)
def reading_book(book_id: int, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    book = db.get(models.Book, book_id)
    quiz = _latest_quizzes(db).get(book_id)
    if book is None or quiz is None:
        raise HTTPException(status_code=404, detail="No quiz for that book")
    reader = current_reader(request, db)
    attempts = []
    if reader:
        attempts = db.execute(
            select(models.QuizAttempt)
            .join(models.Quiz)
            .where(models.QuizAttempt.kid_id == reader.id, models.Quiz.book_id == book_id)
            .order_by(models.QuizAttempt.started_at.desc())
        ).scalars().all()
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    return render(
        request,
        "reading_book.html",
        book=book,
        full_points=quiz_points(book, reader),
        kid_points={k.id: quiz_points(book, k) for k in kids},
        limit=quiz_limit_status(db, reader) if reader else None,
        cap=quiz_cap_status(db, reader) if reader else None,
        pass_pct=PASS_PCT,
        quiz=quiz,
        question_count=len(quiz.questions),
        reader=reader,
        readable=ereader.can_read(reader, book.calibre_id),
        attempts=attempts,
        kids=kids,
        fmt_seconds=fmt_seconds,
    )


@router.post("/reading/book/{book_id}/start")
def reading_start(
    book_id: int,
    request: Request,
    kid_id: Annotated[int | None, Form()] = None,
    kid_pin: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    quiz = _latest_quizzes(db).get(book_id)
    if quiz is None:
        return redirect("/reading", error="That book has no quiz right now.")
    reader = current_reader(request, db)
    if reader is None or (kid_id is not None and kid_id != reader.id):
        kid = db.get(models.Kid, kid_id) if kid_id else None
        if kid is None:
            return redirect(f"/reading/book/{book_id}", error="Tap your picture first.")
        problem = _quiz_pin_error(kid, kid_pin)
        if problem:
            return redirect(f"/reading/book/{book_id}?kid={kid.id}", error=problem)
        reader = kid
    _set_reader(request, reader.id)

    # Resume an unfinished attempt at this quiz instead of starting over.
    attempt = db.execute(
        select(models.QuizAttempt).where(
            models.QuizAttempt.kid_id == reader.id,
            models.QuizAttempt.quiz_id == quiz.id,
            models.QuizAttempt.finished_at.is_(None),
        )
    ).scalars().first()
    if attempt is None:
        limit = quiz_limit_status(db, reader)
        if limit and limit["left"] <= 0:
            return redirect(f"/reading/book/{book_id}", error=limit["message"])
        attempt = models.QuizAttempt(kid_id=reader.id, quiz_id=quiz.id, total=len(quiz.questions))
        db.add(attempt)
        db.commit()
    return redirect(f"/reading/attempt/{attempt.id}")


def _own_attempt(attempt_id: int, request: Request, db: Session) -> models.QuizAttempt:
    attempt = db.execute(
        select(models.QuizAttempt)
        .options(
            selectinload(models.QuizAttempt.quiz).selectinload(models.Quiz.questions),
            selectinload(models.QuizAttempt.quiz).selectinload(models.Quiz.book),
            selectinload(models.QuizAttempt.answers),
            selectinload(models.QuizAttempt.kid),
        )
        .where(models.QuizAttempt.id == attempt_id)
    ).scalar_one_or_none()
    if attempt is None:
        raise HTTPException(status_code=404, detail="Quiz not found")
    reader = current_reader(request, db)
    if reader is None or reader.id != attempt.kid_id:
        # Someone else's quiz, or the reader timed out: back to the book page.
        raise HTTPException(status_code=303, headers={"Location": f"/reading/book/{attempt.quiz.book_id}"})
    return attempt


def _clock_tick(attempt: models.QuizAttempt, now: datetime, *, on: bool = True, book: bool = False) -> None:
    """Count the time since the last report, at most CLOCK_GAP_MAX of it."""
    if attempt.clock_at is not None:
        gap = min(CLOCK_GAP_MAX, max(0.0, (now - _aware(attempt.clock_at)).total_seconds()))
        attempt.clock_seconds = (attempt.clock_seconds or 0.0) + gap
        if book:
            attempt.clock_book_seconds = (attempt.clock_book_seconds or 0.0) + gap
    attempt.clock_at = now if on else None


def _clock_reset(attempt: models.QuizAttempt, now: datetime | None) -> None:
    attempt.clock_at = now
    attempt.clock_seconds = attempt.clock_book_seconds = 0.0
    attempt.clock_reports = 0


@router.post("/reading/attempt/{attempt_id}/clock")
def reading_clock(
    attempt_id: int, request: Request, q: int, on: int = 1, book: int = 0, db: Session = Depends(get_db)
) -> Response:
    """The quiz page (or the open book) says it is on screen, or just went off."""
    attempt = _own_attempt(attempt_id, request, db)
    if attempt.finished_at is None and attempt.current_question_id == q:  # else a late report
        _clock_tick(attempt, _utcnow(), on=bool(on), book=bool(book))
        attempt.clock_reports = (attempt.clock_reports or 0) + 1
        db.commit()
        _set_reader(request, attempt.kid_id)
    return Response(status_code=204)


def _next_question(attempt: models.QuizAttempt) -> models.QuizQuestion | None:
    done = {a.question_id for a in attempt.answers}
    return next((q for q in attempt.quiz.questions if q.id not in done), None)


def _question_on_screen(attempt: models.QuizAttempt) -> models.QuizQuestion | None:
    """The question the kid went back to, else the first unanswered one; None
    when every question is answered and only Finish is left."""
    current = next((q for q in attempt.quiz.questions if q.id == attempt.current_question_id), None)
    return current or _next_question(attempt)


def _take_times(attempt: models.QuizAttempt, now: datetime) -> tuple[float, float, float]:
    """Stop the clock of the question on screen: its seconds, seconds in the book, seconds away."""
    wall = max(0.0, (now - _aware(attempt.shown_at or now)).total_seconds())
    if attempt.clock_reports:
        _clock_tick(attempt, now)
        seconds = min(wall, attempt.clock_seconds)
    else:  # left before the first report, or the browser sends none
        seconds = wall
    times = (seconds, min(seconds, attempt.clock_book_seconds or 0.0), wall - seconds)
    attempt.current_question_id = None
    attempt.shown_at = None
    _clock_reset(attempt, None)
    return times


def _add_times(answer: models.QuizAnswer, times: Iterable[float]) -> None:
    seconds, book, away = times
    answer.seconds = round((answer.seconds or 0.0) + seconds, 1)
    answer.book_seconds = round((answer.book_seconds or 0.0) + book, 1)
    answer.away_seconds = round((answer.away_seconds or 0.0) + away, 1)


def _leave_question(attempt: models.QuizAttempt) -> None:
    """Leave the question on screen without answering, and keep the time spent on it."""
    question_id = attempt.current_question_id
    if question_id is None:
        return
    times = _take_times(attempt, _utcnow())
    answer = next((a for a in attempt.answers if a.question_id == question_id), None)
    if answer is not None:
        _add_times(answer, times)
        return
    parked = json.loads(attempt.parked_json or "{}")
    before = parked.get(str(question_id), [0, 0, 0])
    parked[str(question_id)] = [round(a + b, 1) for a, b in zip(before, times)]
    attempt.parked_json = json.dumps(parked)


def _seeable(attempt: models.QuizAttempt, by_q: dict[int, models.QuizAnswer]) -> set[int]:
    """Missed questions whose answer can be shown in the reader."""
    calibre_id = attempt.quiz.book.calibre_id
    return {
        q.id for q in attempt.quiz.questions
        if q.id in by_q and not by_q[q.id].is_correct and ereader.spot(calibre_id, q)
    }


@router.get("/reading/attempt/{attempt_id}", response_class=HTMLResponse)
def reading_attempt(attempt_id: int, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    attempt = _own_attempt(attempt_id, request, db)
    if attempt.finished_at is not None:
        by_q = {a.question_id: a for a in attempt.answers}
        flagged = set(db.execute(
            select(models.QuizFlag.question_id).where(models.QuizFlag.attempt_id == attempt.id)
        ).scalars())
        _set_reader(request, attempt.kid_id)
        return render(
            request,
            "reading_result.html",
            attempt=attempt,
            book=attempt.quiz.book,
            rows=[(q, by_q.get(q.id)) for q in attempt.quiz.questions],
            flagged=flagged,
            seeable=_seeable(attempt, by_q) if ereader.can_read(attempt.kid, attempt.quiz.book.calibre_id) else set(),
            flag_reasons=models.FLAG_REASONS,
            full_points=quiz_points(attempt.quiz.book, attempt.kid),
            cap=quiz_cap_status(db, attempt.kid),
            must_dos=required.still_to_do(db, attempt.kid_id) if attempt.points_held else [],
            pass_pct=PASS_PCT,
            fmt_seconds=fmt_seconds,
        )
    question = _question_on_screen(attempt)
    if question is None:  # every question answered: check, then finish
        _set_reader(request, attempt.kid_id)
        return render(
            request, "reading_finish.html", attempt=attempt, book=attempt.quiz.book, total=len(attempt.quiz.questions)
        )
    if attempt.current_question_id != question.id or attempt.shown_at is None:
        attempt.current_question_id = question.id
        attempt.shown_at = _utcnow()
        _clock_reset(attempt, attempt.shown_at)
        db.commit()
    _set_reader(request, attempt.kid_id)
    return render(
        request,
        "reading_question.html",
        attempt=attempt,
        book=attempt.quiz.book,
        question=question,
        number=attempt.quiz.questions.index(question) + 1,
        answered=len(attempt.answers),
        chosen=next((a.chosen for a in attempt.answers if a.question_id == question.id), None),
        total=len(attempt.quiz.questions),
        look_in_book=attempt.kid.quiz_open_book and ereader.can_read(attempt.kid, attempt.quiz.book.calibre_id),
    )


@router.post("/reading/attempt/{attempt_id}/answer")
def reading_answer(
    attempt_id: int,
    request: Request,
    question_id: Annotated[int, Form()],
    choice: Annotated[int, Form()],
    db: Session = Depends(get_db),
) -> RedirectResponse:
    attempt = _own_attempt(attempt_id, request, db)
    question = None if attempt.finished_at else _question_on_screen(attempt)
    # Only the question on screen can be answered (stops double taps and
    # the browser's back button from changing other answers).
    if question is None or question.id != question_id or attempt.current_question_id != question_id:
        return redirect(f"/reading/attempt/{attempt.id}")
    options = question.options
    if not 0 <= choice < len(options):
        return redirect(f"/reading/attempt/{attempt.id}")
    now = _utcnow()
    answer = next((a for a in attempt.answers if a.question_id == question.id), None)
    if answer is None:
        answer = models.QuizAnswer(attempt_id=attempt.id, question_id=question.id)
        attempt.answers.append(answer)
        _add_times(answer, json.loads(attempt.parked_json or "{}").get(str(question.id), [0, 0, 0]))
    answer.chosen = options[choice]
    answer.is_correct = answer.chosen == question.answer
    answer.answered_at = now
    _add_times(answer, _take_times(attempt, now))
    attempt.seconds = round(sum(a.seconds for a in attempt.answers), 1)
    attempt.correct = sum(1 for a in attempt.answers if a.is_correct)
    db.commit()
    _set_reader(request, attempt.kid_id)
    return redirect(f"/reading/attempt/{attempt.id}")


@router.post("/reading/attempt/{attempt_id}/back")
def reading_back(attempt_id: int, request: Request, db: Session = Depends(get_db)) -> RedirectResponse:
    """Go to the previous question, to look at its answer or change it."""
    attempt = _own_attempt(attempt_id, request, db)
    if attempt.finished_at is None:
        questions = attempt.quiz.questions
        shown = _question_on_screen(attempt)
        index = questions.index(shown) if shown else len(questions)
        if index > 0:
            _leave_question(attempt)
            attempt.current_question_id = questions[index - 1].id  # shown_at is set when the page opens
            db.commit()
        _set_reader(request, attempt.kid_id)
    return redirect(f"/reading/attempt/{attempt.id}")


@router.post("/reading/attempt/{attempt_id}/keep")
def reading_keep(attempt_id: int, request: Request, db: Session = Depends(get_db)) -> RedirectResponse:
    """Keep the answer of a question the kid went back to, and carry on with the quiz."""
    attempt = _own_attempt(attempt_id, request, db)
    if attempt.finished_at is None and any(a.question_id == attempt.current_question_id for a in attempt.answers):
        _leave_question(attempt)
        db.commit()
    return redirect(f"/reading/attempt/{attempt.id}")


@router.post("/reading/attempt/{attempt_id}/finish")
def reading_finish(
    attempt_id: int, request: Request, background: BackgroundTasks, db: Session = Depends(get_db)
) -> RedirectResponse:
    """Score the quiz. Until then every answer can still be changed."""
    attempt = _own_attempt(attempt_id, request, db)
    if attempt.finished_at is None and _next_question(attempt) is None:
        _leave_question(attempt)
        now = _utcnow()
        attempt.seconds = round(sum(a.seconds for a in attempt.answers), 1)
        attempt.correct = sum(1 for a in attempt.answers if a.is_correct)
        attempt.total = len(attempt.quiz.questions)
        attempt.finished_at = now
        attempt.passed = attempt.percent >= PASS_PCT
        if required.gate_open(db, attempt.kid_id):
            gain = award_points(db, attempt)
            points = f"+{gain} points" if gain else "No new points"
        else:
            attempt.points_held = True  # paid when today's must-dos are done
            points = "Points on hold until today's must-dos are done"
        if not attempt.passed:
            points = f"No points (needs {PASS_PCT}%)"
        background.add_task(
            notify.alert_quiz_done, attempt.kid.name, attempt.quiz.book.title,
            f"{attempt.correct}/{attempt.total} ({attempt.percent}%)", attempt.passed, points,
            fmt_seconds(attempt.seconds), base_url(request),
        )
    db.commit()
    _set_reader(request, attempt.kid_id)
    if attempt.finished_at is not None:
        new = [b for b in badges.sync_all(db) if b.kid_id == attempt.kid_id]
        if new:
            names = ", ".join(
                f"{achievements.BADGES_BY_KEY[b.badge_key]['emoji']} {achievements.BADGES_BY_KEY[b.badge_key]['name']} (+{b.points})"
                for b in new
            )
            return redirect(f"/reading/attempt/{attempt.id}", msg=f"🏅 New badge: {names}")
    return redirect(f"/reading/attempt/{attempt.id}")


@router.post("/reading/attempt/{attempt_id}/flag")
def reading_flag(
    attempt_id: int,
    request: Request,
    background: BackgroundTasks,
    question_id: Annotated[int, Form()],
    reason: Annotated[str, Form()],
    note: Annotated[str, Form()] = "",
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Kid reports a question as wrong; the parent gets a Pushover alert."""
    attempt = _own_attempt(attempt_id, request, db)
    url = f"/reading/attempt/{attempt.id}"
    question = next((q for q in attempt.quiz.questions if q.id == question_id), None)
    if attempt.finished_at is None or question is None or reason not in models.FLAG_REASONS:
        return redirect(url)
    already = db.execute(
        select(models.QuizFlag).where(models.QuizFlag.attempt_id == attempt.id, models.QuizFlag.question_id == question.id)
    ).scalars().first()
    if already is None:
        flag = models.QuizFlag(
            attempt_id=attempt.id, question_id=question.id, kid_id=attempt.kid_id,
            reason=reason, note=note.strip()[:256],
        )
        db.add(flag)
        db.commit()
        background.add_task(
            notify.alert_quiz_flag, attempt.kid.name, attempt.quiz.book.title, question.prompt,
            models.FLAG_REASONS[reason], flag.note, flag.id, base_url(request),
        )
    return redirect(url, msg="🚩 Thanks! A parent will check that question.")


# ---------------------------------------------------------------------------
# Parent routes (included in main.py behind the parent gate)
# ---------------------------------------------------------------------------


@parent_router.get("/parent/reading", response_class=HTMLResponse)
def parent_reading(request: Request, kid: int | None = None, db: Session = Depends(get_db)) -> HTMLResponse:
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    query = (
        select(models.QuizAttempt)
        .options(
            selectinload(models.QuizAttempt.kid),
            selectinload(models.QuizAttempt.quiz).selectinload(models.Quiz.book),
        )
        .order_by(models.QuizAttempt.started_at.desc())
        .limit(300)
    )
    if kid:
        query = query.where(models.QuizAttempt.kid_id == kid)
    attempts = db.execute(query).scalars().all()

    summary = []
    for k in kids:
        best = _best_by_book(db, k.id)
        done = list(best.values())
        summary.append({
            "kid": k,
            "books": len(done),
            "passed": sum(1 for a in done if a.passed),
            "avg": round(sum(a.percent for a in done) / len(done)) if done else None,
        })
    flags = db.execute(
        select(models.QuizFlag)
        .options(selectinload(models.QuizFlag.kid), selectinload(models.QuizFlag.question).selectinload(models.QuizQuestion.quiz).selectinload(models.Quiz.book))
        .where(models.QuizFlag.status == models.FLAG_OPEN)
        .order_by(models.QuizFlag.created_at)
    ).scalars().all()
    book_count = len(_latest_quizzes(db))
    return render(
        request,
        "parent_reading.html",
        flags=flags,
        kids=kids,
        kid_filter=kid,
        attempts=attempts,
        summary=summary,
        book_count=book_count,
        places=ereader.places_for_parent(db, kid),
        fmt_seconds=fmt_seconds,
    )


@parent_router.get("/parent/reading/attempt/{attempt_id}", response_class=HTMLResponse)
def parent_reading_attempt(attempt_id: int, request: Request, missed: bool = False, db: Session = Depends(get_db)) -> HTMLResponse:
    attempt = db.execute(
        select(models.QuizAttempt)
        .options(
            selectinload(models.QuizAttempt.quiz).selectinload(models.Quiz.questions),
            selectinload(models.QuizAttempt.quiz).selectinload(models.Quiz.book),
            selectinload(models.QuizAttempt.answers),
            selectinload(models.QuizAttempt.kid),
        )
        .where(models.QuizAttempt.id == attempt_id)
    ).scalar_one_or_none()
    if attempt is None:
        raise HTTPException(status_code=404, detail="Attempt not found")
    by_q = {a.question_id: a for a in attempt.answers}
    return render(
        request,
        "parent_reading_attempt.html",
        attempt=attempt,
        book=attempt.quiz.book,
        rows=[(q, by_q.get(q.id)) for q in attempt.quiz.questions],
        only_missed=missed,
        seeable=_seeable(attempt, by_q),
        fmt_seconds=fmt_seconds,
    )


@parent_router.post("/parent/reading/attempt/{attempt_id}/delete")
def parent_reading_attempt_delete(attempt_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    attempt = db.get(models.QuizAttempt, attempt_id)
    if attempt is None:
        return redirect("/parent/reading", error="That attempt is already gone.")
    db.delete(attempt)
    db.commit()
    return redirect("/parent/reading", msg="Quiz attempt deleted.")


def _flag_or_404(db: Session, flag_id: int) -> models.QuizFlag:
    flag = db.execute(
        select(models.QuizFlag)
        .options(
            selectinload(models.QuizFlag.kid),
            selectinload(models.QuizFlag.question).selectinload(models.QuizQuestion.quiz).selectinload(models.Quiz.book),
        )
        .where(models.QuizFlag.id == flag_id)
    ).scalar_one_or_none()
    if flag is None:
        raise HTTPException(status_code=404, detail="Flag not found")
    return flag


@parent_router.get("/parent/reading/flag/{flag_id}", response_class=HTMLResponse)
def parent_reading_flag(flag_id: int, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    flag = _flag_or_404(db, flag_id)
    answer = db.execute(
        select(models.QuizAnswer).where(
            models.QuizAnswer.attempt_id == flag.attempt_id, models.QuizAnswer.question_id == flag.question_id
        )
    ).scalars().first()
    others = db.execute(
        select(models.QuizFlag).options(selectinload(models.QuizFlag.kid))
        .where(models.QuizFlag.question_id == flag.question_id, models.QuizFlag.id != flag.id)
    ).scalars().all()
    return render(
        request, "parent_reading_flag.html",
        flag=flag, question=flag.question, book=flag.question.quiz.book, answer=answer, others=others,
    )


def _close_flags(db: Session, question_id: int, status: str) -> int:
    open_flags = db.execute(
        select(models.QuizFlag).where(
            models.QuizFlag.question_id == question_id, models.QuizFlag.status == models.FLAG_OPEN
        )
    ).scalars().all()
    for f in open_flags:
        f.status = status
        f.resolved_at = _utcnow()
    return len(open_flags)


@parent_router.post("/parent/reading/flag/{flag_id}/approve")
def parent_reading_flag_approve(flag_id: int, db: Session = Depends(get_db)) -> RedirectResponse:
    """The question is fine as it is: close every open flag on it."""
    flag = _flag_or_404(db, flag_id)
    _close_flags(db, flag.question_id, models.FLAG_APPROVED)
    db.commit()
    return redirect("/parent/reading", msg="Question approved as correct.")


def regrade_question(db: Session, question: models.QuizQuestion, old_options: list[str]) -> tuple[int, int]:
    """Re-mark every answer to a corrected question; pay any new points.

    Answers are matched by option position, so fixing the wording of an
    option keeps the kid's choice. Scores can go down, but points already
    paid are never taken back. Returns (attempts re-scored, points paid).
    """
    new_options = question.options
    answers = db.execute(
        select(models.QuizAnswer).where(models.QuizAnswer.question_id == question.id)
    ).scalars().all()
    touched: dict[int, models.QuizAttempt] = {}
    for a in answers:
        if a.chosen in old_options and old_options.index(a.chosen) < len(new_options):
            a.chosen = new_options[old_options.index(a.chosen)]
        a.is_correct = a.chosen == question.answer
        touched[a.attempt_id] = a.attempt
    paid = 0
    for attempt in touched.values():
        attempt.correct = sum(1 for x in attempt.answers if x.is_correct)
        if attempt.finished_at is not None:
            attempt.passed = attempt.percent >= PASS_PCT
            paid += award_points(db, attempt)
    return len(touched), paid


@parent_router.post("/parent/reading/flag/{flag_id}/correct")
def parent_reading_flag_correct(
    flag_id: int,
    prompt: Annotated[str, Form()],
    options: Annotated[list[str], Form()],
    correct: Annotated[int, Form()],
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Save the parent's fix to the question, re-grade it, close its flags."""
    flag = _flag_or_404(db, flag_id)
    question = flag.question
    cleaned = [o.strip() for o in options]
    back = f"/parent/reading/flag/{flag_id}"
    if not prompt.strip() or any(not o for o in cleaned) or len(set(cleaned)) != len(cleaned) or len(cleaned) < 2:
        return redirect(back, error="Every answer needs text, and no two answers can be the same.")
    if not 0 <= correct < len(cleaned):
        return redirect(back, error="Pick which answer is correct.")
    old_options = question.options
    question.prompt = prompt.strip()
    question.options_json = json.dumps(cleaned)
    question.answer = cleaned[correct]
    attempts, paid = regrade_question(db, question, old_options)
    _close_flags(db, question.id, models.FLAG_CORRECTED)
    db.commit()
    extra = f" {paid} extra points paid." if paid else ""
    return redirect("/parent/reading", msg=f"Question fixed; {attempts} quiz attempt(s) re-scored.{extra}")


# ---------------------------------------------------------------------------
# Import (python -m app import-quizzes <folder>)
# ---------------------------------------------------------------------------


def _clean_questions(raw: list[dict]) -> list[dict]:
    out = []
    for i, q in enumerate(raw, 1):
        prompt = str(q.get("prompt", "")).strip()
        options = [str(o).strip() for o in q.get("options", [])]
        answer = str(q.get("answer", q.get("correct_answer", ""))).strip()
        if not prompt or len(options) < 2 or answer not in options or len(set(options)) != len(options):
            raise ValueError(f"question {i} is incomplete or its answer isn't one of its options")
        out.append({"prompt": prompt, "options": options, "answer": answer})
    if not out:
        raise ValueError("no questions")
    return out


def import_quiz(db: Session, data: dict, cover: Path | None = None) -> str:
    """Add or update one book and its quiz. Returns what happened."""
    questions = _clean_questions(data.get("questions", []))
    calibre_id = data.get("calibre_id")
    book = None
    if calibre_id is not None:
        book = db.execute(select(models.Book).where(models.Book.calibre_id == int(calibre_id))).scalar_one_or_none()
    if book is None:
        book = models.Book(calibre_id=int(calibre_id) if calibre_id is not None else None, title="")
        db.add(book)
    book.title = str(data.get("title", "")).strip() or "Untitled"
    book.authors = str(data.get("authors", "")).strip()
    book.series = str(data.get("series", "") or "").strip()
    book.series_index = data.get("series_index") if book.series else None
    book.ar_level = data.get("ar_level")
    book.ar_points = data.get("ar_points")
    db.flush()

    if cover is not None and cover.is_file():
        covers_dir().mkdir(mode=0o755, parents=True, exist_ok=True)
        target = covers_dir() / f"{book.id}.jpg"
        shutil.copyfile(cover, target)
        target.chmod(0o644)
        book.has_cover = True

    passing = int(data.get("passing_pct", PASS_PCT))
    latest = db.execute(
        select(models.Quiz).where(models.Quiz.book_id == book.id).order_by(models.Quiz.version.desc())
    ).scalars().first()
    if latest is not None:
        same = [{"prompt": q.prompt, "options": q.options, "answer": q.answer} for q in latest.questions] == questions
        if same:
            latest.passing_pct = passing
            latest.is_active = True
            db.commit()
            return "unchanged"
    quiz = models.Quiz(book_id=book.id, version=(latest.version + 1) if latest else 1, passing_pct=passing)
    quiz.questions = [
        models.QuizQuestion(position=i, prompt=q["prompt"], options_json=json.dumps(q["options"]), answer=q["answer"])
        for i, q in enumerate(questions, 1)
    ]
    db.add(quiz)
    db.commit()
    return "new version" if latest else "added"


def import_folder(db: Session, folder: Path) -> dict[str, int]:
    """Import every <name>.json in a folder, with <name>.jpg as its cover."""
    counts: dict[str, int] = {}
    for path in sorted(folder.glob("*.json")):
        try:
            result = import_quiz(db, json.loads(path.read_text(encoding="utf-8")), path.with_suffix(".jpg"))
        except (ValueError, KeyError, TypeError, json.JSONDecodeError) as exc:
            db.rollback()
            result = "failed"
            print(f"{path.name}: {exc}")
        counts[result] = counts.get(result, 0) + 1
    return counts


def import_quotes(db: Session, data: dict) -> dict[str, int]:
    """Fill in QuizQuestion.quote from {"<calibre id>": [{"prompt", "answer", "quote"}]}.

    Matched by the question's text, or by its answer when that fits only one
    entry (the question was reworded).
    """
    counts = {"filled": 0, "unchanged": 0, "without a quote": 0}
    questions = db.execute(
        select(models.QuizQuestion, models.Book.calibre_id)
        .join(models.Quiz, models.QuizQuestion.quiz_id == models.Quiz.id)
        .join(models.Book, models.Quiz.book_id == models.Book.id)
        .where(models.Book.calibre_id.in_([int(i) for i in data]))
    ).all()
    for question, calibre_id in questions:
        entries = data[str(calibre_id)]
        found = {e["quote"].strip() for e in entries if booksearch.plain(e["prompt"]) == booksearch.plain(question.prompt)}
        if not found:
            found = {e["quote"].strip() for e in entries if booksearch.plain(e["answer"]) == booksearch.plain(question.answer)}
            found = found if len(found) == 1 else set()
        if question.quote and (not found or question.quote in found):
            counts["unchanged"] += 1
        elif found:
            question.quote = sorted(found)[0]
            counts["filled"] += 1
        else:
            counts["without a quote"] += 1
    db.commit()
    return counts


# At the end: ereader imports the reader sign-in helpers above.
from app import ereader  # noqa: E402
