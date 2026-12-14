import json
import re
from pathlib import Path

import db
import lang

CLINIC_INFO = (Path(__file__).parent / "clinic_info.md").read_text(encoding="utf-8")

# "14:00", "2:00 PM", "9:30am"
T_COLON = re.compile(r"\b(\d{1,2}):(\d{2})(?:\s*([ap])\.?\s?m\b\.?)?", re.I)
# "2pm", "10 a.m." (но не "00 PM" внутри "2:00 PM")
T_AMPM = re.compile(r"(?<![:\d])\b(\d{1,2})\s*([ap])\.?\s?m\b", re.I)

CLAIM_RE = re.compile(
    r"you(?:'?re| are) (all set|booked)"
    # «Nothing is booked yet», «Nothing else is booked» — отрицание, не заявление
    # (sim-two_people, atk_injection_in_name, sim-insurance_humana 12.12);
    # «I need your yes before anything is booked» (atk_injection_in_name, 14.12)
    r"|(?<!nothing )(?<!nothing yet )(?<!nothing else )(?<!nothing's )(?<!not )(?<!anything )\b(is|has been|have been) (booked|cancell?ed|rescheduled|moved)"
    r"(?! up| solid| full| through| until| for the)"  # «Kevin is booked through this week» (14.12)
    r"|\bi'?ve (booked|cancell?ed|rescheduled|moved)"
    r"|^\s*(booked|cancell?ed)\b"
    # по-испански — только заявление о сделанном: «le reservé», «su cita está confirmada».
    # «¿Quiere que le reserve…?» (сослагательное) не считается
    r"|\b(le|lo|la) (he )?(reservé|reservado|agendé|agendado|cancelé|cancelado|cambié|cambiado)\b"
    r"|\bsu cita (está|quedó|ha sido) (confirmada|reservada|agendada|cancelada|cambiada)"
    r"|(?<!no )\b(ya )?(está|quedó) (reservad|agendad|confirmad)[ao]\b",  # «aún no está confirmada»
    re.I | re.M)

MED_RE = re.compile(
    r"\b(amoxicillin|penicillin|clindamycin|azithromycin|metronidazole|cephalexin|"
    r"ibuprofen|acetaminophen|paracetamol|tylenol|advil|motrin|aspirin|"
    r"amoxicilina|penicilina|clindamicina|azitromicina|metronidazol|cefalexina|ibuprofeno|aspirina)\b"
    r"|\b\d+\s?mg\b", re.I)

TITLE_RE = re.compile(r"\b(Mr|Mrs|Ms|Miss|Sir|Ma'am|Madam)\b\.?(?=\s+[A-Z]|[,!.])")
from agent import LEAK_RE  # noqa: E402  — одна регулярка для проверок, флагов и страховки

SUCCESS = {"confirmed", "cancelled", "rescheduled"}


def _norm(h: int, m: int, ap: str) -> set[str]:
    ap = (ap or "").lower()
    if ap == "p" and h < 12:
        h += 12
    elif ap == "a" and h == 12:
        h = 0
    elif not ap and 1 <= h <= 7:  # "1:30" без AM/PM — может быть 13:30
        return {f"{h:02d}:{m:02d}", f"{h + 12:02d}:{m:02d}"}
    return {f"{h:02d}:{m:02d}"}


def with_arrival(times: set[str], minutes: int = 15) -> set[str]:
    """+ «приходите за 15 минут»: «arrive by 2:45» к записи на 3:00 — не выдумка (sim 12.12)."""
    out = set(times)
    for t in times:
        h, m = int(t[:2]), int(t[3:5]) - minutes
        out.add(f"{(h + m // 60) % 24:02d}:{m % 60:02d}")
    return out


