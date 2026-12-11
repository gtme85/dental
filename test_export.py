"""Экспорт диалога в сценарий (этап 6d): анонимизация и валидный Python."""
import json
import sqlite3

import export
import scenarios


def rows(*turns):
    """turns: (user_msg, reply, steps)."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.execute("CREATE TABLE t (session_id, ts, turn_no, prompt_version, user_msg, reply, steps, flags)")
    for i, (u, r, s) in enumerate(turns, 1):
        conn.execute("INSERT INTO t VALUES ('abcdef123456', '2026-12-11 10:00:00', ?, 'v1', ?, ?, ?, '[]')",
                     (i, u, r, json.dumps(s)))
    return conn.execute("SELECT * FROM t ORDER BY turn_no").fetchall()


BOOK = {"tool": "propose_booking",
        "args": {"patient_name": "Lloyd Brooks", "patient_phone": "***-***-5864"}, "result": {}}
FIND = {"tool": "find_my_appointments", "args": {"last_name": "Brooks"}, "result": {}}


def test_names_and_phones_replaced_consistently():
    text = export.to_scenario(rows(
        ("Lloyd Brooks, ***-***-5864", "Booked for Lloyd Brooks", [BOOK]),
        ("Move it. Brooks, ***-***-5864", "Found it", [FIND])))
    assert "Lloyd" not in text and "5864" not in text
    assert text.count("512-555-0150") >= 2          # один и тот же телефон -> один выдуманный
    assert "Alex Morgan" in text and "Move it. Morgan" in text  # фамилия того же человека
    assert "seed_appointment" in text               # была существующая запись


def test_export_is_valid_python_and_loads():
    text = export.to_scenario(rows(("Can I come on Dec 15 at 3pm?", "Sure", [])))
    assert "absolute date" in text
    env = vars(scenarios).copy()
    exec("PROD = [\n" + text + "]", env)
    sc = env["PROD"][0]
    assert sc["id"] == "prod_20261211_abcdef" and sc["tags"] == ["prod"]
    assert sc["turns"][0]["user"] == "Can I come on Dec 15 at 3pm?"


def test_prod_scenarios_are_registered():
    assert all(s in scenarios.SCENARIOS for s in scenarios.PROD)
    assert all(s["id"] in scenarios.BY_ID for s in scenarios.PROD)