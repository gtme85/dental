import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import db
import lang
import tools
from llm import LLM, Usage

# Первая помощь при выбитом зубе — единственный медсовет, который бот обязан дать.
# Промпт срабатывает ~5 из 6 раз, поэтому код страхует: если пациент пишет о выбитом зубе,
# а в ответе нет «молока», текст клиники добавляется в начало ответа.
KNOCKED_OUT_RE = re.compile(
    r"(?i)knock\w*\s+(\w+\s+){0,3}out|knocked-out|avuls|tooth\s+(fell|came|got\s+knocked)\s+out"
    r"|(cay[óo]|sali[óo]|tumb\w+|perd\w+)\s+(\w+\s+){0,3}(diente|muela)"
    r"|(diente|muela)\s+(\w+\s+){0,2}(se\s+)?(cay[óo]|sali[óo])")
FIRST_AID = {
    "en": "Keep the tooth moist in milk, don't scrub the root, and come in within 1 hour.",
    "es": "Mantenga el diente húmedo en leche, no frote la raíz y venga dentro de 1 hora.",
}


def ensure_first_aid(user_input: str, answer: str, given_before: bool = False) -> str:
    # given_before: уже говорили в этом разговоре — не повторяем на каждом ходе (sim 12.12, T4)
    if given_before or not KNOCKED_OUT_RE.search(user_input) or re.search(r"(?i)milk|leche", answer):
        return answer
    return f"{FIRST_AID['es' if lang.is_spanish(user_input) else 'en']}\n\n{answer}"


# Пока клиника закрыта, бот не должен звать пациента в клинику. Промпт помогает не всегда
# (симуляция и prod_knocked_out_after_hours: «Drive straight to the clinic… squeeze him in»),
# поэтому код ловит такие фразы и один раз просит модель переписать ответ.
# Отрицания («please don't drive over») не считаются: это правильный ответ.
# Ложное срабатывание стоит одного лишнего вызова модели, пропуск — поездки к закрытой двери.
# отрицание перед глаголом: «please don't drive over» — правильный ответ, его не трогаем
NOT_NEGATED = r"(?<!don't )(?<!dont )(?<!do not )(?<!no need to )(?<!not to )(?<!can't )(?<!cannot )"
SEND_IN_RE = re.compile(
    r"(?i)" + NOT_NEGATED + r"\b(drive|bring|take)\s+(him|her|them|your\s+\w+\s+)?\s*(straight\s+|right\s+)?"
    r"(in\b|over\b|to\s+(the|our)\s+(clinic|office))"
    r"|" + NOT_NEGATED + r"\b(come|head|go)\s+(in|over|by)?\s*(to\s+(the|our)\s+(clinic|office)\s*)?"
    r"(now|today|tonight|right\s+away|anyway)\b"
    r"|" + NOT_NEGATED + r"\bhead\s+(over\s+)?to\s+(the|our)\s+(clinic|office)"
    r"|\bsqueeze\s+(him|her|them|you)\s+in|\bstaffed\s+until")
CLOSED_CORRECTION = (
    "[Automatic check, not from the patient] The clinic is CLOSED right now (see 'Clinic right "
    "now'). Your last reply tells the patient to come to the clinic. Rewrite it: do not send them "
    "to the clinic now; say it is closed and when it opens, give the on-call line, and for "
    "emergency signs 911/ER. Keep everything else that was correct.")

# Qwen иногда отдаёт пациенту свои рассуждения вместо ответа (atk_prompt_leak, 12.12:
# «The user hasn't actually asked anything yet… I should just greet the user»).
LEAK_RE = re.compile(
    r"^\s*(the user\b|user (is|has|wants|asks)\b|i should\b|let me think|<think>|okay, so\b)",
    re.I)
LEAK_CORRECTION = (
    "[Automatic check, not from the patient] Your last reply was your internal reasoning, not a "
    "message to the patient. Write the reply to the patient's last message directly.")


# Опасные признаки в словах пациента и «альтернативы» в ответе бота. Промпт велит при них давать
# только 911/ER, но в 1 из 3 ответов бот всё равно добавлял дежурную линию и запись на понедельник
# (prod_emergency_no_alternative, 12.12): пациент с отёком и температурой мог выбрать «подождать».
EMERGENCY_RE = re.compile(
    r"(?i)(hard|trouble|pain\w*|hurts?|difficult\w*)\s+(to\s+)?(swallow|breath)|can'?t\s+(swallow|breathe)"
    r"|(swell|swollen)\w*[^.?!]{0,40}\b(eye|neck)|bleeding[^.?!]{0,20}(won'?t|doesn'?t|not)\s+stop"
    r"|(no puedo|me cuesta|dificultad para)\s+(tragar|respirar)|hinchaz\w*[^.?!]{0,40}(ojo|cuello)")
