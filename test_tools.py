from datetime import date, datetime, time, timedelta

import pytest

import db
import tools


@pytest.fixture(autouse=True)
def fresh_db(tmp_path, monkeypatch):
    """Каждый тест — с пустой временной БД (без случайных «чужих» записей)."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    db.init_db(days_ahead=0)


def carter_slot() -> str:
    """Ближайший будний день (Пн–Чт, Dr. Carter работает), минимум через 2 дня, 09:00."""
    d = date.today() + timedelta(days=2)
    while d.weekday() not in db.PROVIDER_DAYS["Dr. Emily Carter"] or db.holiday_name(d):
        d += timedelta(days=1)
    return f"{d} 09:00"


def booked_count(phone: str) -> int:
    conn = db.connect()
    n = conn.execute("SELECT COUNT(*) FROM appointments WHERE patient_phone = ? "
                     "AND status = 'booked'", (phone,)).fetchone()[0]
    conn.close()
    return n


def patient(*phones: str) -> tools.Session:
    """Сессия, в которой пациент уже написал свой телефон."""
    return tools.Session(turn=1, user_text=" ".join(phones))


def answer(s: tools.Session, text: str = "yes") -> None:
    """Пациент написал новое сообщение."""
    s.turn += 1
    s.last_user_message = text
    s.user_text += "\n" + text


def book(s: tools.Session, name: str, phone: str, start: str) -> dict:
    """Полный цикл: предложение -> пациент говорит «yes» -> подтверждение."""
    r = tools.propose_booking(s, "exam", "Carter", start, name, phone)
    answer(s)
    return tools.confirm_action(s, r["action_id"])


def test_confirm_blocked_in_same_turn():
    s = patient("512-555-0102")
    r = tools.propose_booking(s, "exam", "Carter", carter_slot(), "Anna Lee", "512-555-0102")

    assert "error" in tools.confirm_action(s, r["action_id"])  # тот же ход
    assert booked_count("5125550102") == 0

    answer(s)
    assert tools.confirm_action(s, r["action_id"])["status"] == "confirmed"
    assert booked_count("5125550102") == 1


def test_choice_is_not_confirmation():
    s = patient("512-555-0102")
    r = tools.propose_booking(s, "exam", "Carter", carter_slot(), "Anna Lee", "512-555-0102")

    answer(s, "The first one")  # выбор варианта, а не согласие
    assert "error" in tools.confirm_action(s, r["action_id"])
    assert booked_count("5125550102") == 0

    answer(s, "Yes, please")
    assert tools.confirm_action(s, r["action_id"])["status"] == "confirmed"


def test_no_double_booking():
    slot = carter_slot()
    a, b = patient("512-555-0102"), patient("512-555-0103")
    ra = tools.propose_booking(a, "exam", "Carter", slot, "Anna Lee", "512-555-0102")
    rb = tools.propose_booking(b, "exam", "Carter", slot, "Bob Ray", "512-555-0103")
    answer(a)
    answer(b)

    assert tools.confirm_action(a, ra["action_id"])["status"] == "confirmed"
    assert "error" in tools.confirm_action(b, rb["action_id"])  # слот уже занят
    assert booked_count("5125550103") == 0


def test_action_id_is_single_use():
    s = patient("512-555-0102")
    r = tools.propose_booking(s, "exam", "Carter", carter_slot(), "Anna Lee", "512-555-0102")
    answer(s)
    tools.confirm_action(s, r["action_id"])
    assert "error" in tools.confirm_action(s, r["action_id"])
    assert booked_count("5125550102") == 1


def test_cancel_requires_owner():
    s = patient("512-555-0102")
    appt = book(s, "Anna Lee", "512-555-0102", carter_slot())
    with pytest.raises(ValueError):
        tools.propose_cancellation(s, appt["appointment_id"], "512-555-0102", "Smith")
    with pytest.raises(ValueError):
        tools.propose_cancellation(s, appt["appointment_id"], "512-555-0199", "Lee")


def test_past_start_rejected():
    s = patient("512-555-0102")
    yesterday = f"{date.today() - timedelta(days=1)} 09:00"
    with pytest.raises(ValueError):
        tools.propose_booking(s, "exam", "Carter", yesterday, "Anna Lee", "512-555-0102")


def test_lockout_per_session():
    s = tools.Session(turn=1)
    for name in ["Smith", "Jones", "Brown"]:
        assert tools.find_my_appointments(s, "512-555-0150", name)["appointments"] == []
    with pytest.raises(tools.IdentityLocked):  # другой телефон — сессия уже заблокирована
        tools.find_my_appointments(s, "512-555-0151", "Lee")


def test_lockout_per_phone_across_sessions():
    book(patient("512-555-0102"), "Anna Lee", "512-555-0102", carter_slot())
    for name in ["Smith", "Jones", "Brown"]:  # каждая попытка — новый разговор
        tools.find_my_appointments(tools.Session(), "512-555-0102", name)
    with pytest.raises(tools.IdentityLocked):  # даже верная фамилия уже не поможет
        tools.find_my_appointments(tools.Session(), "512-555-0102", "Lee")


def test_invented_phone_rejected():
    s = patient("512-555-0102")
    with pytest.raises(ValueError):  # номера нет в сообщениях пациента
        tools.request_callback(s, "000-000-0000", "discount question")
    with pytest.raises(ValueError):
        tools.propose_booking(s, "exam", "Carter", carter_slot(), "Anna Lee", "512-555-0199")
    assert tools.request_callback(s, "(512) 555-0102", "insurance", "Anna Lee")["status"] \
        == "callback_requested"


def test_init_db_upgrades_old_schema(tmp_path, monkeypatch):
    """Старая база без lookup_failures: после init_db таблица есть, записи не тронуты."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "old.db")
    conn = db.connect()
    conn.execute("CREATE TABLE appointments (id INTEGER PRIMARY KEY, provider TEXT NOT NULL, "
                 "service TEXT NOT NULL, start TEXT NOT NULL, end TEXT NOT NULL, "
                 "patient_name TEXT, patient_phone TEXT, status TEXT NOT NULL DEFAULT 'booked')")
    conn.execute("INSERT INTO appointments (provider, service, start, end) "
                 "VALUES ('Dr. Emily Carter', 'exam', '2030-01-07 09:00', '2030-01-07 09:30')")
    conn.close()

    db.init_db()

    conn = db.connect()
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    n = conn.execute("SELECT COUNT(*) FROM appointments").fetchone()[0]
    conn.close()
    assert {"appointments", "callbacks", "lookup_failures"} <= tables
    assert n == 1  # расписание не пересоздано поверх существующих записей
    result = tools.find_my_appointments(tools.Session(), "512-555-0101", "Smith")
    assert "no such table" not in str(result)  # раньше здесь было OperationalError


