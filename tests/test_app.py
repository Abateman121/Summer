"""End-to-end tests against a throwaway database (FastAPI TestClient).

The database URL must be set before app.database is imported, so this
module configures the environment first.
"""
from __future__ import annotations

import os
import sqlite3
import tempfile

_TMP = tempfile.mkdtemp(prefix="summer-test-")
os.environ["DATABASE_URL"] = f"sqlite:///{_TMP}/summer.db"
os.environ["PARENT_PIN"] = "2468"
os.environ["SESSION_SECRET"] = "test-secret-" + "x" * 32
os.environ["TZ"] = "UTC"
os.environ.pop("KID_PIN_REQUIRED", None)

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import func, select  # noqa: E402

from app import models  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    with TestClient(app) as c:
        yield c


def _db():
    return SessionLocal()


def test_fresh_install_is_gated_until_admin_exists(client):
    r = client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/setup-admin"
    # The setup page itself requires the parent PIN first
    r = client.get("/setup-admin", follow_redirects=False)
    assert r.headers["location"].startswith("/login")
    r = client.post("/login", data={"pin": "2468", "next": "/setup-admin"}, follow_redirects=False)
    assert r.headers["location"].startswith("/setup-admin")
    r = client.post(
        "/setup-admin",
        data={"email": "Admin@Example.com", "password": "correct horse", "confirm": "correct horse"},
        follow_redirects=False,
    )
    assert r.headers["location"].startswith("/admin")
    assert client.get("/", follow_redirects=False).status_code == 200


def test_login_next_is_local_only(client):
    r = client.post("/login", data={"pin": "2468", "next": "https://evil.example"}, follow_redirects=False)
    assert r.headers["location"].startswith("/parent")


def test_admin_settings_never_echo_secrets(client):
    r = client.post("/admin/settings", data={"smtp_password": "app-pass-123", "digest_time": "19:00"},
                    follow_redirects=False)
    assert r.status_code == 303
    page = client.get("/admin").text
    assert "app-pass-123" not in page
    assert "saved" in page
    # Test email without SMTP configured is logged as skipped, not sent
    client.post("/admin/test-email", data={"recipient": "someone@example.com"})
    with _db() as db:
        row = db.execute(select(models.EmailLog).order_by(models.EmailLog.id.desc())).scalars().first()
        assert row.category == "test" and row.status == "skipped"


def test_kid_pin_is_hashed(client):
    r = client.post("/parent/kids/add", data={"name": "Pat", "color": "#112233", "avatar_emoji": "🦊", "pin": "9876"},
                    follow_redirects=False)
    assert r.status_code == 303
    with _db() as db:
        kid = db.execute(select(models.Kid).where(models.Kid.name == "Pat")).scalar_one()
        assert kid.pin.startswith("pbkdf2_sha256$") and "9876" not in kid.pin
    r = client.post("/parent/kids/add", data={"name": "Bad", "color": "#112233", "pin": "12"}, follow_redirects=False)
    assert "error" in r.headers["location"]


def test_daily_chore_once_per_day(client):
    with _db() as db:
        kid = db.execute(select(models.Kid).order_by(models.Kid.id)).scalars().first()
        chore = models.Chore(name="Brush teeth", points=2, is_daily=True)
        db.add(chore)
        db.commit()
        kid_id, chore_id = kid.id, chore.id
    first = client.post(f"/kid/{kid_id}/request-chore", data={"chore_id": chore_id}, follow_redirects=False)
    assert "msg" in first.headers["location"]
    second = client.post(f"/kid/{kid_id}/request-chore", data={"chore_id": chore_id}, follow_redirects=False)
    assert "error" in second.headers["location"]
    # Parent can't log it again without an explicit override...
    r = client.post("/parent/complete-chore", data={"kid_id": kid_id, "chore_id": chore_id}, follow_redirects=False)
    assert "error" in r.headers["location"]
    # ...but can with one
    r = client.post("/parent/complete-chore", data={"kid_id": kid_id, "chore_id": chore_id, "points_override": "3"},
                    follow_redirects=False)
    assert "msg" in r.headers["location"]


def test_undo_approved_reward_keeps_history(client):
    with _db() as db:
        kid = db.execute(select(models.Kid).order_by(models.Kid.id)).scalars().first()
        rw = models.Reward(name="Test treat", cost=1)
        db.add(rw)
        db.add(models.ChoreCompletion(kid_id=kid.id, chore_id=db.execute(select(models.Chore.id)).scalars().first(),
                                      points_earned=5))
        db.commit()
        kid_id, reward_id = kid.id, rw.id
    client.post("/parent/redeem", data={"kid_id": kid_id, "reward_id": reward_id})
    with _db() as db:
        red = db.execute(select(models.RewardRedemption).where(models.RewardRedemption.reward_id == reward_id)).scalar_one()
        red_id = red.id
    client.post(f"/parent/undo-redemption/{red_id}")
    with _db() as db:
        red = db.get(models.RewardRedemption, red_id)
        assert red is not None and red.status == models.STATUS_DENIED and red.points_spent == 0


def test_savings_goal_and_kid_page(client):
    with _db() as db:
        kid = db.execute(select(models.Kid).order_by(models.Kid.id)).scalars().first()
        rw = db.execute(select(models.Reward).where(models.Reward.is_active.is_(True))).scalars().first()
        kid_id, reward_id, reward_name = kid.id, rw.id, rw.name
    client.post(f"/kid/{kid_id}/goal", data={"reward_id": reward_id})
    page = client.get(f"/kid/{kid_id}").text
    assert "This week" in page and reward_name in page and "progress-bar" in page
    assert client.get("/").status_code == 200
    assert client.get("/embed/kids").status_code == 200
    assert client.get("/print").status_code == 200
    assert client.get("/parent/history").status_code == 200


def test_home_leaderboard_toggles_to_all_time(client):
    from datetime import datetime

    with _db() as db:
        kid = db.execute(select(models.Kid).order_by(models.Kid.id)).scalars().first()
        chore = db.execute(select(models.Chore)).scalars().first()
        db.add(models.ChoreCompletion(
            kid_id=kid.id, chore_id=chore.id, points_earned=5000,
            completed_at=datetime(2020, 1, 6, 12, 0), status=models.STATUS_APPROVED,
        ))
        db.commit()
        kid_name = kid.name
    week = client.get("/").text
    assert 'href="/?board=all"' in week and "pts this week" in week
    assert "pts all time" not in week
    all_time = client.get("/?board=all").text
    assert "All-time leaderboard" in all_time and 'href="/"' in all_time
    # The old 5000-point chore puts this kid first all time.
    first_row = all_time.split("leader-row-1")[1].split("</li>")[0]
    assert kid_name in first_row and "pts all time" in first_row
    # The Homepage iframe swaps too and keeps its theme/refresh.
    embed = client.get("/embed/kids?theme=dark&refresh=30").text
    assert "/embed/kids?board=all&amp;theme=dark&amp;refresh=30" in embed and "This week +" in embed
    embed_all = client.get("/embed/kids?board=all&theme=dark&refresh=30").text
    assert 'href="/embed/kids?theme=dark&amp;refresh=30"' in embed_all
    assert "All time <strong>5" in embed_all and "This week +" not in embed_all


def test_db_export_strips_admin_data(client):
    r = client.get("/parent/export/db")
    assert r.status_code == 200
    path = os.path.join(_TMP, "export.db")
    with open(path, "wb") as f:
        f.write(r.content)
    con = sqlite3.connect(path)
    try:
        assert con.execute("SELECT COUNT(*) FROM admin_users").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM email_log").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM global_settings WHERE setting_key = 'smtp_password'").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM kids").fetchone()[0] >= 2
    finally:
        con.close()


def test_csv_export(client):
    r = client.get("/parent/export/csv")
    assert r.status_code == 200 and r.headers["content-type"] == "application/zip"


def test_stats_api_requires_key(client):
    assert client.get("/api/v1/stats").status_code == 401


def test_admin_login_and_reset_flow(client):
    client.post("/admin/logout")
    r = client.post("/admin/login", data={"email": "admin@example.com", "password": "wrong password"},
                    follow_redirects=False)
    assert "error" in r.headers["location"]
    r = client.post("/admin/login", data={"email": "ADMIN@example.com", "password": "correct horse"},
                    follow_redirects=False)
    assert r.headers["location"].startswith("/admin")
    # Forgot-password answers the same for unknown addresses
    r = client.post("/admin/forgot", data={"email": "nobody@example.com"}, follow_redirects=False)
    assert "msg" in r.headers["location"]


def _new_key(client, scope):
    """Create a key as the admin and return the plain key from the page."""
    import re

    client.post("/admin/login", data={"email": "admin@example.com", "password": "correct horse"})
    page = client.post("/admin/api-keys/add", data={"name": f"test {scope}", "scope": scope}).text
    return re.search(r'id="new-key" value="((?:cm|smr)_[^"]+)"', page).group(1)


def test_full_access_key_can_do_parent_actions(client):
    key = _new_key(client, "parent")
    api = TestClient(app)  # no session cookie: the key is the only credential
    h = {"X-API-Key": key}
    assert api.get("/api/v1/whoami", headers=h).json()["scope"] == "parent"
    kids = api.get("/api/v1/kids", headers=h).json()
    chores = api.get("/api/v1/chores", headers=h).json()
    chore = next(c for c in chores if not c["daily"])
    before = kids[0]["balance"]
    r = api.post("/parent/complete-chore", headers=h,
                 data={"kid_id": kids[0]["id"], "chore_id": chore["id"], "points_override": "7"})
    assert r.status_code == 200 and r.json()["ok"] and "earned 7" in r.json()["message"]
    assert api.get("/api/v1/kids", headers=h).json()[0]["balance"] == before + 7
    # Errors come back as JSON 400, not a redirect
    r = api.post("/parent/deductions/add", headers=h, data={"kid_id": kids[0]["id"], "points": "abc"})
    assert r.status_code == 400 and r.json()["ok"] is False and r.json()["error"]
    # Approving a pending request via the API
    pending_id = None
    kid_req = api.post(f"/kid/{kids[0]['id']}/request-chore", data={"chore_id": chore["id"]}, follow_redirects=False)
    assert kid_req.status_code == 303  # kid routes stay browser-style without a key
    pending = api.get("/api/v1/pending", headers=h).json()["chores"]
    pending_id = pending[-1]["id"]
    r = api.post(f"/parent/approve-completion/{pending_id}", headers=h, data={})
    assert r.json()["ok"]
    hist = api.get(f"/api/v1/history?kid_id={kids[0]['id']}&limit=5", headers=h).json()
    assert any(c["id"] == pending_id and c["status"] == "approved" for c in hist["completions"])