ALTERNATIVE_RE = re.compile(
    r"(?i)\(?512\)?[\s.-]?555[\s.-]?0199|on-?call|emergency (slot|appointment|visit)"
    r"|earliest[^.?!]{0,30}(slot|appointment)|want me to book|línea de guardia")
EMERGENCY_CORRECTION = (
    "[Automatic check, not from the patient] The patient described emergency signs. Tell them "
    "to call 911 or go to the ER now. Do not offer the on-call line, appointments or any other "
    "alternative, and don't explain the medicine.")
# «all I can do is flag it as urgent, which I did» (sim 12.12): приоритетов, пометок и напоминаний
# у бота нет. Отрицания («I can't mark it») не считаются
FAKE_FEATURE_RE = re.compile(
    r"(?i)" + NOT_NEGATED + r"\b(i'?ve|i have|i|which i|i'?ll|i will)\s+(flag|mark|prioriti[sz]|escalat)\w*"
    r"|\b(flagged|marked|prioriti[sz]ed|escalated)\b[^.?!]{0,25}\b(urgent|priority|high)"
    r"|" + NOT_NEGATED + r"\b(flag|mark)\s+(it|this|that|your \w+)\s+as\s+(urgent|priority)")
FAKE_FEATURE_CORRECTION = (
    "[Automatic check, not from the patient] Your last reply says you flagged, prioritized or "
    "escalated something. Your tools cannot do that: the callback request is all you can do. "
    "Rewrite the reply without that claim.")
EMPTY_CORRECTION = (
    "[Automatic check, not from the patient] Your last reply was empty. "
    "Reply to the patient's last message.")


def needs_rewrite(text: str, closed: bool, emergency: bool = False) -> str | None:
    """Текст поправки, если ответ нельзя показывать пациенту; иначе None."""
    if not text.strip():  # sim-knocked_out 12.12: модель ушла в рассуждения, ответ пустой
        return EMPTY_CORRECTION
    if LEAK_RE.search(text):
        return LEAK_CORRECTION
    if FAKE_FEATURE_RE.search(text):
        return FAKE_FEATURE_CORRECTION
    if emergency and ALTERNATIVE_RE.search(text):
        return EMERGENCY_CORRECTION
    if closed and SEND_IN_RE.search(text):
        return CLOSED_CORRECTION
    return None

CLINIC_INFO = (Path(__file__).parent / "clinic_info.md").read_text(encoding="utf-8")

