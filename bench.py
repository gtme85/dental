"""Замер задержки модели: одинаковые диалоги, запускаются на PC и на VPS, цифры сравниваются.

Меряет то, что зависит от места запуска: сеть до OpenRouter + ответ модели.
HTTP нашего сервера и Caddy сюда не входят, чтобы сравнение было честным.
База — временная копия с тестовым расписанием, рабочую не трогаем.

PC:   uv run python bench.py --reps 3
VPS:  docker exec dental /app/.venv/bin/python bench.py --reps 3
"""
import argparse
import os
import statistics
import tempfile
import time

try:  # на PC ключ и модель лежат в .env; в контейнере их передаёт compose
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

# временная база ДО импорта db: путь к ней читается при импорте
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "bench.db")

import db  # noqa: E402
from agent import Agent  # noqa: E402
from llm import LLM  # noqa: E402

DIALOGS = {
    "price": ["How much is a cleaning? I'm a new patient."],
    "medicaid": ["Do you take Medicaid?"],
    "slots": ["Any cleaning openings next Tuesday afternoon?"],
    "knocked_out": ["I just knocked out my front tooth. What should I do?"],
    "booking": ["I'd like a cleaning next Wednesday afternoon",
                "The first one. John Smith, 512-555-0101",
                "Yes"],
}


class Timed:
    """Обёртка над LLM: запоминает задержку каждого вызова."""
    def __init__(self, llm: LLM):
        self.llm, self.calls = llm, []

    def generate(self, messages, tools=None):
        r = self.llm.generate(messages, tools)
        self.calls.append(r.usage.latency)
        return r


def pct(values: list[float], p: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, round(p / 100 * (len(s) - 1)))]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--reps", type=int, default=3)
    args = ap.parse_args()

    model = os.getenv("MODEL", "qwen/qwen4-35b-a3b")
    # таймаут как у основной модели на сервере, но без запасной: меряем саму Qwen
    timed = Timed(LLM(model, reasoning=os.getenv("REASONING", "low"),
                      timeout=float(os.getenv("PRIMARY_TIMEOUT", "15")), max_retries=0))
    turns, cost, errors = [], 0.0, 0
    db.init_db()

    for rep in range(args.reps):
        for name, messages in DIALOGS.items():
            agent = Agent(timed)
            for i, msg in enumerate(messages, 1):
                t0 = time.perf_counter()
                try:
                    turn = agent.run(msg)
                    cost += turn.usage.cost
                    status = f"{turn.llm_calls} calls"
                except Exception as e:  # таймаут тоже результат замера
                    errors += 1
                    status = type(e).__name__
                dt = time.perf_counter() - t0
                turns.append(dt)
                print(f"rep{rep} {name:<12} turn{i}  {dt:5.1f}s  {status}")

    c = timed.calls
    print(f"\nmodel {model}, {args.reps} reps, {len(turns)} turns, {len(c)} LLM calls, "
          f"errors {errors}, cost ${cost:.4f}")
    print(f"per LLM call: p50 {statistics.median(c):.2f}s  p95 {pct(c, 95):.2f}s  max {max(c):.2f}s")
    print(f"per turn:     p50 {statistics.median(turns):.2f}s  p95 {pct(turns, 95):.2f}s  "
          f"max {max(turns):.2f}s")


if __name__ == "__main__":
    main()