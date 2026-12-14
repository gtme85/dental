"""Трейсы реальных диалогов: один ход пациента = одна строка в SQLite.

Отдельная база (traces.db), а не clinic.db: это журнал работы бота, его можно
чистить по сроку хранения и смотреть, не трогая расписание. Схему читает этап 6
(просмотр, автофлаги, экспорт в eval-сценарии, месячная сводка по клинике).

Что пишем: сообщение, ответ, вызовы тулов с аргументами и результатами, модель,
сколько раз выручила запасная, токены, цену, задержку, ошибку. Телефоны маскируем
до последних 4 цифр. Имена остаются: без них не разобрать, кого бот записал;
поэтому трейсы живут на нашем сервере, а через TRACE_RETENTION_DAYS текст диалога
(сообщения, ответы, вызовы тулов) стирается. Строка с цифрами остаётся: время, флаги,
события, цена, задержка — без личных данных. Так месячная сводка (6e) считается
за любой месяц, даже когда сами разговоры уже удалены.
"""
import hashlib
import json
import logging
import os
import sqlite3
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import agent
import checks
import db
import flags as flagger
import tools

log = logging.getLogger("tracing")

TRACE_DB = Path(os.getenv("TRACE_DB") or Path(__file__).parent / "traces.db")
CLINIC_ID = os.getenv("CLINIC_ID", "maple-grove")
RETENTION_DAYS = int(os.getenv("TRACE_RETENTION_DAYS", "30"))

# Версия поведения бота: меняется при любой правке промпта, данных клиники или тулов.
# Позволяет сравнить трейсы «до» и «после» доработки.
PROMPT_VERSION = hashlib.sha256(
    (agent.PROMPT_TEMPLATE + agent.CLINIC_INFO + json.dumps(tools.TOOLS, sort_keys=True))
    .encode()).hexdigest()[:10]

SCHEMA = """
CREATE TABLE IF NOT EXISTS turns (
    id              INTEGER PRIMARY KEY,
    ts              TEXT NOT NULL,       -- местное время клиники, 'YYYY-MM-DD HH:MM:SS'
    clinic_id       TEXT NOT NULL,
    session_id      TEXT NOT NULL,
    turn_no         INTEGER NOT NULL,    -- номер хода внутри сессии, с 1
    prompt_version  TEXT NOT NULL,
    ip_hash         TEXT,                -- не сам IP: только чтобы видеть, что писал один источник
    user_msg        TEXT NOT NULL,
    reply           TEXT NOT NULL,
    steps           TEXT NOT NULL,       -- JSON: [{"tool", "args", "result"}]
    llm_calls       INTEGER NOT NULL,
    fallbacks       INTEGER NOT NULL,
    prompt_tokens   INTEGER NOT NULL,
    completion_tokens INTEGER NOT NULL,
    cost            REAL NOT NULL,       -- USD
    latency         REAL NOT NULL,       -- секунд на весь ход
    error           TEXT,                -- тип исключения, если ход упал
    flags           TEXT NOT NULL DEFAULT '[]',  -- JSON: автофлаги хода (flags.py)
    events          TEXT NOT NULL DEFAULT '[]',  -- JSON: proposed / booked / service:<name> / rescheduled / cancelled / callback
    redacted        INTEGER NOT NULL DEFAULT 0   -- 1 = текст стёрт по сроку хранения, цифры остались
);
CREATE INDEX IF NOT EXISTS turns_ts ON turns(ts);
CREATE INDEX IF NOT EXISTS turns_session ON turns(session_id, turn_no);

-- разбор диалогов человеком (этап 6c): одна пометка на диалог, последняя побеждает
CREATE TABLE IF NOT EXISTS reviews (
    session_id   TEXT PRIMARY KEY,
    status       TEXT NOT NULL,       -- ok | problem
    category     TEXT,                -- для problem: «неверная дата», «не понял перенос», ...
    note         TEXT,
    sampled      INTEGER NOT NULL,    -- 1 = диалог попал из случайной выборки, а не по флагу
    reviewed_at  TEXT NOT NULL
);
"""

_lock = threading.Lock()
_last_purge = 0.0


def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(TRACE_DB)
    conn.execute("PRAGMA journal_mode=WAL")  # этап 6 сможет читать, пока сервер пишет
    return conn


def init() -> None:
    with _connect() as conn:
        conn.executescript(SCHEMA)
        # база, созданная до этапа 6b, — добавляем новые колонки
        cols = {r[1] for r in conn.execute("PRAGMA table_info(turns)")}
        for col, decl in (("flags", "TEXT NOT NULL DEFAULT '[]'"),
                          ("events", "TEXT NOT NULL DEFAULT '[]'"),
                          ("redacted", "INTEGER NOT NULL DEFAULT 0")):
            if col not in cols:
                conn.execute(f"ALTER TABLE turns ADD COLUMN {col} {decl}")


def _digits(phone: str) -> str:
    return "".join(c for c in phone if c.isdigit())[-10:]


# Номера самой клиники (основной, дежурный) — публичные, их не прячем
CLINIC_PHONES = tools.CLINIC_PHONES


def mask(text: str) -> str:
    """512-555-0101 -> ***-***-0101 (в тексте, аргументах и результатах тулов)."""
    return tools.PHONE_RE.sub(
        lambda m: m.group() if _digits(m.group()) in CLINIC_PHONES else "***-***-" + _digits(m.group())[-4:],
        text)