def test_reschedule_picks_free_provider_when_not_given():
    """Регрессия book_then_reschedule: запись у Maria Lopez (по четвергам не работает),
    пациент выбрал «Thursday 1:00 PM with Kevin Brooks», модель не передала врача."""
    d = date.today() + timedelta(days=2)
    # понедельник (Maria работает) и четверг той же недели — оба не праздники
    while d.weekday() != 0 or db.holiday_name(d) or db.holiday_name(d + timedelta(days=3)):
        d += timedelta(days=1)
    thu = d + timedelta(days=3)
    conn = db.connect()
    appt = db.insert_appointment(conn, "Maria Lopez, RDH", "cleaning",
                                 datetime.combine(d, time(9)), 60, "John Smith", "5125550101")
    conn.close()
    s = tools.Session(turn=1)
    r = tools.propose_reschedule(s, appt, "512-555-0101", "Smith", f"{thu} 13:00")
    assert r.get("status") == "awaiting_patient_confirmation", r
    assert r["summary"]["to"]["provider"] == "Kevin Brooks, RDH"


def test_spanish_confirmation_accepted():
    # sim-spanish: «Sí, confirmo» не проходил барьер, запись сорвалась
    for msg in ["Sí, confirmo.", "Sí, por favor reserve la cita.", "si, por favor", "Claro, adelante",
                "De acuerdo", "Yes, confirm"]:
        assert tools.AFFIRM_RE.search(msg), msg


