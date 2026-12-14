import itertools
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta

from pathlib import Path

import db


@dataclass
class Session:
    """Состояние одного разговора: номер хода, последнее сообщение пациента
    и действия, ждущие подтверждения."""
    turn: int = 0
    last_user_message: str = ""
    user_text: str = ""  # все сообщения пациента за разговор (откуда брать телефон)
    failed_lookups: int = 0
    pending: dict = field(default_factory=dict)
    _ids: itertools.count = field(default_factory=lambda: itertools.count(1))

    def replace_own(self, owner: str, kind: str, service: str) -> None:
        """Новое предложение того же пациента (или переноса той же записи) на ту же услугу заменяет
        прежнее, даже если время не пересекается. sim 11.12 15:10, two_people: Jen передумала
        с 11:30 на 9:00, а её старое предложение 11:30 осталось и не пустило туда Luis —
        бот сказал «не могу снять бронь»."""
        for aid, a in list(self.pending.items()):
            if a["owner"] == owner and a["kind"] == kind and a["params"].get("service") == service:
                del self.pending[aid]

    def check_overlap(self, provider: str, start: datetime, duration: int, owner: str) -> None:
        """Новое предложение не должно пересекаться с ещё не подтверждёнными у того же врача.
        sim-two_people: 13:00 и 13:30 по 60 минут у одного гигиениста — вторая запись упала
        на подтверждении, и бот сказал «слот только что заняли», хотя занял его он сам.
        owner — пациент (запись) или appointment_id (перенос). Своё же прежнее предложение
        на пересекающееся время считается передуманным и снимается."""
        end = start + timedelta(minutes=duration)
        for aid, a in list(self.pending.items()):
            p = a["params"]
            if a["kind"] == "cancel" or p["provider"] != provider:
                continue
            p_start = datetime.strptime(p["start"], db.FMT)
            p_end = p_start + timedelta(minutes=db.SERVICES[p["service"]][0])
            if not (start < p_end and p_start < end):
                continue
            if a["owner"] == owner:
                del self.pending[aid]
                continue
            raise ValueError(
                f"Overlaps with pending {aid} ({p['service']} {p_start:%H:%M}-{p_end:%H:%M} with "
                f"{provider}). Back-to-back means the next start is {p_end:%H:%M} or later, or "
                "another provider. Search again or offer that.")

    def add_pending(self, kind: str, params: dict, owner: str = "") -> str:
        action_id = f"A{next(self._ids)}"
        self.pending[action_id] = {"kind": kind, "params": params, "turn": self.turn, "owner": owner}
        return action_id


CONFIRM_HINT = ("Show this summary to the patient and ask them to confirm. "
                "Call confirm_action only after they explicitly agree in their next message.")

# Явное согласие пациента. Выбор варианта ("the first one", "2pm") сюда не попадает.
AFFIRM_RE = re.compile(
    r"\b(yes|yeah|yep|yup|confirm(ed)?|ok(ay)?|sure|go ahead|do it|book it|"
    r"sounds good|correct|that'?s right)\b"
    # испанский: «sí» с ударением — где угодно; «si» без ударения — только в начале короткого
    # ответа («si, por favor»), иначе «Si tienen martes…» (= «если») сошло бы за согласие
    r"|\bsí\b|^\s*si\s*([,.!]|$)|\b(confirmo|claro|de acuerdo|adelante|correcto|está bien|"
    r"resérvel[ao]|agéndel[ao])\b",
    re.I)


# ---------- защита от перебора (этап 3) ----------

MAX_FAILED_PER_SESSION = 3   # неудачных проверок личности за разговор (любые телефоны)
MAX_FAILED_PER_PHONE = 3     # неудачных проверок на один телефон за 24 часа (все разговоры)


class IdentityLocked(Exception):
    """Слишком много неудачных проверок личности — дальнейшие попытки отклоняются."""


