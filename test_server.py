"""Тесты HTTP-слоя без сети: вместо модели — заглушка, которая считает сообщения пациента."""
import os

os.environ.setdefault("OPENROUTER_API_KEY", "test")  # server создаёт LLM при импорте

import pytest
from fastapi.testclient import TestClient

import json
import sqlite3

import db
import server
import tracing
from llm import Response


class FakeLLM:
    def generate(self, messages, tools=None):
        n_user = sum(m["role"] == "user" for m in messages)
        return Response(content=f"reply to message #{n_user}",
                        raw_message={"role": "assistant", "content": "ok"})


class BrokenLLM:
    def generate(self, messages, tools=None):
        raise TimeoutError("provider is down")


@pytest.fixture(autouse=True)
def setup(tmp_path, monkeypatch):
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    db.init_db(days_ahead=0)
    monkeypatch.setattr(tracing, "TRACE_DB", tmp_path / "traces.db")
    # номера клиники берутся из clinic_info.md; фиксируем их, чтобы тест не зависел от файла
    monkeypatch.setattr(tracing, "CLINIC_PHONES", {"5125550142", "5125550199"})
    tracing.init()
    monkeypatch.setattr(server, "llm", FakeLLM())
    server._sessions.clear()
    server._hits.clear()
    server._spend.update(day=None, usd=0.0)


client = TestClient(server.app)


def test_session_keeps_history():
    r1 = client.post("/v1/chat", json={"message": "hi"}).json()
    r2 = client.post("/v1/chat", json={"session_id": r1["session_id"], "message": "again"}).json()
    assert r1["reply"] == "reply to message #1"
    assert r2["reply"] == "reply to message #2"  # тот же агент, история сохранилась
    assert r2["session_id"] == r1["session_id"]


def test_sessions_are_isolated():
    a = client.post("/v1/chat", json={"message": "hi"}).json()
    b = client.post("/v1/chat", json={"message": "hi"}).json()
    assert a["session_id"] != b["session_id"]
    assert b["reply"] == "reply to message #1"


def test_unknown_session_gets_new_one():
    r = client.post("/v1/chat", json={"session_id": "expired", "message": "hi"}).json()
    assert r["session_id"] != "expired"


def test_message_too_long_rejected():
    r = client.post("/v1/chat", json={"message": "x" * (server.MAX_MESSAGE_LEN + 1)})
    assert r.status_code == 422


def test_llm_failure_returns_fallback(monkeypatch):
    monkeypatch.setattr(server, "llm", BrokenLLM())
    r = client.post("/v1/chat", json={"message": "hi"})
    assert r.status_code == 200
    assert r.json()["reply"] == server.FALLBACK_REPLY


def test_rate_limit_per_minute(monkeypatch):
    monkeypatch.setattr(server, "RATE_PER_MINUTE", 3)
    codes = [client.post("/v1/chat", json={"message": "hi"}).status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]


def test_sessions_per_ip_limited(monkeypatch):
    monkeypatch.setattr(server, "MAX_SESSIONS_PER_IP", 2)
    codes = [client.post("/v1/chat", json={"message": "hi"}).status_code for _ in range(3)]
    assert codes == [200, 200, 429]  # каждый запрос без session_id открывает новую сессию


def test_budget_exhausted_skips_model(monkeypatch):
    monkeypatch.setattr(server, "DAILY_BUDGET_USD", 0)
    monkeypatch.setattr(server, "llm", BrokenLLM())  # если бы модель вызвалась — был бы лог ошибки
    r = client.post("/v1/chat", json={"message": "hi"}).json()
    assert r["reply"] == server.FALLBACK_REPLY
    assert server._sessions[r["session_id"]]["agent"].session.turn == 0  # агент не запускался


def test_chat_page_served():
    r = client.get("/")
    assert r.status_code == 200 and "/v1/chat" in r.text


def traces() -> list[dict]:
    conn = sqlite3.connect(tracing.TRACE_DB)
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute("SELECT * FROM turns ORDER BY id")]


def test_turns_are_traced_with_masked_phone():
    r = client.post("/v1/chat", json={"message": "I'm Anna Lee, 512-555-0102"}).json()
    client.post("/v1/chat", json={"session_id": r["session_id"], "message": "thanks"})
    rows = traces()
    assert [t["turn_no"] for t in rows] == [1, 2]
    assert rows[0]["user_msg"] == "I'm Anna Lee, ***-***-0102"
    assert rows[0]["session_id"] == r["session_id"] and rows[0]["error"] is None
    assert json.loads(rows[0]["steps"]) == []


def test_failed_turn_is_traced(monkeypatch):
    monkeypatch.setattr(server, "llm", BrokenLLM())
    client.post("/v1/chat", json={"message": "hi"})
    row = traces()[0]
    assert row["error"] == "TimeoutError" and row["reply"] == server.FALLBACK_REPLY


def test_mask_tool_results():
    assert tracing.mask('{"patient_phone": "5125550101"}') == '{"patient_phone": "***-***-0101"}'
    assert tracing.mask("2026-12-15 14:00") == "2026-12-15 14:00"  # даты не трогаем
    assert tracing.mask("my cell 674-485-98-98") == "my cell ***-***-9898"
    assert tracing.mask("call (512) 555-0142") == "call (512) 555-0142"  # номер клиники публичный