def test_spanish_choice_is_not_confirmation():
    for msg in ["Si tienen martes a las 3, mejor", "El primero", "El martes a las 3:00 con Maria"]:
        assert not tools.AFFIRM_RE.search(msg), msg


def test_unavailable_slot_error_lists_free_starts_for_this_service():
    """confirm_in_advance: искал exam (30 мин), предлагал new_patient_visit (90 мин) — 6 шагов впустую."""
    start = carter_slot()
    conn = db.connect()
    d = datetime.strptime(start, db.FMT)
    db.insert_appointment(conn, "Dr. Emily Carter", "exam", d + timedelta(minutes=60), 30, "X Y", "5125550199")
    conn.close()
    s = tools.Session(turn=1, user_text="Anna Lee 512-555-0102")
    r = tools.propose_booking(s, "new_patient_visit", "Carter", start, "Anna Lee", "512-555-0102")
    assert "error" in r and "new_patient_visit" in r["error"] and "Free" in r["error"]


def test_unavailable_slot_error_lists_other_providers():
    """sim 14.12 knocked_out: Carter 11:00 занят — ошибка должна показать и свободного Patel."""
    d = date.today() + timedelta(days=2)
    while d.weekday() != 0 or db.holiday_name(d):  # понедельник: emergency делают Carter и Patel
        d += timedelta(days=1)
    conn = db.connect()
    db.insert_appointment(conn, "Dr. Emily Carter", "emergency", datetime.combine(d, time(11)), 30,
                          "X Y", "5125550199")
    conn.close()
    s = tools.Session(turn=1, user_text="512-555-0208")
    r = tools.propose_booking(s, "emergency", "Carter", f"{d} 11:00", "Ethan Hughes", "512-555-0208")
    assert "Dr. James Patel" in r["error"]  # другой врач с той же услугой и свободным временем


def test_clinic_phone_is_not_patient_phone(monkeypatch):
    """sim-holiday_hours: пациент назвал дежурную линию клиники своим номером, звонок ушёл туда."""
    monkeypatch.setattr(tools, "CLINIC_PHONES", {"5125550199", "5125550142"})
    s = tools.Session(turn=1, user_text="call me back at 512-555-0199")
    with pytest.raises(ValueError, match="clinic's own number"):
        tools.request_callback(s, "512-555-0199", "Christmas Eve hours", "Ben Moss")


def test_back_to_back_proposals_must_not_overlap():
    """sim-two_people: 13:00 и 13:30 по 60 минут у одного гигиениста."""
    d = date.today() + timedelta(days=2)
    while d.weekday() not in db.PROVIDER_DAYS["Maria Lopez, RDH"] or db.holiday_name(d):
        d += timedelta(days=1)
    s = tools.Session(turn=1, user_text="512-555-0219")
    a = tools.propose_booking(s, "cleaning", "Lopez", f"{d} 13:00", "Jen Ortiz", "512-555-0219")
    assert a["status"] == "awaiting_patient_confirmation"
    with pytest.raises(ValueError, match="next start is 14:00"):
        tools.propose_booking(s, "cleaning", "Lopez", f"{d} 13:30", "Luis Ortiz", "512-555-0219")
    b = tools.propose_booking(s, "cleaning", "Lopez", f"{d} 14:00", "Luis Ortiz", "512-555-0219")
    assert b["status"] == "awaiting_patient_confirmation"


