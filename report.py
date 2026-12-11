"""Месячная сводка (этап 6e): одна часть для клиники, другая — для нас.

Для клиники — что бот сделал: диалоги, записи, переносы, отмены, звонки, сколько разговоров
пришлось на нерабочее время (когда администратора нет). Это аргумент продлить подписку.
Для нас — качество и деньги: флаги, итоги разбора, доля проблем в случайной выборке,
цена, задержка, сбои, какие версии промпта работали в этом месяце.

Считается только из цифр (события, флаги, время, цена), поэтому работает и за месяцы,
у которых текст диалогов уже стёрт по сроку хранения.
"""
import json
import sqlite3
import statistics
from collections import Counter
from datetime import datetime

import db
import flags as flagger
import tracing

SERVICE_NAMES = {s: s.replace("_", " ") for s in db.SERVICES}


def _rows(sql: str, args=()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(f"file:{tracing.TRACE_DB}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


def _after_hours(ts: str) -> bool:
    t = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    hours = db.clinic_hours(t.date())
    return hours is None or not (hours[0] <= t.time() < hours[1])


def _pct(values: list[float], p: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, round(p / 100 * (len(s) - 1)))] if s else 0.0


def build(month: str, clinic: str | None = None) -> dict:
    """month = 'YYYY-MM'. Возвращает цифры; HTML рисует admin.py."""
    where, args = "ts LIKE ?", [f"{month}-%"]
    if clinic:
        where += " AND clinic_id = ?"
        args.append(clinic)
    turns = _rows(f"SELECT session_id, ts, events, flags, cost, latency, fallbacks, error,"
                  f" prompt_version FROM turns WHERE {where} ORDER BY ts", args)

    sessions: dict[str, dict] = {}
    for t in turns:
        s = sessions.setdefault(t["session_id"], {"start": t["ts"], "events": [], "flags": set()})
        s["events"] += json.loads(t["events"])
        s["flags"] |= set(json.loads(t["flags"]))

    events = Counter(e for s in sessions.values() for e in s["events"])
    done = {"booked", "rescheduled", "cancelled"}
    abandoned = sum("proposed" in s["events"] and not done & set(s["events"])
                    for s in sessions.values())
    by_day = Counter(s["start"][:10] for s in sessions.values())

    reviews = _rows("SELECT * FROM reviews WHERE session_id IN"
                    f" (SELECT session_id FROM turns WHERE {where})", args)
    sampled = [r for r in reviews if r["sampled"]]
    latencies = [t["latency"] for t in turns if not t["error"]]

    versions = {}
    for t in turns:
        v = versions.setdefault(t["prompt_version"], {"first": t["ts"], "turns": 0})
        v["turns"] += 1

    return {
        "month": month, "clinic": clinic,
        # --- для клиники ---
        "conversations": len(sessions),
        "messages": len(turns),
        "after_hours": sum(_after_hours(s["start"]) for s in sessions.values()),
        "booked": events["booked"], "rescheduled": events["rescheduled"],
        "cancelled": events["cancelled"], "callbacks": events["callback"],
        "by_service": {SERVICE_NAMES.get(k[8:], k[8:]): n for k, n in events.most_common()
                       if k.startswith("service:")},
        "by_day": dict(sorted(by_day.items())),
        # --- для нас ---
        "abandoned": abandoned,
        "flagged": Counter(f for s in sessions.values() for f in s["flags"]),
        "problem_sessions": sum(any(flagger.SEVERITY.get(f) in ("high", "medium") for f in s["flags"])
                                for s in sessions.values()),
        "reviewed": len(reviews),
        "review_problems": Counter(r["category"] or "uncategorized"
                                   for r in reviews if r["status"] == "problem"),
        "sample_reviewed": len(sampled),
        "sample_problems": sum(r["status"] == "problem" for r in sampled),
        "cost": sum(t["cost"] for t in turns),
        "latency_p50": statistics.median(latencies) if latencies else 0.0,
        "latency_p95": _pct(latencies, 95),
        "fallbacks": sum(t["fallbacks"] for t in turns),
        "errors": sum(bool(t["error"]) for t in turns),
        "versions": versions,
    }