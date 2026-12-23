"""E-reader and the pausing quiz clock (shares test_app's client and database)."""
from __future__ import annotations

import json
import zipfile
from datetime import timedelta

import pytest

from app import models, reading
from app.auth import hash_secret
from tests.test_app import _db, _reading_quiz, client  # noqa: F401 - fixture


@pytest.fixture
def shelf(client, tmp_path, monkeypatch):  # noqa: F811
    from app.main import app
    from app.reading import import_quiz

    app.state.admin_setup_needed = False
    monkeypatch.setattr("app.admin.admin_count", lambda db: 1)
    monkeypatch.setenv("LIBRARY_DIR", str(tmp_path))
    for i in (7001, 7002):
        with zipfile.ZipFile(tmp_path / f"{i}.epub", "w") as zf:
            zf.writestr("META-INF/container.xml", "<container/>")
            zf.writestr("OEBPS/ch 1.xhtml", "<html><script>alert(1)</script></html>")
    (tmp_path / "library.json").write_text(json.dumps({"books": [
        {"id": 7001, "title": "The Rose Book", "authors": "A", "series": None, "series_index": None, "ar_level": 5.5, "tags": ["Reada"]},
        {"id": 7002, "title": "Ethan Book", "authors": "B", "series": "S", "series_index": 2.0, "ar_level": 2.0, "tags": ["Readb"]},
    ]}))
    with _db() as db:
        kids = [
            models.Kid(name="Reada", pin=hash_secret("1111")),
            models.Kid(name="Readb", pin=hash_secret("2222"), quiz_open_book=True),
            models.Kid(name="Readc", pin=hash_secret("3333"), book_tag="Readb"),
        ]
        db.add_all(kids)
        for i in (7001, 7002):
            import_quiz(db, _reading_quiz(i))
        db.commit()
        ids = [k.id for k in kids]
        books = {b.calibre_id: b.id for b in db.query(models.Book).filter(models.Book.calibre_id.in_((7001, 7002)))}
    client.get("/reading/switch")
    yield ids, books
    client.get("/reading/switch")
    client.post("/login", data={"pin": "2468"})
    for i in ids:
        client.post(f"/parent/kids/{i}/delete")
    with _db() as db:
        assert not db.query(models.QuizAttempt).filter(models.QuizAttempt.kid_id.in_(ids)).count()
        assert not db.query(models.ReadingPlace).count()
        for b in books.values():
            db.delete(db.get(models.Book, b))
        db.commit()


def _sign_in(client, kid, pin):  # noqa: F811
    client.get("/reading/switch")
    return client.post("/reading/library/open", data={"kid_id": kid, "kid_pin": pin}, follow_redirects=False)


def test_each_kid_sees_only_their_books(client, shelf):  # noqa: F811
    (a, b, c), _ = shelf
    assert "Rose Book" not in client.get("/reading/library").text  # needs a PIN first
    assert client.get("/reading/read/7001/file/META-INF/container.xml").status_code == 403
    assert "error=" in _sign_in(client, a, "9999").headers["location"]
    _sign_in(client, a, "1111")
    page = client.get("/reading/library").text
    assert "The Rose Book" in page and "Ethan Book" not in page
    assert client.get("/reading/read/7002", follow_redirects=False).status_code == 303
    assert client.get("/reading/read/7002/file/OEBPS/ch 1.xhtml").status_code == 403
    _sign_in(client, c, "3333")  # reads Readb's list
    page = client.get("/reading/library").text
    assert "Ethan Book" in page and "Rose Book" not in page


def test_book_files_are_sandboxed_and_stay_in_the_zip(client, shelf):  # noqa: F811
    (a, _, _), _ = shelf
    _sign_in(client, a, "1111")
    r = client.get("/reading/read/7001/file/OEBPS/ch%201.xhtml")
    assert r.status_code == 200 and r.headers["content-security-policy"].startswith("sandbox;")
    assert r.headers["cache-control"] == "no-store"
    for bad in ("nope.xhtml", "..%2f..%2flibrary.json", "%2fetc%2fpasswd"):
        assert client.get(f"/reading/read/7001/file/{bad}").status_code == 404
    page = client.get("/reading/read/7001")
    assert "script-src 'self';" in page.headers["content-security-policy"]