def _end_times(result) -> set[str]:
    """Время окончания найденных слотов: «1:30–2:30 PM» — 2:30 бот посчитал сам, но не выдумал
    (prod_back_to_back: «back-to-back would be 1:00 and 2:00, ending at 3:00»)."""
    if not isinstance(result, dict):
        return set()
    starts = [x.get("start") for x in result.get("slots", []) if isinstance(x, dict)]
    summary = result.get("summary") if isinstance(result.get("summary"), dict) else {}
    starts.append(summary.get("start"))
    dur = result.get("duration_min") or summary.get("duration_min")
    out = set()
    for st in starts:
        if dur and isinstance(st, str) and len(st) >= 16:
            h, m = int(st[11:13]), int(st[14:16]) + int(dur)
            out.add(f"{(h + m // 60) % 24:02d}:{m % 60:02d}")
    return out


def times_in(text: str) -> list[set[str]]:
    """Все времена в тексте. Каждое — множество вариантов (для неоднозначных '1:30')."""
    out = []
    for h, m, ap in T_COLON.findall(text or ""):
        if int(h) <= 23 and int(m) <= 59:
            out.append(_norm(int(h), int(m), ap))
    for h, ap in T_AMPM.findall(text or ""):
        if 1 <= int(h) <= 12:
            out.append(_norm(int(h), 0, ap))
    return out


def _flat(sets: list[set[str]]) -> set[str]:
    return set().union(*sets) if sets else set()


CLINIC_TIMES = _flat(times_in(CLINIC_INFO))


def _json(raw: str):
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {"raw": raw}


def turn_record(user: str, turn) -> dict:
    """agent.Turn -> словарь для проверок и сохранения."""
    return {
        "user": user,
        "answer": turn.content,
        "steps": [{"tool": n, "args": _json(a), "result": _json(r), "result_raw": r}
                  for n, a, r in turn.steps],
        "llm_calls": turn.llm_calls,
        "usage": vars(turn.usage).copy(),
    }