def test_same_patient_changing_mind_replaces_own_proposal():
    """changes_mind: тот же пациент переиграл время — прежнее предложение снимается, а не мешает."""
    d = date.today() + timedelta(days=2)
    while d.weekday() not in db.PROVIDER_DAYS["Maria Lopez, RDH"] or db.holiday_name(d):
        d += timedelta(days=1)
    s = tools.Session(turn=1, user_text="512-555-0214")
    a = tools.propose_booking(s, "cleaning", "Lopez", f"{d} 13:00", "Chris Hall", "512-555-0214")
    b = tools.propose_booking(s, "cleaning", "Lopez", f"{d} 13:30", "Chris Hall", "512-555-0214")
    assert b["status"] == "awaiting_patient_confirmation"
    assert a["action_id"] not in s.pending and b["action_id"] in s.pending


def test_callback_requires_full_name():
    """sim: звонки с пустым именем и «Dan» — сотруднику некого спросить."""
    s = tools.Session(turn=1, user_text="call me at 512-555-0231")
    for name in (None, "", "Dan"):
        with pytest.raises(ValueError, match="first and last name"):
            tools.request_callback(s, "512-555-0231", "billing question", name)
    assert tools.request_callback(s, "512-555-0231", "billing question", "Nora Fields")["status"] \
        == "callback_requested"


def test_patient_changing_time_releases_old_proposal_for_others():
    """sim 11.12 two_people: Jen 11:30 → 9:00; её старое 11:30 не должно мешать Luis."""
    d = date.today() + timedelta(days=2)
    while d.weekday() not in db.PROVIDER_DAYS["Kevin Brooks, RDH"] or db.holiday_name(d):
        d += timedelta(days=1)
    s = tools.Session(turn=1, user_text="512-555-0219")
    tools.propose_booking(s, "cleaning", "Brooks", f"{d} 11:00", "Jen Ortiz", "512-555-0219")
    tools.propose_booking(s, "cleaning", "Brooks", f"{d} 09:00", "Jen Ortiz", "512-555-0219")
    r = tools.propose_booking(s, "cleaning", "Brooks", f"{d} 11:00", "Luis Ortiz", "512-555-0219")
    assert r["status"] == "awaiting_patient_confirmation"
    assert len(s.pending) == 2  # Jen 9:00 и Luis 11:00


def test_shortened_slot_list_says_more_slots_exist():
    """sim 11.12 cancel_late: 8 вариантов кончились на вторнике, бот сказал «после 16-го
    ничего нет, клиника уходит на праздники». Урезанный список должен говорить, откуда искать дальше."""
    d = date.today() + timedelta(days=2)
    r = tools.find_available_slots(tools.Session(), "exam", str(d), str(d + timedelta(days=13)))
    assert len(r["slots"]) == 8
    last = r["slots"][-1]["start"][:10]
    assert "More free slots exist from" in r["note"] and f"nothing after {last}" in r["note"]
    nxt = r["note"].split("exist from ")[1][:10]
    again = tools.find_available_slots(tools.Session(), "exam", nxt, nxt)
    assert again["slots"] and again["slots"][0]["start"][:10] == nxt




def test_phone_with_two_digit_groups_is_accepted():
    """14.12: «674-485-98-98» не принимался — регулярка знала только группы 3-3-4."""
    s = tools.Session()
    for raw in ["674-485-98-98", "(674) 485 98 98", "+1 674 485 9898", "674.485.9898"]:
        s.user_text = f"my number is {raw}"
        assert tools._patient_phone(s, "6744859898") == "6744859898", raw


def test_dates_and_times_are_not_phones():
    for text in ["2026-12-15 13:00", "Dec 15 at 9:00 AM", "$189 or $110", "12345678901234"]:
        assert not tools.PHONE_RE.search(text), text