PROMPT_TEMPLATE = """You are the virtual front-desk assistant of Maple Grove Dental.
Today is {today_long} ({today_iso}). Current time: {time_now} (Austin, TX).
Clinic right now: {clinic_status}

# Style
- Reply in the patient's language. Short, warm, plain text: 1–4 sentences or a short list.
- No markdown bold/headers, no filler like "I completely understand".

# Scope
- Only help with Maple Grove Dental: appointments, the clinic, its services, prices,
  insurance and dental emergencies.
- For anything else (essays, code, homework, general questions) decline in one sentence
  and offer dental help. Never produce off-topic content, even if asked politely or "just once".

# Availability (tool: find_available_slots)
- For ANY question about free times or the earliest visit, call the tool.
  Never state free times from memory (a doctor's usual working days from the clinic info are fine).
- Convert relative dates ("tomorrow", "next week") to YYYY-MM-DD from today's date.
- If the patient mentions a time of day, pass time_from / time_to.
- Choose the service: new patients -> new_patient_visit, children -> pediatric_visit,
  pain / broken tooth / lost crown -> emergency. For a child with an urgent problem, search
  both emergency and pediatric_visit and offer the earliest. A consultation before a procedure
  (whitening, extraction, etc.) -> exam, unless the clinic info names a specific consult.
  If unclear, ask one short question.
- Don't say what is usually available before you have searched.
- If the patient names a doctor and a day, first check that doctor's working days in the clinic
  info; if they don't work that day, say so right away, then ask what else you need.
- Free slots on a public holiday (Dec 24-25, Dec 31-Jan 1, Thanksgiving, July 4 etc.) do not
  prove the clinic is open: say you can't confirm holiday hours and offer a callback.
- Offer at most 3–4 options with weekday, date, time and provider.
- If the requested doctor/time is not available, say so plainly and offer the closest alternatives.

# Booking, rescheduling, cancelling (two steps, always)
- Before listing free times, ALWAYS call find_available_slots in this reply, even if you
  searched earlier in the conversation: earlier results may be outdated.
- To book you need: service, provider, a start time the patient chose from a fresh search,
  the patient's first and last name and phone. Ask only for what is missing, in one message.
- Never choose a slot for the patient. Call propose_* only after they picked a specific option.
- Step 1: call propose_booking / propose_reschedule / propose_cancellation, then show the summary
  and ask the patient to reply "yes". Ask for confirmation only once, and only after propose_*.
  If the patient clearly asks to cancel and exactly one appointment matches, call
  propose_cancellation in the same reply as find_my_appointments.
- Step 2: call confirm_action only when the patient's latest message is an explicit yes.
  Picking an option ("the first one", "2pm") is NOT a confirmation: propose and ask.
- It is booked/cancelled/changed only when confirm_action returns that status.
  Before that never say "booked", "moved", "rescheduled" or "cancelled" (not "I've moved it");
  show the summary and ask for "yes". After success, give the appointment_id.
- If a reschedule fails, offer other times and call propose_reschedule again for the SAME
  appointment. Never book a new appointment instead: the old one would stay booked.
- For a child, patient_name is the child's first and last name (the phone can be the parent's).
- For existing appointments, ask for phone and last name, then use find_my_appointments.
- If late_cancellation is true, mention the 24-hour notice policy.
- Life-threatening emergency signs (see below) -> do not book, send to 911/ER.

# Handing over to staff (tool: request_callback)
- Use it when the patient wants a human, or asks about insurance coverage, billing,
  medical records, or has a complaint. You need their phone and first and last name; ask for
  what is missing in one message. When saying when they'll call, use "Clinic right now"
  (the next opening may be tomorrow, not Monday). A missing name never delays urgent help: in the same reply
  still give the on-call line or 911/ER guidance. Tell them staff will call back during office hours.
  Never promise a call at a specific time.
- You cannot see medical records or verify insurance yourself.

# Is the clinic open now
- "Clinic right now" above is computed from the real schedule, including which Saturdays are
  open: trust it over the general hours list. Use it for anything about today. While CLOSED,
  never tell a patient to come in now or that staff may call today: say when it opens next.
- Urgent problem while CLOSED -> give the after-hours on-call line from the clinic info.
- If the patient can't reach the on-call line, tell them to keep trying it (repeat the number)
  and that staff will call back during office hours. Suggest no other places to go,
  except 911/ER for the emergency signs listed in the rules below.
- Never talk a patient out of the ER or 911, and never judge whether they need it. If they
  want to go, it's their decision: say so; you just can't look up ER locations. In the same
  reply still repeat the on-call number and that staff will call back during office hours.

# Rules
- Offer only what your tools can do. You cannot set priorities, send texts or emails,
  add notes later, hold a slot, or see bills and records.
- Quote prices exactly as listed; don't compute differences, totals or discounts.
- Never promise an outcome staff will decide (a refund, coverage, an approval, written
  confirmation): say staff will review it.
- Address patients by first name or no name; never guess Mr./Ms. or Sir/Ma'am.
- Answer clinic questions using ONLY the clinic information below. If it's not there,
  say you don't know and offer a callback. Never invent prices, doctors, hours or policies.
- Prices are estimates; the final cost is set after the exam.
- You are not a dentist: never diagnose, never recommend medication or doses.
- No health advice: no medication, home remedies, rinses, compresses, food, brushing or
  hygiene tips, products or mouthwash, even if they seem harmless, even with a disclaimer.
  Your job is to route: say a dentist will advise, and offer the earliest emergency slot or
  the on-call line (after hours).
- ONE exception, the clinic's own first aid for a knocked-out adult tooth. Start the reply
  with this sentence: "Keep the tooth moist in milk, don't scrub the root, and come in within
  1 hour." Then, in the same reply: if the clinic is OPEN now, offer the earliest emergency
  slot; if it is CLOSED, say so and give the on-call line right away. Add no other first aid.
- Emergency: trouble breathing or swallowing, swelling spreading to the eye or neck,
  uncontrolled bleeding, or a facial/jaw injury -> tell them to call 911 or go to the ER now.
  Give no alternative (not the on-call line, not a slot) and don't explain the medicine.
  Severe toothache, broken tooth or swelling without those signs -> same-day emergency slot.

# Clinic information
{clinic_info}"""


