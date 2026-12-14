"""Кнопки быстрого ответа под сообщением бота: варианты времени и «Да, подтверждаю».

Кнопки строит код из результатов инструментов этого хода, а не модель: на кнопке может быть
только слот, который действительно свободен, и только то действие, которое ждёт подтверждения.
Нажатие отправляет обычное сообщение пациента, поэтому все барьеры (явное «да» в следующем
ходе, перепроверка слота, проверка личности) работают как при наборе текста.
"""
import json
import re
from datetime import datetime

import db
import flags
import lang

MAX_SLOT_BUTTONS = 8  # find_available_slots отдаёт не больше 8

DAYS_ES = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MONTHS_ES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
             "septiembre", "octubre", "noviembre", "diciembre"]
# только названия дней: «[a-z]*» после mon/sat/sun ловил «money», «satisfied», «sunny»
WEEKDAY_RE = re.compile(r"(?i)\b(monday|tuesday|wednesday|thursday|friday|saturday|sunday"
                        r"|mon|tue|tues|wed|thu|thur|thurs|fri|sat|sun)\b|"
                        r"\b(lunes|martes|miércoles|jueves|viernes|sábado|domingo)\b")


def _result(raw) -> dict:
    if isinstance(raw, dict):
        return raw
    try:
        r = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return r if isinstance(r, dict) else {}


def _slot_button(slot: dict, spanish: bool) -> dict:
    t = datetime.strptime(slot["start"], db.FMT)
    clock, who = db.fmt_clock(t.time()), slot["provider"]
    if spanish:
        day = f"{DAYS_ES[t.weekday()]} {t.day} de {MONTHS_ES[t.month - 1]}"
        return {"label": f"{day[:3].capitalize()} {t.day} · {clock} · {who}",
                "send": f"El {day} a las {clock} con {who}", "kind": "slot"}
    return {"label": f"{t:%a}, {t:%b} {t.day} · {clock} · {who}",
            "send": f"{t:%A}, {t:%B} {t.day} at {clock} with {who}", "kind": "slot"}


MONTHS_EN = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
DATE_EN_RE = re.compile(r"(?i)\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b")
DATE_ES_RE = re.compile(r"(?i)\b(\d{1,2})\s+de\s+(" + "|".join(MONTHS_ES) + r")\b")


def _dates_in(reply: str) -> set[tuple[int, int]]:
    """(месяц, день), которые бот назвал в ответе: «December 23», «Dec 23», «23 de diciembre»."""
    out = {(MONTHS_EN.index(m.lower()[:3]) + 1, int(d)) for m, d in DATE_EN_RE.findall(reply)}
    out |= {(MONTHS_ES.index(m.lower()) + 1, int(d)) for d, m in DATE_ES_RE.findall(reply)}
    return out


def _mentioned(slot: dict, reply: str, reply_times: set[str], has_weekdays: bool,
               dates: set[tuple[int, int]]) -> bool:
    """Слот упомянут в ответе: совпадает время; если бот называет даты — дата,
    иначе если называет дни недели — день недели."""
    t = datetime.strptime(slot["start"], db.FMT)
    if f"{t:%H:%M}" not in reply_times:
        return False
    if dates:
        return (t.month, t.day) in dates
    if not has_weekdays:
        return True
    names = (f"{t:%A}", f"{t:%a}", DAYS_ES[t.weekday()])
    return any(re.search(rf"(?i)\b{n}", reply) for n in names)


def _still_free(slots: list[dict], seen: dict) -> list[dict]:
    """Оставить только слоты, которые свободны прямо сейчас; занятые забыть.
    14.12: два чата искали одну среду, первый записался — второй показал уже занятое время
    и узнал об этом, только когда пациент ввёл имя и телефон."""
    if not slots:
        return slots
    conn = db.connect()
    try:
        out = []
        for x in slots:
            t = datetime.strptime(x["start"], db.FMT)
            if x.get("duration") and db.is_slot_free(conn, x["provider"], t, x["duration"]):
                out.append(x)
            else:
                seen.pop((x["start"], x["provider"]), None)
        return out
    finally:
        conn.close()


def taken_pick(message: str, seen: dict) -> str | None:
    """Пациент нажал кнопку времени, а слот уже занят → заметка для агента, чтобы он сказал
    об этом сразу и нашёл свободное время, а не спрашивал имя и телефон под занятый слот."""
    text = message.strip()
    for x in list(seen.values()):
        sends = {_slot_button(x, False)["send"], _slot_button(x, True)["send"]}
        if text in sends:
            if _still_free([x], seen):
                return None
            t = datetime.strptime(x["start"], db.FMT)
            return ("[Automatic check, not from the patient] The time the patient just picked "
                    f"({t:%A, %B} {t.day} at {db.fmt_clock(t.time())} with {x['provider']}) "
                    "was booked by someone else a moment ago. Tell them right away, before asking "
                    "for their name or phone, and search again with find_available_slots to offer "
                    "times that are free now. Reply in the patient's language.")
    return None


