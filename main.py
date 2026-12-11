import json
import os
from dataclasses import asdict
from datetime import datetime

from dotenv import load_dotenv

load_dotenv()

import db
from agent import Agent
from llm import LLM

db.init_db()
llm = LLM(model=os.environ["MODEL"], reasoning=os.getenv("REASONING") or None)
agent = Agent(llm)
total = 0.0
trace_file = open("traces.jsonl", "a", encoding="utf-8")

print(f"model={llm.model} reasoning={llm.reasoning}  (exit — выход)")
while True:
    q = input("\nyou> ").strip()
    if q in {"exit", "quit"}:
        break
    t = agent.run(q)

    for name, args, result in t.steps:
        print(f"  🔧 {name}({args})\n     -> {result[:300]}")
    u = t.usage
    total += u.cost
    print(f"agent> {t.content}")
    print(f"  [{t.llm_calls} LLM calls | {u.latency:.1f}s | in {u.prompt_tokens} "
          f"out {u.completion_tokens} (reasoning {u.reasoning_tokens}) | "
          f"${u.cost:.6f} | total ${total:.6f}]")

    # полный ход в лог: результаты тулов без обрезки
    trace_file.write(json.dumps({
        "ts": datetime.now().isoformat(timespec="seconds"),
        "model": llm.model,
        "reasoning": llm.reasoning,
        "user": q,
        "steps": [{"tool": n, "args": a, "result": r} for n, a, r in t.steps],
        "answer": t.content,
        "llm_calls": t.llm_calls,
        "usage": asdict(t.usage),
    }, ensure_ascii=False) + "\n")
    trace_file.flush()

trace_file.close()