"""Where in a book a quiz question's answer is (v0.20.0).

Each quiz question can carry `quote`, the sentence from the book that proves
its answer. locate() finds that sentence in the reader's copy, so the review
pages can open the book there. ereader.js highlights it, using the same
letters-and-digits comparison as plain().
"""
from __future__ import annotations

import html
import logging
import re
import unicodedata
import zipfile
from functools import lru_cache
from pathlib import Path

log = logging.getLogger("summer.booksearch")

CHAPTER_TYPES = (".xhtml", ".html", ".htm", ".xml")
_NOT_TEXT = (".jpg", ".jpeg", ".png", ".gif", ".svg", ".css", ".otf", ".ttf", ".woff", ".woff2", ".opf", ".ncx", ".mp3")
# When the whole sentence isn't there, this many words of it in a row will do,
# as long as they appear only once in the book.
_PIECES = (12, 8, 6)
_SKIP = re.compile(r"<!--.*?-->|<(head|script|style)\b.*?</\1\s*>", re.S | re.I)


def plain(text: str) -> str:
    """Letters and digits only: spaces, quote marks and markup differ between copies."""
    return re.sub(r"[^a-z0-9]", "", unicodedata.normalize("NFKD", text).lower())


@lru_cache(maxsize=8)
def _chapters(path: str, version: int) -> tuple[tuple[str, str], ...]:
    out = []
    with zipfile.ZipFile(path) as zf:
        for name in zf.namelist():
            if name.startswith("META-INF/") or name.lower().endswith(_NOT_TEXT):
                continue
            data = zf.read(name)
            # Some books' chapters have no file extension, or an odd one.
            if name.lower().endswith(CHAPTER_TYPES) or b"<html" in data[:2000].lower():
                text = _SKIP.sub(" ", data.decode("utf-8", "replace"))
                out.append((name, plain(html.unescape(re.sub(r"<[^>]+>", "", text)))))
    return tuple(out)


def locate(epub: Path, quote: str) -> dict | None:
    """{"files": chapters that have the sentence, "text": what to look for in them}, or None."""
    whole = plain(quote)
    if len(whole) < 12:
        return None
    try:
        chapters = _chapters(str(epub), epub.stat().st_mtime_ns)
    except (OSError, zipfile.BadZipFile, RuntimeError) as exc:
        if not isinstance(exc, FileNotFoundError):
            log.warning("can't search %s: %s", epub.name, exc)
        return None
    files = [name for name, text in chapters if whole in text]
    if files:
        return {"files": files, "text": whole}
    words = [w for w in map(plain, quote.split()) if w]
    for size in _PIECES:
        for start in range(len(words) - size + 1):
            piece = "".join(words[start:start + size])
            files = [name for name, text in chapters if piece in text]
            if len(files) == 1 and dict(chapters)[files[0]].count(piece) == 1:
                return {"files": files, "text": piece}
    return None
