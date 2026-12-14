"""Админка трейсов (этап 6a): список диалогов и просмотр одного диалога с вызовами тулов.

Только чтение traces.db. Вход по HTTP Basic: логин admin, пароль из ADMIN_PASSWORD.
Без ADMIN_PASSWORD админка выключена (404), чтобы случайно не открыть её без пароля.

Весь текст пациента экранируется: пациент может прислать <script>, а открывать
эту страницу будет человек с доступом ко всем диалогам.
"""
import html
import json
import os
import random
import secrets
import sqlite3
from datetime import date, datetime, timedelta
from urllib.parse import parse_qs, quote, urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials

import export
import flags as flagger
import report
import tracing

router = APIRouter(prefix="/admin", include_in_schema=False)
_basic = HTTPBasic(realm="dental-admin", auto_error=False)

SLOW_SEC = flagger.SLOW_SEC
PROBLEMS = [f for f, sev in flagger.SEVERITY.items() if sev != "low"]
ABANDON_MIN = 30  # запись предложена, «да» нет, и пациент молчит дольше — брошена
NAV = ("<p><a href='/admin'>Conversations</a> · <a href='/admin/sample'>Weekly sample</a>"
       " · <a href='/admin/report'>Monthly report</a> · <a href='/admin/calendar'>Calendar</a></p>")


def _auth(creds: HTTPBasicCredentials | None = Depends(_basic)) -> None:
    password = os.getenv("ADMIN_PASSWORD")
    if not password:
        raise HTTPException(404)
    ok = creds is not None and secrets.compare_digest(creds.username, "admin") \
        and secrets.compare_digest(creds.password.encode(), password.encode())
    if not ok:
        raise HTTPException(401, headers={"WWW-Authenticate": 'Basic realm="dental-admin"'})


def _query(sql: str, args=()) -> list[sqlite3.Row]:
    conn = sqlite3.connect(f"file:{tracing.TRACE_DB}?mode=ro", uri=True)  # только чтение
    conn.row_factory = sqlite3.Row
    try:
        return conn.execute(sql, args).fetchall()
    finally:
        conn.close()


e = lambda v: html.escape(str(v if v is not None else ""))  # noqa: E731

CSS = """
body{font:14px/1.45 system-ui,sans-serif;margin:24px;color:#1f2a24;background:#f7f5f0}
h1{font-size:18px;margin:0 0 12px} a{color:#2f5d4a}
table{border-collapse:collapse;width:100%;background:#fff}
th,td{border-bottom:1px solid #e2ddd2;padding:6px 8px;text-align:left;vertical-align:top}
th{font-size:12px;color:#6b746e;font-weight:600}
form{display:flex;gap:8px;align-items:center;margin-bottom:12px;flex-wrap:wrap}
input{padding:4px 6px;font:inherit} .num{text-align:right;white-space:nowrap}
.bad{color:#a3361d;font-weight:600} .warn{color:#8a5a00} .muted{color:#6b746e;font-size:12px}
.flag{display:inline-block;border-radius:4px;padding:0 5px;margin:1px 2px 1px 0;font-size:12px}
.high{background:#f6d5cc;color:#7a2210} .medium{background:#f6e7c1;color:#6b4a00}
.low{background:#e4e9e5;color:#44504a} .ev{font-size:12px;color:#2f5d4a}
select{padding:4px;font:inherit}
.turn{background:#fff;border:1px solid #e2ddd2;border-radius:8px;padding:10px 14px;margin:10px 0}
.msg{white-space:pre-wrap;margin:4px 0} .who{font-size:12px;color:#6b746e}
details{margin:4px 0} pre{background:#f4f1ea;padding:8px;overflow-x:auto;font-size:12px;margin:4px 0}
"""


def _badges(names) -> str:
    return "".join(f"<span class='flag {flagger.SEVERITY.get(n, 'low')}'>{e(n)}</span>"
                   for n in sorted(set(names), key=lambda n: ("high", "medium", "low")
                                   .index(flagger.SEVERITY.get(n, "low"))))


def _merge(concat: str | None) -> list[str]:
    """group_concat JSON-списков по ходам -> один список (с повторами)."""
    out = []
    for part in (concat or "").split("|"):
        out += json.loads(part) if part else []
    return out


def _page(title: str, body: str) -> HTMLResponse:
    return HTMLResponse(f"<!DOCTYPE html><html><head><meta charset='utf-8'>"
                        f"<title>{e(title)}</title><style>{CSS}</style></head>"
                        f"<body>{body}</body></html>")