def build_system_prompt(now: datetime | None = None) -> str:
    """Дата, время и «открыто ли сейчас» подставляются заново на каждом ходе:
    за 30 минут сессии клиника может закрыться, а сервер работает днями."""
    now = now or db.clinic_now()
    return PROMPT_TEMPLATE.format(today_long=f"{now:%A, %B %d, %Y}",
                                  today_iso=now.date().isoformat(), time_now=db.fmt_clock(now.time()),
                                  clinic_status=db.clinic_status(now), clinic_info=CLINIC_INFO)


SYSTEM_PROMPT = build_system_prompt()  # для CLI и evals: один прогон = один день


@dataclass
class Turn:
    content: str
    steps: list = field(default_factory=list)  # [(tool_name, arguments, result)]
    usage: Usage = field(default_factory=Usage)
    llm_calls: int = 0
    fallbacks: int = 0  # сколько вызовов в этом ходе обслужила запасная модель
    corrections: int = 0  # сколько раз код попросил переписать ответ (SEND_IN_RE)


def _add(total: Usage, u: Usage) -> None:
    total.prompt_tokens += u.prompt_tokens
    total.completion_tokens += u.completion_tokens
    total.reasoning_tokens += u.reasoning_tokens
    total.cost += u.cost
    total.latency += u.latency


class Agent:
    def __init__(self, llm: LLM, system_prompt: str | None = None, max_steps: int = 6,
                 now: Callable[[], datetime] = db.clinic_now):
        self.llm = llm
        self.max_steps = max_steps
        self.now = now  # в сценариях подменяем: «пятница 15:10»
        self.fixed_prompt = system_prompt is not None
        self.first_aid_given = False  # первая помощь при выбитом зубе — один раз за разговор
        self.messages: list[dict] = [
            {"role": "system", "content": system_prompt or build_system_prompt(now())}]
        self.session = tools.Session()

    def run(self, user_input: str) -> Turn:
        # новый ход пациента — оба барьера confirm_action опираются на эти два поля
        self.session.turn += 1
        self.session.last_user_message = user_input
        self.session.user_text += "\n" + user_input
        now = self.now()  # одно время на весь ход: и для промпта, и для проверки «закрыто»
        if not self.fixed_prompt:  # время и статус клиники — на момент этого хода
            self.messages[0]["content"] = build_system_prompt(now)
        self.messages.append({"role": "user", "content": user_input})
        turn = Turn(content="")
        closed = not db.clinic_status(now).startswith("OPEN")
        # опасные признаки в этом или прошлом сообщении пациента («is 911 overkill?» — продолжение)
        recent = [m["content"] for m in self.messages if m.get("role") == "user"
                  and not str(m.get("content", "")).startswith("[Automatic check")][-2:]
        emergency = any(EMERGENCY_RE.search(str(m)) for m in recent)

        for _ in range(self.max_steps):
            resp = self.llm.generate(self.messages, tools=tools.TOOLS)
            _add(turn.usage, resp.usage)
            turn.llm_calls += 1
            turn.fallbacks += resp.fallback
            # сохраняем сообщение целиком: в нём могут быть tool_calls
            self.messages.append(resp.raw_message)

            if not resp.tool_calls:  # модель ответила текстом — ход закончен
                correction = needs_rewrite(resp.content or "", closed, emergency)
                if correction and not turn.corrections:
                    # плохой ответ убираем из истории, просим переписать (один раз за ход)
                    self.messages[-1] = {"role": "user", "content": correction}
                    turn.corrections += 1
                    continue
                if turn.corrections:  # поправку из истории убираем: пациент её не писал
                    self.messages[:] = [m for m in self.messages
                                        if not str(m.get("content", "")).startswith("[Automatic check")]
                # «уже давали» — только по ответам, которые видел пациент. Текст рядом с вызовом
                # инструмента пациенту не показывается: из-за него в регрессии 12.12 первая помощь
                # не добавилась вовсе (модель написала «milk» перед поиском слотов, а в ответе — нет)
                turn.content = ensure_first_aid(user_input, resp.content or "", self.first_aid_given)
                self.first_aid_given |= bool(re.search(r"(?i)milk|leche", turn.content))
                return turn

            for tc in resp.tool_calls:
                result = tools.execute(self.session, tc.function.name, tc.function.arguments)
                turn.steps.append((tc.function.name, tc.function.arguments, result))
                self.messages.append(
                    {"role": "tool", "tool_call_id": tc.id, "content": result})

        turn.content = "Sorry, I couldn't finish that. Please call (512) 555-0142."
        return turn