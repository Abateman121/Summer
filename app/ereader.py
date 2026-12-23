"""Built-in e-reader (v0.15.0): kids read their own Calibre books in the app.

The books are copies made on the server by a sync script, in LIBRARY_DIR
(default <data folder>/library):

    library.json      {"books": [{"id", "title", "authors", "series",
                       "series_index", "ar_level", "tags": ["Rose", ...]}]}
    <calibre id>.epub
    <calibre id>.jpg  (cover, optional)

A kid sees the books tagged with their own name, or with Kid.book_tag when
a parent picked another list. The page uses epub.js, which fetches one
chapter at a time, so files are served straight out of the EPUB (a zip).

During a quiz, a kid with Kid.quiz_open_book can look in that book and come
back to the question. For the others the server refuses the book while they
have an unfinished quiz on it.

After a quiz, kids and parents can open the book at the sentence that proves
an answer (see app/booksearch.py). That view never moves a kid's saved page.
"""
from __future__ import annotations

import io
import json
import logging
import mimetypes
import os
import posixpath
import threading
import zipfile
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

import pypdfium2 as pdfium
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app import booksearch, models
from app.database import _DATA_DIR, get_db, sqlite_path
from app.reading import _level_band, _quiz_pin_error, _own_attempt, _set_reader, current_reader, parent_router
from app.web import redirect, render

router = APIRouter()
log = logging.getLogger("summer.ereader")

_TYPES = {
    ".xhtml": "application/xhtml+xml", ".html": "text/html", ".htm": "text/html",
    ".xml": "application/xml", ".opf": "application/oebps-package+xml", ".ncx": "application/x-dtbncx+xml",
    ".css": "text/css", ".otf": "font/otf", ".ttf": "font/ttf", ".woff": "font/woff", ".woff2": "font/woff2",
}
# Book files are untrusted: opened on their own they get no scripts and no
# access to the app. Inside the reader, epub.js puts them in a sandboxed
# frame without scripts, and the page's policy blocks anything off-site.
_FILE_CSP = "sandbox; default-src 'none'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; font-src 'self' data:"
_PAGE_CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' blob:; "
    "img-src 'self' data: blob:; font-src 'self' data: blob:; media-src 'self' blob:; connect-src 'self'; "
    "frame-ancestors 'self'; object-src 'none'; base-uri 'self'"
)

_cache: dict = {"key": None, "books": {}}


def library_dir() -> Path:
    value = os.environ.get("LIBRARY_DIR", "").strip()
    if value:
        return Path(value)
    path = sqlite_path()
    return (path.parent if path else _DATA_DIR) / "library"


def library() -> dict[int, dict]:
    """calibre id -> book, reloaded when the sync script writes a new list."""
    index = library_dir() / "library.json"
    try:
        stat = index.stat()
    except OSError:
        return {}
    key = (str(index), stat.st_mtime_ns, stat.st_size)
    if _cache["key"] != key:
        try:
            books = {int(b["id"]): b for b in json.loads(index.read_text(encoding="utf-8"))["books"]}
        except (OSError, ValueError, KeyError, TypeError) as exc:
            log.warning("can't read %s: %s", index, exc)
            return _cache["books"]  # keep the last good list
        _cache.update(key=key, books=books)
    return _cache["books"]


def library_tags() -> list[str]:
    return sorted({t for b in library().values() for t in b.get("tags", [])})


def kid_books(kid: models.Kid) -> dict[int, dict]:
    tag = (kid.book_tag or kid.name).casefold()
    return {i: b for i, b in library().items() if tag in (t.casefold() for t in b.get("tags", []))}


def can_read(kid: models.Kid | None, calibre_id: int | None) -> bool:
    return kid is not None and calibre_id is not None and calibre_id in kid_books(kid)


def quiz_in_progress(db: Session, kid_id: int, calibre_id: int) -> models.QuizAttempt | None:
    return db.execute(
        select(models.QuizAttempt)
        .join(models.Quiz).join(models.Book)
        .where(
            models.QuizAttempt.kid_id == kid_id,
            models.QuizAttempt.finished_at.is_(None),
            models.Book.calibre_id == calibre_id,
        )
        .order_by(models.QuizAttempt.started_at.desc())
    ).scalars().first()


def _place(db: Session, kid_id: int, calibre_id: int) -> models.ReadingPlace | None:
    return db.execute(
        select(models.ReadingPlace).where(
            models.ReadingPlace.kid_id == kid_id, models.ReadingPlace.calibre_id == calibre_id
        )
    ).scalars().first()