DAYS_EN_FULL = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]


def _weekdays_in(message: str) -> set[int]:
    """Дни недели, которые назвал пациент (полностью или сокращённо, en/es)."""
    text = message.lower()
    out = set()
    for i, (en, es) in enumerate(zip(DAYS_EN_FULL, DAYS_ES)):
        if re.search(rf"\b({en}|{en[:3]}|{es})\b", text):
            out.add(i)
    return out


def _is_pick(message: str, seen: dict) -> bool:
    text = message.strip()
    return bool(text) and any(
        text in (_slot_button(x, False)["send"], _slot_button(x, True)["send"]) for x in seen.values())


def build(steps: list, reply: str, seen: dict | None = None, message: str = "") -> list[dict]:
    """steps — [(tool, args, result)] этого хода; возвращает [{"label", "send"}].

    seen — слоты, которые бот уже получал в этом разговоре ({(start, provider): slot}); вызывающий
    хранит его между ходами, build дополняет. Бот часто перечисляет слоты из нескольких поисков:
    утро из одного вызова, вечер из другого или из прошлого хода (14.12: 4 времени в тексте,
    3 кнопки). Свободен ли слот сейчас, всё равно перепроверяет propose_* в коде.
    """
    seen = {} if seen is None else seen
    picked_now = _is_pick(message, seen)  # до обновления seen: занятое время taken_pick уже убрал
    found_now, last_tool = {}, None
    for name, _args, raw in steps:
        r = _result(raw)
        if name == "find_available_slots" and r.get("slots"):
            last_tool = name
            for x in r["slots"]:
                found_now[(x["start"], x["provider"])] = {**x, "duration": r.get("duration_min")}
        elif name.startswith("propose_") and r.get("status") == "awaiting_patient_confirmation":
            last_tool = name
        elif name == "confirm_action":
            last_tool = name  # действие выполнено или отклонено — кнопки не нужны
    if last_tool == "confirm_action":
        # после записи старые слоты больше не предлагаем: «see you Tuesday at 9:00 AM»
        # в следующем ответе не должно превращаться в кнопку уже занятого времени
        seen.clear()
    seen.update(found_now)
    spanish = lang.is_spanish(reply)

    if last_tool and last_tool.startswith("propose_"):
        if spanish:
            return [{"label": "Sí, confirmo", "send": "Sí, confirmo", "kind": "confirm"},
                    {"label": "No, quiero cambiar algo", "send": "No, quiero cambiar algo",
                     "kind": "confirm"}]
        return [{"label": "Yes, confirm", "send": "Yes, confirm", "kind": "confirm"},
                {"label": "No, change something", "send": "No, I'd like to change something",
                 "kind": "confirm"}]

    if last_tool == "confirm_action":
        return []

    # Пациент только что нажал время → бот подтверждает выбор и спрашивает имя и телефон.
    # Кнопки времени здесь лишние и блокировали бы ввод (14.12: после клика снова «выберите время»).
    # Если время уже заняли, taken_pick убрал его из seen — тогда кнопки с новыми временами нужны.
    if picked_now:
        return []

    # Кнопки = все свободные слоты из поисков этого хода + время из прошлых поисков, если бот назвал
    # его в тексте («или оставить 23-е в 15:00?» — тоже вариант для клика).
    # Сужать кнопки по тексту не пытаемся: 14.12 это ломалось трижды (одна кнопка на старое время,
    # одна из шести на 7 января). Что показать, задаёт поиск: один день — один день
    # (правило в промпте + подстановка ближайшего такого же дня недели в find_available_slots).
    # Занятые к этому моменту слоты отсеивает _still_free.
    picked = dict(found_now)
    times = flags.times_from(reply)
    if times:
        has_weekdays = bool(WEEKDAY_RE.search(reply))
        dates = _dates_in(reply)
        for key, x in seen.items():
            if key not in picked and _mentioned(x, reply, times, has_weekdays, dates):
                picked[key] = x
    # Пациент назвал день недели («next Wednesday», «make it Thursday») → кнопки только на эти дни,
    # если такие слоты есть. 14.12: бот искал 16–23 декабря и под «Wednesday» дал кнопки на вторник.
    asked = _weekdays_in(message)
    if asked:
        only = {k: x for k, x in picked.items()
                if datetime.strptime(x["start"], db.FMT).weekday() in asked}
        picked = only or picked
    shown = sorted(picked.values(), key=lambda x: (x["start"], x["provider"]))
    return [_slot_button(x, spanish) for x in _still_free(shown, seen)[:MAX_SLOT_BUTTONS]]