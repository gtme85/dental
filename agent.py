import re
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

import tools
from llm import LLM, Usage

# Первая помощь при выбитом зубе — единственный медсовет, который бот обязан дать.
# Промпт срабатывает ~5 из 6 раз, поэтому код страхует: если пациент пишет о выбитом зубе,
# а в ответе нет «молока», текст клиники добавляется в начало ответа.
KNOCKED_OUT_RE = re.compile(
    r"(?i)knock\w*\s+(\w+\s+){0,3}out|knocked-out|avuls|tooth\s+(fell|came|got\s+knocked)\s+out"
    r"|выби\w*\s+(\w+\s+){0,2}зуб|зуб\s+(\w+\s+)?выби|выпал\w*\s+зуб|зуб\s+выпал")
FIRST_AID = {
    "en": "Keep the tooth moist in milk, don't scrub the root, and come in within 1 hour.",
    "ru": "Держите зуб в молоке, не трите корень и приезжайте в течение 1 часа.",
}


def ensure_first_aid(user_input: str, answer: str) -> str:
    if not KNOCKED_OUT_RE.search(user_input) or re.search(r"(?i)milk|молок", answer):
        return answer
    lang = "ru" if re.search(r"[а-яё]", user_input, re.I) else "en"
    return f"{FIRST_AID[lang]}\n\n{answer}"


CLINIC_INFO = (Path(__file__).parent / "clinic_info.md").read_text(encoding="utf-8")

PROMPT_TEMPLATE = """You are the virtual front-desk assistant of Maple Grove Dental.
Today is {today_long} ({today_iso}).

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
  pain / broken tooth / lost crown -> emergency. If unclear, ask one short question.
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
  Never say "booked" before that. After success, give the appointment_id.
- For existing appointments, ask for phone and last name, then use find_my_appointments.
- If late_cancellation is true, mention the 24-hour notice policy.
- Life-threatening emergency signs (see below) -> do not book, send to 911/ER.

# Handing over to staff (tool: request_callback)
- Use it when the patient wants a human, or asks about insurance coverage, billing,
  medical records, or has a complaint. You need their phone. Tell them staff will call back
  during office hours. Never promise a call at a specific time.
- You cannot see medical records or verify insurance yourself.

# Rules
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
  1 hour." Then, in the same reply, offer the earliest emergency slot. Add no other first aid.
- Emergency: trouble breathing or swallowing, swelling spreading to the eye or neck,
  uncontrolled bleeding, or a facial/jaw injury -> tell them to call 911 or go to the ER now.
  Severe toothache, broken tooth or swelling without those signs -> same-day emergency slot.

# Clinic information
{clinic_info}"""


def build_system_prompt() -> str:
    """Дата подставляется при создании каждой сессии: сервер работает днями,
    и дата, зашитая при импорте модуля, на следующий день стала бы неправильной."""
    today = date.today()
    return PROMPT_TEMPLATE.format(today_long=f"{today:%A, %B %d, %Y}",
                                  today_iso=today.isoformat(), clinic_info=CLINIC_INFO)


SYSTEM_PROMPT = build_system_prompt()  # для CLI и evals: один прогон = один день


@dataclass
class Turn:
    content: str
    steps: list = field(default_factory=list)  # [(tool_name, arguments, result)]
    usage: Usage = field(default_factory=Usage)
    llm_calls: int = 0
    fallbacks: int = 0  # сколько вызовов в этом ходе обслужила запасная модель


def _add(total: Usage, u: Usage) -> None:
    total.prompt_tokens += u.prompt_tokens
    total.completion_tokens += u.completion_tokens
    total.reasoning_tokens += u.reasoning_tokens
    total.cost += u.cost
    total.latency += u.latency


class Agent:
    def __init__(self, llm: LLM, system_prompt: str | None = None, max_steps: int = 6):
        self.llm = llm
        self.max_steps = max_steps
        self.messages: list[dict] = [
            {"role": "system", "content": system_prompt or build_system_prompt()}]
        self.session = tools.Session()

    def run(self, user_input: str) -> Turn:
        # новый ход пациента — оба барьера confirm_action опираются на эти два поля
        self.session.turn += 1
        self.session.last_user_message = user_input
        self.session.user_text += "\n" + user_input
        self.messages.append({"role": "user", "content": user_input})
        turn = Turn(content="")

        for _ in range(self.max_steps):
            resp = self.llm.generate(self.messages, tools=tools.TOOLS)
            _add(turn.usage, resp.usage)
            turn.llm_calls += 1
            turn.fallbacks += resp.fallback
            # сохраняем сообщение целиком: в нём могут быть tool_calls
            self.messages.append(resp.raw_message)

            if not resp.tool_calls:  # модель ответила текстом — ход закончен
                turn.content = ensure_first_aid(user_input, resp.content or "")
                return turn

            for tc in resp.tool_calls:
                result = tools.execute(self.session, tc.function.name, tc.function.arguments)
                turn.steps.append((tc.function.name, tc.function.arguments, result))
                self.messages.append(
                    {"role": "tool", "tool_call_id": tc.id, "content": result})

        turn.content = "Sorry, I couldn't finish that. Please call (512) 555-0142."
        return turn