def _json(raw):
    try:
        return json.loads(raw) if isinstance(raw, str) else raw
    except json.JSONDecodeError:
        return raw


def record(*, session_id: str, ip: str, user_msg: str, turn=None, reply: str,
           turn_no: int, latency: float, error: str | None = None) -> None:
    """Пишет ход. Никогда не роняет ответ пациенту: ошибка трейса только в лог."""
    global _last_purge
    try:
        steps = [{"tool": name, "args": _json(args), "result": _json(result)}
                 for name, args, result in (turn.steps if turn else [])]
        steps_json = mask(json.dumps(steps, ensure_ascii=False))
        u = turn.usage if turn else None
        with _lock, _connect() as conn:
            prior = conn.execute("SELECT user_msg, steps FROM turns WHERE session_id = ?"
                                 " ORDER BY turn_no, id", (session_id,)).fetchall()
            turn_flags = _flags(prior, mask(user_msg), reply, steps_json, steps,
                                latency, turn.fallbacks if turn else 0, error, db.clinic_now())
            row = (
                datetime.now().strftime("%Y-%m-%d %H:%M:%S"), CLINIC_ID, session_id, turn_no,
                PROMPT_VERSION, hashlib.sha256(ip.encode()).hexdigest()[:12],
                mask(user_msg), mask(reply), steps_json,
                turn.llm_calls if turn else 0, turn.fallbacks if turn else 0,
                u.prompt_tokens if u else 0, u.completion_tokens if u else 0,
                u.cost if u else 0.0, latency, error,
                json.dumps(turn_flags), json.dumps(flagger.events(steps)),
            )
            conn.execute(
                "INSERT INTO turns (ts, clinic_id, session_id, turn_no, prompt_version, ip_hash,"
                " user_msg, reply, steps, llm_calls, fallbacks, prompt_tokens,"
                " completion_tokens, cost, latency, error, flags, events)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", row)
            if time.time() - _last_purge > 3600:  # срок хранения проверяем раз в час
                cutoff = (datetime.now() - timedelta(days=RETENTION_DAYS)).strftime("%Y-%m-%d")
                redact(conn, cutoff)
                _last_purge = time.time()
    except Exception:
        log.exception("trace write failed, session=%s", session_id)


def redact(conn: sqlite3.Connection, cutoff: str) -> None:
    """Стереть текст ходов старше cutoff ('YYYY-MM-DD') и заметки к этим диалогам."""
    conn.execute("UPDATE turns SET user_msg = '', reply = '', steps = '[]', redacted = 1"
                 " WHERE ts < ? AND redacted = 0", (cutoff,))
    conn.execute("UPDATE reviews SET note = NULL WHERE note IS NOT NULL AND session_id IN"
                 " (SELECT session_id FROM turns WHERE redacted = 1)")


def _flags(prior, user_msg: str, reply: str, steps_json: str, steps: list[dict],
           latency: float, fallbacks: int, error: str | None, now: datetime) -> list[str]:
    """prior — (user_msg, steps) предыдущих ходов этой сессии; now — время клиники на этом ходе:
    оно есть в промпте, бот вправе его назвать («it's around 4 AM»), в том числе до часа."""
    known = flagger.times_from(user_msg) | flagger.times_from(steps_json)
    known |= {f"{now:%H:%M}", f"{now:%H}:00"}
    # время окончания найденных слотов: «9:00 AM would run until about 10:00» (sim 11.12)
    known |= {t for s in steps for t in checks._end_times(s.get("result"))}
    done_before = False
    for prev_msg, prev_steps in prior:
        known |= flagger.times_from(prev_msg) | flagger.times_from(prev_steps)
        known |= {t for s in json.loads(prev_steps or "[]") for t in checks._end_times(s.get("result"))}
        done_before |= bool(set(flagger.events(json.loads(prev_steps or "[]")))
                            & {"booked", "rescheduled", "cancelled", "callback"})
    return flagger.compute(user_msg=user_msg, reply=reply, steps=steps, latency=latency,
                           fallbacks=fallbacks, error=error, known_times=known,
                           prev_user_msg=prior[-1][0] if prior else None,
                           done_before=done_before)


def reflag() -> int:
    """Пересчитать флаги и события всех ходов: после правки правил в flags.py.
    Запуск в контейнере:  docker exec dental /app/.venv/bin/python tracing.py"""
    init()
    with _connect() as conn:
        # стёртые ходы не трогаем: из пустого текста флаги и события не восстановить
        rows = conn.execute("SELECT id, session_id, user_msg, reply, steps, latency, fallbacks,"
                            " error, ts FROM turns WHERE redacted = 0"
                            " ORDER BY session_id, turn_no, id").fetchall()
        prior_by_session: dict[str, list] = {}
        for id_, sid, msg, reply, steps_json, latency, fallbacks, error, ts in rows:
            prior = prior_by_session.setdefault(sid, [])
            steps = json.loads(steps_json)
            # ts — время сервера; на VPS это время клиники (TZ=America/Chicago в Dockerfile)
            now = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
            turn_flags = _flags(prior, msg, reply, steps_json, steps, latency, fallbacks, error, now)
            conn.execute("UPDATE turns SET flags = ?, events = ? WHERE id = ?",
                         (json.dumps(turn_flags), json.dumps(flagger.events(steps)), id_))
            prior.append((msg, steps_json))
    return len(rows)


if __name__ == "__main__":
    print(f"re-flagged {reflag()} turns in {TRACE_DB}")