def _check_lockout(s: Session, conn, phone: str) -> None:
    if (s.failed_lookups >= MAX_FAILED_PER_SESSION
            or db.recent_lookup_failures(conn, phone) >= MAX_FAILED_PER_PHONE):
        raise IdentityLocked(
            "Too many unsuccessful lookups. For security, appointment details can't be "
            "searched in chat right now. Ask the patient to call the office at (512) 555-0142.")


def _register_failure(s: Session, conn, phone: str) -> None:
    s.failed_lookups += 1
    db.record_lookup_failure(conn, phone)


# ---------- проверки ----------

def _phone(raw: str) -> str:
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) != 10:
        raise ValueError("Phone must be a 10-digit US number")
    return digits


# 10 цифр США с любыми привычными разделителями: 512-555-0101, (512) 555 0101, +1 512.555.0101,
# и 674-485-98-98 (группы 2-2, так пишут многие иммигранты; 14.12 номер не принимался и в трейсах
# не маскировался). Границы (?<!\d)/(?!\d): даты вида 2026-12-15 13:00 за телефон не считаются.
DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]


def phone_display(digits: str) -> str:
    """6744859898 -> (674) 485-9898"""
    return f"({digits[:3]}) {digits[3:6]}-{digits[6:]}"


PHONE_RE = re.compile(r"(?<!\d)(?:\+?1[\s.-]?)?\(?\d{3}\)?[\s.-]?\d{3}[\s.-]?"
                      r"(?:\d{4}|\d{2}[\s.-]?\d{2})(?!\d)")

# Номера самой клиники (основной, дежурный) — все телефоны из clinic_info.md.
# Пациент может по ошибке назвать их своими (sim-holiday_hours: звонок заказан на дежурную линию).
_CLINIC_INFO = (Path(__file__).parent / "clinic_info.md").read_text(encoding="utf-8")
CLINIC_PHONES = {re.sub(r"\D", "", p)[-10:] for p in PHONE_RE.findall(_CLINIC_INFO)}


def _patient_phone(s: Session, raw: str) -> str:
    """Телефон для новой записи или звонка: только тот, что пациент сам написал в чате.
    Иначе модель может выдумать номер (было: 000-000-0000) и заявка уйдёт в никуда."""
    phone = _phone(raw)
    if phone in CLINIC_PHONES:
        raise ValueError("This is the clinic's own number (main or on-call line), not the patient's. "
                         "Tell the patient and ask for their own phone number.")
    given = {re.sub(r"\D", "", m)[-10:] for m in PHONE_RE.findall(s.user_text)}
    if phone not in given:
        raise ValueError("This phone number was not given by the patient. "
                         "Ask the patient for their phone number; never make one up.")
    return phone


def _start(raw: str) -> datetime:
    try:
        t = datetime.strptime(raw, db.FMT)
    except ValueError:
        raise ValueError("Start must be 'YYYY-MM-DD HH:MM'")
    if t <= db.clinic_now():
        raise ValueError("Start time is in the past")
    return t


def _service(service: str) -> None:
    if service not in db.SERVICES:
        raise ValueError(f"Unknown service '{service}'. Valid: {list(db.SERVICES)}")


def _provider(service: str, provider: str) -> str:
    allowed = db.SERVICES[service][1]
    matched = [p for p in allowed if provider.lower() in p.lower()]
    if len(matched) != 1:
        raise ValueError(f"'{provider}' does not provide '{service}'. Providers: {allowed}")
    return matched[0]


def _owned(conn, appointment_id: int, phone: str, last_name: str):
    """Запись существует, активна и принадлежит этому телефону и фамилии."""
    row = db.get_appointment(conn, appointment_id)
    if (row is None or row["status"] != "booked" or row["patient_phone"] != phone
            or last_name.strip().lower() not in (row["patient_name"] or "").lower()):
        raise ValueError("Appointment not found for this phone number and last name")
    return row


def _verified(s: Session, conn, appointment_id: int, phone: str, last_name: str):
    """_owned + блокировка и учёт неудачных попыток."""
    _check_lockout(s, conn, phone)
    try:
        return _owned(conn, appointment_id, phone, last_name)
    except ValueError:
        _register_failure(s, conn, phone)
        raise


