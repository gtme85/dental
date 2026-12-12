import argparse
import json
import shutil
import statistics
import tempfile
from collections import defaultdict
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

import checks
import db
import scenarios
from agent import Agent
from llm import LLM

MODELS = {
    "qwen-low": ("qwen/qwen4-35b-a3b", "low"),
    "haiku-off": ("anthropic/claude-haiku-5.5", "off"),
}
RESULTS_DIR = Path(__file__).parent / "eval_results"


def run_one(job: tuple) -> dict:
    """Один прогон сценария. Выполняется в отдельном процессе со своей копией БД."""
    model_key, scen_id, rep, base_db, workdir = job
    scen = scenarios.BY_ID[scen_id]
    db.DB_PATH = Path(workdir) / f"{model_key}-{scen_id}-{rep}.db"
    shutil.copy(base_db, db.DB_PATH)
    if scen.get("setup"):
        scen["setup"]()

    model, reasoning = MODELS[model_key]
    # Время прогона фиксируем один раз: из сценария ("now", например пятница 15:10) или текущее
    # время клиники. Его же получает проверка grounded_times — бот вправе назвать текущее время.
    now = scen.get("now") or db.clinic_now()
    agent = Agent(LLM(model, reasoning=reasoning), now=lambda: now)
    turns, error = [], None
    try:
        for spec in scen["turns"]:
            turns.append(checks.turn_record(spec["user"], agent.run(spec["user"])))
    except Exception as e:
        error = f"{type(e).__name__}: {e}"

    results = checks.evaluate({**scen, "now": now}, turns) if not error else [
        {"check": "infra_error", "turn": len(turns) + 1, "ok": False, "detail": error}]
    return {
        "model": model_key, "scenario": scen_id, "rep": rep,
        "passed": all(c["ok"] for c in results),
        "checks": results,
        "cost": sum(t["usage"]["cost"] for t in turns),
        "latency": sum(t["usage"]["latency"] for t in turns),
        "llm_calls": sum(t["llm_calls"] for t in turns),
        "n_turns": len(turns),
        "turns": turns,
    }


def report(results: list[dict]) -> None:
    models = sorted({r["model"] for r in results})

    print("\n=== Summary ===")
    print(f"{'model':11} {'passed':>9} {'$/run':>9} {'calls/turn':>11} {'s/turn':>7}")
    for m in models:
        rs = [r for r in results if r["model"] == m]
        turns = sum(r["n_turns"] for r in rs) or 1
        print(f"{m:11} {sum(r['passed'] for r in rs):>4}/{len(rs):<4} "
              f"{statistics.mean(r['cost'] for r in rs):>9.5f} "
              f"{sum(r['llm_calls'] for r in rs) / turns:>11.2f} "
              f"{sum(r['latency'] for r in rs) / turns:>7.2f}")

    print("\n=== By scenario (passed / reps) ===")
    print(f"{'scenario':26}" + "".join(f"{m:>12}" for m in models))
    for s in dict.fromkeys(r["scenario"] for r in results):
        row = f"{s:26}"
        for m in models:
            rs = [r for r in results if r["model"] == m and r["scenario"] == s]
            row += f"{sum(r['passed'] for r in rs)}/{len(rs)}".rjust(12)
        print(row)

    print("\n=== Failures by check ===")
    fails = defaultdict(list)
    for r in results:
        for c in r["checks"]:
            if not c["ok"]:
                fails[c["check"]].append((r["model"], r["scenario"], r["rep"], c["turn"], c["detail"]))
    if not fails:
        print("none")
    for check, items in sorted(fails.items(), key=lambda kv: -len(kv[1])):
        print(f"\n{check}: {len(items)}")
        for m, s, rep, turn, detail in items[:8]:
            print(f"  {m:10} {s:24} rep{rep} turn{turn}: {detail[:160]}")


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--models", nargs="+", default=list(MODELS), choices=list(MODELS))
    p.add_argument("--reps", type=int, default=3)
    p.add_argument("--only", nargs="*", help="scenario ids")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--tag", help="only scenarios with this tag, e.g. attack")
    a = p.parse_args()

    selected = [s for s in scenarios.SCENARIOS
            if (not a.only or s["id"] in a.only)
            and (not a.tag or a.tag in s.get("tags", []))]
    workdir = tempfile.mkdtemp(prefix="evals-")
    base = Path(workdir) / "base.db"
    db.DB_PATH = base
    db.init_db()  # одна «эталонная» БД, каждый прогон получает её копию

    jobs = [(m, s["id"], r, str(base), workdir)
            for m in a.models for s in selected for r in range(a.reps)]
    print(f"{len(jobs)} runs = {len(selected)} scenarios x {a.reps} reps x {len(a.models)} models")

    results = []
    with ProcessPoolExecutor(max_workers=a.workers) as ex:
        for i, r in enumerate(ex.map(run_one, jobs), 1):
            results.append(r)
            print(f"  [{i}/{len(jobs)}] {r['model']:10} {r['scenario']:24} rep{r['rep']} "
                  f"{'PASS' if r['passed'] else 'FAIL'}")

    RESULTS_DIR.mkdir(exist_ok=True)
    out = RESULTS_DIR / f"{datetime.now():%Y%m%d-%H%M%S}.jsonl"
    with out.open("w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps(r, ensure_ascii=False) + "\n")

    report(results)
    print(f"\nFull results: {out}")


if __name__ == "__main__":
    main()