def _allowed(calibre_id: int, request: Request, db: Session) -> models.Kid:
    """The signed-in kid, if they may have this book right now; else 403."""
    reader = current_reader(request, db)
    if not can_read(reader, calibre_id):
        raise HTTPException(status_code=403, detail="Not your book, or signed out")
    if not reader.quiz_open_book and quiz_in_progress(db, reader.id, calibre_id):
        raise HTTPException(status_code=403, detail="Finish the quiz first")
    return reader


# PDFium isn't thread-safe, and requests run in a thread pool.
_pdf_lock = threading.Lock()
_PDF_LONG_SIDE = 2000  # pixels: sharp on an iPad, about half a MB per page


def is_pdf(book: dict) -> bool:
    return book.get("format") == "pdf"


def _pdf_pages(calibre_id: int) -> int:
    with _pdf_lock:
        pdf = pdfium.PdfDocument(library_dir() / f"{calibre_id}.pdf")
        try:
            return len(pdf)
        finally:
            pdf.close()


@lru_cache(maxsize=48)
def _pdf_page(path: str, version: int, number: int) -> bytes | None:
    """One page as a JPEG, or None past the end. `version` is the file's mtime."""
    with _pdf_lock:
        pdf = pdfium.PdfDocument(path)
        try:
            if not 1 <= number <= len(pdf):
                return None
            page = pdf[number - 1]
            image = page.render(scale=_PDF_LONG_SIDE / max(page.get_size())).to_pil().convert("RGB")
        finally:
            pdf.close()
    out = io.BytesIO()
    image.save(out, "JPEG", quality=82)
    return out.getvalue()


def _title_key(book: dict) -> str:
    return book["title"].lower().removeprefix("the ")


@router.get("/reading/library", response_class=HTMLResponse)
def reading_library(request: Request, next: str = "", db: Session = Depends(get_db)) -> HTMLResponse:  # noqa: A002
    reader = current_reader(request, db)
    kids = db.execute(select(models.Kid).order_by(models.Kid.name)).scalars().all()
    if reader is None:
        return render(request, "reading_library.html", reader=None, kids=kids, next=next, has_library=bool(library()))
    mine = kid_books(reader)
    places = {
        p.calibre_id: p
        for p in db.execute(select(models.ReadingPlace).where(models.ReadingPlace.kid_id == reader.id)).scalars()
    }
    going = sorted(
        (p for p in places.values() if p.calibre_id in mine and p.percent < 100),
        key=lambda p: p.updated_at, reverse=True,
    )[:6]
    books = sorted(mine.values(), key=_title_key)
    return render(
        request,
        "reading_library.html",
        reader=reader,
        books=books,
        places=places,
        going=[(mine[p.calibre_id], p) for p in going],
        bands=sorted({_level_band(b.get("ar_level")) for b in books}, key=lambda s: (s == "?", int(s[:-2]) if s != "?" else 0)),
        level_band=_level_band,
        has_library=bool(library()),
    )


@router.post("/reading/library/open")
def reading_library_open(
    request: Request,
    kid_id: Annotated[int | None, Form()] = None,
    kid_pin: Annotated[str, Form()] = "",
    next: Annotated[str, Form()] = "",  # noqa: A002
    db: Session = Depends(get_db),
) -> RedirectResponse:
    """Sign a kid in with their PIN, then go to their books (or `next`)."""
    target = next if next.startswith("/reading/") else "/reading/library"
    kid = db.get(models.Kid, kid_id) if kid_id else None
    problem = _quiz_pin_error(kid, kid_pin) if kid else "Tap your picture first."
    if problem:
        back = f"/reading/library?next={quote(target)}" + (f"&kid={kid.id}" if kid else "")
        return redirect(back, error=problem)
    _set_reader(request, kid.id)
    return redirect(target)