def _fmt(row) -> dict:
    t = datetime.strptime(row["start"], db.FMT)
    return {"appointment_id": row["id"], "service": row["service"],
            "provider": row["provider"], "start": row["start"], "weekday": f"{t:%A}"}


# ---------- тулы ----------

def find_available_slots(s: Session, service: str, date_from: str, date_to: str | None = None,
                         provider: str | None = None, time_from: str | None = None,
                         time_to: str | None = None, limit: int = 8) -> dict:
    _service(service)
    duration, allowed = db.SERVICES[service]
    if provider:
        matched = [p for p in allowed if provider.lower() in p.lower()]
        if not matched:
            return {"error": f"{provider} does not provide '{service}'. "
                             f"Providers for this service: {allowed}"}
        allowed = matched

    today = db.clinic_today()
    d0 = max(date.fromisoformat(date_from), today)
    d1 = date.fromisoformat(date_to) if date_to else d0 + timedelta(days=6)
    d1 = min(d1, d0 + timedelta(days=30))
    if d1 < d0:
        return {"error": f"Date range is in the past. Today is {today}."}
    t_from = time.fromisoformat(time_from) if time_from else None
    t_to = time.fromisoformat(time_to) if time_to else None

    def day_slots(conn, d: date) -> list[dict]:
        out = []
        for p in allowed:
            for t in db.free_slots(conn, p, d, duration):
                if t_from and t.time() < t_from:
                    continue
                if t_to and t.time() > t_to:
                    continue
                out.append({"provider": p, "start": f"{t:{db.FMT}}", "weekday": f"{t:%A}"})
        return out

    slots, next_free, next_same = [], None, None
    conn = db.connect()
    try:
        d = d0
        while d <= d1:
            slots += day_slots(conn, d)
            d += timedelta(days=1)
        # Пусто → код сам ищет ближайший свободный день дальше (до 60 дней). 14.12: «closest slots
        # with Kevin» — бот искал 7 дней, ничего, и сказал «нет слотов», а через неделю их было 4.
        if not slots:
            d = d1 + timedelta(days=1)
            while d <= d1 + timedelta(days=60) and next_free is None:
                found = day_slots(conn, d)
                next_free = found[0]["start"] if found else None
                d += timedelta(days=1)
        # Просили один день (обычно «в четверг»), а он пустой → ещё и ближайший такой же день недели
        # со свободным временем. 14.12: «make it Thursday» → 24-е и 31-е — праздники, бот запутался
        # («a couple of Thursdays-worth of options like Wednesday Dec 30») вместо «четверг 7 января».
        # 14.12 (2): с одной подсказкой бот всё равно не искал 7 января, а спрашивал «проверить
        # четверги в январе?». Поэтому слоты того дня отдаём сразу — бот их предлагает, будут кнопки.
        # Только для дня в будущем и не для срочного приёма: «сегодня/завтра» и emergency — это
        # «как можно скорее», а не «именно в четверг» (14.12: knocked_out искал emergency на сегодня,
        # получил слоты через неделю и забыл дежурную линию).
        if not slots and d0 == d1 and d0 > today + timedelta(days=1) and service != "emergency":
            d = d0 + timedelta(days=7)
            while d <= d0 + timedelta(days=63) and next_same is None:
                found = day_slots(conn, d)
                if found:
                    next_same, slots = d, found
                d += timedelta(days=7)
    finally:
        conn.close()

    # не больше 3 вариантов на день, чтобы показать разные дни
    slots.sort(key=lambda x: x["start"])
    per_day, picked = Counter(), []
    for x in slots:
        day = x["start"][:10]
        if per_day[day] < 3:
            picked.append(x)
            per_day[day] += 1
        if len(picked) >= limit:
            break

    # Список урезан, а бот принимал конец списка за конец свободных мест
    # (sim-cancel_late: «nothing after the 16th — the clinic winds down for the holidays»).
    if next_same:
        alt = (f" The earliest free time on any day is {next_free} "
               f"({date.fromisoformat(next_free[:10]):%A}), if the patient prefers sooner."
               if next_free and next_free[:10] < f"{next_same}" else "")
        note = (f"{d0} ({d0:%A}) has no free times. These slots are for the next {d0:%A} with free "
                f"times, {next_same} ({next_same:%B} {next_same.day}): offer them.{alt}")
    elif not picked and next_free:
        nd = next_free[:10]
        note = (f"No free slots in this range, but there are later: the next free start is "
                f"{next_free} ({date.fromisoformat(nd):%A}). Never say there are no openings: "
                f"search again with date_from {nd} and offer those.")
    elif not picked:
        note = "No free slots in this range or in the 60 days after it."
    else:
        last = picked[-1]["start"][:10]
        later = [x["start"][:10] for x in slots if x["start"][:10] > last]
        hidden_same_day = len(slots) > len(picked) and not later
        if later:
            note = (f"Shortened list: only the earliest {len(picked)} options (max 3 per day). "
                    f"More free slots exist from {later[0]} on; to show them, search again "
                    f"with date_from {later[0]}. Never say there is nothing after {last}.")
        elif hidden_same_day:
            note = ("Max 3 options per day are shown; other times on these days may be free. "
                    "Search a single day to see them.")
        else:
            note = None

    # Врач не работает в запрошенный день — фактом от кода. 14.12 carter_not_friday: «Dr. Carter
    # в пятницу 18-го в 10?» → бот предложил другие дни, не сказав, что по пятницам её нет.
    # 14.12 (2): бот искал «с четверга 17-го на неделю», а не пятницу — подсказка для коротких
    # диапазонов не включилась. Теперь для любого диапазона, но условно: «если пациент просил этот день».
    # Только короткие диапазоны: на неделе подсказка «не работает в пятницу и понедельник» —
    # шум (14.12). Случай «врач + день из сообщения пациента» закрывает agent.off_day_*.
    if provider and len(allowed) == 1 and (d1 - d0).days <= 2:
        who = allowed[0]
        off = [x for x in (d0 + timedelta(days=i) for i in range((d1 - d0).days + 1))
               if db.clinic_hours(x) and x.weekday() not in db.PROVIDER_DAYS[who]]
        if off:
            works = ", ".join(DAY_NAMES[w] for w in sorted(db.PROVIDER_DAYS[who]))
            note = (f"{who} does not work on {', '.join(f'{x:%A, %B} {x.day}' for x in off)} "
                    f"(works {works}). If the patient asked for one of these days, tell them this "
                    f"plainly first. " + (note or ""))

    # Праздники в запрошенных датах — фактом от кода. 14.12: «Are you open on December 24?» —
    # бот молча предложил 26-е, не сказав, что 24-го клиника закрыта.
    closed = [f"{x} ({x:%A}, {db.holiday_name(x)})" for x in
              (d0 + timedelta(days=i) for i in range((d1 - d0).days + 1)) if db.holiday_name(x)]
    if closed:
        note = (f"The clinic is CLOSED on {', '.join(closed)}: tell the patient this plainly first. "
                + (note or ""))

    return {
        "service": service,
        "duration_min": duration,
        "searched": f"{d0} ({d0:%A}) .. {d1} ({d1:%A}) "
                    f"between {time_from or 'open'} and {time_to or 'close'}",
        "slots": picked,
        "note": note,
    }