@router.get("", response_class=HTMLResponse)
def sessions(day: str = "", q: str = "", errors: bool = False, slow: bool = False,
             flag: str = "", abandoned: bool = False, review: str = "",
             _=Depends(_auth)) -> HTMLResponse:
    where, args = [], []
    if review == "none":
        where.append("session_id NOT IN (SELECT session_id FROM reviews)")
    elif review in ("ok", "problem"):
        where.append("session_id IN (SELECT session_id FROM reviews WHERE status = ?)")
        args.append(review)
    if day:
        where.append("ts LIKE ?")
        args.append(f"{day}%")
    if q:
        where.append("session_id IN (SELECT session_id FROM turns WHERE user_msg LIKE ? OR reply LIKE ?)")
        args += [f"%{q}%", f"%{q}%"]
    wanted = PROBLEMS if flag == "problems" else [flag] if flag in flagger.SEVERITY else []
    if wanted:
        where.append("session_id IN (SELECT session_id FROM turns WHERE "
                     + " OR ".join("flags LIKE ?" for _ in wanted) + ")")
        args += [f'%"{f}"%' for f in wanted]
    having = []
    if abandoned:
        cutoff = (datetime.now() - timedelta(minutes=ABANDON_MIN)).strftime("%Y-%m-%d %H:%M:%S")
        having.append("events_all LIKE '%\"proposed\"%' AND events_all NOT LIKE '%\"booked\"%'"
                      " AND events_all NOT LIKE '%\"rescheduled\"%'"
                      f" AND events_all NOT LIKE '%\"cancelled\"%' AND MAX(ts) < '{cutoff}'")
    if errors:
        having.append("errors > 0")
    if slow:
        having.append(f"max_latency > {SLOW_SEC}")
    sql = f"""
        SELECT session_id, clinic_id, MIN(ts) AS started, COUNT(*) AS turns,
               SUM(cost) AS cost, MAX(latency) AS max_latency, SUM(fallbacks) AS fallbacks,
               SUM(error IS NOT NULL) AS errors,
               group_concat(flags, '|') AS flags_all, group_concat(events, '|') AS events_all,
               (SELECT user_msg FROM turns f WHERE f.session_id = t.session_id
                ORDER BY turn_no LIMIT 1) AS first_msg,
               (SELECT status FROM reviews rv WHERE rv.session_id = t.session_id) AS rv_status,
               (SELECT category FROM reviews rv WHERE rv.session_id = t.session_id) AS rv_category
        FROM turns t
        {"WHERE " + " AND ".join(where) if where else ""}
        GROUP BY session_id
        {"HAVING " + " AND ".join(having) if having else ""}
        ORDER BY started DESC LIMIT 200"""
    rows = _query(sql, args)

    trs = "".join(
        f"<tr><td><a href='/admin/session/{e(r['session_id'])}'>{e(r['started'])}</a></td>"
        f"<td>{e(r['clinic_id'])}</td><td>{e(r['first_msg'])[:90]}</td>"
        f"<td>{_badges(_merge(r['flags_all']))}</td>"
        f"<td class='ev'>{e(', '.join(sorted(set(_merge(r['events_all'])))))}</td>"
        f"<td class='num'>{r['turns']}</td><td class='num'>${r['cost']:.4f}</td>"
        f"<td class='num {'warn' if r['max_latency'] > SLOW_SEC else ''}'>{r['max_latency']:.1f} s</td>"
        f"<td class='num'>{r['fallbacks'] or ''}</td>"
        f"<td class='num bad'>{r['errors'] or ''}</td><td>{_review_cell(r)}</td></tr>"
        for r in rows)
    form = (f"<form><input type='date' name='day' value='{e(day)}'>"
            f"<input name='q' placeholder='search text' value='{e(q)}'>"
            f"<label><input type='checkbox' name='errors' value='1' {'checked' if errors else ''}> errors</label>"
            f"<label><input type='checkbox' name='slow' value='1' {'checked' if slow else ''}> slow &gt;{SLOW_SEC}s</label>"
            f"<label><input type='checkbox' name='abandoned' value='1' {'checked' if abandoned else ''}>"
            f" abandoned booking</label>"
            "<select name='flag'><option value=''>any flags</option>"
            f"<option value='problems' {'selected' if flag == 'problems' else ''}>problems (high+medium)</option>"
            + "".join(f"<option {'selected' if flag == f else ''}>{e(f)}</option>" for f in flagger.SEVERITY)
            + "</select><select name='review'>"
            + "".join(f"<option value='{v}' {'selected' if review == v else ''}>{label}</option>"
                      for v, label in [("", "any review"), ("none", "not reviewed"),
                                       ("problem", "problem"), ("ok", "ok")])
            + "</select>"
            f"<button>Filter</button> <a href='/admin'>reset</a></form>")
    return _page("Conversations", f"{NAV}<h1>Conversations ({len(rows)})</h1>{form}"
                 "<table><tr><th>Started</th><th>Clinic</th><th>First message</th><th>Flags</th>"
                 "<th>Outcome</th><th>Turns</th>"
                 "<th>Cost</th><th>Slowest turn</th><th>Fallbacks</th><th>Errors</th><th>Review</th></tr>"
                 f"{trs}</table>")


