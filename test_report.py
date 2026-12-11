"""Месячная сводка и стирание текста по сроку хранения (этап 6e)."""
import os

os.environ.setdefault("OPENROUTER_API_KEY", "test")

import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

import report
import server
import tracing
from agent import Turn
from llm import Usage

client = TestClient(server.app)
AUTH = ("admin", "s3cret")
BOOKED = ("confirm_action", "{}", '{"status": "confirmed", "service": "cleaning"}')
PROPOSED = ("propose_booking", "{}", '{"status": "awaiting_patient_confirmation"}')


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(tracing, "TRACE_DB", tmp_path / "traces.db")
    monkeypatch.setenv("ADMIN_PASSWORD", "s3cret")
    tracing.init()


def add(session, ts, msg="hi", steps=(), cost=0.001):
    tracing.record(session_id=session, ip="1", user_msg=msg, reply="ok", turn_no=1, latency=2.0,
                   turn=Turn("ok", list(steps), Usage(cost=cost), 1))
    with sqlite3.connect(tracing.TRACE_DB) as conn:
        conn.execute("UPDATE turns SET ts = ? WHERE session_id = ?", (ts, session))


def test_monthly_numbers():
    add("a", "2026-11-03 10:00:00", steps=[PROPOSED, BOOKED])   # вторник, рабочее время
    add("b", "2026-11-03 21:30:00", steps=[PROPOSED])            # вечер, запись брошена
    add("c", "2026-11-08 11:00:00")                              # воскресенье — клиника закрыта
    add("d", "2026-10-30 10:00:00", steps=[BOOKED])              # другой месяц
    r = report.build("2026-11")
    assert r["conversations"] == 3 and r["booked"] == 1 and r["abandoned"] == 1
    assert r["after_hours"] == 2
    assert r["by_service"] == {"cleaning": 1}
    assert r["cost"] == pytest.approx(0.003)


def test_sample_rate_uses_only_sampled_reviews():
    for s in "abcd":
        add(s, "2026-11-03 10:00:00")
    with sqlite3.connect(tracing.TRACE_DB) as conn:
        conn.executemany("INSERT INTO reviews VALUES (?, ?, ?, NULL, ?, '2026-11-04 10:00:00')", [
            ("a", "problem", "wrong date", 1), ("b", "ok", None, 1),
            ("c", "problem", "wrong date", 0), ("d", "problem", "medical advice", 0)])
    r = report.build("2026-11")
    assert (r["sample_problems"], r["sample_reviewed"]) == (1, 2)   # флагнутые не искажают оценку
    assert r["review_problems"]["wrong date"] == 2


def test_redaction_keeps_numbers_and_removes_text():
    add("a", "2026-11-03 10:00:00", msg="I'm John Smith", steps=[PROPOSED, BOOKED])
    with sqlite3.connect(tracing.TRACE_DB) as conn:
        conn.execute("INSERT INTO reviews VALUES ('a', 'ok', NULL, 'patient John', 0, '2026-11-04')")
        tracing.redact(conn, "2026-12-01")
        row = conn.execute("SELECT user_msg, reply, steps, events, redacted FROM turns").fetchone()
        note = conn.execute("SELECT note FROM reviews").fetchone()[0]
    assert row[:3] == ("", "", "[]") and row[4] == 1 and note is None
    assert "booked" in json.loads(row[3])
    assert tracing.reflag() == 0                       # стёртые ходы не пересчитываются
    assert report.build("2026-11")["booked"] == 1      # сводка за старый месяц всё ещё верна
    assert client.get("/admin/session/a/export", auth=AUTH).status_code == 410


def test_report_page_client_version_hides_internal():
    add("a", "2026-11-03 10:00:00", steps=[PROPOSED, BOOKED])
    full = client.get("/admin/report?month=2026-11", auth=AUTH).text
    assert "appointments booked" in full and "Internal" in full
    short = client.get("/admin/report?month=2026-11&client=1", auth=AUTH).text
    assert "appointments booked" in short and "Internal" not in short and "cost" not in short
    assert client.get("/admin/report?month=nov", auth=AUTH).status_code == 400