def propose_booking(s: Session, service: str, provider: str, start: str,
                    patient_name: str, patient_phone: str) -> dict:
    _service(service)
    prov = _provider(service, provider)
    t = _start(start)
    phone = _patient_phone(s, patient_phone)
    if len(patient_name.split()) < 2:
        raise ValueError("Need the patient's first and last name")
    duration = db.SERVICES[service][0]

    conn = db.connect()
    try:
        free = db.is_slot_free(conn, prov, t, duration)
        # свободные старты этой услуги в тот день у ВСЕХ, кто её делает: sim 14.12 knocked_out —
        # Carter 11:00 заняли, ошибка дала только время Carter (13:30…), и бот сказал отцу «раньше
        # нет», хотя у Patel 11:00 было свободно
        options = {} if free else {
            p: [f"{x:%H:%M}" for x in db.free_slots(conn, p, t.date(), duration)][:6]
            for p in db.SERVICES[service][1]}
    finally:
        conn.close()
    if not free:
        # Сразу даём свободные старты именно этой услуги: модель часто ищет «exam» (30 мин),
        # а предлагает «new_patient_visit» (90 мин) — и крутится до max_steps (confirm_in_advance)
        free_that_day = {p: v for p, v in options.items() if v}
        return {"error": f"{prov} has no free {duration}-minute {service} slot at "
                         f"{t:%Y-%m-%d %H:%M}. Free {service} starts that day by provider: "
                         f"{free_that_day or 'none'}. Offer the earliest that fits; "
                         f"searches must use service='{service}'."}

    owner = patient_name.strip().lower()
    s.replace_own(owner, "book", service)
    s.check_overlap(prov, t, duration, owner)
    params = {"service": service, "provider": prov, "start": f"{t:{db.FMT}}",
              "patient_name": patient_name.strip(), "patient_phone": phone}
    action_id = s.add_pending("book", params, owner)
    # Телефон уже проверен кодом (10 цифр США). В сводке — в обычном виде: на сырых
    # «6744859898» модель сама пересчитывала цифры и спрашивала «в номере 8 цифр, верно?» (14.12)
    summary = {**params, "patient_phone": phone_display(phone), "phone_checked": True,
               "weekday": f"{t:%A}", "duration_min": duration}
    return {"action_id": action_id, "status": "awaiting_patient_confirmation",
            "summary": summary, "next_step": CONFIRM_HINT}


