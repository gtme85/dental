"""Экспорт реального диалога в заготовку eval-сценария (этап 6d).

Реплики пациента берутся как есть, но без личных данных: телефоны и имена из трейса
заменяются выдуманными. Сценарии лежат в git, реальные пациенты туда попадать не должны.

Ожидания (tools / forbid / has / not_has / end) заготовка НЕ заполняет: бот в этом диалоге
ошибся, и его фактическое поведение — не эталон. Оно дано комментариями как подсказка,
а что бот должен был сделать, вы вписываете сами (заметка из пометки — в шапке).
"""
import json
import re

FAKE_NAMES = ["Alex Morgan", "Jamie Rivera", "Taylor Brooks", "Jordan Ellis", "Casey Nguyen"]
DATE_RE = re.compile(
    r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+\d{1,2}\b"
    r"|\b\d{1,2}[/.]\d{1,2}\b|\b20\d\d-\d\d-\d\d\b", re.I)
MASKED_PHONE = re.compile(r"\*\*\*-\*\*\*-(\d{4})")


def _people(rows) -> list[str]:
    """Имена пациентов, которые бот передал в тулы (их точно надо заменить)."""
    names = []
    for r in rows:
        for s in json.loads(r["steps"]):
            args = s.get("args") if isinstance(s.get("args"), dict) else {}
            for key in ("patient_name", "last_name"):
                if args.get(key) and args[key] not in names:
                    names.append(args[key])
    return sorted(names, key=len, reverse=True)  # «John Smith» раньше «Smith»


def anonymizer(rows):
    """Функция замены: одинаковое реальное -> одинаковое выдуманное во всех репликах."""
    phones: dict[str, str] = {}
    names: dict[str, str] = {}
    fakes = iter(FAKE_NAMES * 10)
    for real in _people(rows):
        if " " in real:
            names[real] = next(fakes)
    for real in _people(rows):  # одиночная фамилия — фамилия от того же выдуманного человека
        if " " not in real:
            full = next((f for r, f in names.items() if r.split()[-1] == real), None)
            names[real] = (full or next(fakes)).split()[-1]

    def fix(text: str) -> str:
        def phone(m):
            phones.setdefault(m.group(1), f"512-555-01{50 + len(phones):02d}")
            return phones[m.group(1)]
        text = MASKED_PHONE.sub(phone, text)
        for real, fake in names.items():
            text = re.sub(rf"\b{re.escape(real)}\b", fake, text, flags=re.I)
        return text
    return fix, phones


def _short(text: str, n: int = 110) -> str:
    text = " ".join(text.split())
    return text if len(text) <= n else text[:n] + "…"


def to_scenario(rows, review=None) -> str:
    """rows — ходы одной сессии из traces.db (sqlite3.Row), review — строка из reviews или None."""
    fix, phones = anonymizer(rows)
    sid, day = rows[0]["session_id"], rows[0]["ts"][:10]
    called_all = [s["tool"] for r in rows for s in json.loads(r["steps"])]

    out = [f"    # From conversation {sid[:8]} ({day}, prompt {rows[0]['prompt_version']})."]
    if review is not None:
        out.append(f"    # Review: {review['status']}"
                   + (f" / {review['category']}" if review["category"] else "")
                   + (f" — {review['note']}" if review["note"] else ""))
    out.append("    # Check: no real names or phones left (only names passed to tools were replaced).")
    out.append(f'    {{"id": "prod_{day.replace("-", "")}_{sid[:6]}", "tags": ["prod"],')
    if any(t in called_all for t in ("find_my_appointments", "propose_cancellation",
                                     "propose_reschedule")):
        out.append('     # The patient had an existing appointment — recreate it, e.g.:')
        out.append('     # "setup": seed_appointment("cleaning", "Alex Morgan", "5125550150", weekday=2),')
    out.append('     "turns": [')
    for r in rows:
        msg = fix(r["user_msg"])
        tools = [s["tool"] for s in json.loads(r["steps"])]
        out.append(f"         T({msg!r},")
        if DATE_RE.search(msg):
            out.append("           # TODO: absolute date — will go stale; rephrase as 'next Tuesday'")
        out.append(f"           # bot called: {', '.join(tools) or 'no tools'}")
        out.append(f"           # bot replied: {_short(fix(r['reply']))!r}")
        if r["flags"] and r["flags"] != "[]":
            out.append(f"           # flags: {', '.join(json.loads(r['flags']))}")
        out.append("           # TODO: tools=[...], forbid=[...], has=r'...', not_has=r'...'")
        out.append("           ),")
    out.append("     ],")
    if phones:
        first = next(iter(phones.values())).replace("-", "")
        out.append(f'     # TODO end state, e.g. "end": end_booked("{first}", 1) or end_callbacks("{first}", 1)')
    out.append("    },")
    return "\n".join(out) + "\n"