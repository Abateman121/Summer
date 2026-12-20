"""Reading quizzes: kids browse books, take a quiz with their PIN, parents
see scores and times.

Kid routes live on `router`; parent routes on `parent_router`, which
main.py includes behind `_require_parent_or_redirect` (same gate as every
other parent page). Quizzes and covers come in through
`python -m app import-quizzes <folder>` (see `import_folder`).

Timing is measured on the server: an attempt remembers which question is
on screen and when it was first shown, so a reload doesn't restart the
clock and a kid can't fake a time.
"""
from __future__ import annotations

import json
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from sqlalchemy import select
from sqlalchemy.orm import Session, selectinload

from app import models
from app.auth import clear_failed_attempts, lockout_remaining, record_failed_attempt, verify_secret
from app.database import _DATA_DIR, get_db, sqlite_path
from app.web import redirect, render

router = APIRouter()
parent_router = APIRouter()

READER_KEY = "reader"
READER_SECONDS = 30 * 60  # a picked reader is remembered this long after their last quiz step
DEFAULT_PASSING_PCT = 70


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
        quiz=quiz,
        question_count=len(quiz.questions),
        reader=reader,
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


def _next_question(attempt: models.QuizAttempt) -> models.QuizQuestion | None:
    done = {a.question_id for a in attempt.answers}
    return next((q for q in attempt.quiz.questions if q.id not in done), None)


@router.get("/reading/attempt/{attempt_id}", response_class=HTMLResponse)
def reading_attempt(attempt_id: int, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
    attempt = _own_attempt(attempt_id, request, db)
    if attempt.finished_at is not None:
        by_q = {a.question_id: a for a in attempt.answers}
        return render(
            request,
            "reading_result.html",
            attempt=attempt,
            book=attempt.quiz.book,
            rows=[(q, by_q.get(q.id)) for q in attempt.quiz.questions],
            fmt_seconds=fmt_seconds,
        )
    question = _next_question(attempt)
    if question is None:  # every question answered; shouldn't happen, but don't crash
        return redirect("/reading")
    if attempt.current_question_id != question.id or attempt.shown_at is None:
        attempt.current_question_id = question.id
        attempt.shown_at = _utcnow()
        db.commit()
    _set_reader(request, attempt.kid_id)
    return render(
        request,
        "reading_question.html",
        attempt=attempt,
        book=attempt.quiz.book,
        question=question,
        number=len(attempt.answers) + 1,
        total=len(attempt.quiz.questions),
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
    question = None if attempt.finished_at else _next_question(attempt)
    # Only the question on screen can be answered (stops double taps and
    # back-button re-answers from counting twice).
    if question is None or question.id != question_id or attempt.current_question_id != question_id:
        return redirect(f"/reading/attempt/{attempt.id}")
    options = question.options
    if not 0 <= choice < len(options):
        return redirect(f"/reading/attempt/{attempt.id}")
    now = _utcnow()
    seconds = max(0.0, (now - _aware(attempt.shown_at or now)).total_seconds())
    chosen = options[choice]
    answer = models.QuizAnswer(
        attempt_id=attempt.id,
        question_id=question.id,
        chosen=chosen,
        is_correct=chosen == question.answer,
        seconds=round(seconds, 1),
        answered_at=now,
    )
    attempt.answers.append(answer)
    attempt.seconds = round(sum(a.seconds for a in attempt.answers), 1)
    attempt.correct = sum(1 for a in attempt.answers if a.is_correct)
    attempt.current_question_id = None
    attempt.shown_at = None
    if _next_question(attempt) is None:
        attempt.total = len(attempt.quiz.questions)
        attempt.finished_at = now
        attempt.passed = attempt.percent >= attempt.quiz.passing_pct
    db.commit()
    _set_reader(request, attempt.kid_id)
    return redirect(f"/reading/attempt/{attempt.id}")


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
    book_count = len(_latest_quizzes(db))
    return render(
        request,
        "parent_reading.html",
        kids=kids,
        kid_filter=kid,
        attempts=attempts,
        summary=summary,
        book_count=book_count,
        fmt_seconds=fmt_seconds,
    )


@parent_router.get("/parent/reading/attempt/{attempt_id}", response_class=HTMLResponse)
def parent_reading_attempt(attempt_id: int, request: Request, db: Session = Depends(get_db)) -> HTMLResponse:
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

    passing = int(data.get("passing_pct", DEFAULT_PASSING_PCT))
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