def test_place_is_saved_per_kid(client, shelf):  # noqa: F811
    (a, b, c), _ = shelf
    _sign_in(client, b, "2222")
    r = client.post("/reading/read/7002/place", json={"cfi": "epubcfi(/6/4!/4/2)", "percent": 42.4})
    assert r.status_code == 204
    assert "epubcfi(/6/4!/4/2)" in client.get("/reading/read/7002").text
    assert "Keep reading" in client.get("/reading/library").text
    assert client.post("/reading/read/7002/place", json={"cfi": "x", "percent": 400}).status_code == 422
    _sign_in(client, c, "3333")
    assert "epubcfi(/6/4!/4/2)" not in client.get("/reading/read/7002").text


def test_book_is_locked_during_the_quiz_unless_open_book(client, shelf):  # noqa: F811
    (a, b, _), books = shelf
    _sign_in(client, a, "1111")
    url = client.post(f"/reading/book/{books[7001]}/start", follow_redirects=False).headers["location"]
    assert "Look in the book" not in client.get(url).text
    r = client.get("/reading/read/7001", follow_redirects=False)
    assert r.headers["location"].startswith(f"/reading/book/{books[7001]}")
    assert client.get("/reading/read/7001/file/META-INF/container.xml").status_code == 403
    assert client.post("/reading/read/7001/place", json={"cfi": "x", "percent": 1}).status_code == 403

    _sign_in(client, b, "2222")
    url = client.post(f"/reading/book/{books[7002]}/start", follow_redirects=False).headers["location"]
    attempt = url.rsplit("/", 1)[1]
    assert f"/reading/read/7002?quiz={attempt}" in client.get(url).text
    page = client.get(f"/reading/read/7002?quiz={attempt}").text
    assert "Back to the quiz" in page and "book=1" in page.replace("\\u0026", "&") and '"save": null' in page
    assert client.get("/reading/read/7002/file/META-INF/container.xml").status_code == 200


def test_quiz_clock_pauses_when_the_screen_is_off(client, shelf, monkeypatch):  # noqa: F811
    (_, b, _), books = shelf
    now = [reading._utcnow()]
    monkeypatch.setattr(reading, "_utcnow", lambda: now[0])

    def later(s):
        now[0] += timedelta(seconds=s)

    _sign_in(client, b, "2222")
    url = client.post(f"/reading/book/{books[7002]}/start", follow_redirects=False).headers["location"]
    client.get(url)
    with _db() as db:
        attempt = db.get(models.QuizAttempt, int(url.rsplit("/", 1)[1]))
        q1, q2 = [q.id for q in attempt.quiz.questions]
    clock = f"{url}/clock?q={q1}"
    client.post(f"{clock}&on=1"); later(10)
    client.post(f"{clock}&on=1"); later(5)
    client.post(f"{clock}&on=0"); later(600)      # screen off for ten minutes
    client.post(f"{clock}&on=1&book=1"); later(10)
    client.post(f"{clock}&on=1&book=1"); later(5)  # looked in the book for 15 s
    client.post(f"{clock}&on=0&book=1"); later(1)
    client.get(url)
    client.post(f"{clock}&on=1"); later(3)
    client.post(f"{url}/answer", data={"question_id": q1, "choice": 0})
    client.post(f"{clock}&on=0")  # the old page's goodbye arrives late: ignored
    client.get(url); later(8)
    client.post(f"{url}/answer", data={"question_id": q2, "choice": 0})  # no reports: plain time
    client.post(f"{url}/finish")
    with _db() as db:
        attempt = db.get(models.QuizAttempt, attempt.id)
        first, second = sorted(attempt.answers, key=lambda x: x.id)
        assert (first.seconds, first.book_seconds, first.away_seconds) == (33, 15, 601)
        assert (second.seconds, second.away_seconds) == (8, 0)
        assert attempt.seconds == 41 and attempt.book_seconds == 15 and attempt.away_seconds == 601
    client.post("/login", data={"pin": "2468"})
    page = client.get(f"/parent/reading/attempt/{attempt.id}").text
    assert "15s of it in the book" in page and "10m 01s with the screen off" in page
    assert "Readb's answer" in page.replace("&#39;", "'") and page.count("card review-q") == 2
    only = client.get(f"/parent/reading/attempt/{attempt.id}?missed=1").text
    assert only.count("card review-q") == sum(1 for a in (first, second) if not a.is_correct)