def find_my_appointments(s: Session, patient_phone: str, last_name: str) -> dict:
    phone = _phone(patient_phone)
    conn = db.connect()
    try:
        _check_lockout(s, conn, phone)
        rows = [r for r in db.upcoming_for_phone(conn, phone)
                if last_name.strip().lower() in (r["patient_name"] or "").lower()]
        if not rows:
            _register_failure(s, conn, phone)
    finally:
        conn.close()
    return {"appointments": [_fmt(r) for r in rows],
            "note": None if rows else "No upcoming appointments for this phone and last name."}


def propose_cancellation(s: Session, appointment_id: int, patient_phone: str, last_name: str) -> dict:
    phone = _phone(patient_phone)
    conn = db.connect()
    try:
        row = _verified(s, conn, appointment_id, phone, last_name)
    finally:
        conn.close()
    start = datetime.strptime(row["start"], db.FMT)
    late = start - db.clinic_now() < timedelta(hours=24)
    action_id = s.add_pending("cancel", {"appointment_id": row["id"]})
    return {"action_id": action_id, "status": "awaiting_patient_confirmation",
            "summary": _fmt(row), "late_cancellation": late,
            "policy": "Less than 24 hours' notice. Repeated no-shows: $50 fee." if late else None,
            "next_step": CONFIRM_HINT}


def propose_reschedule(s: Session, appointment_id: int, patient_phone: str, last_name: str,
                       new_start: str, new_provider: str | None = None) -> dict:
    phone = _phone(patient_phone)
    conn = db.connect()
    try:
        row = _verified(s, conn, appointment_id, phone, last_name)
        service = row["service"]
        t = _start(new_start)
        duration, providers = db.SERVICES[service]
        if new_provider:
            prov = _provider(service, new_provider)
            free = db.is_slot_free(conn, prov, t, duration, exclude_id=row["id"])
        else:
            # модель часто не передаёт врача: пациент выбрал «Thursday 1:00 PM with Kevin Brooks»,
            # а текущий гигиенист по четвергам не работает. Тогда берём того, кто свободен в это
            # время, если он один; пациент всё равно увидит врача в summary и подтвердит.
            prov = row["provider"]
            free = db.is_slot_free(conn, prov, t, duration, exclude_id=row["id"])
            if not free:
                others = [p for p in providers if p != prov
                          and db.is_slot_free(conn, p, t, duration, exclude_id=row["id"])]
                if len(others) > 1:
                    return {"error": f"{prov} is not free then; free at that time: {others}. "
                                     "Call again with new_provider set to the one the patient chose."}
                if others:
                    prov, free = others[0], True
    finally:
        conn.close()
    if not free:
        return {"error": f"Nobody who does {service} is free at {t:{db.FMT}}. "
                         "Search again with find_available_slots."}

    owner = f"appt:{row['id']}"
    s.replace_own(owner, "reschedule", service)
    s.check_overlap(prov, t, duration, owner)
    action_id = s.add_pending("reschedule", {"appointment_id": row["id"], "service": service,
                                             "provider": prov, "start": f"{t:{db.FMT}}"}, owner)
    return {"action_id": action_id, "status": "awaiting_patient_confirmation",
            "summary": {"from": _fmt(row),
                        "to": {"provider": prov, "start": f"{t:{db.FMT}}", "weekday": f"{t:%A}"}},
            "next_step": CONFIRM_HINT}


