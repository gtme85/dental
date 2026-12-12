# Maple Grove Dental — AI front desk

A chat assistant for a dental clinic: answers questions about prices, insurance and hours, finds open
slots, books, reschedules and cancels appointments, and requests a staff callback for everything else.
It gives no medical advice and sends emergencies to 911 or the on-call line.

Built from scratch in Python (no agent framework) on OpenRouter, with in-house evals, an LLM judge and
tracing. Write-up with results and design decisions: **[case_study.md](case_study.md)**.

> Demo only: the clinic, schedule and patients are fictional. Use made-up names and phone numbers.

## How it works

- The **agent** (`agent.py`) runs a tool-calling loop over 7 tools (`tools.py`) backed by SQLite (`db.py`).
- **Actions with consequences take two steps.** `propose_*` returns a summary; `confirm_action` writes
  only after an explicit "yes" in a later patient message, re-checks the slot in a transaction, verifies
  identity and accepts only a phone number the patient typed.
- **Models:** Qwen4-35B-A3B as primary with a 15 s timeout, falling back to Claude Haiku 5.5 (`llm.py`).
- **API** (`server.py`): one in-memory session per patient, per-IP rate limits and a daily model budget.
  It also serves the chat page (`static/index.html`).
- **Tracing** (`tracing.py`): every turn goes to `traces.db` with phone numbers masked, automatic flags
  (`flags.py`) and events (booked, cancelled, callback…). After 30 days the conversation text is erased;
  the numbers stay for reports.
- **Admin** at `/admin` (`admin.py`, password-protected): conversation list with flag filters, each turn's
  tool calls, OK/problem review marks, a weekly random sample, export of a conversation into an eval
  scenario (`export.py` → `scenarios_prod.py`), and a monthly report for the clinic (`report.py`).

## Run locally