def test_parent_sets_books_and_open_book(client, shelf):  # noqa: F811
    (a, _, _), _ = shelf
    client.post("/login", data={"pin": "2468"})
    assert "Same books as Readb" in client.get("/parent/kids").text
    form = {"name": "Reada", "color": "#112233", "avatar_emoji": "🙂", "book_tag": "Readb", "quiz_open_book": "yes"}
    client.post(f"/parent/kids/{a}/edit", data=form)
    with _db() as db:
        kid = db.get(models.Kid, a)
        assert kid.book_tag == "Readb" and kid.quiz_open_book
    form.pop("quiz_open_book")
    client.post(f"/parent/kids/{a}/edit", data=form)
    with _db() as db:
        assert db.get(models.Kid, a).quiz_open_book is False


def test_pdf_books_show_page_pictures(client, shelf, tmp_path):  # noqa: F811
    from PIL import Image

    (a, b, _), _ = shelf
    sheets = [Image.new("RGB", (200, 300), c) for c in ("red", "white")]
    sheets[0].save(tmp_path / "7003.pdf", save_all=True, append_images=sheets[1:])
    index = json.loads((tmp_path / "library.json").read_text())
    index["books"].append({"id": 7003, "title": "Scan", "authors": "", "series": None, "series_index": None,
                           "ar_level": None, "tags": ["Reada"], "format": "pdf"})
    (tmp_path / "library.json").write_text(json.dumps(index))
    _sign_in(client, a, "1111")
    page = client.get("/reading/read/7003").text
    assert '"pages": 2' in page and "epub.min.js" not in page
    r = client.get("/reading/read/7003/page/1")
    assert r.headers["content-type"] == "image/jpeg" and r.content[:2] == b"\xff\xd8"
    assert client.get("/reading/read/7003/page/3").status_code == 404
    assert client.get("/reading/read/7003/page/0").status_code == 404
    _sign_in(client, b, "2222")
    assert client.get("/reading/read/7003/page/1").status_code == 403


def test_missed_question_opens_the_book_at_the_sentence(client, shelf, tmp_path):  # noqa: F811
    from app import booksearch

    (a, b, _), books = shelf
    with zipfile.ZipFile(tmp_path / "7001.epub", "w") as zf:
        zf.writestr("OEBPS/nav.xhtml", "<html><head><title>The brave fox ran over the hill at dawn</title></head></html>")
        zf.writestr("OEBPS/ch 2.xhtml", "<html><body><p><b>T</b>he brave fox&nbsp;ran \u201cover\u201d the <i>hill</i> at dawn.</p></body></html>")
    quote = "The brave fox ran over the hill at dawn."
    assert booksearch.locate(tmp_path / "7001.epub", quote) == {"files": ["OEBPS/ch 2.xhtml"], "text": "thebravefoxranoverthehillatdawn"}
    with zipfile.ZipFile(tmp_path / "7009.epub", "w") as zf:  # chapters without a file extension
        zf.writestr("OEBPS/content/chapter1", "<?xml version='1.0'?><html><body>The brave fox ran over the hill at dawn.</body></html>")
    assert booksearch.locate(tmp_path / "7009.epub", quote)["files"] == ["OEBPS/content/chapter1"]
    # Only part of it is there: a long enough piece still finds the page.
    assert booksearch.locate(tmp_path / "7001.epub", "Once, " + quote)["text"].startswith("thebravefox")
    assert booksearch.locate(tmp_path / "7001.epub", "Nothing like this is in the book at all") is None
    assert booksearch.locate(tmp_path / "none.epub", quote) is None

    with _db() as db:
        quiz = db.query(models.Quiz).filter_by(book_id=books[7001]).one()
        qs = [(q.id, q.prompt, q.answer, q.options) for q in quiz.questions]
        # Matched even though the capitals differ.
        data = {"7001": [{"prompt": qs[0][1].upper(), "answer": "x", "quote": quote}]}
        assert reading.import_quotes(db, data)["filled"] == 1
        assert reading.import_quotes(db, data)["filled"] == 0

    _sign_in(client, a, "1111")
    url = client.post(f"/reading/book/{books[7001]}/start", follow_redirects=False).headers["location"]
    see = f"{url}/see/{qs[0][0]}"
    assert client.get(see, follow_redirects=False).headers["location"] == url  # not before the quiz is done
    assert quote not in client.get(url).text
    for qid, _, answer, options in qs:
        client.get(url)  # shows the question
        right = options.index(answer)
        client.post(f"{url}/answer", data={"question_id": qid, "choice": 1 - right if qid == qs[0][0] else right})
    client.post(f"{url}/finish")
    page = client.get(url).text
    assert quote in page and see in page and page.count("/see/") == 1
    book = client.get(see)
    assert "Back to the answers" in book.text and '"find": {"files": ["OEBPS/ch 2.xhtml"]' in book.text
    assert '"save": null' in book.text and "script-src 'self';" in book.headers["content-security-policy"]

    # Another kid can't use the link; a retake closes it again.
    _sign_in(client, b, "2222")
    assert client.get(see, follow_redirects=False).status_code == 303
    parent = f"/parent{see}"
    client.post("/logout")
    assert client.get(parent, follow_redirects=False).status_code in (302, 303, 401)
    assert client.get("/parent/reading/read/7001/file/OEBPS/ch%202.xhtml", follow_redirects=False).status_code in (302, 303, 401)
    client.post("/login", data={"pin": "2468"})
    page = client.get(f"/parent{url}").text
    assert quote in page and parent in page
    assert "/parent/reading/read/7001/file/" in client.get(parent).text
    r = client.get("/parent/reading/read/7001/file/OEBPS/ch%202.xhtml")
    assert r.status_code == 200 and r.headers["content-security-policy"].startswith("sandbox;")
    assert client.get("/parent/reading/read/999/file/x.xhtml").status_code == 404
    _sign_in(client, a, "1111")
    client.post(f"/reading/book/{books[7001]}/start")
    assert "error=" in client.get(see, follow_redirects=False).headers["location"]


