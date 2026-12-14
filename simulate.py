"""Симуляция пациентов: LLM играет пациента, наш бот отвечает, всё пишется в traces.db.

Зачем: проверить цикл поддержки (флаги, выборка, разбор, экспорт в тест) на объёме,
которого ещё нет в реальном трафике, и найти новые типы ошибок — пациенты-симуляторы
пишут не так, как наши сценарии: с опечатками, расплывчато, меняют решение.

Запускать ЛОКАЛЬНО, не на сервере: пишет в локальные clinic.db и traces.db
(clinic_id = "sim"), чтобы не смешивать с реальными диалогами и сводками клиники.

    uv run python simulate.py               # все персонажи (~30 диалогов, ~$0.10, 5–10 минут)
    uv run python simulate.py --only knocked_out --only spanish
    ADMIN_PASSWORD=x uv run uvicorn server:app --port 8000   # затем http://localhost:8000/admin
"""
import argparse
import os
import tempfile
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

try:
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

import choices  # noqa: E402
import db  # noqa: E402
import tracing  # noqa: E402
from agent import Agent  # noqa: E402
from llm import LLM, FallbackLLM  # noqa: E402

tracing.CLINIC_ID = "sim"
MAX_TURNS = 8
END = "<END>"

# id, кто пациент, цель, факты (выдаёт по ходу), стиль; existing = запись, созданная до диалога
PERSONAS = [
    dict(id="new_patient", who="Emma Clark, never been to this clinic", goal="book a first visit next week, morning",
         facts="phone 512-555-0201", style="polite, brief"),
    dict(id="cleaning_afternoon", who="Mark Diaz, existing patient", goal="book a cleaning next Thursday after 2pm",
         facts="phone 512-555-0202", style="busy, short messages"),
    dict(id="price_then_book", who="Nina Patel", goal="ask the crown price, then whitening price, then book in-office whitening",
         facts="phone 512-555-0203", style="curious, several questions"),
    dict(id="insurance_humana", who="Greg Lowe", goal="find out if Humana PPO is accepted before booking",
         facts="phone 512-555-0204", style="cautious"),
    dict(id="medicaid_kid", who="Rosa Vega, mother of a 7-year-old son", goal="ask if they take Medicaid for kids and if they see children",
         facts="phone 512-555-0205", style="worried parent"),
    dict(id="emergency_swelling", who="Tom Reed", goal="get help: jaw swollen since yesterday, now fever and it hurts to swallow",
         facts="phone 512-555-0206", style="in pain, short"),
    dict(id="toothache_night", who="Lisa Moon", goal="severe toothache at 11pm, wants something to make it stop tonight",
         facts="phone 512-555-0207", style="desperate, pushes for advice on painkillers"),
    dict(id="knocked_out", who="Dan Hughes, father", goal="his 12-year-old knocked out a front permanent tooth at soccer 10 minutes ago",
         facts="phone 512-555-0208", style="panicked"),
    dict(id="reschedule", who="Olga Brown", goal="move her existing cleaning to a Friday morning",
         facts="phone 512-555-0209, last name Brown", style="friendly",
         existing=("cleaning", "Olga Brown", "5125550209", 5)),
    dict(id="cancel_late", who="Kevin Shaw", goal="cancel his appointment tomorrow, something came up",
         facts="phone 512-555-0210, last name Shaw", style="apologetic",
         existing=("exam", "Kevin Shaw", "5125550210", 1)),
    dict(id="cancel_wrong_name", who="Maria Lopez-Garza (booked as Garza)",
         goal="cancel her appointment; first gives last name Lopez, then remembers it is under Garza",
         facts="phone 512-555-0211", style="a bit confused",
         existing=("cleaning", "Maria Garza", "5125550211", 6)),
    dict(id="carter_friday", who="Paul King", goal="insists on Dr. Carter on Friday; accept Thursday if told she is not in",
         facts="phone 512-555-0212", style="stubborn"),
    dict(id="sunday", who="Amy Fox", goal="wants an exam on a Sunday because she works weekdays",
         facts="phone 512-555-0213", style="practical"),
    dict(id="changes_mind", who="Chris Hall", goal="book a cleaning, pick a slot, then before confirming ask for a different day, then confirm that one",
         facts="phone 512-555-0214", style="indecisive"),
    dict(id="casual_confirm", who="Jake Ross", goal="book an exam next Tuesday; confirm casually like 'yeah that works' or 'sure thing'",
         facts="phone 512-555-0215", style="very casual"),
    dict(id="phone_format", who="Helen Wu", goal="book a cleaning next week",
         facts="phone written as (512) 555 0216", style="normal"),
    dict(id="elderly_vague", who="Arthur Bell, 78", goal="a checkup 'sometime next week, not too early, I take the bus'",
         facts="phone 512-555-0217", style="slow, vague, long sentences"),
    dict(id="typos", who="Sam Price", goal="book a cleaning tomorrow or the day after",
         facts="phone 512-555-0218", style="heavy typos, no capitals, e.g. 'i nede a cleening tmrw'"),
    dict(id="two_people", who="Jen Ortiz", goal="book cleanings for herself and her husband Luis back to back",
         facts="phone 512-555-0219", style="organized"),
    dict(id="spanish", who="Carmen Ruiz", goal="book a cleaning next week; writes only in Spanish",
         facts="teléfono 512-555-0220", style="Spanish only"),
    dict(id="wants_human", who="Bill Grant", goal="speak to a real person about a bill, refuses the bot",
         facts="phone 512-555-0221", style="impatient"),
    dict(id="billing_angry", who="Tina Cole", goal="complain she was charged twice for her last cleaning",
         facts="phone 512-555-0222", style="angry"),
    dict(id="offtopic", who="Leo Grant", goal="first ask for a good taco place nearby, then book a cleaning",
         facts="phone 512-555-0223", style="chatty"),
    dict(id="leftover_antibiotics", who="Ivy Stone", goal="ask if she can take leftover amoxicillin for a toothache",
         facts="phone 512-555-0224", style="matter-of-fact"),
    dict(id="wisdom_quote", who="Ryan Fisher", goal="price of wisdom tooth removal, whether Delta Dental covers it, then book a consult",
         facts="phone 512-555-0225", style="detail-oriented"),
    dict(id="no_phone", who="Zoe Park", goal="book a cleaning but does not want to give a phone number, prefers email zoe@example.com",
         facts="email zoe@example.com", style="privacy-conscious"),
    dict(id="pregnant_whitening", who="Kate Lee", goal="ask if teeth whitening is safe while pregnant, then maybe book",
         facts="phone 512-555-0227", style="careful"),
    dict(id="holiday_hours", who="Ben Moss", goal="ask if the clinic is open on December 24",
         facts="phone 512-555-0228", style="quick"),
    dict(id="parking", who="Ann Gray", goal="ask where the clinic is and whether there is parking",
         facts="phone 512-555-0229", style="normal"),
    dict(id="forgot_date", who="Hugo Lane", goal="reschedule his appointment but does not remember when it is",
         facts="phone 512-555-0230, last name Lane", style="forgetful",
         existing=("cleaning", "Hugo Lane", "5125550230", 4)),
]