def _review_cell(r) -> str:
    if r["rv_status"] == "ok":
        return "<span class='ev'>ok</span>"
    if r["rv_status"] == "problem":
        return f"<span class='bad'>{e(r['rv_category'] or 'problem')}</span>"
    return ""


def _pretty(value) -> str:
    return e(json.dumps(value, ensure_ascii=False, indent=2))


@router.get("/session/{session_id}", response_class=HTMLResponse)
def session(session_id: str, sample: bool = False, _=Depends(_auth)) -> HTMLResponse:
    rows = _query("SELECT * FROM turns WHERE session_id = ? ORDER BY turn_no, id", (session_id,))
    if not rows:
        raise HTTPException(404, "No such conversation")

    turns = []
    for r in rows:
        steps = json.loads(r["steps"])
        tools_html = "".join(
            f"<details><summary>{e(s['tool'])}"
            f"{' <span class=bad>error</span>' if isinstance(s['result'], dict) and 'error' in s['result'] else ''}"
            f"</summary><div class='muted'>args</div><pre>{_pretty(s['args'])}</pre>"
            f"<div class='muted'>result</div><pre>{_pretty(s['result'])}</pre></details>"
            for s in steps)
        meta = (f"{e(r['ts'])} · {r['latency']:.1f} s · {r['llm_calls']} LLM calls · "
                f"${r['cost']:.5f} · prompt {e(r['prompt_version'])}"
                + (f" · <span class='warn'>{r['fallbacks']} fallback</span>" if r["fallbacks"] else "")
                + (f" · <span class='bad'>{e(r['error'])}</span>" if r["error"] else ""))
        if r["redacted"]:
            meta += f" · <span class='muted'>text deleted after {tracing.RETENTION_DAYS} days</span>"
        turns.append(
            f"<div class='turn'><div class='muted'>Turn {r['turn_no']} · {meta}</div>"
            f"<div>{_badges(json.loads(r['flags']))}"
            f"<span class='ev'>{e(', '.join(json.loads(r['events'])))}</span></div>"
            f"<div class='who'>Patient</div><div class='msg'>{e(r['user_msg'])}</div>"
            f"{tools_html}"
            f"<div class='who'>Bot</div><div class='msg'>{e(r['reply'])}</div></div>")

    head = (f"{NAV}<h1>Conversation {e(session_id[:8])}</h1>"
            f"<p class='muted'>{e(rows[0]['clinic_id'])} · {len(rows)} turns · "
            f"${sum(r['cost'] for r in rows):.4f} · "
            f"<a href='/admin/session/{e(session_id)}/export'>export as eval scenario</a></p>")
    return _page(f"Conversation {session_id[:8]}",
                 head + _review_form(session_id, sample) + "".join(turns))


def _review_form(session_id: str, sample: bool) -> str:
    current = _query("SELECT * FROM reviews WHERE session_id = ?", (session_id,))
    cats = [r[0] for r in _query("SELECT DISTINCT category FROM reviews"
                                 " WHERE category IS NOT NULL ORDER BY category")]
    now = ""
    if current:
        c = current[0]
        now = (f"<p class='muted'>Reviewed {e(c['reviewed_at'])}: <b>{e(c['status'])}</b>"
               f"{' · ' + e(c['category']) if c['category'] else ''}"
               f"{' · ' + e(c['note']) if c['note'] else ''}"
               f"{' · from sample' if c['sampled'] else ''}</p>")
    sampled = int(sample or bool(current and current[0]["sampled"]))
    return (f"{now}<form method='post' action='/admin/session/{e(session_id)}/review'>"
            f"<input type='hidden' name='sampled' value='{sampled}'>"
            "<input name='category' list='cats' placeholder='problem category'>"
            "<datalist id='cats'>" + "".join(f"<option value='{e(c)}'>" for c in cats) + "</datalist>"
            "<input name='note' placeholder='note: what should have happened' size='40'>"
            "<button name='status' value='problem'>Problem</button>"
            "<button name='status' value='ok'>OK</button></form>")


