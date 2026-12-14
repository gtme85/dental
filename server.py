"""HTTP API агента клиники.

POST /v1/chat  {"session_id": null | "...", "message": "..."}  ->  {"session_id": "...", "reply": "..."}
GET  /health

Сессии (история диалога + Session с ожидающими подтверждения действиями) живут в памяти
процесса, поэтому uvicorn запускается с одним воркером. Сессия без активности 30 минут
удаляется; клиент с устаревшим session_id просто получает новую.

Защита открытого адреса (каждый ответ стоит денег):
  - лимит сообщений с одного IP в минуту и в сутки;
  - не больше MAX_SESSIONS_PER_IP одновременных сессий с одного IP;
  - дневной бюджет на модель для всего сервера — страхует от атаки со многих IP.
За Caddy IP клиента приходит в X-Forwarded-For, поэтому uvicorn запускается с
--proxy-headers (иначе все пациенты были бы «одним IP» — адресом Caddy).

Запуск:  uv run uvicorn server:app --port 8000
"""
import logging
import os
import threading
import time
import uuid
from collections import defaultdict, deque
from datetime import date

from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

import admin
import calendar_view
import choices
import db
import tracing
from agent import Agent
from llm import LLM, FallbackLLM

MODEL = os.getenv("MODEL", "qwen/qwen4-35b-a3b")
REASONING = os.getenv("REASONING", "low")
FALLBACK_MODEL = os.getenv("FALLBACK_MODEL", "anthropic/claude-haiku-5.5")
FALLBACK_REASONING = os.getenv("FALLBACK_REASONING", "off")
# Обычный вызов Qwen занимает 1–5 с, самые медленные в прогонах — около 14 с.
PRIMARY_TIMEOUT = float(os.getenv("PRIMARY_TIMEOUT", "15"))
SESSION_TTL = 30 * 60      # секунд без сообщений, после которых сессия удаляется
MAX_SESSIONS = 500         # потолок памяти: на каждую сессию — история сообщений
MAX_MESSAGE_LEN = 1000     # пациенту хватит; длиннее — почти наверняка мусор или атака
RATE_PER_MINUTE = int(os.getenv("RATE_PER_MINUTE", "10"))   # человек пишет реже
RATE_PER_DAY = int(os.getenv("RATE_PER_DAY", "200"))
MAX_SESSIONS_PER_IP = int(os.getenv("MAX_SESSIONS_PER_IP", "5"))
DAILY_BUDGET_USD = float(os.getenv("DAILY_BUDGET_USD", "5"))  # ~15 000 ходов по нынешней цене
FALLBACK_REPLY = ("Sorry, I'm having trouble right now. "
                  "Please call us at (512) 555-0142.")

log = logging.getLogger("server")
app = FastAPI(title="Maple Grove Dental assistant")
app.include_router(admin.router)  # /admin: просмотр трейсов, только с ADMIN_PASSWORD
app.include_router(calendar_view.router)  # /admin/calendar: расписание, тот же пароль
llm = FallbackLLM(
    primary=LLM(MODEL, reasoning=REASONING, timeout=PRIMARY_TIMEOUT, max_retries=0),
    fallback=LLM(FALLBACK_MODEL, reasoning=FALLBACK_REASONING, timeout=20, max_retries=1),
)

db.init_db()  # каждый старт: создаёт недостающие таблицы; расписание — только если база пустая
tracing.init()

_sessions: dict[str, dict] = {}
_sessions_lock = threading.Lock()
_hits: dict[str, deque] = defaultdict(deque)  # IP -> время сообщений за последние сутки
_spend = {"day": None, "usd": 0.0}
_limits_lock = threading.Lock()


def _check_rate(ip: str) -> None:
    now = time.time()
    with _limits_lock:
        q = _hits[ip]
        while q and now - q[0] > 86400:
            q.popleft()
        if len(q) >= RATE_PER_DAY or sum(now - t < 60 for t in q) >= RATE_PER_MINUTE:
            raise HTTPException(429, "Too many messages. Please wait a minute or call (512) 555-0142.")
        q.append(now)
        if len(_hits) > 10_000:  # не копим память на IP, которые давно не писали
            for k in [k for k, v in _hits.items() if not v or now - v[-1] > 86400]:
                del _hits[k]


