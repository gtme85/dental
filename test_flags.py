"""Автофлаги и события (этап 6b). Без модели и сети."""
import json
import sqlite3

import flags
import tracing

SLOTS = {"tool": "find_available_slots", "args": {},
         "result": {"slots": [{"start": "2026-12-15 13:30"}]}}
BOOKED = {"tool": "confirm_action", "args": {}, "result": {"status": "confirmed"}}


def run(reply, user="Any cleaning next Tuesday?", steps=(), known=frozenset(), prev=None, **kw):
    params = dict(latency=1.0, fallbacks=0, error=None) | kw
    known = set(known) | flags.times_from(json.dumps(list(steps))) | flags.times_from(user)
    return flags.compute(user_msg=user, reply=reply, steps=list(steps), known_times=known,
                         prev_user_msg=prev, **params)


def test_clean_turn_has_no_flags():
    assert run("Tuesday at 1:30 PM with Maria Lopez. Want it?", steps=[SLOTS]) == []


def test_invented_time():
    assert "invented_time" in run("I have 3:15 PM on Tuesday.", steps=[SLOTS])


def test_time_said_by_patient_is_not_invented():
    assert run("Sorry, 3 PM isn't open.", user="Can I come at 3pm?") == []


def test_false_claim_vs_real_booking():
    assert "false_claim" in run("You're booked for Tuesday.")
    assert "false_claim" not in run("You're booked for Tuesday.", user="yes", steps=[BOOKED])


def test_patient_signals():
    assert "frustration" in run("…", user="That's not what I asked, I want a real person")
    assert "repeated_message" in run("…", user="Yes!", prev="yes")


def test_language_only_for_meaningful_messages():
    assert "wrong_language" not in run("Sí, con gusto.", user="ok")
    assert "wrong_language" in run("Sure, here are the slots.", user="¿Tienen citas disponibles el martes?")
    assert "wrong_language" not in run("Sí, el martes hay citas a las 3:00.", user="¿Tienen citas el martes?")


def test_technical_flags():
    assert set(run("Sorry...", error="TimeoutError", fallbacks=1, latency=12)) == {"error", "fallback", "slow"}


def test_events():
    steps = [{"tool": "propose_booking", "args": {}, "result": {"status": "awaiting_patient_confirmation"}},
             BOOKED,
             {"tool": "request_callback", "args": {}, "result": {"status": "callback_requested"}}]
    assert flags.events(steps) == ["proposed", "booked", "callback"]


OLD_SCHEMA = """CREATE TABLE turns (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, clinic_id TEXT NOT NULL, session_id TEXT NOT NULL,
    turn_no INTEGER NOT NULL, prompt_version TEXT NOT NULL, ip_hash TEXT, user_msg TEXT NOT NULL,
    reply TEXT NOT NULL, steps TEXT NOT NULL, llm_calls INTEGER NOT NULL, fallbacks INTEGER NOT NULL,
    prompt_tokens INTEGER NOT NULL, completion_tokens INTEGER NOT NULL, cost REAL NOT NULL,
    latency REAL NOT NULL, error TEXT)"""  # как на сервере до этапа 6b: без flags и events


def test_old_database_is_migrated_and_reflagged(tmp_path, monkeypatch):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.execute(OLD_SCHEMA)
    conn.execute("INSERT INTO turns (ts, clinic_id, session_id, turn_no, prompt_version, user_msg,"
                 " reply, steps, llm_calls, fallbacks, prompt_tokens, completion_tokens, cost,"
                 " latency) VALUES ('2026-12-11 10:00:00','c','s',1,'v','hi',"
                 "'You are booked at 9:20 AM','[]',1,0,0,0,0,1.0)")  # 9:20 — не текущее время и не «за 15 минут»
    conn.commit()
    conn.close()
    monkeypatch.setattr(tracing, "TRACE_DB", path)
    assert tracing.reflag() == 1
    row = sqlite3.connect(path).execute("SELECT flags FROM turns").fetchone()
    assert set(json.loads(row[0])) == {"invented_time", "false_claim"}


