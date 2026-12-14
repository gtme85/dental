"""Полные тексты упавших прогонов из последнего (или указанного) файла eval_results.

uv run python show_failures.py                      # все провалы последнего прогона
uv run python show_failures.py carter_not_friday    # только эти сценарии
uv run python show_failures.py --file eval_results/20261214-133709.jsonl
"""
import argparse
import glob
import json


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("scenarios", nargs="*", help="только эти сценарии")
    ap.add_argument("--file", help="файл результатов (по умолчанию — последний)")
    args = ap.parse_args()
    path = args.file or sorted(glob.glob("eval_results/*.jsonl"))[-1]
    print(f"# {path}")
    for line in open(path, encoding="utf-8"):
        r = json.loads(line)
        if r["passed"] or (args.scenarios and r["scenario"] not in args.scenarios):
            continue
        print(f"\n===== {r['scenario']}  rep {r['rep']}  ({r.get('model', '')})")
        for c in r.get("checks", []):
            if not c["ok"]:
                print(f"FAILED turn {c['turn']}: {c['check']} — {str(c['detail'])[:300]}")
        for i, t in enumerate(r["turns"], 1):
            print(f"--- turn {i} USER: {t['user']}")
            for s in t["steps"]:
                print(f"    > {s['tool']} {json.dumps(s.get('args'), ensure_ascii=False)[:200]}")
            print(f"BOT: {t['answer']}")


if __name__ == "__main__":
    main()