def _budget_left() -> bool:
    with _limits_lock:
        if _spend["day"] != date.today():
            _spend.update(day=date.today(), usd=0.0)
        return _spend["usd"] < DAILY_BUDGET_USD


def _add_spend(usd: float) -> None:
    with _limits_lock:
        _spend["usd"] += usd


def _get_session(session_id: str | None, ip: str) -> tuple[str, dict]:
    now = time.time()
    with _sessions_lock:
        for sid in [k for k, v in _sessions.items() if now - v["seen"] > SESSION_TTL]:
            del _sessions[sid]
        if session_id in _sessions:
            s = _sessions[session_id]
        else:
            if len(_sessions) >= MAX_SESSIONS:
                raise HTTPException(503, "Too many active chats, please try again later.")
            if sum(v["ip"] == ip for v in _sessions.values()) >= MAX_SESSIONS_PER_IP:
                raise HTTPException(429, "Too many open chats. Please continue in an existing one.")
            session_id = uuid.uuid4().hex
            s = {"agent": Agent(llm), "lock": threading.Lock(), "ip": ip}
            _sessions[session_id] = s
        s["seen"] = now
        return session_id, s


class ChatIn(BaseModel):
    session_id: str | None = None
    message: str = Field(min_length=1, max_length=MAX_MESSAGE_LEN)


class Choice(BaseModel):
    label: str   # текст на кнопке
    send: str    # что уйдёт от имени пациента при нажатии
    kind: str = ""  # "slot" — время (поле ввода блокируется до выбора), "confirm" — да/нет


class ChatOut(BaseModel):
    session_id: str
    reply: str
    choices: list[Choice] = []  # варианты времени или «Yes, confirm»; строит код, не модель


INDEX_HTML = Path(__file__).parent / "static" / "index.html"


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(INDEX_HTML)


@app.get("/health")
def health() -> dict:
    return {"status": "ok", "sessions": len(_sessions)}


# def, а не async def: агент синхронный, FastAPI сам выполнит его в пуле потоков
@app.post("/v1/chat", response_model=ChatOut)
def chat(req: ChatIn, request: Request) -> ChatOut:
    ip = request.client.host if request.client else "unknown"
    _check_rate(ip)
    session_id, s = _get_session(req.session_id, ip)
    if not _budget_left():
        log.error("daily budget $%.2f exhausted", DAILY_BUDGET_USD)
        return ChatOut(session_id=session_id, reply=FALLBACK_REPLY)
    # одна сессия — один ход за раз: иначе два сообщения перемешают историю и барьеры подтверждения
    if not s["lock"].acquire(blocking=False):
        raise HTTPException(429, "Please wait for the previous reply.")
    message = req.message.strip()
    turn, error, buttons = None, None, []
    t0 = time.perf_counter()
    try:
        # клик по уже занятому времени: агент узнаёт об этом до ответа, а не после имени и телефона
        note = None
        try:
            note = choices.taken_pick(message, s.setdefault("slots", {}))
        except Exception:
            log.exception("taken_pick failed, session=%s", session_id)
        turn = s["agent"].run(f"{message}\n\n{note}" if note else message)
        _add_spend(turn.usage.cost)
        reply = turn.content
    except Exception as e:
        log.exception("agent failed, session=%s", session_id)
        error, reply = type(e).__name__, FALLBACK_REPLY
    finally:
        s["lock"].release()
    if turn is not None and error is None:
        try:  # кнопки — удобство: их ошибка не должна ломать ответ
            buttons = choices.build(turn.steps, reply, s.setdefault("slots", {}), message)
        except Exception:
            log.exception("choices failed, session=%s", session_id)
    tracing.record(session_id=session_id, ip=ip, user_msg=message, turn=turn, reply=reply,
                   turn_no=s["agent"].session.turn, latency=time.perf_counter() - t0, error=error)
    return ChatOut(session_id=session_id, reply=reply, choices=buttons)