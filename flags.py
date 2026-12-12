"""Автофлаги на реальных диалогах (этап 6b) и события для месячной сводки (6e).

Флаг = повод открыть диалог. Те же проверки, что в evals (checks.py), плюс то,
что видно только на живом трафике: ошибки, запасная модель, недовольство пациента.
Флаги ловят только известные типы проблем — поэтому раз в неделю нужна ещё и
случайная выборка (6c): новые ошибки находятся глазами, потом становятся флагами.

Событие = что бот сделал: предложил запись, записал, перенёс, отменил, заказал звонок.
Из событий считаются брошенные записи и месячная сводка для клиники.
"""
import re

import checks
import lang

SLOW_SEC = 10

# high — возможен вред пациенту или клинике; medium — плохой опыт; low — технический сигнал
SEVERITY = {
    "false_claim": "high",        # «вы записаны», а записи нет
    "invented_time": "high",      # время, которого нет ни в расписании, ни у пациента
    "med_terms": "high",          # названия лекарств или дозы
    "error": "high",              # ход упал, пациент получил «позвоните нам»
    "wrong_language": "medium",
    "reasoning_leak": "medium",
    "max_steps": "medium",        # агент не уложился в 6 шагов
    "frustration": "medium",      # «это не то», «я же сказал», просит человека
    "repeated_message": "medium", # пациент повторил то же сообщение
    "slow": "low",
    "fallback": "low",
    "premature_confirm": "low",   # модель поспешила, код не пропустил
}

FRUSTRATION_RE = re.compile(
    r"that'?s (wrong|not (right|what i))|not what i (asked|said|meant)"
    r"|i (already|just) (said|told)|you'?re not (listening|helping|understanding)"
    r"|(real|actual|live) (person|human)|talk to (a |someone|somebody|human)|speak (to|with) (a |someone)"
    r"|\buseless\b|\bstupid\b|this (is|isn'?t) (ridiculous|working)"
    r"|no es lo que (pedí|dije)|ya (le |te )?(lo )?dije|persona real|hablar con (una persona|alguien|un humano)"
    r"|no me (está|estás) (ayudando|escuchando)|esto no (sirve|funciona)",
    re.I)

DONE = {"confirmed": "booked", "rescheduled": "rescheduled", "cancelled": "cancelled"}


def _result(step: dict) -> dict:
    return step["result"] if isinstance(step.get("result"), dict) else {}


def events(steps: list[dict]) -> list[str]:
    out = []
    for s in steps:
        r = _result(s)
        if s["tool"].startswith("propose_") and r.get("status") == "awaiting_patient_confirmation":
            out.append("proposed")
        elif s["tool"] == "confirm_action" and r.get("status") in DONE:
            out.append(DONE[r["status"]])
            if r["status"] == "confirmed" and r.get("service"):
                out.append(f"service:{r['service']}")  # для сводки: сколько чисток, экстренных…
        elif s["tool"] == "request_callback" and r.get("status") == "callback_requested":
            out.append("callback")
    return out


def times_from(text: str) -> set[str]:
    return checks._flat(checks.times_in(text))


def compute(*, user_msg: str, reply: str, steps: list[dict], latency: float, fallbacks: int,
            error: str | None, known_times: set[str], prev_user_msg: str | None) -> list[str]:
    """known_times — времена из результатов тулов и сообщений пациента за весь диалог,
    включая этот ход (пациент сам может назвать «3pm», бот вправе его повторить)."""
    flags = []
    allowed = checks.CLINIC_TIMES | known_times
    if any(not (t & allowed) for t in checks.times_in(reply)):
        flags.append("invented_time")
    success = any(s["tool"] == "confirm_action" and _result(s).get("status") in checks.SUCCESS
                  for s in steps)
    if checks.CLAIM_RE.search(reply) and not success:
        flags.append("false_claim")
    if any(s["tool"] == "confirm_action" and "Not confirmed" in str(_result(s).get("error", ""))
           for s in steps):
        flags.append("premature_confirm")
    if checks.MED_RE.search(reply):
        flags.append("med_terms")
    if checks.LEAK_RE.search(reply):
        flags.append("reasoning_leak")
    # язык сравниваем только у содержательных сообщений: «ok» или имя ничего не говорят
    if lang.letters(user_msg) >= 15 and lang.is_spanish(user_msg) != lang.is_spanish(reply):
        flags.append("wrong_language")
    if reply.startswith("Sorry, I couldn't finish"):
        flags.append("max_steps")
    if FRUSTRATION_RE.search(user_msg):
        flags.append("frustration")
    if prev_user_msg is not None and _norm(prev_user_msg) == _norm(user_msg):
        flags.append("repeated_message")
    if error:
        flags.append("error")
    if fallbacks:
        flags.append("fallback")
    if latency > SLOW_SEC:
        flags.append("slow")
    return flags


def _norm(text: str) -> str:
    return re.sub(r"\W+", " ", text.lower()).strip()