def test_previous_question_changes_an_answer_before_finishing(client, shelf, monkeypatch):  # noqa: F811
    (a, _, _), books = shelf
    now = [reading._utcnow()]
    monkeypatch.setattr(reading, "_utcnow", lambda: now[0])

    def show(after=0):
        page = client.get(url).text
        now[0] += timedelta(seconds=after)
        return page

    _sign_in(client, a, "1111")
    url = client.post(f"/reading/book/{books[7001]}/start", follow_redirects=False).headers["location"]
    with _db() as db:
        q1, q2 = [q.id for q in db.get(models.QuizAttempt, int(url.rsplit("/", 1)[1])).quiz.questions]
    first = show(5)
    assert "Previous question" not in first and "Keep my answer" not in first
    client.post(f"{url}/back")  # nothing before the first question
    client.post(f"{url}/finish")  # and nothing to finish yet
    assert "Question 1 of 2" in show()
    client.post(f"{url}/answer", data={"question_id": q1, "choice": 0})  # Red: a slip
    assert "Question 2 of 2" in show(7)
    client.post(f"{url}/back")
    page = show(3)
    assert "Question 1 of 2" in page and "your answer" in page and "Right answer" not in page
    client.post(f"{url}/answer", data={"question_id": q2, "choice": 0})  # not the question on screen
    client.post(f"{url}/keep")
    assert "Question 2 of 2" in show(1)
    client.post(f"{url}/back"); show(2)
    client.post(f"{url}/answer", data={"question_id": q1, "choice": 1})  # Blue: fixed
    show(4)
    client.post(f"{url}/keep")  # not answered yet: stays
    client.post(f"{url}/answer", data={"question_id": q2, "choice": 0})
    assert "Finish the quiz" in show()
    client.post(f"{url}/back"); show(6)  # the last question can be changed too
    client.post(f"{url}/answer", data={"question_id": q2, "choice": 1})
    with _db() as db:
        assert db.get(models.QuizAttempt, int(url.rsplit("/", 1)[1])).finished_at is None
    show()
    client.post(f"{url}/finish")
    client.post(f"{url}/back")  # too late now
    client.post(f"{url}/answer", data={"question_id": q1, "choice": 0})
    with _db() as db:
        attempt = db.get(models.QuizAttempt, int(url.rsplit("/", 1)[1]))
        assert attempt.finished_at and attempt.correct == 2 and attempt.percent == 100
        assert [(x.question_id, x.chosen, x.seconds) for x in attempt.answers] == [(q1, "Blue", 10), (q2, "Two", 18)]
        assert attempt.seconds == 28