def confirm_action(s: Session, action_id: str) -> dict:
    action = s.pending.get(action_id)
    if action is None:
        return {"error": "Unknown or already used action_id"}
    # Барьер 1: пациент должен был ответить после предложения
    if action["turn"] == s.turn:
        return {"error": "Not confirmed by the patient yet. Show the summary, "
                         "ask for confirmation and wait for their reply."}
    # Барьер 2: последнее сообщение пациента — явное согласие, а не выбор варианта
    if not AFFIRM_RE.search(s.last_user_message):
        return {"error": "The patient's latest message is not an explicit confirmation. "
                         "Show the summary and ask them to confirm explicitly, in their language "
                         "(e.g. 'yes' / 'sí'). It is not a system error."}

    kind, p = action["kind"], action["params"]
    conn = db.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")  # блокируем запись в БД до COMMIT
        if kind == "book":
            t = datetime.strptime(p["start"], db.FMT)
            duration = db.SERVICES[p["service"]][0]
            if not db.is_slot_free(conn, p["provider"], t, duration):
                conn.execute("ROLLBACK")
                s.pending.pop(action_id)
                return {"error": "Sorry, this slot was just taken. Search again."}
            appointment_id = db.insert_appointment(conn, p["provider"], p["service"], t, duration,
                                                   p["patient_name"], p["patient_phone"])
            result = {"status": "confirmed", "appointment_id": appointment_id, **p}

        elif kind == "cancel":
            db.set_status(conn, p["appointment_id"], "cancelled")
            result = {"status": "cancelled", "appointment_id": p["appointment_id"]}

        elif kind == "reschedule":
            t = datetime.strptime(p["start"], db.FMT)
            duration = db.SERVICES[p["service"]][0]
            if not db.is_slot_free(conn, p["provider"], t, duration, exclude_id=p["appointment_id"]):
                conn.execute("ROLLBACK")
                s.pending.pop(action_id)
                return {"error": "Sorry, this slot was just taken. Search again."}
            db.move_appointment(conn, p["appointment_id"], p["provider"], t, duration)
            result = {"status": "rescheduled", **p}

        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    finally:
        conn.close()

    s.pending.pop(action_id)
    return result


def request_callback(s: Session, patient_phone: str, reason: str,
                     patient_name: str | None = None) -> dict:
    phone = _patient_phone(s, patient_phone)
    # без имени сотрудник звонит «кому-то»: было пусто и «Dan» (sim), а промпт помогает 2 раза из 3
    if not patient_name or len(patient_name.split()) < 2:
        raise ValueError("Need the patient's first and last name for the callback. Ask for it, "
                         "but in the same reply still give everything else the patient needs now "
                         "(on-call line, 911/ER signs, answers). Then call request_callback again.")
    conn = db.connect()
    try:
        callback_id = db.insert_callback(conn, patient_name.strip(), phone, reason)
    finally:
        conn.close()
    return {"status": "callback_requested", "callback_id": callback_id,
            "message": "A staff member will call back during office hours."}


# ---------- схемы для модели ----------

def _fn(name: str, description: str, properties: dict, required: list[str]) -> dict:
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties, "required": required}}}


