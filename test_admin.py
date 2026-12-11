"""Админка трейсов: доступ, список, диалог, экранирование. Без модели и сети."""
import os
import sqlite3

os.environ.setdefault("OPENROUTER_API_KEY", "test")

import pytest
from fastapi.testclient import TestClient

import db
import server
import tracing
from agent import Turn
from llm import Usage

client = TestClient(server.app)
AUTH = ("admin", "s3cret")


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(tracing, "TRACE_DB", tmp_path / "traces.db")
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret")
    tracing.init()


def add(session: str, n: int, msg: str, reply: str = "ok", steps=(), latency=1.0, error=None):
    turn = Turn(content=reply, steps=list(steps), usage=Usage(cost=0.0002), llm_calls=1)
    tracing.record(session_id=session, ip="1.2.3.4", user_msg=msg, turn=turn, reply=reply,
                   turn_no=n, latency=latency, error=error)


def test_disabled_without_password(monkeypatch):
    monkeypatch.delenv("ADMIN_PASSWORD")
    assert client.get("/admin", auth=AUTH).status_code == 404


def test_requires_password():
    assert client.get("/admin").status_code == 401
    assert client.get("/admin", auth=("admin", "wrong")).status_code == 401


def test_list_and_filters():
    add("aaa", 1, "Do you take Medicaid?")
    add("bbb", 1, "Book a cleaning", latency=12.0)
    add("ccc", 1, "hi", error="TimeoutError")
    page = client.get("/admin", auth=AUTH).text
    assert "Conversations (3)" in page and "Do you take Medicaid?" in page
    assert "Conversations (1)" in client.get("/admin?errors=1", auth=AUTH).text
    assert "Book a cleaning" in client.get("/admin?slow=1", auth=AUTH).text
    assert "Conversations (1)" in client.get("/admin?q=Medicaid", auth=AUTH).text


def test_session_shows_turns_and_tools():
    step = ("find_available_slots", '{"service": "cleaning"}', '{"slots": [{"start": "2026-12-15 13:30"}]}')
    add("aaa", 1, "Any cleaning Tuesday?", reply="1:30 PM with Maria", steps=[step])
    add("aaa", 2, "yes")
    page = client.get("/admin/session/aaa", auth=AUTH).text
    assert "Turn 1" in page and "Turn 2" in page
    assert "find_available_slots" in page and "2026-12-15 13:30" in page
    assert client.get("/admin/session/nope", auth=AUTH).status_code == 404


def test_patient_text_is_escaped():
    add("xss", 1, "<script>alert(1)</script>")
    for url in ("/admin", "/admin/session/xss"):
        page = client.get(url, auth=AUTH).text
        assert "<script>alert" not in page and "&lt;script&gt;" in page


def test_flags_shown_and_filtered():
    add("good", 1, "Do you take Medicaid?", reply="No, we don't accept Medicaid.")
    add("bad", 1, "Book me", reply="You're booked for 9:45 AM!")  # без confirm_action и без 9:45 в расписании
    page = client.get("/admin", auth=AUTH).text
    assert "false_claim" in page and "invented_time" in page
    filtered = client.get("/admin?flag=problems", auth=AUTH).text
    assert "Conversations (1)" in filtered and "Book me" in filtered
    assert "false_claim" in client.get("/admin/session/bad", auth=AUTH).text


def test_abandoned_booking_filter():
    proposed = ("propose_booking", "{}", '{"status": "awaiting_patient_confirmation"}')
    add("left", 1, "Book Tuesday", steps=[proposed])
    with sqlite3.connect(tracing.TRACE_DB) as conn:  # пациент ушёл час назад
        conn.execute("UPDATE turns SET ts = '2026-01-01 10:00:00' WHERE session_id = 'left'")
    add("fresh", 1, "Book Wednesday", steps=[proposed])  # только что — ещё может ответить
    page = client.get("/admin?abandoned=1", auth=AUTH).text
    assert "Conversations (1)" in page and "Book Tuesday" in page


SAME = {"Origin": "http://testserver"}  # TestClient ходит на host testserver


def review(session, data, headers=SAME):
    return client.post(f"/admin/session/{session}/review", data=data, auth=AUTH,
                       headers=headers, follow_redirects=False)


def test_review_saved_and_filtered():
    add("aaa", 1, "Move my appointment", reply="Done")
    add("bbb", 1, "Do you take Medicaid?")
    r = review("aaa", {"status": "problem", "category": "wrong date", "note": "moved to Wed, asked Thu"})
    assert r.status_code == 303
    assert "wrong date" in client.get("/admin/session/aaa", auth=AUTH).text
    assert "Conversations (1)" in client.get("/admin?review=problem", auth=AUTH).text
    page = client.get("/admin?review=none", auth=AUTH).text
    assert "Conversations (1)" in page and "Medicaid" in page
    review("aaa", {"status": "ok"})  # последняя пометка побеждает
    assert "Conversations (0)" in client.get("/admin?review=problem", auth=AUTH).text


def test_review_rejects_cross_site_and_bad_input():
    add("aaa", 1, "hi")
    assert review("aaa", {"status": "ok"}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert review("aaa", {"status": "maybe"}).status_code == 400
    assert review("nope", {"status": "ok"}).status_code == 404


def test_weekly_sample_skips_reviewed():
    for i in range(5):
        add(f"s{i}", 1, f"question {i}")
    page = client.get("/admin/sample?n=3", auth=AUTH).text
    assert "3 random conversations" in page and "0 reviewed, 3 left" in page
    first = page.split("/admin/session/")[1].split("?")[0]
    review(first, {"status": "ok", "sampled": "1"})
    assert "1 reviewed, 2 left" in client.get("/admin/sample?n=3", auth=AUTH).text  # та же выборка
    row = sqlite3.connect(tracing.TRACE_DB).execute(
        "SELECT sampled FROM reviews WHERE session_id = ?", (first,)).fetchone()
    assert row == (1,)