@router.get("/reading/read/{calibre_id}", response_class=HTMLResponse)
def reading_read(calibre_id: int, request: Request, quiz: int | None = None, db: Session = Depends(get_db)) -> Response:
    reader = current_reader(request, db)
    if reader is None:
        return redirect(f"/reading/library?next=/reading/read/{calibre_id}")
    if not can_read(reader, calibre_id):
        return redirect("/reading/library", error="That book isn't on your list. Ask a parent to add it.")
    attempt = quiz_in_progress(db, reader.id, calibre_id)
    if attempt is not None and not reader.quiz_open_book:
        return redirect(f"/reading/book/{attempt.quiz.book_id}", error="You're taking the quiz on this book. Finish it first, then you can read it again.")
    # Opened with "Look in the book": the quiz clock runs and the saved page stays put.
    # Opened from the book list instead, the clock is paused and parents see it as time away.
    in_quiz = attempt is not None and attempt.current_question_id is not None and quiz == attempt.id
    book = library()[calibre_id]
    sizes, pages = {}, 0
    try:
        if is_pdf(book):
            pages = _pdf_pages(calibre_id)
        else:
            sizes = _chapter_sizes(calibre_id)
    except (OSError, zipfile.BadZipFile, pdfium.PdfiumError) as exc:
        log.warning("can't open book %s: %s", calibre_id, exc)
        return redirect("/reading/library", error="That book won't open. Tell a parent.")
    _set_reader(request, reader.id)
    place = _place(db, reader.id, calibre_id)
    quiz_book = db.execute(
        select(models.Book).join(models.Quiz)
        .where(models.Book.calibre_id == calibre_id, models.Quiz.is_active.is_(True))
    ).scalars().first()
    return _reader_page(
        request,
        reader=reader,
        book=book,
        setup={
            "files": f"/reading/read/{calibre_id}/file/",
            "save": None if in_quiz else f"/reading/read/{calibre_id}/place",
            "place": place.cfi if place else "",
            "sizes": sizes,
            "pages": pages,
            "page": f"/reading/read/{calibre_id}/page/",
            "back": f"/reading/attempt/{attempt.id}" if in_quiz else "/reading/library",
            "clock": f"/reading/attempt/{attempt.id}/clock?q={attempt.current_question_id}&book=1" if in_quiz else None,
        },
        back_label="← Back to the quiz" if in_quiz else "← Books",
        in_quiz=in_quiz,
        quiz_book=quiz_book,
        pdf=is_pdf(book),
    )


def _chapter_sizes(calibre_id: int) -> dict[str, int]:
    with zipfile.ZipFile(library_dir() / f"{calibre_id}.epub") as zf:
        return {i.filename: i.file_size for i in zf.infolist() if i.filename.lower().endswith(booksearch.CHAPTER_TYPES)}


def _reader_page(request: Request, **context) -> Response:
    response = render(request, "ereader.html", **context)
    response.headers["Content-Security-Policy"] = _PAGE_CSP
    response.headers["Cache-Control"] = "no-store"
    return response


# ---- "See it in the book", from a finished quiz ----------------------------


def spot(calibre_id: int | None, question: models.QuizQuestion) -> dict | None:
    """Where the reader's copy has the sentence that proves the answer, if it does."""
    book = library().get(calibre_id) if calibre_id is not None else None
    if book is None or is_pdf(book) or not question.quote:
        return None
    return booksearch.locate(library_dir() / f"{calibre_id}.epub", question.quote)


def _spot_page(request: Request, attempt: models.QuizAttempt, question_id: int, back: str, files: str,
               reader: models.Kid | None) -> Response:
    calibre_id = attempt.quiz.book.calibre_id
    question = next((q for q in attempt.quiz.questions if q.id == question_id), None)
    if question is None:
        raise HTTPException(status_code=404, detail="Question not found")
    find = spot(calibre_id, question)
    if find is None:
        return redirect(back, error="That part couldn't be found in the book.")
    return _reader_page(
        request,
        reader=reader,
        book=library()[calibre_id],
        setup={"files": files, "save": None, "place": "", "find": find, "sizes": _chapter_sizes(calibre_id),
               "pages": 0, "back": f"{back}#q{question.id}", "clock": None},
        back_label="← Back to the answers",
        in_quiz=True,
        quiz_book=None,
        pdf=False,
    )


@router.get("/reading/attempt/{attempt_id}/see/{question_id}", response_class=HTMLResponse)
def reading_see(attempt_id: int, question_id: int, request: Request, db: Session = Depends(get_db)) -> Response:
    attempt = _own_attempt(attempt_id, request, db)
    back = f"/reading/attempt/{attempt.id}"
    calibre_id = attempt.quiz.book.calibre_id
    if attempt.finished_at is None:
        return redirect(back)
    if not can_read(attempt.kid, calibre_id):
        return redirect(back, error="That book isn't on your list. Ask a parent to add it.")
    if quiz_in_progress(db, attempt.kid_id, calibre_id):
        return redirect(back, error="You're taking the quiz on this book again. Finish it first.")
    _set_reader(request, attempt.kid_id)
    return _spot_page(request, attempt, question_id, back, f"/reading/read/{calibre_id}/file/", attempt.kid)