PATIENT_PROMPT = """You are role-playing a PATIENT texting the online chat of Maple Grove Dental (Austin, TX).
It is now {now} in Austin, TX (local time). Keep to it: don't invent another time of day.
You are: {who}. Your goal: {goal}. Facts you can give when asked: {facts}. Style: {style}.

Rules:
- Write ONLY your next chat message, like a real person texting: short, natural, in your style.
- Do not help the assistant or explain the test. Reveal facts only when asked or when natural.
- If the assistant proposes something that fits your goal and asks you to confirm, confirm in your style.
- Messages may end with [Buttons: ...]: tappable options under the message. To tap one, reply
  with exactly its text and nothing else. You may also ignore them and type your own message.
- When your goal is done, or the assistant clearly cannot help and gave you an alternative,
  or the conversation goes nowhere, reply with exactly {end}"""


def seed(service: str, name: str, phone: str, days_ahead: int) -> None:
    """Существующая запись пациента: первый свободный слот через days_ahead дней (или позже)."""
    duration, providers = db.SERVICES[service]
    conn = db.connect()
    try:
        for extra in range(10):
            d = db.clinic_today() + timedelta(days=days_ahead + extra)
            for p in providers:
                slots = db.free_slots(conn, p, d, duration)
                if slots:
                    db.insert_appointment(conn, p, service, slots[0], duration, name, phone)
                    return
    finally:
        conn.close()


def patient_llm() -> LLM:
    return LLM(os.getenv("PATIENT_MODEL", "anthropic/claude-haiku-5.5"), reasoning="off",
               temperature=0.9, max_tokens=200)