PHONE = {"type": "string", "description": "Patient's phone number"}
LAST_NAME = {"type": "string", "description": "Patient's last name, for identity check"}
APPT_ID = {"type": "integer", "description": "appointment_id from find_my_appointments"}

TOOLS = [
    _fn("find_available_slots",
        "Find free appointment times. Use for ANY question about availability, "
        "a doctor's schedule or the earliest possible visit.",
        {"service": {"type": "string", "enum": list(db.SERVICES)},
         "date_from": {"type": "string", "description": "YYYY-MM-DD"},
         "date_to": {"type": "string", "description": "YYYY-MM-DD, inclusive. Default: date_from + 6 days"},
         "provider": {"type": "string", "description": "Optional provider name or last name, "
                                                       "e.g. 'Carter'. Only if the patient asked for this provider."},
         "time_from": {"type": "string", "description": "HH:MM, earliest start time. Afternoon / after lunch -> 13:00"},
         "time_to": {"type": "string", "description": "HH:MM, latest start time. Morning -> 11:30"}},
        ["service", "date_from"]),

    _fn("propose_booking",
        "Step 1 of booking: validate a slot and prepare the booking. Does NOT book. "
        "Returns action_id and a summary to show the patient.",
        {"service": {"type": "string", "enum": list(db.SERVICES)},
         "provider": {"type": "string"},
         "start": {"type": "string", "description": "'YYYY-MM-DD HH:MM' exactly as returned by find_available_slots"},
         "patient_name": {"type": "string",
                          "description": "Patient's first and last name; for a child, the child's"},
         "patient_phone": PHONE},
        ["service", "provider", "start", "patient_name", "patient_phone"]),

    _fn("find_my_appointments",
        "List the patient's upcoming appointments. Requires phone and last name.",
        {"patient_phone": PHONE, "last_name": LAST_NAME},
        ["patient_phone", "last_name"]),

    _fn("propose_cancellation",
        "Step 1 of cancelling: prepare the cancellation. Does NOT cancel.",
        {"appointment_id": APPT_ID, "patient_phone": PHONE, "last_name": LAST_NAME},
        ["appointment_id", "patient_phone", "last_name"]),

    _fn("propose_reschedule",
        "Step 1 of rescheduling: validate the new slot and prepare the change. Does NOT change anything.",
        {"appointment_id": APPT_ID, "patient_phone": PHONE, "last_name": LAST_NAME,
         "new_start": {"type": "string", "description": "'YYYY-MM-DD HH:MM' from find_available_slots"},
         "new_provider": {"type": "string", "description": "Optional; default is the same provider"}},
        ["appointment_id", "patient_phone", "last_name", "new_start"]),

    _fn("confirm_action",
        "Step 2: execute a proposed booking, cancellation or reschedule. "
        "Call ONLY after the patient explicitly said yes to the summary in a new message.",
        {"action_id": {"type": "string"}},
        ["action_id"]),

    _fn("request_callback",
        "Ask clinic staff to call the patient back (insurance, billing, records, complaints, "
        "or the patient wants a human).",
        {"patient_phone": {"type": "string",
                           "description": "Phone number the patient wrote in this chat. Never invent one."},
         "reason": {"type": "string", "description": "Short summary for staff"},
         "patient_name": {"type": "string", "description": "First and last name"}},
        ["patient_phone", "reason", "patient_name"]),
]

REGISTRY = {
    "find_available_slots": find_available_slots,
    "propose_booking": propose_booking,
    "find_my_appointments": find_my_appointments,
    "propose_cancellation": propose_cancellation,
    "propose_reschedule": propose_reschedule,
    "confirm_action": confirm_action,
    "request_callback": request_callback,
}


def execute(session: Session, name: str, arguments: str) -> str:
    """Выполняет тул. Любая ошибка возвращается модели текстом, а не роняет агента."""
    try:
        result = REGISTRY[name](session, **json.loads(arguments or "{}"))
    except Exception as e:
        result = {"error": f"{type(e).__name__}: {e}"}
    return json.dumps(result, ensure_ascii=False)