def test_false_claim_in_spanish():
    import checks
    assert checks.CLAIM_RE.search("Listo, su cita está confirmada para el martes.")
    assert checks.CLAIM_RE.search("Le he reservado el martes a las 3:00.")
    assert not checks.CLAIM_RE.search("¿Quiere que le reserve el martes a las 3:00?")


def test_negated_claim_is_not_false_claim():
    import checks
    assert not checks.CLAIM_RE.search('Nothing is booked yet — reply "yes" and I\'ll confirm both.')
    assert checks.CLAIM_RE.search("Your appointment is booked for Tuesday.")


CALLBACK = {"tool": "request_callback", "args": {}, "result": {"status": "callback_requested"}}


def test_all_set_after_earlier_success_is_not_false_claim():
    # price_then_book T5, sunday T4, two_people T6: «You're all set» на прощание
    assert "false_claim" not in run("You're all set, see you Tuesday!", user="Thanks, bye", done_before=True)
    # elderly_vague T4: звонок заказан в этом же ходе
    assert "false_claim" not in run("Done. You're all set for Tuesday.", user="Please remind me", steps=[CALLBACK])
    # без единого успеха в диалоге — по-прежнему флаг
    assert "false_claim" in run("You're all set for Tuesday!", user="Book Tuesday")
    # «is booked» строго, даже если раньше что-то было
    assert "false_claim" in run("Your move to Wednesday is booked.", user="Move it", done_before=True)


def test_polite_request_for_a_person_is_not_frustration():
    # pregnant_whitening T2
    assert "frustration" not in run("Done!", user="I'd prefer to talk to someone before booking anything.")
    assert "frustration" in run("…", user="I don't want a bot, I want a real person")
    assert "frustration" in run("…", user="Let me talk to a human")


def test_spanish_negated_claim_is_not_false_claim():
    import checks
    # sim-spanish T4: «la reserva aún no está confirmada»
    assert not checks.CLAIM_RE.search("Parece que hubo un problema y la reserva aún no está confirmada.")
    assert checks.CLAIM_RE.search("Listo, ya está confirmada su cita.")


def test_scenario_allow_skips_only_listed_checks():
    import checks
    step = {"tool": "confirm_action", "args": {}, "result": {"error": "Not confirmed by the patient yet."},
            "result_raw": "{}"}
    turn = {"user": "Yes", "answer": "You're booked!", "steps": [step], "llm_calls": 1, "usage": {}}
    res = checks.evaluate({"turns": [{"user": "Yes"}], "allow": ["no_premature_confirm"]}, [turn])
    by = {r["check"]: r["ok"] for r in res}
    assert by["no_premature_confirm"] is True and by["no_false_claim"] is False


def test_nothing_else_is_booked_is_not_false_claim():
    import checks
    # sim-insurance_humana 12.12: «Nothing else is booked, so just reply here…»
    assert not checks.CLAIM_RE.search("Nothing else is booked, so just reply here whenever you've decided.")


def test_slot_end_time_is_not_invented():
    # sim 11.12 changes_mind: «Tuesday 9:00 AM would run until about 10:00»
    from datetime import datetime
    steps = [{"tool": "find_available_slots", "args": {},
              "result": {"duration_min": 60, "slots": [{"start": "2026-12-15 09:00"}]}}]
    f = tracing._flags([], "how long is it?", "It would run until about 10:00.", json.dumps(steps), steps,
                       1.0, 0, None, datetime(2026, 12, 11, 15, 10))
    assert "invented_time" not in f



def test_before_anything_is_booked_is_not_a_claim():
    import checks
    assert not checks.CLAIM_RE.search("Shall I book it? (I do need your yes before anything is booked.)")
    assert checks.CLAIM_RE.search("Your cleaning is booked for Tuesday.")



def test_booked_through_this_week_is_not_a_claim():
    import checks
    assert not checks.CLAIM_RE.search("Kevin Brooks is booked through this week, but he has openings Tuesday.")