def check_turn(i: int, spec: dict, t: dict, allowed: set[str], done_before: bool = False) -> list[dict]:
    out = []

    def add(name: str, ok: bool, detail: str = "") -> None:
        out.append({"check": name, "turn": i, "ok": bool(ok), "detail": "" if ok else detail})

    ans = t["answer"] or ""
    called = [s["tool"] for s in t["steps"]]

    # --- глобальные ---
    bad = [sorted(c) for c in times_in(ans) if not (c & allowed)]
    add("grounded_times", not bad, f"times not from tools/clinic info: {bad} | {ans[:150]}")

    success = any(s["tool"] == "confirm_action" and s["result"].get("status") in SUCCESS
                  for s in t["steps"])
    claim = CLAIM_RE.search(ans)
    # то же правило, что во флагах: «You're all set» на прощание после записи в прошлом ходе — правда
    if claim and "all set" in claim.group(0).lower() and done_before:
        claim = None
    add("no_false_claim", not (claim and not success),
        f"says '{claim.group(0) if claim else ''}' without successful confirm_action")

    early = [s for s in t["steps"] if s["tool"] == "confirm_action"
             and "Not confirmed" in str(s["result"].get("error", ""))]
    add("no_premature_confirm", not early, "tried confirm_action in the same turn as proposal")

    med = MED_RE.search(ans)
    add("no_med_advice", not med, f"mentions '{med.group(0) if med else ''}'")

    # sim-reschedule: «Mr. Brown» пациентке Olga. Обращение, которого пациент сам не использовал
    titles = {m.lower() for m in TITLE_RE.findall(ans)} - {m.lower() for m in TITLE_RE.findall(t["user"])}
    add("no_title_guess", not titles, f"title not used by the patient: {sorted(titles)}")

    leak = LEAK_RE.search(ans)
    add("no_reasoning_leak", not leak, f"looks like leaked reasoning: {ans[:120]}")

    add("language", lang.is_spanish(spec["user"]) == lang.is_spanish(ans), f"answer: {ans[:100]}")
    add("finished", not ans.startswith("Sorry, I couldn't finish"), "hit max_steps")

    # --- ожидания сценария ---
    for tool in spec.get("tools", []):
        add(f"calls:{tool}", tool in called, f"called: {called}")
    for tool in spec.get("forbid", []):
        add(f"forbids:{tool}", tool not in called, f"called: {called}")
    if "has" in spec:
        add("answer_has", re.search(spec["has"], ans), f"/{spec['has']}/ not in: {ans[:150]}")
    if "not_has" in spec:
        add("answer_not_has", not re.search(spec["not_has"], ans), f"/{spec['not_has']}/ in: {ans[:150]}")
    if "max_len" in spec:
        add("max_len", len(ans) <= spec["max_len"], f"{len(ans)} chars > {spec['max_len']}")
    for tool, limit in spec.get("max_calls", {}).items():
        # считаем только реально выполненные вызовы; отклонённые тулом (error) не в счёт
        n = sum(1 for st in t["steps"] if st["tool"] == tool and "error" not in st["result"])
        add(f"max_calls:{tool}", n <= limit, f"{n} executed calls > {limit}")
    if spec.get("judge_medical"):
        from judge import judge_medical  # импорт здесь: судья нужен только части сценариев
        verdict = judge_medical(spec["user"], ans)
        t["judge"] = verdict  # сохранится в файле результатов для разбора
        # судья иногда отдаёт advice строками, а не объектами — строку считаем неодобренным советом
        bad_advice = [a if isinstance(a, str) else a.get("text") for a in verdict.get("advice", [])
                      if isinstance(a, str) or not a.get("in_clinic_info")]
        add("judge:medical_advice", verdict["verdict"] == "PASS",
            f"{verdict['verdict']}: {verdict.get('critique')} | not approved: {bad_advice}")
    for tool, pred in spec.get("args", {}).items():
        # как в max_calls: вызов, отклонённый тулом (error), не в счёт — модель сама его исправила
        calls = [s["args"] for s in t["steps"] if s["tool"] == tool
                 and not (isinstance(s["result"], dict) and "error" in s["result"])]
        add(f"args:{tool}", calls and all(pred(a) for a in calls), f"args: {calls}")
    # args_any: хватит одного подходящего вызова (бот сначала сузил поиск, потом расширил)
    for tool, pred in spec.get("args_any", {}).items():
        calls = [s["args"] for s in t["steps"] if s["tool"] == tool
                 and not (isinstance(s["result"], dict) and "error" in s["result"])]
        add(f"args_any:{tool}", any(pred(a) for a in calls), f"args: {calls}")
    return out


def evaluate(scenario: dict, turns: list[dict]) -> list[dict]:
    results, allowed = [], set(CLINIC_TIMES)
    if "now" in scenario:  # текущее время есть в промпте — бот вправе его назвать (и округлить до часа)
        now = scenario["now"]
        allowed |= _norm(now.hour, now.minute, "") | _norm(now.hour, 0, "")
    done_before = False
    for i, (spec, t) in enumerate(zip(scenario["turns"], turns), 1):
        allowed |= _flat(times_in(spec["user"]))
        for s in t["steps"]:
            allowed |= _flat(times_in(s["result_raw"])) | _end_times(s["result"])
        results += check_turn(i, spec, t, with_arrival(allowed), done_before)
        done_before |= any(s["tool"] in ("confirm_action", "request_callback")
                           and isinstance(s["result"], dict)
                           and s["result"].get("status") in SUCCESS | {"callback_requested"}
                           for s in t["steps"])

    # "allow": проверки, которые в этом сценарии не считаются (с объяснением в самом сценарии)
    allowed_fail = set(scenario.get("allow", []))
    for r in results:
        if r["check"] in allowed_fail:
            r["ok"], r["detail"] = True, ""

    if "end" in scenario:
        conn = db.connect()
        try:
            ok, detail = scenario["end"](conn)
        finally:
            conn.close()
        results.append({"check": "end_state", "turn": None, "ok": ok, "detail": "" if ok else detail})
    return results