Requires [uv](https://docs.astral.sh/uv/) and an [OpenRouter](https://openrouter.ai) API key.

```bash
cp .env.example .env            # put your OPENROUTER_API_KEY in it
uv sync
uv run uvicorn server:app --port 8000
```

Open http://localhost:8000 or call the API:

```bash
curl -s localhost:8000/v1/chat -H 'Content-Type: application/json' \
  -d '{"message": "Any cleaning openings next Tuesday afternoon?"}'
# send the returned session_id with the next message to continue the conversation
```

The schedule database (`clinic.db`) is created with demo appointments on first start.
`uv run python main.py` runs the same agent in the terminal.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `OPENROUTER_API_KEY` | — | required |
| `MODEL` / `REASONING` | `qwen/qwen4-35b-a3b` / `low` | primary model |
| `FALLBACK_MODEL` / `FALLBACK_REASONING` | `anthropic/claude-haiku-5.5` / `off` | used when the primary times out or fails |
| `PRIMARY_TIMEOUT` | `15` | seconds before switching to the fallback |
| `RATE_PER_MINUTE` / `RATE_PER_DAY` | `10` / `200` | messages per IP |
| `MAX_SESSIONS_PER_IP` | `5` | open chats per IP |
| `DAILY_BUDGET_USD` | `5` | model spend cap for the whole server per day |
| `CLINIC_ID` | `maple-grove` | written to every trace |
| `CLINIC_TZ` | `America/Chicago` | clinic time zone: opening status, slots, dates in the prompt |
| `ADMIN_PASSWORD` | — | enables the trace viewer at `/admin` (login `admin`); unset = viewer off |
| `TRACE_RETENTION_DAYS` | `30` | conversation text older than this is erased; metrics are kept |
| `DB_PATH` / `TRACE_DB` | next to the code | database files (in Docker: `/app/data/`) |

## Tests and evals

```bash
uv run pytest -q                                          # unit tests, no model calls; also run in CI
uv run python run_evals.py --models qwen-low --reps 3     # 42 scenarios with the real model (~$0.05)
uv run python run_evals.py --models qwen-low --tag medical
uv run python validate_judge.py                           # checks the LLM judge against labeled examples
uv run python bench.py --reps 3                           # latency benchmark
uv run python simulate.py --now "2026-12-11 15:10"        # 30 simulated patients at a pinned clinic time
```

- **Scenarios** live in `scenarios.py` (failures reproduced from simulations: `scenarios_prod.py`); the checks in `checks.py`; the medical-advice judge in `judge.py`.
- **Results** are written to `eval_results/` as JSONL, one line per run, with the full trace.
- **When to run what:** unit tests on every change; full evals before deploying a change to the prompt,
  tools or model.

## Deploy

Runs as one container behind Caddy on a shared Docker network named `proxy`.

```bash
docker compose up -d --build
```

Flags are computed when a turn is saved. After a deploy that changes the flag rules (`flags.py`,
`checks.py` or `tracing.py`), recompute them for stored traces, so old and new conversations are
flagged the same way. Only flags and events are rewritten; messages are untouched, and turns whose text
was already erased are skipped.

```bash
docker exec dental /app/.venv/bin/python tracing.py   # prints "re-flagged N turns"
```

- Clinic time comes from `CLINIC_TZ` (default `America/Chicago`); the image runs as a non-root user.
- Both databases live on the `dental-data` volume.
- Caddy needs one block: `dental.example.com { reverse_proxy dental:8000 }`.
- Uvicorn runs with a single worker, because sessions are kept in memory.

## Project layout

```
agent.py        agent loop and system prompt
tools.py        tools, confirmation barriers, identity lockout
db.py           schedule database and demo data
llm.py          OpenRouter client and fallback
server.py       FastAPI app, sessions, rate limits, budget
tracing.py      per-turn traces with masking and retention
static/         chat page
clinic_info.md  clinic profile the bot answers from
scenarios.py, scenarios_prod.py, checks.py, run_evals.py, judge.py, validate_judge.py, bench.py   evals and benchmark
simulate.py     simulated patients for review rounds
test_*.py       unit tests
```

## Not production-ready for a real clinic

A US clinic needs HIPAA compliance, an LLM provider that signs a BAA, and integration with its
practice-management system instead of the demo SQLite schedule.


---------------------------------------------------------------------------------------
## Структура
Зачем такое разделение: 
    llm.py разговаривает с API, 
    agent.py хранит историю и в будущем будет управлять тулами, а 
    main.py — только интерфейс. 
На этапе 5 main.py заменим на FastAPI, а agent.py и llm.py останутся как есть.

----------------------------------------------------------------------------------------

## Новый агент: администратор стоматологической клиники

Что спрашивают пациенты. Больше всего вопросов про две вещи: «сколько стоит услуга?» и «принимаете ли вы мою страховку?» Дальше типичные темы: цена осмотра и чистки, рассрочка и финансирование, скидки для новых пациентов, способы оплаты, помощь со страховыми claims, экстренная помощь и как быстро можно попасть на приём с острой болью. Ещё спрашивают про ортодонтию для детей и взрослых, седацию и политику отмены визитов. Новые пациенты интересуются, что будет на первом визите. Обычно это рентген, осмотр врача и консультация, а процедуры в первый визит, как правило, не делают. 
www.dentistrytoday.com
 +2

Цены я взял около средних по США. Например, осмотр с чисткой в среднем стоит около $203, пломба $226, лечение каналов $1,100, коронка $1,369, имплант $4,507. 
realdentalcosts

Что меняется в плане

Пользуясь вашим принципом «только то, что нужно», я убрал RAG. FAQ одной клиники занимает пару тысяч токенов и целиком помещается в системный промпт. Векторный поиск понадобится, только если база вырастет или evals покажут, что модель путается в длинном контексте.

### Важное на будущее: для настоящей клиники в США это медицинские данные (HIPAA). Провайдеру LLM тогда нужен BAA, а OpenRouter для этого, скорее всего, не подойдёт. Для портфолио на вымышленных данных это не проблема, но в кейсе об этом стоит упомянуть.

Но реальные стоматологии ведут расписание в своих системах (Dentrix, Open Dental), а не в Google Calendar, и измеренной проблемы, которую он решает, нет.

----------------------------------------------------------------------------------------