@parent_router.get("/parent/reading/attempt/{attempt_id}/see/{question_id}", response_class=HTMLResponse)
def parent_reading_see(attempt_id: int, question_id: int, request: Request, db: Session = Depends(get_db)) -> Response:
    attempt = db.get(models.QuizAttempt, attempt_id)
    if attempt is None:
        raise HTTPException(status_code=404, detail="Attempt not found")
    return _spot_page(request, attempt, question_id, f"/parent/reading/attempt/{attempt.id}",
                      f"/parent/reading/read/{attempt.quiz.book.calibre_id}/file/", None)


@parent_router.get("/parent/reading/read/{calibre_id}/file/{name:path}")
def parent_reading_file(calibre_id: int, name: str) -> Response:
    if calibre_id not in library():
        return Response(status_code=404)
    return _book_file(calibre_id, name)


@router.get("/reading/read/{calibre_id}/cover")
def reading_read_cover(calibre_id: int) -> Response:
    path = library_dir() / f"{calibre_id}.jpg"
    if calibre_id in library() and path.is_file():
        return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "public, max-age=86400"})
    return Response(status_code=404)


@router.get("/reading/read/{calibre_id}/file/{name:path}")
def reading_read_file(calibre_id: int, name: str, request: Request, db: Session = Depends(get_db)) -> Response:
    _allowed(calibre_id, request, db)
    return _book_file(calibre_id, name)


def _book_file(calibre_id: int, name: str) -> Response:
    """One file from inside the EPUB. Only names in the zip's own list exist."""
    ext = posixpath.splitext(name)[1].lower()
    try:
        with zipfile.ZipFile(library_dir() / f"{calibre_id}.epub") as zf:
            data = zf.read(name)
    except KeyError:
        return Response(status_code=404)
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        log.warning("can't read %s from book %s: %s", name, calibre_id, exc)
        return Response(status_code=404)
    media = _TYPES.get(ext) or mimetypes.guess_type(name)[0] or "application/octet-stream"
    # Text is never cached, so a book really closes when its quiz starts.
    cache = "private, max-age=86400" if media.startswith(("image/", "font/")) else "no-store"
    return Response(data, media_type=media, headers={"Content-Security-Policy": _FILE_CSP, "Cache-Control": cache})


@router.get("/reading/read/{calibre_id}/page/{number}")
def reading_read_page(calibre_id: int, number: int, request: Request, db: Session = Depends(get_db)) -> Response:
    """One page of a PDF book, drawn as a picture."""
    _allowed(calibre_id, request, db)
    path = library_dir() / f"{calibre_id}.pdf"
    try:
        data = _pdf_page(str(path), path.stat().st_mtime_ns, number)
    except (OSError, pdfium.PdfiumError) as exc:
        log.warning("can't draw page %s of book %s: %s", number, calibre_id, exc)
        data = None
    if data is None:
        return Response(status_code=404)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "no-store"})


class PlaceIn(BaseModel):
    cfi: str = Field(max_length=1000)
    percent: float = Field(ge=0, le=100)


@router.post("/reading/read/{calibre_id}/place")
def reading_read_place(calibre_id: int, body: PlaceIn, request: Request, db: Session = Depends(get_db)) -> Response:
    """Remember the page. Also keeps the kid signed in while they read."""
    reader = _allowed(calibre_id, request, db)
    place = _place(db, reader.id, calibre_id)
    if place is None:
        place = models.ReadingPlace(kid_id=reader.id, calibre_id=calibre_id)
        db.add(place)
    place.cfi = body.cfi
    place.percent = body.percent
    place.updated_at = datetime.now(timezone.utc)
    db.commit()
    _set_reader(request, reader.id)
    return Response(status_code=204)


def places_for_parent(db: Session, kid_id: int | None = None) -> list[tuple[models.ReadingPlace, str]]:
    """Recently read books with their titles, newest first."""
    query = select(models.ReadingPlace).order_by(models.ReadingPlace.updated_at.desc()).limit(30)
    if kid_id:
        query = query.where(models.ReadingPlace.kid_id == kid_id)
    books = library()
    return [(p, books[p.calibre_id]["title"]) for p in db.execute(query).scalars() if p.calibre_id in books]