def _same_origin(request: Request) -> bool:
    """Защита от CSRF: браузер с сохранённым паролем не должен принимать форму с чужого сайта."""
    source = request.headers.get("origin") or request.headers.get("referer") or ""
    return urlparse(source).netloc == request.headers.get("host")


@router.post("/session/{session_id}/review")
async def save_review(session_id: str, request: Request, _=Depends(_auth)) -> RedirectResponse:
    if not _same_origin(request):
        raise HTTPException(403, "Cross-site request")
    form = {k: v[0].strip() for k, v in parse_qs((await request.body()).decode()).items()}
    status = form.get("status")
    if status not in ("ok", "problem"):
        raise HTTPException(400, "status must be ok or problem")
    if not _query("SELECT 1 FROM turns WHERE session_id = ? LIMIT 1", (session_id,)):
        raise HTTPException(404, "No such conversation")
    with tracing._connect() as conn:
        conn.execute(
            "INSERT INTO reviews (session_id, status, category, note, sampled, reviewed_at)"
            " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(session_id) DO UPDATE SET"
            " status = excluded.status, category = excluded.category, note = excluded.note,"
            " sampled = excluded.sampled, reviewed_at = excluded.reviewed_at",
            (session_id, status, (form.get("category") or None) if status == "problem" else None,
             form.get("note") or None, int(form.get("sampled") == "1"),
             datetime.now().strftime("%Y-%m-%d %H:%M:%S")))
    return RedirectResponse(f"/admin/session/{quote(session_id)}", status_code=303)


