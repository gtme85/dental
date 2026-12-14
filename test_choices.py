"""Кнопки под ответом бота строит код из результатов инструментов, а не модель."""
import json
from datetime import datetime

import pytest

import choices
import db
import tools


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    """Пустая БД и зафиксированное «сейчас»: понедельник 14.12.2026, 8:00 — все слоты ниже свободны."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(db, "clinic_now", lambda: datetime(2026, 12, 14, 8, 0))
    db.init_db(days_ahead=0)

SLOTS = {"service": "cleaning", "duration_min": 60, "slots": [
    {"provider": "Maria Lopez, RDH", "start": "2026-12-15 09:00", "weekday": "Tuesday"},
    {"provider": "Kevin Brooks, RDH", "start": "2026-12-15 10:30", "weekday": "Tuesday"},
    {"provider": "Maria Lopez, RDH", "start": "2026-12-16 15:30", "weekday": "Wednesday"},
]}
PROPOSAL = {"action_id": "a1", "status": "awaiting_patient_confirmation", "summary": "..."}


def step(tool, result):
    return (tool, "{}", json.dumps(result))


def test_search_results_of_this_turn_become_buttons():
    """14.12: бот не перечисляет времена в тексте — кнопки берутся из поиска этого хода."""
    reply = "Kevin and Maria both have openings Tuesday and Wednesday. Tap a time below."
    out = choices.build([step("find_available_slots", SLOTS)], reply)
    assert [c["label"] for c in out] == ["Tue, Dec 15 · 9:00 AM · Maria Lopez, RDH",
                                        "Tue, Dec 15 · 10:30 AM · Kevin Brooks, RDH",
                                        "Wed, Dec 16 · 3:30 PM · Maria Lopez, RDH"]
    assert out[0]["send"] == "Tuesday, December 15 at 9:00 AM with Maria Lopez, RDH"
    assert {c["kind"] for c in out} == {"slot"}


def test_no_search_and_no_times_no_buttons():
    seen = {}
    choices.build([step("find_available_slots", SLOTS)], "Tap a time below.", seen)
    assert choices.build([], "Are you a new patient or have you been here before?", seen) == []


def test_pending_proposal_gets_confirm_buttons():
    steps = [step("find_available_slots", SLOTS), step("propose_booking", PROPOSAL)]
    out = choices.build(steps, "Here's what I have ready: cleaning Tue 9:00 AM. Shall I book it?")
    assert [c["send"] for c in out] == ["Yes, confirm", "No, I'd like to change something"]


def test_confirm_button_passes_barrier_and_others_do_not():
    """«Yes, confirm» — явное согласие для барьера; кнопки слотов и «No» — нет:
    клик по времени не должен подтвердить висящее предложение."""
    assert tools.AFFIRM_RE.search("Yes, confirm") and tools.AFFIRM_RE.search("Sí, confirmo")
    out = choices.build([step("find_available_slots", SLOTS)],
                        "Tuesday 9:00 AM, Tuesday 10:30 AM or Wednesday 3:30 PM.")
    for c in out + [{"send": "No, I'd like to change something"},
                    {"send": "No, quiero cambiar algo"}]:
        assert not tools.AFFIRM_RE.search(c["send"]), c["send"]


def test_after_confirm_or_failed_proposal_no_buttons():
    done = [step("propose_booking", PROPOSAL), step("confirm_action", {"status": "confirmed"})]
    assert choices.build(done, "You're booked for Tuesday at 9:00 AM.") == []
    failed = [step("propose_booking", {"error": "That slot is taken."})]
    assert choices.build(failed, "Sorry, 9:00 is taken.") == []


def test_spanish_buttons():
    reply = "El martes tengo 9:00 AM con Maria. ¿Le funciona?"
    out = choices.build([step("find_available_slots", SLOTS)], reply)
    assert out and out[0]["send"] == "El martes 15 de diciembre a las 9:00 AM con Maria Lopez, RDH"
    out = choices.build([step("propose_booking", PROPOSAL)], "¿Confirmo la cita para el martes?")
    assert out[0]["send"] == "Sí, confirmo"


def test_words_like_money_are_not_weekdays():
    """«money»/«sunny» не должны требовать день недели у слотов и прятать кнопки
    (путь без поиска в этом ходе: бот называет время из прошлого поиска)."""
    seen = {}
    choices.build([step("find_available_slots", SLOTS)], "Tap a time below.", seen)
    reply = "No extra money needed — 9:00 AM with Maria or 10:30 AM with Kevin?"
    assert len(choices.build([], reply, seen)) == 2


WED_AM = {"service": "cleaning", "duration_min": 60, "slots": [
    {"provider": "Kevin Brooks, RDH", "start": "2026-12-23 08:00"},
    {"provider": "Maria Lopez, RDH", "start": "2026-12-23 09:00"},
    {"provider": "Kevin Brooks, RDH", "start": "2026-12-23 09:30"},
]}
WED_PM = {"service": "cleaning", "duration_min": 60, "slots": [{"provider": "Kevin Brooks, RDH", "start": "2026-12-23 15:00"}]}
WED_LIST = ("Yes, Wednesday, December 23 has several openings:\n- 8:00 AM with Kevin Brooks, RDH\n"
            "- 9:00 AM with Maria Lopez, RDH\n- 9:30 AM with Kevin Brooks, RDH\n"
            "- 3:00 PM with Kevin Brooks, RDH\n\nWhich one works for you?")


def test_slots_from_two_searches_in_one_turn():
    """14.12: в тексте 4 времени, кнопок было 3 — четвёртое пришло из второго поиска."""
    steps = [step("find_available_slots", WED_AM), step("find_available_slots", WED_PM)]
    assert len(choices.build(steps, WED_LIST)) == 4


def test_time_from_previous_search_needs_no_new_search_to_get_a_button():
    """Без поиска в этом ходе («а в 3 можно?» — бот отвечает по прошлому списку) кнопка строится
    из прошлого поиска. Если поиск в этом ходе был, кнопки только из него: старое время в тексте —
    это ссылка («or should I keep …?»), а не новое предложение."""
    seen = {}
    choices.build([step("find_available_slots", WED_PM)], "Tap a time below.", seen)
    out = choices.build([], "Yes, Wednesday, December 23 at 3:00 PM is still open.", seen)
    assert [c["label"] for c in out] == ["Wed, Dec 23 · 3:00 PM · Kevin Brooks, RDH"]


def test_named_date_excludes_same_weekday_of_other_week():
    seen = {}
    other_wed = {"duration_min": 60, "slots": [{"provider": "Maria Lopez, RDH", "start": "2026-12-16 09:00"}]}
    choices.build([step("find_available_slots", other_wed)], "Wednesday the 16th at 9:00 AM.", seen)
    out = choices.build([step("find_available_slots", WED_AM)], WED_LIST, seen)
    assert all("Dec 23" in c["label"] for c in out)


def test_no_slot_buttons_after_booking():
    seen = {}
    choices.build([step("find_available_slots", WED_AM)], WED_LIST, seen)
    done = [step("propose_booking", PROPOSAL), step("confirm_action", {"status": "confirmed"})]
    choices.build(done, "You're booked for Wednesday, December 23 at 9:00 AM.", seen)
    assert choices.build([], "See you Wednesday, December 23 at 9:00 AM!", seen) == []



def _book(provider: str, start: str) -> None:
    conn = db.connect()
    db.insert_appointment(conn, provider, "cleaning", datetime.strptime(start, db.FMT), 60,
                          "Other Patient", "5125550999")
    conn.close()


def test_taken_slot_gets_no_button():
    """14.12: два чата, первый записался на среду — второй не должен показывать это время кнопкой."""
    seen = {}
    choices.build([step("find_available_slots", WED_AM)], WED_LIST, seen)
    _book("Maria Lopez, RDH", "2026-12-23 09:00")
    out = choices.build([], WED_LIST, seen)
    assert all("9:00 AM · Maria" not in c["label"] for c in out) and len(out) == 2


def test_click_on_taken_slot_warns_agent_before_name_and_phone():
    seen = {}
    out = choices.build([step("find_available_slots", WED_AM)], WED_LIST, seen)
    click = next(c["send"] for c in out if "Maria" in c["send"])
    assert choices.taken_pick(click, seen) is None  # пока свободно — без заметки
    _book("Maria Lopez, RDH", "2026-12-23 09:00")
    note = choices.taken_pick(click, seen)
    assert note.startswith("[Automatic check") and "find_available_slots" in note
    assert choices.taken_pick("Yes, confirm", seen) is None  # обычный текст не трогаем



def test_no_time_buttons_right_after_a_pick():
    """14.12: клик по времени → бот «Got it — Tue 8:00 AM, your name and phone?» → под ответом
    снова кнопка этого времени и заблокированный ввод. После выбора кнопок времени нет."""
    seen = {}
    out = choices.build([step("find_available_slots", WED_AM)], "Tap a time below.", seen)
    click = out[0]["send"]
    reply = "Got it — Wednesday, December 23 at 8:00 AM with Kevin Brooks. Your first and last name and phone?"
    assert choices.build([], reply, seen, click) == []
    # бот перепроверил время поиском — всё равно без кнопок: пациент уже выбрал
    assert choices.build([step("find_available_slots", WED_AM)], reply, seen, click) == []


def test_taken_pick_still_gets_new_buttons():
    seen = {}
    out = choices.build([step("find_available_slots", WED_AM)], "Tap a time below.", seen)
    click = next(c["send"] for c in out if "Maria" in c["send"])
    _book("Maria Lopez, RDH", "2026-12-23 09:00")
    assert choices.taken_pick(click, seen)  # убирает занятое время из seen
    again = choices.build([step("find_available_slots", WED_AM)], "That time was just taken.", seen, click)
    assert again and all("Maria" not in c["send"] for c in again)



def test_buttons_are_all_new_results_plus_old_times_named_in_text():
    """14.12: «next free Thursday is January 7. Sooner: Dec 22 10:30 AM or Dec 23 3:00 PM» —
    кнопки на все времена 7 января из этого поиска и на 22-е и 23-е из прошлого."""
    seen = {}
    choices.build([step("find_available_slots", {"service": "cleaning", "duration_min": 60, "slots": [
        {"provider": "Kevin Brooks, RDH", "start": "2026-12-22 10:30"},
        {"provider": "Kevin Brooks, RDH", "start": "2026-12-23 15:00"}]})], "Tap a time below.", seen)
    jan7 = {"service": "cleaning", "duration_min": 60, "slots": [
        {"provider": "Kevin Brooks, RDH", "start": "2027-01-07 11:00"},
        {"provider": "Kevin Brooks, RDH", "start": "2027-01-07 15:00"}]}
    reply = ("Kevin's next free Thursday is January 7. Sooner option: Dec 22 (Tuesday) 10:30 AM, "
             "or Dec 23 3:00 PM with Kevin. Which would you like?")
    out = choices.build([step("find_available_slots", jan7)], reply, seen)
    assert [c["label"][:20] for c in out] == ["Tue, Dec 22 · 10:30 ", "Wed, Dec 23 · 3:00 P",
                                             "Thu, Jan 7 · 11:00 A", "Thu, Jan 7 · 3:00 PM"]


def test_old_time_named_in_text_does_not_replace_new_search_buttons():
    """14.12: «His next free times are Dec 29 and 30… or should I keep Wednesday, December 23 at
    3:00 PM?» — кнопки на 29–30 из нового поиска и на 23-е (его тоже можно выбрать)."""
    seen = {}
    choices.build([step("find_available_slots", WED_PM)], "Tap a time below.", seen)  # 23-е, 15:00
    late = {"service": "cleaning", "duration_min": 60, "slots": [
        {"provider": "Kevin Brooks, RDH", "start": "2026-12-29 09:30"},
        {"provider": "Kevin Brooks, RDH", "start": "2026-12-30 09:00"}]}
    reply = ("His next free times are Tuesday, December 29 and Wednesday, December 30. Would one of "
             "those work, or should I keep Wednesday, December 23 at 3:00 PM?")
    out = choices.build([step("find_available_slots", late)], reply, seen)
    assert [c["label"][:11] for c in out] == ["Wed, Dec 23", "Tue, Dec 29", "Wed, Dec 30"]



def test_patient_named_weekday_filters_buttons():
    """14.12: «cleaning with Kevin next Wednesday» — поиск 16–23 декабря, кнопки только на среду."""
    res = {"service": "cleaning", "duration_min": 60, "slots": [
        {"provider": "Kevin Brooks, RDH", "start": "2026-12-22 10:30"},
        {"provider": "Kevin Brooks, RDH", "start": "2026-12-22 11:00"},
        {"provider": "Kevin Brooks, RDH", "start": "2026-12-23 15:00"}]}
    msg = "cleaning with Kevin next Wednesday please, existing patient, Sam Lee 512-555-0177"
    out = choices.build([step("find_available_slots", res)], "Wednesday Dec 23 has one opening.", {}, msg)
    assert [c["label"] for c in out] == ["Wed, Dec 23 · 3:00 PM · Kevin Brooks, RDH"]
    # нет слотов на названный день → показываем, что есть
    out = choices.build([step("find_available_slots", res)], "Nothing on Monday.", {}, "Monday please")
    assert len(out) == 3