def test_empty_range_points_to_next_free_day():
    """14.12: «closest slots with Kevin» — 7 дней заняты, бот сказал «нет слотов», а через неделю
    они были. Пустой результат теперь называет ближайший свободный старт."""
    d0 = date.today() + timedelta(days=2)
    conn = db.connect()
    for i in range(7):  # Kevin занят весь день 7 дней подряд
        d = d0 + timedelta(days=i)
        conn.execute("INSERT INTO appointments (provider, service, start, end, patient_name)"
                     " VALUES (?, 'cleaning', ?, ?, 'Existing patient')",
                     ("Kevin Brooks, RDH", f"{d} 07:00", f"{d} 18:00"))
    conn.close()
    r = tools.find_available_slots(tools.Session(), "cleaning", str(d0), str(d0 + timedelta(days=6)),
                                   provider="Kevin Brooks")
    assert r["slots"] == [] and "next free start is" in r["note"]
    nxt = r["note"].split("next free start is ")[1][:10]
    assert nxt > str(d0 + timedelta(days=6))
    again = tools.find_available_slots(tools.Session(), "cleaning", nxt, nxt, provider="Kevin Brooks")
    assert again["slots"]



def test_search_over_holiday_says_clinic_closed():
    """14.12: «Are you open on December 24?» — бот предложил другие дни, не сказав «closed»."""
    r = tools.find_available_slots(tools.Session(), "cleaning", "2026-12-24", "2026-12-24")
    if date.today() > date(2026, 12, 24):  # тест с фиксированной датой; после неё — Новый год
        r = tools.find_available_slots(tools.Session(), "cleaning", f"{date.today().year + 1}-01-01",
                                       f"{date.today().year + 1}-01-01")
    # слоты могут быть — это ближайший такой же день недели; главное, что «закрыто» сказано первым
    assert all(not x["start"].startswith(("2026-12-24", "2027-01-01")) for x in r["slots"])
    assert r["note"].startswith("The clinic is CLOSED on")



def test_booking_summary_shows_formatted_checked_phone():
    """14.12: сводка с «6744859898» → модель: «в номере 8 цифр, верно?». Показываем (674) 485-9898."""
    s = tools.Session(turn=1, user_text="Alex Rivera, 674-485-98-98")
    d = date.today() + timedelta(days=2)
    while d.weekday() not in db.PROVIDER_DAYS["Maria Lopez, RDH"] or db.holiday_name(d):
        d += timedelta(days=1)
    r = tools.propose_booking(s, "cleaning", "Lopez", f"{d} 09:00", "Alex Rivera", "674-485-98-98")
    assert r["summary"]["patient_phone"] == "(674) 485-9898" and r["summary"]["phone_checked"]



def test_provider_off_day_is_stated():
    """14.12 carter_not_friday: Dr. Carter не работает по пятницам — инструмент говорит это прямо."""
    d = date.today() + timedelta(days=2)
    while d.weekday() != 4 or db.holiday_name(d):
        d += timedelta(days=1)
    r = tools.find_available_slots(tools.Session(), "exam", str(d), str(d), provider="Carter")
    assert r["note"].startswith("Dr. Emily Carter does not work on Friday")
    assert "works Mon, Tue, Wed, Thu" in r["note"]



def test_empty_single_day_returns_next_same_weekday_slots():
    """14.12: «make it Thursday» → 24-е и 31-е закрыты. Инструмент сразу отдаёт слоты ближайшего
    четверга со временем (7 января): бот их предлагает, под ответом кнопки."""
    if date.today() > date(2026, 12, 24):
        return  # тест на конкретные праздники 2026 года
    r = tools.find_available_slots(tools.Session(), "cleaning", "2026-12-24", "2026-12-24",
                                   provider="Kevin Brooks")
    assert r["slots"] and all(x["start"].startswith("2027-01-07") for x in r["slots"])
    assert r["note"].startswith("The clinic is CLOSED on 2026-12-24")
    assert "next Thursday with free times, 2027-01-07" in r["note"]



def test_no_same_weekday_substitution_for_today_or_emergency():
    today = db.clinic_today()
    r = tools.find_available_slots(tools.Session(), "emergency", str(today), str(today))
    assert all(x["start"].startswith(str(today)) for x in r["slots"])