@router.get("/sample", response_class=HTMLResponse)
def sample(n: int = 20, days: int = 7, _=Depends(_auth)) -> HTMLResponse:
    """Случайные диалоги за последние дни, без флагов-фильтров: флаги ловят только известные
    проблемы, новые находятся глазами. Выборка постоянна в пределах недели (seed = неделя),
    поэтому её можно разбирать в несколько заходов; разобранные уходят из списка."""
    since = (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d")
    ids = [r[0] for r in _query("SELECT DISTINCT session_id FROM turns WHERE ts >= ?"
                                " ORDER BY session_id", (since,))]
    year, week, _wd = date.today().isocalendar()
    picked = random.Random(f"{year}-W{week}").sample(ids, min(n, len(ids)))
    reviewed = {r[0]: r[1] for r in _query("SELECT session_id, status FROM reviews")}
    first = {r[0]: r[1] for r in _query(
        "SELECT session_id, user_msg FROM turns WHERE turn_no = 1")}
    todo = [s for s in picked if s not in reviewed]
    items = "".join(
        f"<tr><td><a href='/admin/session/{e(s)}?sample=1'>{e(s[:8])}</a></td>"
        f"<td>{e(first.get(s, ''))[:90]}</td></tr>" for s in todo)
    done = len(picked) - len(todo)
    return _page("Weekly sample",
                 f"{NAV}<h1>Weekly sample {year}-W{week:02d}</h1>"
                 f"<p class='muted'>{len(picked)} random conversations from the last {days} days · "
                 f"{done} reviewed, {len(todo)} left</p>"
                 "<table><tr><th>Conversation</th><th>First message</th></tr>"
                 f"{items}</table>")


@router.get("/session/{session_id}/export", response_class=PlainTextResponse)
def export_scenario(session_id: str, _=Depends(_auth)) -> PlainTextResponse:
    """Заготовка сценария для scenarios_prod.py — скопировать целиком в список PROD."""
    rows = _query("SELECT * FROM turns WHERE session_id = ? ORDER BY turn_no, id", (session_id,))
    if not rows:
        raise HTTPException(404, "No such conversation")
    if any(r["redacted"] for r in rows):
        raise HTTPException(410, "Conversation text was deleted by the retention policy")
    review = _query("SELECT * FROM reviews WHERE session_id = ?", (session_id,))
    return PlainTextResponse(export.to_scenario(rows, review[0] if review else None))


REPORT_CSS = """
.cards{display:flex;gap:12px;flex-wrap:wrap;margin:12px 0}
.card{background:#fff;border:1px solid #e2ddd2;border-radius:8px;padding:10px 16px;min-width:130px}
.card b{display:block;font-size:24px;color:#2f5d4a} .card span{font-size:12px;color:#6b746e}
.bar{background:#2f5d4a;height:12px;border-radius:2px;display:inline-block;vertical-align:middle}
h2{font-size:16px;margin:24px 0 8px} table.r{width:auto;min-width:360px}
@media print{.noprint{display:none}}
"""


def _table(rows: list[tuple], head: tuple) -> str:
    if not rows:
        return "<p class='muted'>none</p>"
    return ("<table class='r'><tr>" + "".join(f"<th>{e(h)}</th>" for h in head) + "</tr>"
            + "".join("<tr>" + "".join(f"<td>{c}</td>" for c in row) + "</tr>" for row in rows)
            + "</table>")


@router.get("/report", response_class=HTMLResponse)
def monthly_report(month: str = "", client: bool = False, _=Depends(_auth)) -> HTMLResponse:
    month = month or date.today().strftime("%Y-%m")
    try:
        datetime.strptime(month, "%Y-%m")
    except ValueError:
        raise HTTPException(400, "month must be YYYY-MM")
    r = report.build(month)
    title = f"{tracing.CLINIC_ID} · {datetime.strptime(month, '%Y-%m'):%B %Y}"
    conv = r["conversations"] or 1
    cards = "".join(f"<div class='card'><b>{v}</b><span>{e(k)}</span></div>" for k, v in [
        ("conversations", r["conversations"]),
        ("outside office hours", f"{r['after_hours']} ({100 * r['after_hours'] // conv}%)"),
        ("appointments booked", r["booked"]), ("rescheduled", r["rescheduled"]),
        ("cancelled", r["cancelled"]), ("callback requests for staff", r["callbacks"])])
    peak = max(r["by_day"].values(), default=1)
    days = _table([(e(d), f"<span class='bar' style='width:{120 * n // peak}px'></span> {n}")
                   for d, n in r["by_day"].items()], ("Day", "Conversations"))
    clinic_part = (f"<h1>{e(title)}</h1><div class='cards'>{cards}</div>"
                   "<h2>Appointments booked by service</h2>"
                   + _table([(e(s), n) for s, n in r["by_service"].items()], ("Service", "Booked"))
                   + f"<h2>Conversations per day</h2>{days}")
    if client:
        return _page(title, f"<style>{REPORT_CSS}</style>{clinic_part}")

    sev = flagger.SEVERITY
    sample = (f"<b>{r['sample_problems']} of {r['sample_reviewed']}</b>"
              + (f" ({100 * r['sample_problems'] // r['sample_reviewed']}%)" if r["sample_reviewed"] else "")
              + " had a problem"
              + (" (too few to judge: aim for 20+ a week)" if r["sample_reviewed"] < 20 else ""))
    internal = (
        "<h2>Internal — not for the clinic</h2><div class='cards'>"
        + "".join(f"<div class='card'><b>{v}</b><span>{e(k)}</span></div>" for k, v in [
            ("conversations with problem flags", r["problem_sessions"]),
            ("abandoned bookings", r["abandoned"]),
            ("model cost", f"${r['cost']:.2f}"),
            ("cost per conversation", f"${r['cost'] / conv:.4f}"),
            ("turn latency p50 / p95", f"{r['latency_p50']:.1f} / {r['latency_p95']:.1f} s"),
            ("fallbacks / errors", f"{r['fallbacks']} / {r['errors']}")])
        + "</div><h2>Flags (conversations)</h2>"
        + _table([(f"<span class='flag {sev.get(f, 'low')}'>{e(f)}</span>", n)
                  for f, n in sorted(r["flagged"].items(),
                                     key=lambda x: (("high", "medium", "low").index(sev.get(x[0], "low")),
                                                    -x[1]))], ("Flag", "Conversations"))
        + f"<h2>Review</h2><p>Reviewed {r['reviewed']} conversations. "
          f"Random sample: {sample}. This is the best estimate of real quality.</p>"
        + _table([(e(c), n) for c, n in r["review_problems"].most_common()], ("Problem category", "Conversations"))
        + "<h2>Prompt versions in use</h2>"
        + _table([(e(v), e(x["first"]), x["turns"]) for v, x in r["versions"].items()],
                 ("Version", "First seen", "Turns")))
    picker = (f"<form class='noprint'><input type='month' name='month' value='{e(month)}'>"
              f"<button>Show</button> <a href='/admin/report?month={e(month)}&client=1'>"
              "client version (print or save as PDF)</a></form>")
    return _page(f"Report {month}", f"<style>{REPORT_CSS}</style><div class='noprint'>{NAV}</div>"
                 f"{picker}{clinic_part}{internal}")