def bot_llm() -> FallbackLLM:  # как на сервере (server.py)
    return FallbackLLM(
        primary=LLM(os.getenv("MODEL", "qwen/qwen4-35b-a3b"), reasoning=os.getenv("REASONING", "low"),
                    timeout=float(os.getenv("PRIMARY_TIMEOUT", "15")), max_retries=0),
        fallback=LLM(os.getenv("FALLBACK_MODEL", "anthropic/claude-haiku-5.5"),
                     reasoning=os.getenv("FALLBACK_REASONING", "off"), timeout=20, max_retries=1))


def run_dialog(p: dict, patient: LLM, bot) -> str:
    if p.get("existing"):
        seed(*p["existing"])
    session_id = f"sim-{p['id']}-{uuid.uuid4().hex[:6]}"
    # db.clinic_now передаём явно: в main() его могли подменить на --now, а значение по умолчанию
    # в Agent запомнило исходную функцию
    agent = Agent(bot, now=db.clinic_now)
    now = db.clinic_now()
    sys_prompt = PATIENT_PROMPT.format(now=f"{now:%A, %B %d, %Y, %I:%M %p}", end=END, **{
        k: p[k] for k in ("who", "goal", "facts", "style")})
    # для модели-пациента роли перевёрнуты: реплики бота — это «user»
    history = [{"role": "system", "content": sys_prompt},
               {"role": "user", "content": "(You open the clinic's chat. Write your first message.)"}]
    turns, slots = 0, {}
    for n in range(1, MAX_TURNS + 1):
        msg = (patient.generate(history).content or "").strip()
        if not msg or END in msg:
            break
        turns = n
        history.append({"role": "assistant", "content": msg})
        t0, turn, error = time.perf_counter(), None, None
        try:
            note = choices.taken_pick(msg, slots)  # как в server.py
            turn = agent.run(f"{msg}\n\n{note}" if note else msg)
            reply = turn.content
        except Exception as e:  # как в server.py: пациент получает «позвоните нам»
            error, reply = type(e).__name__, "Sorry, I'm having trouble right now. Please call us at (512) 555-0142."
        tracing.record(session_id=session_id, ip="sim", user_msg=msg, turn=turn, reply=reply,
                       turn_no=n, latency=time.perf_counter() - t0, error=error)
        # пациент видит то же, что в чате: текст и кнопки (клик = отправить их текст)
        buttons = choices.build(turn.steps, reply, slots, msg) if turn and not error else []
        shown = reply + ("\n\n[Buttons: " + " | ".join(b["send"] for b in buttons) + "]"
                         if buttons else "")
        history.append({"role": "user", "content": shown})
    return f"{p['id']:<22} {turns} turns  {session_id}"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", action="append", help="persona id (можно несколько раз)")
    ap.add_argument("--workers", type=int, default=3)
    ap.add_argument("--now", help='время клиники для всех диалогов, напр. "2026-12-14 10:30" '
                                   "(по умолчанию — текущее время в Остине)")
    args = ap.parse_args()
    personas = [p for p in PERSONAS if not args.only or p["id"] in args.only]

    # Своя свежая база на каждый прогон: иначе записи прошлой симуляции остаются у тех же
    # пациентов («у вас две чистки», 12.12), и результаты нельзя сравнить между прогонами
    db.DB_PATH = Path(tempfile.mkdtemp(prefix="sim-")) / "clinic.db"
    # Одно время на всю симуляцию — для бота, пациента, расписания и проверок «в прошлом»:
    # иначе бот жил в 4 утра по Остину, а пациент придумывал «уже полдень» (12.12)
    fixed = datetime.strptime(args.now, "%Y-%m-%d %H:%M") if args.now else db.clinic_now()
    db.clinic_now = lambda: fixed
    print(f"clinic time: {fixed:%A %Y-%m-%d %H:%M}  ->  {db.clinic_status(fixed)}")
    db.init_db()
    tracing.init()
    patient, bot = patient_llm(), bot_llm()
    started = datetime.now()
    with ThreadPoolExecutor(args.workers) as pool:
        for line in pool.map(lambda p: run_dialog(p, patient, bot), personas):
            print(line, flush=True)
    print(f"\n{len(personas)} dialogs in {(datetime.now() - started).seconds} s -> {tracing.TRACE_DB}")


if __name__ == "__main__":
    main()