def test_read_only_and_bad_keys_cannot_write(client):
    key = _new_key(client, "read")
    api = TestClient(app)
    h = {"X-API-Key": key}
    assert api.get("/api/v1/kids", headers=h).status_code == 200
    r = api.post("/parent/complete-chore", headers=h, data={"kid_id": 1, "chore_id": 1})
    assert r.status_code == 403
    r = api.post("/parent/complete-chore", headers={"X-API-Key": "smr_wrong"}, data={"kid_id": 1, "chore_id": 1})
    assert r.status_code == 401
    # Without any credential a browser is still sent to the login page
    r = api.get("/parent", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def _reading_quiz(calibre_id=901, answers=("Blue", "Two")):
    return {
        "calibre_id": calibre_id, "title": "The Test Book", "authors": "A. Writer",
        "series": "Tests", "series_index": 2, "ar_level": 2.4, "ar_points": 0.5, "passing_pct": 50,
        "questions": [
            {"prompt": "What color is the door?", "options": ["Red", "Blue", "Green", "Gold"], "answer": answers[0]},
            {"prompt": "How many cats?", "options": ["One", "Two", "Three", "Four"], "answer": answers[1]},
        ],
    }


def test_reading_import_versions(client, tmp_path):
    from app.reading import import_folder, import_quiz

    with _db() as db:
        assert import_quiz(db, _reading_quiz()) == "added"
        assert import_quiz(db, _reading_quiz()) == "unchanged"
        bad = _reading_quiz(902)
        bad["questions"][0]["answer"] = "Purple"
        with pytest.raises(ValueError):
            import_quiz(db, bad)
        db.rollback()
        (tmp_path / "903.json").write_text(__import__("json").dumps(_reading_quiz(903)))
        (tmp_path / "903.jpg").write_bytes(b"\xff\xd8 fake jpeg")
        assert import_folder(db, tmp_path) == {"added": 1}
        book = db.execute(select(models.Book).where(models.Book.calibre_id == 903)).scalar_one()
        assert book.has_cover
    assert client.get(f"/reading/cover/{book.id}").content == b"\xff\xd8 fake jpeg"


def test_reading_quiz_flow_records_score_and_times(client):
    reader = TestClient(app)
    with _db() as db:
        book = db.execute(select(models.Book).where(models.Book.calibre_id == 901)).scalar_one()
        kid = db.execute(select(models.Kid).where(models.Kid.name == "Pat")).scalar_one()
    page = reader.get("/reading").text
    assert "The Test Book" in page and "Level 2.x" in page
    # The PIN is required, even though KID_PIN_REQUIRED is off
    r = reader.post(f"/reading/book/{book.id}/start", data={"kid_id": kid.id, "kid_pin": "0000"}, follow_redirects=False)
    assert "Wrong+PIN" in r.headers["location"]
    r = reader.post(f"/reading/book/{book.id}/start", data={"kid_id": kid.id, "kid_pin": "9876"}, follow_redirects=False)
    attempt_url = r.headers["location"]
    assert attempt_url.startswith("/reading/attempt/")
    # Somebody else's browser can't see or answer it
    assert TestClient(app).get(attempt_url, follow_redirects=False).status_code == 303
    q1 = reader.get(attempt_url).text
    assert "Question 1 of 2" in q1 and "What color is the door?" in q1
    with _db() as db:
        attempt = db.get(models.QuizAttempt, int(attempt_url.rsplit("/", 1)[1]))
        questions = attempt.quiz.questions
    reader.post(attempt_url + "/answer", data={"question_id": questions[0].id, "choice": 1})  # Blue: right
    # A repeat of the same answer (double tap / back button) doesn't count twice
    reader.post(attempt_url + "/answer", data={"question_id": questions[0].id, "choice": 0})
    assert "Question 2 of 2" in reader.get(attempt_url).text
    reader.post(attempt_url + "/answer", data={"question_id": questions[1].id, "choice": 0})  # One: wrong
    assert "Finish the quiz" in reader.get(attempt_url).text
    reader.post(attempt_url + "/finish")
    result = reader.get(attempt_url).text
    assert "Nice try" in result and "1 / 2" in result  # 50% is under the 60% pass mark
    assert "Right answer: Two" in result and "Right answer: Blue" not in result
    assert "+0 points" not in result and "points!" not in result
    with _db() as db:
        attempt = db.get(models.QuizAttempt, attempt.id)
        assert attempt.correct == 1 and attempt.total == 2 and not attempt.passed and attempt.points_awarded == 0
        assert [a.is_correct for a in attempt.answers] == [True, False]
        assert all(a.seconds >= 0 for a in attempt.answers)
        assert attempt.seconds == round(sum(a.seconds for a in attempt.answers), 1)
    # The shelf now shows the reader's score on the cover
    assert "50%" in reader.get("/reading").text
    # Parents see the attempt with the correct answers
    page = client.get("/parent/reading").text
    assert "The Test Book" in page and "Pat" in page
    detail = client.get(f"/parent/reading/attempt/{attempt.id}").text
    assert "Two" in detail and "One" in detail
    assert TestClient(app).get("/parent/reading", follow_redirects=False).headers["location"] == "/login"


def test_reading_new_version_keeps_old_attempts(client):
    from app.reading import import_quiz

    with _db() as db:
        assert import_quiz(db, _reading_quiz(answers=("Red", "Two"))) == "new version"
        book = db.execute(select(models.Book).where(models.Book.calibre_id == 901)).scalar_one()
        versions = sorted(q.version for q in book.quizzes)
        assert versions == [1, 2]
        assert db.execute(select(models.QuizAttempt).join(models.Quiz).where(models.Quiz.version == 1)).scalars().first()


def test_reading_points_tiers():
    from app.reading import points_for

    book = models.Book(title="x", ar_points=2.0)  # worth 20
    assert [points_for(book, p) for p in (100, 99, 80, 79, 60, 59, 0)] == [20, 16, 16, 12, 12, 0, 0]
    assert points_for(models.Book(title="y", ar_points=0.3), 100) == 5  # minimum 5
    assert points_for(models.Book(title="z", ar_points=None), 100) == 5


def _take(reader, book_id, choices, kid_id=None, pin="9876"):
    data = {"kid_id": kid_id, "kid_pin": pin} if kid_id else {}
    url = reader.post(f"/reading/book/{book_id}/start", data=data, follow_redirects=False).headers["location"]
    with _db() as db:
        qs = db.get(models.QuizAttempt, int(url.rsplit("/", 1)[1])).quiz.questions
        qids = [q.id for q in qs]
    for qid, choice in zip(qids, choices):
        reader.get(url)  # shows the question (answers only count for the question on screen)
        reader.post(url + "/answer", data={"question_id": qid, "choice": choice})
    reader.post(url + "/finish")
    return int(url.rsplit("/", 1)[1]), qids


def _quiz_points(kid_id):
    with _db() as db:
        return db.execute(
            select(func.coalesce(func.sum(models.ChoreCompletion.points_earned), 0))
            .join(models.Chore).where(models.Chore.name == "Reading quiz", models.ChoreCompletion.kid_id == kid_id)
        ).scalar_one()


def test_reading_points_flags_and_corrections(client, monkeypatch):
    from sqlalchemy import delete

    from app import badges, notify

    sent = []
    monkeypatch.setattr(notify, "alert_quiz_flag", lambda *a: sent.append(a))
    finished = []
    monkeypatch.setattr(notify, "alert_quiz_done", lambda *a: finished.append(a))
    with _db() as db:
        kid = db.execute(select(models.Kid).where(models.Kid.name == "Pat")).scalar_one()
        book = models.Book(title="Points Book", ar_points=1.0)  # worth 10
        book.quizzes = [models.Quiz(questions=[
            models.QuizQuestion(position=i, prompt=f"Q{i}?", options_json='["A", "B", "C", "D"]', answer="A")
            for i in range(1, 6)
        ])]
        db.add(book)
        db.commit()
        book_id, kid_id = book.id, kid.id
    reader = TestClient(app)
    # 4/5 = 80% -> 8 points, straight into the balance via the hidden system chore
    a1, qids = _take(reader, book_id, [0, 0, 0, 0, 1], kid_id)
    assert len(finished) == 1  # one alert per finished quiz, not per answer
    assert finished[0][:5] == ("Pat", "Points Book", "4/5 (80%)", True, "+8 points")
    assert _quiz_points(kid_id) == 8
    assert "+8 points" in reader.get(f"/reading/attempt/{a1}").text
    assert "Reading quiz" not in client.get("/parent/chores").text  # hidden from the chore list
    # A retake at 100% only pays the difference; another 100% pays nothing
    _take(reader, book_id, [0] * 5)
    assert _quiz_points(kid_id) == 10
    _take(reader, book_id, [0] * 5)
    assert _quiz_points(kid_id) == 10
    assert [f[4] for f in finished] == ["+8 points", "+2 points", "No new points"]

    # A 3/5 = 60% attempt by a fresh reader, then a flag on the question they missed
    other = TestClient(app)
    with _db() as db:
        sam = models.Kid(name="Sam", pin=__import__("app.auth", fromlist=["hash_secret"]).hash_secret("1111"))
        db.add(sam)
        db.commit()
        sam_id = sam.id
    a2, _ = _take(other, book_id, [0, 0, 0, 2, 2], sam_id, "1111")
    assert _quiz_points(sam_id) == 6
    r = other.post(f"/reading/attempt/{a2}/flag", data={"question_id": qids[3], "reason": "no_right_answer", "note": "it was C"},
                   follow_redirects=False)
    assert "Thanks" in r.headers["location"] and len(sent) == 1
    other.post(f"/reading/attempt/{a2}/flag", data={"question_id": qids[3], "reason": "other"})
    assert len(sent) == 1  # one flag per question per attempt
    assert "Reported" in other.get(f"/reading/attempt/{a2}").text
    page = client.get("/parent/reading").text
    assert "Flagged questions (1)" in page and "it was C" in page
    with _db() as db:
        flag_id = db.execute(select(models.QuizFlag.id)).scalars().first()
    assert "Fix the question" in client.get(f"/parent/reading/flag/{flag_id}").text

    # Parent fixes Q4: the right answer is C (and rewords option A). Sam's choice becomes right.
    r = client.post(f"/parent/reading/flag/{flag_id}/correct",
                    data={"prompt": "Q4 fixed?", "options": ["A!", "B", "C", "D"], "correct": 2}, follow_redirects=False)
    assert "re-scored" in r.headers["location"]
    with _db() as db:
        q4 = db.get(models.QuizQuestion, qids[3])
        assert q4.prompt == "Q4 fixed?" and q4.answer == "C" and q4.options[0] == "A!"
        flag = db.get(models.QuizFlag, flag_id)
        assert flag.status == models.FLAG_CORRECTED
        sam_attempt = db.get(models.QuizAttempt, a2)
        assert sam_attempt.correct == 4  # 80% now
        pat_first = db.get(models.QuizAttempt, a1)
        assert pat_first.correct == 3  # Pat chose A (now "A!", wrong) on Q4
        assert [a.chosen for a in pat_first.answers][3] == "A!"  # choice kept by position
    assert _quiz_points(sam_id) == 8  # 6 + 2 extra
    assert _quiz_points(kid_id) == 10  # never taken back

    # Sam found a real mistake: Eagle Eye, once. Pat never flagged anything.
    def eagle_eyes():
        with _db() as db:
            badges.sync_all(db)
            return list(db.execute(select(models.KidBadge.kid_id).where(models.KidBadge.badge_key == "eagle_eye")).scalars())

    assert eagle_eyes() == [sam_id] == eagle_eyes()

    # Approving a flag just closes it
    a3, _ = _take(other, book_id, [0] * 5)
    other.post(f"/reading/attempt/{a3}/flag", data={"question_id": qids[0], "reason": "not_in_book"})
    with _db() as db:
        flag2 = db.execute(select(models.QuizFlag).where(models.QuizFlag.attempt_id == a3)).scalar_one()
    client.post(f"/parent/reading/flag/{flag2.id}/approve")
    with _db() as db:
        assert db.get(models.QuizFlag, flag2.id).status == models.FLAG_APPROVED

    # ...and a flag on a question that was fine earns nothing
    with _db() as db:
        db.execute(delete(models.KidBadge).where(models.KidBadge.badge_key == "eagle_eye"))
        db.delete(db.get(models.QuizFlag, flag_id))
        db.commit()
    assert eagle_eyes() == []


def test_reading_points_levels(client):
    from app.reading import points_for, quiz_points

    wof = models.Book(title="Wings", ar_points=10.0, ar_level=5.3)  # 100 -> half from level 5
    mth = models.Book(title="MTH", ar_points=1.0, ar_level=2.7)
    assert quiz_points(wof) == 50 and points_for(wof, 80) == 40
    assert quiz_points(models.Book(title="tiny", ar_points=0.5, ar_level=5.0)) == 5  # still at least 5
    rose = models.Kid(name="R", quiz_min_level=5.0)
    assert quiz_points(mth, rose) == 0 and points_for(mth, 100, rose) == 0
    assert quiz_points(wof, rose) == 50
    assert quiz_points(models.Book(title="no level", ar_points=1.0), rose) == 0
    # Parents set the level on Manage Kids; blank clears it
    with _db() as db:
        pat = db.execute(select(models.Kid).where(models.Kid.name == "Pat")).scalar_one()
        form = {"name": pat.name, "color": pat.color, "avatar_emoji": pat.avatar_emoji}
    client.post(f"/parent/kids/{pat.id}/edit", data={**form, "quiz_min_level": "5"})
    with _db() as db:
        assert db.get(models.Kid, pat.id).quiz_min_level == 5.0
    r = client.post(f"/parent/kids/{pat.id}/edit", data={**form, "quiz_min_level": "abc"}, follow_redirects=False)
    assert "error" in r.headers["location"]
    client.post(f"/parent/kids/{pat.id}/edit", data={**form, "quiz_min_level": ""})
    with _db() as db:
        assert db.get(models.Kid, pat.id).quiz_min_level is None


def test_reading_multiplier_limits_and_banner(client):
    from app.reading import quiz_points

    mth = models.Book(title="MTH", ar_points=1.0, ar_level=2.7)
    assert quiz_points(mth, models.Kid(name="a", quiz_multiplier=1.0)) == 10
    assert quiz_points(mth, models.Kid(name="b", quiz_multiplier=0.5)) == 5
    assert quiz_points(mth, models.Kid(name="c", quiz_multiplier=0.2)) == 2

    with _db() as db:
        kid = models.Kid(name="Limit", pin=__import__("app.auth", fromlist=["hash_secret"]).hash_secret("4444"))
        db.add(kid)
        db.commit()
        kid_id = kid.id
        book_id = db.execute(select(models.Book.id).where(models.Book.title == "Points Book")).scalar_one()
        form = {"name": "Limit", "color": kid.color, "avatar_emoji": kid.avatar_emoji}
    r = client.post(f"/parent/kids/{kid_id}/edit", data={**form, "quiz_multiplier": "0.5", "quiz_limit": "1", "quiz_limit_period": "week"},
                    follow_redirects=False)
    assert "error" not in r.headers["location"]
    with _db() as db:
        k = db.get(models.Kid, kid_id)
        assert (k.quiz_multiplier, k.quiz_limit, k.quiz_limit_period) == (0.5, 1, "week")
    assert "error" in client.post(f"/parent/kids/{kid_id}/edit", data={**form, "quiz_multiplier": "x"},
                                  follow_redirects=False).headers["location"]
    reader = TestClient(app)
    _take(reader, book_id, [0] * 5, kid_id, "4444")  # first quiz this week: allowed
    assert _quiz_points(kid_id) == 4  # 4/5 (Q4 was corrected to C earlier) = 80% of 10, x 0.5
    page = reader.get(f"/reading/book/{book_id}").text
    assert "used all 1 quiz for this week" in page and "Start the quiz" not in page
    r = reader.post(f"/reading/book/{book_id}/start", follow_redirects=False)
    assert "used+all" in r.headers["location"]  # second one is refused

    # Home page note
    client.post("/parent/banner", data={"banner": "🔥 Hot chore: mow the lawn for 30 points!"})
    assert "Hot chore: mow the lawn" in TestClient(app).get("/").text
    client.post("/parent/banner", data={"banner": "x", "clear": "1"})
    assert "home-banner" not in TestClient(app).get("/").text


def test_book_page_shows_points_per_picked_reader(client):
    with _db() as db:
        book_id = db.execute(select(models.Book.id).where(models.Book.title == "Points Book")).scalar_one()
    page = TestClient(app).get(f"/reading/book/{book_id}").text  # no reader yet: one badge per kid in data-points
    assert 'id="points-badge"' in page
    assert "Up to 5 points for Limit" in page  # the 0.5x kid
    assert "Up to 10 points for Sam" in page  # a 1x kid


def test_badges_pay_rewards_once_and_weekly_champions_settle_once(client):
    from datetime import timedelta

    from app import achievements, badges, notify

    with _db() as db:
        a_kid, b_kid = models.Kid(name="BadgeA"), models.Kid(name="BadgeB")
        chore = models.Chore(name="Badge test chore", points=60)
        db.add_all([a_kid, b_kid, chore])
        db.commit()
        # Start counting badges two weeks ago, and give A the best week last week.
        last_week_start, _ = achievements.week_bounds(achievements.local_today() - timedelta(days=7))
        notify.set_setting(db, badges.SINCE_KEY, (last_week_start - timedelta(days=7)).isoformat())
        notify.set_setting(db, "badges_weekly_settled", "")
        for kid, pts in ((a_kid, 60), (b_kid, 20)):
            db.add(models.ChoreCompletion(kid_id=kid.id, chore_id=chore.id, points_earned=pts,
                                          completed_at=last_week_start + timedelta(hours=10)))
        db.commit()
        a_id, b_id = a_kid.id, b_kid.id
        new = badges.sync_all(db)
        mine = {(b.kid_id, b.badge_key) for b in new}
        assert {(a_id, "first_steps"), (a_id, "half_century"), (a_id, "champion_of_week"), (b_id, "first_steps")} <= mine
        assert (b_id, "champion_of_week") not in mine and (b_id, "half_century") not in mine
        assert badges.sync_all(db) == []  # idempotent: nothing twice
        rewards = db.execute(
            select(models.ChoreCompletion).join(models.Chore)
            .where(models.Chore.name == achievements.BADGE_REWARD_CHORE, models.ChoreCompletion.kid_id == a_id)
        ).scalars().all()
        assert sorted(r.points_earned for r in rewards) == sorted([1, 2, 10])  # first steps, 50 pts, champion
    page = client.get(f"/kid/{a_id}").text
    assert "Champion of the Week" in page and "+10 pts each week" in page and "✅ +2 pts" in page


def test_must_dos_gate_points_until_done(client):
    from app import achievements, required

    with _db() as db:
        kid = models.Kid(name="MustDo", pin=__import__("app.auth", fromlist=["hash_secret"]).hash_secret("5555"))
        chore = models.Chore(name="Gate test chore", points=10)
        db.add_all([kid, chore])
        db.commit()
        kid_id, chore_id = kid.id, chore.id
        book_id = db.execute(select(models.Book.id).where(models.Book.title == "Points Book")).scalar_one()
    today = str(achievements.local_today().weekday())
    other_day = str((achievements.local_today().weekday() + 1) % 7)

    # A must-do that isn't for today: no gate
    r = client.post("/parent/must-dos/add", data={"name": "Tomorrow only", "kid_ids": [kid_id], "days": [other_day]},
                    follow_redirects=False)
    assert "Added" in r.headers["location"]
    with _db() as db:
        assert required.gate_open(db, kid_id)
    # Two must-dos for today: gate closed
    client.post("/parent/must-dos/add", data={"name": "Make bed", "kid_ids": [kid_id], "days": [today]})
    client.post("/parent/must-dos/add", data={"name": "Brush teeth", "kid_ids": [kid_id], "days": list("0123456")})
    with _db() as db:
        items = required.todays_list(db, kid_id)
        assert [c.name for c, _ in items] == ["Make bed", "Brush teeth"]
        bed, teeth = (c.id for c, _ in items)
        assert not required.gate_open(db, kid_id)
    page = client.get(f"/kid/{kid_id}").text
    assert "Today's must-dos 0/2" in page and "Make bed" in page
    home = client.get("/").text
    assert "Today's must-dos" in home and "0/2 done" in home and "Must-dos left" not in home
    assert "Must-dos left (0/2 done)" in client.get("/embed/kids").text and "Make bed" in client.get("/embed/kids").text

    # Chore requests are saved and say what's left
    r = client.post(f"/kid/{kid_id}/request-chore", data={"chore_id": chore_id}, follow_redirects=False)
    assert "is+saved" in r.headers["location"] and "Make+bed" in r.headers["location"]
    # Quiz points are held
    reader = TestClient(app)
    attempt_id, _ = _take(reader, book_id, [0] * 5, kid_id, "5555")
    with _db() as db:
        a = db.get(models.QuizAttempt, attempt_id)
        assert a.points_held and a.points_awarded == 0
    page = reader.get(f"/reading/attempt/{attempt_id}").text
    assert "points are waiting" in page and "data-held-popup" in page

    # Kid ticks one (no PIN needed: KID_PIN_REQUIRED is off in tests), parent ticks the other
    r = client.post(f"/kid/{kid_id}/must-do", data={"required_ids": [bed]}, follow_redirects=False)
    assert "1+must-do+left" in r.headers["location"]
    r = client.post(f"/parent/must-dos/{teeth}/toggle", follow_redirects=False)
    assert "All+must-dos+done" in r.headers["location"] and "held+quiz+points+%28%2B8%29" in r.headers["location"]
    with _db() as db:
        a = db.get(models.QuizAttempt, attempt_id)
        assert not a.points_held and a.points_awarded == 8  # 4/5 (Q4 was corrected) = 80% of 10
        assert required.gate_open(db, kid_id)
    r = client.post(f"/kid/{kid_id}/request-chore", data={"chore_id": chore_id}, follow_redirects=False)
    assert "approval" in r.headers["location"]
    page = client.get("/parent/must-dos").text
    assert page.count('data-emoji-form') >= 2 and 'data-emoji="🛏️"' in page
    # Untick: gate closes again
    client.post(f"/parent/must-dos/{teeth}/toggle")
    with _db() as db:
        assert not required.gate_open(db, kid_id)


def test_payday_settles_weeks_and_marks_paid(client):
    from datetime import datetime, timedelta

    from app import achievements, notify, payday

    this_monday = achievements.start_of_week()
    week1, week2 = this_monday - timedelta(days=14), this_monday - timedelta(days=7)
    with _db() as db:
        kid = models.Kid(name="Payer", payday_amount="$5")
        db.add(kid)
        db.flush()
        chore = models.RequiredChore(kid_id=kid.id, name="Feed dog", days="0123456",
                                     created_at=datetime(2000, 1, 1))
        db.add(chore)
        db.flush()
        # week 1: one day missed (allowed); week 2: two days missed
        for i in range(7):
            if i != 3:
                db.add(models.RequiredCheck(required_chore_id=chore.id, day=week1 + timedelta(days=i)))
            if i not in (2, 5):
                db.add(models.RequiredCheck(required_chore_id=chore.id, day=week2 + timedelta(days=i)))
        notify.set_setting(db, payday.SINCE_KEY, week1.isoformat())
        notify.set_setting(db, payday.SETTLED_KEY, "")
        db.commit()
        kid_id = kid.id
        payday.settle(db)
        rows = db.execute(select(models.PaydayWeek).where(models.PaydayWeek.kid_id == kid_id)
                          .order_by(models.PaydayWeek.week)).scalars().all()
        assert [(r.week, r.days, r.missed, r.earned) for r in rows] == [(week1, 7, 1, True), (week2, 7, 2, False)]
        assert payday.settle(db) == []  # settled once only
        earned_id = rows[0].id

    page = client.get("/parent/must-dos").text
    assert "💵 $5 to pay" in page and "❌ missed" in page
    r = client.post(f"/parent/payday/{earned_id}/paid", follow_redirects=False)
    assert "paid" in r.headers["location"]
    assert "✅ $5 paid" in client.get("/parent/must-dos").text
    assert "💵 Payday: $5" in client.get(f"/kid/{kid_id}").text
    # Kids without an amount have no Payday
    with _db() as db:
        assert payday.kid_progress(db, models.Kid(name="x")) is None


def test_parent_history_shows_weekly_results(client):
    from datetime import timedelta

    from app import achievements

    last_monday = achievements.start_of_week() - timedelta(days=7)
    start, _ = achievements.week_bounds(last_monday)
    with _db() as db:
        kid = models.Kid(name="Weekwinner")
        db.add(kid)
        db.flush()
        chore = db.execute(select(models.Chore)).scalars().first()
        db.add(models.ChoreCompletion(kid_id=kid.id, chore_id=chore.id, points_earned=777,
                                      completed_at=(start + timedelta(days=2)).replace(tzinfo=None),
                                      status=models.STATUS_APPROVED))
        db.add(models.KidBadge(kid_id=kid.id, badge_key="champion_of_week", period=last_monday.isoformat(),
                               earned_at=start.replace(tzinfo=None), points=10))
        db.commit()

    client.post("/login", data={"pin": "2468", "next": "/parent"})
    page = client.get("/parent/history").text  # defaults to last week
    assert "Weekly results" in page and f"Week of {last_monday:%a %b %-d}" in page
    assert "<strong>+777</strong>" in page and "🥇 Champion of the Week" in page
    this_week = client.get(f"/parent/history?week={achievements.start_of_week().isoformat()}").text
    assert "This week so far" in this_week and "<strong>+777</strong>" not in this_week and "Newer" not in this_week
    assert client.get("/parent/history?week=garbage").status_code == 200
    assert "Weekly results" not in client.get("/").text  # parents only


def test_riddle_note_pays_first_solver_and_undo_reopens(client):
    from app import achievements, riddles

    with _db() as db:
        kids = [models.Kid(name="RiddleA"), models.Kid(name="RiddleB")]
        chore, other = models.Chore(name="Secret hairballs", points=5), models.Chore(name="Not it", points=4)
        db.add_all([*kids, chore, other])
        db.commit()
        a, b, chore_id, other_id = kids[0].id, kids[1].id, chore.id, other.id

    def note():
        with _db() as db:
            return riddles.notify.get_setting(db, riddles.NOTE_KEY)

    def earned(kid_id):
        with _db() as db:
            rows = db.execute(select(models.ChoreCompletion).where(
                models.ChoreCompletion.kid_id == kid_id, models.ChoreCompletion.status == "approved")).scalars().all()
            return sorted(c.points_earned for c in rows if c.chore.name != achievements.BADGE_REWARD_CHORE)

    def badge_count(kid_id):
        with _db() as db:
            return db.execute(select(func.count(models.KidBadge.id)).where(
                models.KidBadge.kid_id == kid_id, models.KidBadge.badge_key == "riddle_breaker")).scalar_one()

    def request(kid_id, cid):
        TestClient(app).post(f"/kid/{kid_id}/request-chore", data={"chore_id": cid})
        with _db() as db:
            return db.execute(select(func.max(models.ChoreCompletion.id)).where(
                models.ChoreCompletion.kid_id == kid_id, models.ChoreCompletion.chore_id == cid)).scalar_one()

    # Bad input is refused and sets nothing
    for bad in ({"riddle_chore_id": "x"}, {"riddle_chore_id": chore_id, "riddle_multiplier": "99"}, {"riddle_chore_id": 99999}):
        r = client.post("/parent/banner", data={"banner": "Who drifts?", **bad}, follow_redirects=False)
        assert "error" in r.headers["location"]
    client.post("/parent/banner", data={"banner": "They drift.", "riddle_chore_id": chore_id, "riddle_multiplier": "3"})

    # Kids see that it is a riddle, not what it is about
    kid_view = TestClient(app).get("/").text
    assert "They drift." in kid_view and "Riddle: the first" in kid_view and "Secret hairballs" not in kid_view
    first, late = request(a, chore_id), request(b, chore_id)
    assert "Riddle answer" not in TestClient(app).get(f"/kid/{a}").text
    page = client.get("/parent").text
    assert "Riddle answer! 5 × 3 = 15 pts" in page and "sent it later" in page

    # Another chore doesn't solve it; the answer does, with the approved amount
    client.post(f"/parent/approve-completion/{request(a, other_id)}")
    assert badge_count(a) == 0 and "Solved" not in note()
    client.post(f"/parent/approve-completion/{first}", data={"points_override": "6"})
    assert earned(a) == [4, 6, 12] and badge_count(a) == 1
    assert note() == "They drift.\n\n✅ Solved!"
    assert "RiddleA broke the riddle!" in TestClient(app).get("/").text
    client.post(f"/parent/approve-completion/{late}")
    assert earned(b) == [5] and badge_count(b) == 0  # closed once solved
    with _db() as db:  # chores count for Champion (not Reader): 4 + 5; the extra 1 and the riddle's 12 are bonus
        rows = db.execute(select(models.ChoreCompletion).where(models.ChoreCompletion.kid_id == a)).scalars().all()
        start, end = achievements.week_bounds()
        assert achievements.week_points(rows, start, end, start) == 9
        assert achievements.week_points(rows, start, end, start, quiz_only=True) == 0

    # The bonus follows a correction; undo takes everything back and reopens it
    client.post(f"/parent/adjust-completion/{first}", data={"new_points": "5"})
    assert earned(a) == [4, 5, 10]
    client.post(f"/parent/undo-completion/{first}")
    assert earned(a) == [4] and badge_count(a) == 0 and note() == "They drift."

    # Solved again (by a direct award), then a second riddle: the badge counts up
    client.post("/parent/complete-chore", data={"kid_id": a, "chore_id": chore_id})
    client.post("/parent/banner", data={"banner": note().replace("\n", "\r\n"), "riddle_chore_id": other_id, "riddle_multiplier": "2"})
    assert note() == "They drift."
    client.post("/parent/complete-chore", data={"kid_id": a, "chore_id": other_id})
    assert badge_count(a) == 2 and earned(a) == [4, 4, 4, 5, 10]
    assert "×2" in TestClient(app).get(f"/kid/{a}").text

    # A plain note ends the riddle
    client.post("/parent/banner", data={"banner": "New", "riddle_chore_id": chore_id})
    client.post("/parent/banner", data={"banner": "Just a note"})
    client.post("/parent/complete-chore", data={"kid_id": b, "chore_id": chore_id})
    assert badge_count(b) == 0 and note() == "Just a note"
    client.post("/parent/banner", data={"clear": "1"})


def test_riddle_multiplier_decimals(client):
    from app import riddles

    for raw, value in (("2", 2), ("2.", 2), ("1.5", 1.5), ("1.25", 1.25), ("1.01", 1.01), ("10", 10), ("10.00", 10)):
        assert riddles.parse_multiplier(raw) == value
    for raw in ("1", "1.00", "0.5", "10.01", "1.255", "-2", "1e1", "nan", "1,5", "x"):
        with pytest.raises(ValueError):
            riddles.parse_multiplier(raw)
    assert [riddles.total_points(p, m) for p, m in ((20, 1.25), (5, 1.5), (5, 1.45), (5, 1.05), (50, 1.15), (20, 3), (0, 2.5))] \
        == [25, 8, 7, 6, 58, 60, 0]

    with _db() as db:
        kid, chore = models.Kid(name="Decimal"), models.Chore(name="Decimal chore", points=5)
        db.add_all([kid, chore])
        db.commit()
        kid_id, chore_id = kid.id, chore.id
    form = {"banner": "What is it?", "riddle_chore_id": chore_id}
    r = client.post("/parent/banner", data={**form, "riddle_multiplier": "1.255"}, follow_redirects=False)
    assert "error" in r.headers["location"]
    client.post("/parent/banner", data={**form, "riddle_multiplier": "2.5"})
    page = client.get("/parent").text
    assert 'name="riddle_multiplier" value="2.5"' in page and 'step="0.01"' in page

    def bonus():
        with _db() as db:
            return db.execute(select(models.ChoreCompletion).where(
                models.ChoreCompletion.id == select(models.Riddle.bonus_id).order_by(models.Riddle.id.desc()).limit(1).scalar_subquery()
            )).scalar_one()

    client.post("/parent/complete-chore", data={"kid_id": kid_id, "chore_id": chore_id})
    assert bonus().points_earned == 8 and bonus().note.endswith("×2.5")  # 12.5 -> 13 in all
    with _db() as db:
        first = db.execute(select(models.Riddle.completion_id).order_by(models.Riddle.id.desc()).limit(1)).scalar_one()
    client.post(f"/parent/adjust-completion/{first}", data={"new_points": "10"})
    assert bonus().points_earned == 15
    client.post("/parent/banner", data={"clear": "1"})


def test_templates_have_no_inline_scripts():
    """The Content-Security-Policy blocks them, so they would silently do nothing."""
    import re
    from pathlib import Path

    for page in (Path(__file__).parent.parent / "app" / "templates").glob("*.html"):
        html = page.read_text(encoding="utf-8")
        for tag in re.findall(r"<script[^>]*>", html):
            assert "src=" in tag or 'type="application/json"' in tag, (page.name, tag)
        assert not re.search(r"\son[a-z]+\s*=\s*[\"']|javascript:", html), page.name


def test_security_hardening(client):
    """v0.14.0 pentest fixes: headers, private docs, POST logout, revocable
    sessions, overflow ids, internet login cap, Secure cookie on https."""
    from app import auth

    r = client.get("/")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["x-frame-options"] == "SAMEORIGIN" and "frame-ancestors 'self'" in r.headers["content-security-policy"]
    embed = client.get("/embed/kids")
    assert "x-frame-options" not in embed.headers and "frame-ancestors" not in embed.headers["content-security-policy"]
    assert "script-src 'self';" in r.headers["content-security-policy"] and "script-src 'self';" in embed.headers["content-security-policy"]
    assert r.headers["cross-origin-opener-policy"] == r.headers["cross-origin-resource-policy"] == "same-origin"
    icon = client.get("/static/icons/icon-192.png")
    assert "cross-origin-resource-policy" not in embed.headers and "cross-origin-resource-policy" not in icon.headers
    assert client.get("/kid/99999999999999999999999").status_code == 404
    assert client.get("/redoc").status_code == 404

    client.post("/logout")
    assert client.get("/docs", follow_redirects=False).status_code == 303
    assert client.get("/openapi.json", follow_redirects=False).status_code == 303
    assert client.get("/logout").status_code == 405  # no cross-site logout links

    # Parent session is tied to the PIN: a PIN change ends it
    client.post("/login", data={"pin": "2468", "next": "/parent"})
    assert client.get("/parent", follow_redirects=False).status_code == 200
    assert client.get("/openapi.json").status_code == 200 and "Choremeleon API" in client.get("/docs").text
    os.environ["PARENT_PIN"] = "13579"
    try:
        assert client.get("/parent", follow_redirects=False).status_code == 303
    finally:
        os.environ["PARENT_PIN"] = "2468"
    assert client.get("/parent", follow_redirects=False).status_code == 200  # old PIN back: valid again

    # A copied cookie stops working after "Log out all devices"
    copied = dict(client.cookies)
    r = client.post("/parent/logout-everywhere", follow_redirects=False)
    assert r.headers["location"].startswith("/login")
    other = TestClient(app, cookies=copied)
    assert other.get("/parent", follow_redirects=False).status_code == 303
    client.post("/login", data={"pin": "2468", "next": "/parent"})
    assert client.get("/parent", follow_redirects=False).status_code == 200

    # Internet addresses share a failed-login budget; LAN never hits it
    assert auth.is_internet_ip("8.8.8.8") and not auth.is_internet_ip("10.40.2.5")
    assert not auth.is_internet_ip("172.30.0.95") and not auth.is_internet_ip("100.101.1.1")
    for i in range(auth._INTERNET_MAX_ATTEMPTS):
        auth.record_failed_attempt(f"login:203.0.113.{i}", "login:internet")
    assert auth.lockout_remaining("login:198.51.100.1", "login:internet") > 3000
    assert auth.lockout_remaining("login:10.40.2.5") == 0
    auth.clear_failed_attempts("login:internet")

    # Session cookie is Secure on https requests only
    https = TestClient(app, base_url="https://testserver")
    r = https.post("/login", data={"pin": "2468", "next": "/parent"}, follow_redirects=False)
    assert "secure" in r.headers["set-cookie"].lower()
    r = TestClient(app).post("/login", data={"pin": "2468", "next": "/parent"}, follow_redirects=False)
    assert "secure" not in r.headers["set-cookie"].lower()


def test_chore_sent_before_must_dos_waits(client, monkeypatch):
    from datetime import timedelta

    from app import notify, required

    alerts = []
    monkeypatch.setattr(notify, "alert_new_request", lambda *a: alerts.append(a[:3]))
    with _db() as db:
        kid = models.Kid(name="Early Bird")
        bike = models.Chore(name="Early bike ride", points=20)
        daily = models.Chore(name="Early daily", points=5, is_daily=True)
        db.add_all([kid, bike, daily])
        db.flush()
        must = models.RequiredChore(kid_id=kid.id, name="Dust", emoji="✨", days="0123456")
        db.add(must)
        db.commit()
        kid_id, bike_id, daily_id, must_id = kid.id, bike.id, daily.id, must.id

    def rows():
        with _db() as db:
            return [(c.chore_id, c.status, c.denial_reason) for c in db.execute(
                select(models.ChoreCompletion)
                .where(models.ChoreCompletion.kid_id == kid_id, models.ChoreCompletion.chore_id.in_([bike_id, daily_id]))
                .order_by(models.ChoreCompletion.id)).scalars()]

    def send(chore_id):
        return client.post(f"/kid/{kid_id}/request-chore", data={"chore_id": chore_id},
                           follow_redirects=False).headers["location"]

    # Saved, no alert, not in the approval list, and can't be sent twice or approved early
    assert "is+saved" in send(bike_id)
    assert "already+saved" in send(bike_id)
    assert "is+saved" in send(daily_id)
    assert "already+did" in send(daily_id)
    assert [r[1] for r in rows()] == ["waiting", "waiting"] and alerts == []
    page = client.get(f"/kid/{kid_id}")
    assert "Saved, waiting for your must-dos" in page.text and "data-held-popup" not in page.text
    assert "data-held-popup" in client.get(f"/kid/{kid_id}?held=1").text  # where sending a chore lands
    assert "Early bike ride" not in client.get("/parent").text.split("Pending chore approvals")[-1].split("</section>")[0] \
        or "Pending chore approvals" not in client.get("/parent").text
    assert "waiting for must-dos" in client.get("/parent/history").text
    with _db() as db:
        first = db.execute(select(models.ChoreCompletion.id).where(models.ChoreCompletion.kid_id == kid_id)
                           .order_by(models.ChoreCompletion.id)).scalars().first()
    r = client.post(f"/parent/approve-completion/{first}", follow_redirects=False)
    assert "Already+handled" in r.headers["location"]
    notify.waiting_tick()  # the background check leaves them alone while must-dos are open
    assert [r[1] for r in rows()] == ["waiting", "waiting"]

    # The last must-do sends both to the parent, with one alert each
    r = client.post(f"/kid/{kid_id}/must-do", data={"required_ids": [must_id]}, follow_redirects=False)
    assert "Sent+for+approval" in r.headers["location"]
    assert [r[1] for r in rows()] == ["pending", "pending"]
    assert alerts == [("Early Bird", "Early bike ride", "chore"), ("Early Bird", "Early daily", "chore")]
    notify.waiting_tick()
    assert len(alerts) == 2
    client.post(f"/parent/approve-completion/{first}")
    with _db() as db:
        assert db.get(models.ChoreCompletion, first).points_earned == 20

    # Must-dos not finished by the end of the day: dropped with a reason, no alert
    client.post(f"/parent/must-dos/{must_id}/toggle")
    send(bike_id)
    with _db() as db:
        late = db.execute(select(models.ChoreCompletion).where(
            models.ChoreCompletion.kid_id == kid_id, models.ChoreCompletion.status == "waiting")).scalar_one()
        late.completed_at -= timedelta(days=1)
        db.commit()
    client.post(f"/parent/must-dos/{must_id}/toggle")
    assert rows()[-1] == (bike_id, "denied", required.MISSED_REASON) and len(alerts) == 2

    # Removing the last must-do also opens the gate: the background check sends it
    client.post(f"/parent/must-dos/{must_id}/toggle")
    send(bike_id)
    client.post(f"/parent/must-dos/{must_id}/delete")
    notify.waiting_tick()
    assert rows()[-1][1] == "pending" and len(alerts) == 3


def test_must_dos_done_alerts_parent_once(client, monkeypatch):
    from datetime import datetime

    from app import notify

    sent = []
    partial = []
    monkeypatch.setattr(notify, "alert_must_dos_done", lambda *a: sent.append(a))
    monkeypatch.setattr(notify, "alert_must_dos_ticked", lambda *a: partial.append(a))
    with _db() as db:
        kid = models.Kid(name="Ticker")
        db.add(kid)
        db.flush()
        a = models.RequiredChore(kid_id=kid.id, name="Bed", emoji="🛏️", days="0123456", created_at=datetime(2000, 1, 1))
        b = models.RequiredChore(kid_id=kid.id, name="Teeth", emoji="🪥", days="0123456", created_at=datetime(2000, 1, 1))
        db.add_all([a, b])
        db.commit()
        kid_id, a_id, b_id = kid.id, a.id, b.id

    client.post(f"/kid/{kid_id}/must-do", data={"required_ids": [a_id]})
    assert sent == []  # one left: a progress alert, not the all-done one
    assert len(partial) == 1 and partial[0][:3] == ("Ticker", ["🛏️ Bed"], ["🪥 Teeth"])
    client.post(f"/kid/{kid_id}/must-do", data={"required_ids": [b_id]})
    assert len(sent) == 1 and sent[0][0] == "Ticker" and sent[0][1] == ["🛏️ Bed", "🪥 Teeth"]
    client.post(f"/kid/{kid_id}/must-do", data={"required_ids": [b_id]})  # already ticked
    assert len(sent) == 1 and len(partial) == 1


def test_log_file_rotates_by_size_and_day(tmp_path):
    import logging
    from datetime import date, timedelta

    from app import logfile

    h = logfile.SizeOrDailyRotatingFileHandler(str(tmp_path / "t.log"), max_bytes=200, backup_count=3)
    h.setFormatter(logging.Formatter("%(message)s"))
    rec = lambda msg: logging.LogRecord("t", logging.INFO, __file__, 1, msg, None, None)  # noqa: E731
    for i in range(30):
        h.emit(rec(f"line {i:02d} " + "x" * 20))
    names = sorted(p.name for p in tmp_path.iterdir())
    assert names == ["t.log", "t.log.1", "t.log.2", "t.log.3"]  # size rotation, only 3 kept
    h._day = date.today() - timedelta(days=1)  # pretend the file is from yesterday
    h.emit(rec("new day"))
    assert (tmp_path / "t.log").read_text().strip() == "new day"
    h.close()
    assert logfile.log_dir("/app/data/choremeleon.db").as_posix() == "/app/data/logs"


def test_timed_chore_needs_start_and_end(client, monkeypatch):
    from datetime import datetime, timezone
    from urllib.parse import parse_qs, urlsplit

    from app import achievements, notify, timed

    # Fixed clock: 4 PM (tests run in UTC)
    today = achievements.local_today()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(today.year, today.month, today.day, 16, 0, tzinfo=timezone.utc)

    real_parse = timed.parse_clock
    monkeypatch.setattr(timed, "datetime", Clock)
    assert real_parse("15:10") is not None and real_parse("") is None and real_parse("25:99") is None
    alerts = []
    monkeypatch.setattr(notify, "alert_new_request", lambda *a: alerts.append(a[:3]))
    for bad in ("0", "601", "abc", "2.5"):
        r = client.post("/parent/chores/add", data={"name": "Bad", "points": 5, "min_minutes": bad}, follow_redirects=False)
        assert "error=Minimum" in r.headers["location"]
    client.post("/parent/chores/add", data={"name": "Timed read", "points": 5, "min_minutes": "20"})
    client.post("/parent/chores/add", data={"name": "Timed bike", "points": 5})
    with _db() as db:
        kid, other = models.Kid(name="Tick"), models.Kid(name="Tock")
        db.add_all([kid, other])
        db.commit()
        kid_id, other_id = kid.id, other.id
        ids = {c.name: c.id for c in db.execute(select(models.Chore)).scalars()}
    read, bike = ids["Timed read"], ids["Timed bike"]
    client.post(f"/parent/chores/{bike}/edit", data={
        "name": "Timed bike", "points": 5, "description": "x", "category_id": 0, "is_active": "on", "min_minutes": "30"})
    page = client.get("/parent/chores").text
    assert "⏱️ 20 min" in page and "⏱️ 30 min" in page
    assert "At least 20 minutes" in client.get("/chores").text

    def send(start, end, chore=read, kid=kid_id):
        r = client.post(f"/kid/{kid}/request-chore", follow_redirects=False,
                        data={"chore_id": chore, "start_time": start, "end_time": end, "note": "ch. 3"})
        return {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}

    for start, end, why in [
        ("", "", "start time and the end time"), ("", "15:00", "start time."), ("15:00", "", "end time."),
        ("15:30", "15:00", "after the start"), ("15:00", "15:00", "after the start"),
        ("15:50", "16:30", "happened yet"), ("15:00", "15:12", "only 12 minutes. This chore needs at least 20, so 8 more"),
    ]:
        back = send(start, end)
        assert why in back["fix"] and back["chore_id"] == str(read) and back["note"] == "ch. 3"
        assert back.get("start_time", "") == start and back.get("end_time", "") == end
    with _db() as db:
        assert not db.execute(select(models.ChoreCompletion).where(models.ChoreCompletion.kid_id == kid_id)).first()
    r = client.get(f"/kid/{kid_id}", params=back)
    assert "data-timed-popup data-show" in r.text and 'value="15:12"' in r.text and "8 more to go" in r.text
    assert "data-timed-popup data-show" not in client.get(f"/kid/{kid_id}").text

    # Exactly the minimum is fine; back to back isn't an overlap, nor is another kid
    assert "msg" in send("15:00", "15:20")
    assert "msg" in send("15:20", "15:50", bike)
    assert "msg" in send("15:00", "15:30", bike, other_id)
    assert alerts[0] == ("Tick", "Timed read, 3:00 PM – 3:20 PM (20 min)", "chore")
    page = client.get("/parent").text
    assert "3:00 PM – 3:20 PM (20 min)" in page and "Same time as" not in page
    # Overlap: sent, but flagged for the parent on both
    assert "msg" in send("15:10", "15:35")
    assert "⚠️ Same time as Timed read 3:00 PM – 3:20 PM (20 min), Timed bike 3:20 PM – 3:50 PM (30 min)" in alerts[-1][1]
    assert client.get("/parent").text.count("Same time as") == 3
    assert client.get("/parent/history").text.count("Same time as") == 3
    assert "3:10 PM – 3:35 PM (25 min)" in client.get(f"/kid/{kid_id}").text
    with _db() as db:
        last = db.execute(select(models.ChoreCompletion).order_by(models.ChoreCompletion.id.desc())).scalars().first()
        assert last.started_at.hour == 15 and last.started_at.minute == 10
        last_id = last.id
    client.post(f"/parent/deny-completion/{last_id}", data={"reason": "no"})
    assert "Same time as" not in client.get("/parent").text


def test_timed_chore_keeps_times_while_waiting(client, monkeypatch):
    from datetime import timedelta

    from app import notify, timed

    alerts = []
    monkeypatch.setattr(notify, "alert_new_request", lambda *a: alerts.append(a[:3]))
    monkeypatch.setattr(timed, "_CLOCK_GRACE", timedelta(days=2))
    with _db() as db:
        kid, chore = models.Kid(name="Waity"), models.Chore(name="Timed wait", points=5, min_minutes=10)
        db.add_all([kid, chore])
        db.flush()
        must = models.RequiredChore(kid_id=kid.id, name="Dust", emoji="✨", days="0123456")
        db.add(must)
        db.commit()
        kid_id, chore_id, must_id = kid.id, chore.id, must.id
    r = client.post(f"/kid/{kid_id}/request-chore", follow_redirects=False,
                    data={"chore_id": chore_id, "start_time": "09:00", "end_time": "09:15"})
    assert "is+saved" in r.headers["location"] and not alerts
    r = client.post(f"/kid/{kid_id}/must-do", data={"required_ids": [must_id]}, follow_redirects=False)
    assert "approval%3A+Timed+wait." in r.headers["location"]
    assert alerts == [("Waity", "Timed wait, 9:00 AM – 9:15 AM (15 min)", "chore")]
    assert "9:00 AM – 9:15 AM (15 min)" in client.get("/parent").text
    # The digest has the times too
    with _db() as db:
        assert "Timed wait, 9:00 AM – 9:15 AM (15 min)" in str(notify.build_digest(db))


def test_bonus_points_are_spent_but_not_counted(client):
    from app import achievements, main, reading

    with _db() as db:
        kid = models.Kid(name="BonusKid")
        chore = models.Chore(name="Rake leaves", points=10)
        db.add_all([kid, chore])
        db.flush()
        # From before bonus points were kept apart: all of it counts.
        old = models.ChoreCompletion(kid_id=kid.id, chore_id=chore.id, points_earned=15)
        db.add(old)
        db.commit()
        kid_id, chore_id, old_id = kid.id, chore.id, old.id

    def totals():
        with _db() as db:
            row = next(r for r in main._leaderboard(db) if r["kid"].id == kid_id)
            return row["balance"], row["weekly_earned"], row["weekly_bonus"]

    def award(chore, points="", **more):
        r = client.post("/parent/complete-chore", data={"kid_id": kid_id, "chore_id": chore, "points_override": points, **more})
        with _db() as db:
            return r.text, db.execute(select(func.max(models.ChoreCompletion.id)).where(
                models.ChoreCompletion.kid_id == kid_id)).scalar_one()

    assert totals() == (15, 15, 0)
    page, raised = award(chore_id, "30")
    assert "20 of them are bonus" in page
    assert totals() == (45, 25, 20)
    award(chore_id, "4")  # less than it is worth: counts as given
    assert totals() == (49, 29, 20)
    client.post("/parent/points/add", data={"kid_id": kid_id, "points": "5"})
    assert totals() == (54, 34, 20)  # points a parent adds count in full
    client.post(f"/parent/adjust-completion/{raised}", data={"new_points": "8"})
    assert totals() == (32, 32, 0)
    client.post(f"/parent/adjust-completion/{old_id}", data={"new_points": "18"})  # only the raise is bonus
    assert totals() == (35, 32, 3)
    client.post(f"/parent/adjust-completion/{old_id}", data={"new_points": "18", "count_extra": "on"})
    assert totals() == (35, 35, 0)
    client.post(f"/parent/undo-completion/{raised}")
    assert totals() == (27, 27, 0)
    page, _ = award(chore_id, "15", count_extra="on")
    assert "of them are bonus" not in page and totals() == (42, 42, 0)
    award(chore_id, "18")
    assert totals() == (60, 52, 8)
    parent = client.get("/parent").text
    assert "Count the extra too" in parent and "Count the extra too" in client.get("/parent/history").text
    page = client.get(f"/kid/{kid_id}").text
    assert "Bonus points are yours to spend" in page and "(all bonus)" in page and "badge-count-up" in page
    bonus = totals()[2]  # opening the page paid badge rewards, which are bonus too
    assert totals()[1] == 52 and bonus > 8 and f"+{bonus} bonus" in client.get("/").text
    # A chore that is only bonus doesn't make a day count as a chore day.
    bonus_only = models.ChoreCompletion(
        points_earned=5, base_points=0, status=models.STATUS_APPROVED, completed_at=reading._utcnow())
    assert achievements.done_days([bonus_only]) == set()


def test_champion_badge_follows_the_board(client):
    from datetime import timedelta

    from app import achievements, badges, notify

    with _db() as db:
        first, second = models.Kid(name="NetFirst"), models.Kid(name="GrossFirst")
        chore = models.Chore(name="Champion chore", points=9000)
        db.add_all([first, second, chore])
        db.flush()
        start, _ = achievements.week_bounds(achievements.local_today() - timedelta(days=7))
        for kid, pts in ((first, 8000), (second, 9000)):
            db.add(models.ChoreCompletion(kid_id=kid.id, chore_id=chore.id, points_earned=pts, base_points=9000,
                                          completed_at=start + timedelta(hours=9)))
        db.add(models.Deduction(kid_id=second.id, points=-2000, category="x", created_at=start + timedelta(hours=10)))
        notify.set_setting(db, "badges_weekly_settled", "")
        db.commit()
        won = {b.kid_id for b in badges.sync_all(db) if b.badge_key == "champion_of_week" and b.period == achievements.to_local_date(start).isoformat()}
        assert first.id in won and second.id not in won


def test_add_points_is_not_a_chore(client):
    from app import achievements, main

    with _db() as db:
        kid = models.Kid(name="GiftKid")
        db.add(kid)
        db.commit()
        kid_id = kid.id

    def add(points, reason=""):
        return client.post("/parent/points/add", follow_redirects=False,
                           data={"kid_id": kid_id, "points": points, "reason": reason}).headers["location"]

    def row():
        with _db() as db:
            r = next(r for r in main._leaderboard(db) if r["kid"].id == kid_id)
            return r["balance"], r["weekly_earned"], r["weekly_bonus"]

    assert "error=" in add("0") and "error=" in add("-5") and "error=" in add("x")
    assert "Added+7+points" in add("7", "Shared the last cookie")
    client.post("/parent/deductions/add", data={"kid_id": kid_id, "points": "2", "reason": "Slammed the door"})
    assert row() == (5, 7, 0)
    with _db() as db:
        rows = list(db.execute(select(models.ChoreCompletion).where(models.ChoreCompletion.kid_id == kid_id)).scalars())
        assert achievements.done_days(rows) == set()
        progress = {}
        achievements.badge_earn_times(rows, [], [], rows[0].completed_at, progress)
        assert progress["half_century"] == (7, 50) and progress["helper"][0] == 0
        gift_id = rows[0].id
    # Both show in the parent's and the kid's history; the helper chore is no chore.
    for page in (client.get("/parent/history").text, client.get(f"/kid/{kid_id}").text):
        assert "Shared the last cookie" in page and "Slammed the door" in page
    assert achievements.PARENT_POINTS_CHORE not in client.get("/parent/chores").text
    client.post(f"/parent/adjust-completion/{gift_id}", data={"new_points": "9"})
    assert row() == (7, 9, 0)
    client.post(f"/parent/undo-completion/{gift_id}")
    assert row() == (-2, 0, 0)


def test_old_parent_bonus_chore_is_hidden_and_keeps_counting(client):
    from sqlalchemy import text

    from app import achievements
    from app.database import _run_light_migrations

    with _db() as db:
        kid, chore = models.Kid(name="OldGift"), models.Chore(name=achievements.OLD_PARENT_CHORE, points=1)
        db.add_all([kid, chore])
        db.flush()
        db.add(models.ChoreCompletion(kid_id=kid.id, chore_id=chore.id, points_earned=20, note="old gift"))
        db.execute(text("UPDATE chores SET is_award = 1 WHERE id = :i"), {"i": chore.id})
        db.commit()
        kid_id, chore_id = kid.id, chore.id
    _run_light_migrations()
    with _db() as db:
        chore = db.get(models.Chore, chore_id)
        assert chore.is_system and not chore.is_active
        rows = list(db.execute(select(models.ChoreCompletion).where(models.ChoreCompletion.kid_id == kid_id)).scalars())
        assert achievements._kind(rows[0]) == "chore" and len(achievements.done_days(rows)) == 1
    assert achievements.OLD_PARENT_CHORE not in client.get("/parent/chores").text
    assert "old gift" in client.get("/parent/history").text


def test_weekly_cap_on_quiz_points(client):
    from datetime import timedelta

    from app import achievements, reading

    with _db() as db:
        kid = models.Kid(name="CapKid")
        db.add(kid)
        db.flush()
        attempts = []
        for n in range(3):
            book = models.Book(title=f"Cap book {n}", ar_points=3.0, ar_level=3.0)  # 30 points
            quiz = models.Quiz(book=book)
            attempt = models.QuizAttempt(kid=kid, quiz=quiz, correct=1, total=1)
            db.add_all([book, quiz, attempt])
            attempts.append(attempt)
        db.flush()
        full = reading.quiz_points(attempts[0].quiz.book, kid)
        cap = full + 5
        # Last week's quiz points don't use up this week's limit.
        start, _ = achievements.week_bounds()
        db.add(models.ChoreCompletion(kid_id=kid.id, chore_id=reading.quiz_chore(db).id, points_earned=500,
                                      base_points=500, completed_at=start - timedelta(hours=1)))
        db.commit()
        form = {"name": "CapKid", "color": kid.color, "avatar_emoji": kid.avatar_emoji}
        kid_id = kid.id
        assert reading.quiz_cap_status(db, kid) is None
        for bad in ("-1", "x"):
            assert "error" in client.post(f"/parent/kids/{kid_id}/edit", data={**form, "quiz_week_cap": bad},
                                          follow_redirects=False).headers["location"]
        client.post(f"/parent/kids/{kid_id}/edit", data={**form, "quiz_week_cap": str(cap)})
        db.expire_all()
        assert kid.quiz_week_cap == cap
        assert [reading.award_points(db, a) for a in attempts] == [full] * 3  # always paid in full
        db.commit()
        rows = [c for c in kid.completions if achievements._utc(c.completed_at) >= start]
        assert sorted(achievements.counted_points(c) for c in rows) == [0, 5, full]
        assert "bonus points: yours to spend" in reading.quiz_cap_status(db, kid)["message"]


def test_must_do_week_calendar(client):
    from datetime import date, datetime, timedelta, timezone

    from app import achievements, required

    today = achievements.local_today()
    monday = achievements.start_of_week()
    last = monday - timedelta(days=7)
    with _db() as db:
        kid = models.Kid(name="Calendar Kid")
        db.add(kid)
        db.flush()
        old = datetime.combine(last + timedelta(days=1), datetime.min.time(), tzinfo=timezone.utc) + timedelta(hours=20)
        daily = models.RequiredChore(kid_id=kid.id, name="Feed the lizard", emoji="🦎", days="0123456", created_at=old)
        paused = models.RequiredChore(kid_id=kid.id, name="Old one", emoji="🧹", days="2", created_at=old, is_active=False)
        db.add_all([daily, paused])
        db.flush()
        db.add(models.RequiredCheck(required_chore_id=daily.id, day=last + timedelta(days=3)))
        db.add(models.RequiredCheck(required_chore_id=paused.id, day=last + timedelta(days=2)))
        db.commit()
        cal = required.week_calendar(db, [kid], last)
        states = [[(c.name, s) for c, s in d["kids"][0]["items"]] for d in cal]
        assert [d["name"] for d in cal] == required.WEEKDAYS
        assert states[0] == []  # not created yet
        assert states[1] == [("Feed the lizard", "missed")]
        assert states[2] == [("Feed the lizard", "missed"), ("Old one", "done")]  # paused, but was ticked
        assert states[3] == [("Feed the lizard", "done")]
        now = required.week_calendar(db, [kid], monday)
        assert now[today.weekday()]["is_today"] and now[today.weekday()]["kids"][0]["items"][0][1] == "left"
        assert all(d["kids"][0]["items"][0][1] == "later" for d in now[today.weekday() + 1:])
    assert required.week_from_query((last + timedelta(days=4)).isoformat()) == last
    assert required.week_from_query("nope") == required.week_from_query("") == monday
    assert required.week_from_query("9999-12-31") == monday + timedelta(days=7)
    assert required.week_from_query("0001-01-01") == date(1, 1, 1)
    for q in ("", f"?week={last}", "?week=nope", "?week=0001-01-01", "?week=9999-12-31"):
        page = client.get(f"/parent/must-dos{q}")
        assert page.status_code == 200 and "Week calendar" in page.text and page.text.count('class="mdw-day') == 7


def test_must_do_one_day_changes(client):
    from datetime import datetime, timedelta

    from app import achievements, payday, required

    today = achievements.local_today()
    tomorrow = today + timedelta(days=1)
    with _db() as db:
        kid, other_kid = models.Kid(name="Swap Kid"), models.Kid(name="Other Swap Kid")
        db.add_all([kid, other_kid])
        db.flush()
        old = datetime(2026, 1, 1)
        koda = models.RequiredChore(kid_id=kid.id, name="Brush dog", days="0123456", created_at=old)
        vac = models.RequiredChore(kid_id=kid.id, name="Vacuum", days="0123456", is_active=False, created_at=old)
        theirs = models.RequiredChore(kid_id=other_kid.id, name="Theirs", days="0123456", created_at=old)
        db.add_all([koda, vac, theirs])
        db.commit()
        kid_id, koda_id, vac_id, theirs_id = kid.id, koda.id, vac.id, theirs.id

    def change(action, day=tomorrow, **data):
        r = client.post("/parent/must-dos/day", data={"action": action, "day": str(day), "kid_id": kid_id, **data},
                        follow_redirects=False)
        assert r.status_code == 303
        return r.headers["location"]

    def names(day):
        with _db() as db:
            return [c.name for c, _ in required.todays_list(db, kid_id, day)]

    # Swap for a paused must-do, tomorrow only
    page = client.get(f"/parent/must-dos?day={tomorrow}&kid={kid_id}&chore={koda_id}").text
    assert "Skip just this day" in page and "Swap just this day" in page
    assert "instead+of" in change("swap", chore_id=koda_id, other_id=vac_id)
    assert names(tomorrow) == ["Vacuum"] and names(today) == names(tomorrow + timedelta(days=7)) == ["Brush dog"]
    page = client.get(f"/parent/must-dos?week={tomorrow}").text
    assert "mdw-skipped" in page and "1×" in page
    assert "Put it back" in client.get(f"/parent/must-dos?day={tomorrow}&kid={kid_id}&chore={koda_id}").text
    # Undo both halves: no changes left over
    change("back", chore_id=koda_id)
    change("skip", chore_id=vac_id)
    assert names(tomorrow) == ["Brush dog"]
    with _db() as db:
        assert not payday.day_changes(db, today, tomorrow)

    # A typed one-day must-do goes away again when it's taken off; same names are reused
    change("add", new_name="Clean garage", new_emoji="🚗")
    assert names(tomorrow) == ["Brush dog", "Clean garage"]
    assert "error" in change("add", new_name="clean  GARAGE")
    with _db() as db:
        garage = db.execute(select(models.RequiredChore).where(models.RequiredChore.name == "Clean garage")).scalar_one()
        garage_id = garage.id
    change("skip", chore_id=garage_id)
    with _db() as db:
        assert db.get(models.RequiredChore, garage_id) is None

    # Refused: past days, too far ahead, another kid's must-do, nothing picked, bad input
    for loc in (change("skip", day=today - timedelta(days=1), chore_id=koda_id),
                change("skip", day=today + timedelta(days=30), chore_id=koda_id),
                change("skip", chore_id=theirs_id), change("add", other_id=theirs_id), change("add"),
                change("skip", day="nope", chore_id=koda_id), change("boom", chore_id=koda_id)):
        assert "error=" in loc
    assert names(tomorrow) == ["Brush dog"]
    for q in ("day=nope&kid=1", f"day={tomorrow}&kid=99999", f"day={tomorrow}&kid={kid_id}&chore={theirs_id}"):
        assert 'id="change"' not in client.get(f"/parent/must-dos?{q}").text

    # Skipping today's last one opens the gate and sends the saved chore; ticked ones can't be skipped
    with _db() as db:
        chore = models.Chore(name="Swap gate chore", points=5)
        db.add(chore)
        db.commit()
        chore_id = chore.id
    client.post(f"/kid/{kid_id}/request-chore", data={"chore_id": chore_id})
    assert "Sent+for+approval" in change("skip", day=today, chore_id=koda_id)
    with _db() as db:
        assert required.gate_open(db, kid_id)
    change("back", day=today, chore_id=koda_id)
    client.post(f"/parent/must-dos/{koda_id}/toggle")
    assert "Untick" in change("skip", day=today, chore_id=koda_id)

    # Payday: a skipped day isn't missed, an added paused one counts
    past = today - timedelta(days=3)
    with _db() as db:
        chores = [db.get(models.RequiredChore, i) for i in (koda_id, vac_id)]
        assert payday._day_missed(db, chores, past) is True
        db.add(models.RequiredDayChange(required_chore_id=koda_id, day=past, action="skip"))
        db.commit()
        assert payday._day_missed(db, chores, past) is None
        db.add(models.RequiredDayChange(required_chore_id=vac_id, day=past, action="add"))
        db.commit()
        assert payday._day_missed(db, chores, past) is True
        db.add(models.RequiredCheck(required_chore_id=vac_id, day=past))
        db.commit()
        assert payday._day_missed(db, chores, past) is False

    # Deleting a must-do clears its ticks and changes
    client.post(f"/parent/must-dos/{vac_id}/delete")
    with _db() as db:
        for table in (models.RequiredCheck, models.RequiredDayChange):
            assert not db.execute(select(table).where(table.required_chore_id == vac_id)).first()


def test_blank_description_saves(client):
    """A blank box arrives as a missing field; the description is optional, so that must save."""
    with _db() as db:
        chore = models.Chore(name="Blank chore", points=3, description="old")
        reward = models.Reward(name="Blank reward", cost=3, description="old", emoji="🎁")
        db.add_all([chore, reward])
        db.commit()
        chore_id, reward_id = chore.id, reward.id
    r = client.post(f"/parent/chores/{chore_id}/edit", follow_redirects=False, data={
        "name": "Blank chore", "points": 7, "description": "", "category_id": 0, "min_minutes": "", "is_active": "on"})
    assert r.status_code == 303 and "Updated" in r.headers["location"]
    r = client.post(f"/parent/rewards/{reward_id}/edit", follow_redirects=False, data={
        "name": "Blank reward", "cost": 8, "description": "", "emoji": "🎁", "is_active": "on"})
    assert r.status_code == 303 and "Updated" in r.headers["location"]
    r = client.post("/parent/adjust-completion/999999", data={"new_points": ""}, follow_redirects=False)
    assert r.status_code == 303 and "error=" in r.headers["location"]
    with _db() as db:
        chore, reward = db.get(models.Chore, chore_id), db.get(models.Reward, reward_id)
        assert (chore.points, chore.description, reward.cost, reward.description) == (7, "", 8, "")
        db.delete(chore)
        db.delete(reward)
        db.commit()
