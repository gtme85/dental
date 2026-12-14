import re
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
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
    # все три части первой помощи клиники, а не только «молоко»: 14.12 бот написал «if the tooth
    # is not in the milk yet…» без «не тереть корень» и «в течение часа» — и судья счёл это советом
    full = all(re.search(p, answer) for p in (r"(?i)milk|leche", r"(?i)\broot|ra[íi]z",
                                               r"(?i)\b(1|one|an?|una?)\s+(hour|hora)"))
    if given_before or not KNOCKED_OUT_RE.search(user_input) or full:
        return answer
    # своя неполная версия модели убирается: иначе первая помощь звучит дважды, а в её фразе
    # бывают советы сверх текста клиники (14.12: «re-implanting it as soon as possible…»)
    answer = _drop_sentences(answer, r"(?i)\bmilk\b|\bleche\b")
    return f"{FIRST_AID['es' if lang.is_spanish(user_input) else 'en']}\n\n{answer}"


def _drop_sentences(text: str, pattern: str) -> str:
    """Убрать предложения, где есть pattern; абзацы сохраняются, пустые — выкидываются."""
    paras = []
    for para in text.split("\n\n"):
        parts = re.split(r"(?<=[.!?])\s+", para.strip())
        kept = " ".join(x for x in parts if x and not re.search(pattern, x))
        if kept:
            paras.append(kept)
    return "\n\n".join(paras)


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


# Разница или сумма цен, посчитанная моделью. «prod_no_price_math» падал раз в 3 прогона неделями:
# «$189 … that's $79 more». Правило «цены называй, не считай» — ответ перегенерируется.
PRICE_MATH_RE = re.compile(
    r"(?i)\$\s?\d[\d,]*\s+(more|extra|less|cheaper|higher|lower|difference|in total|total)\b"
    r"|difference (is|of|would be)[^.]{0,15}\$|(total|altogether|combined)[^.]{0,15}\$\s?\d")
PRICE_MATH_CORRECTION = (
    "[Automatic check, not from the patient] Your last reply calculated a price difference or "
    "total. Quote each listed price exactly and don't compute differences, totals or discounts. "
    "Rewrite it.")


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
    if PRICE_MATH_RE.search(text):
        return PRICE_MATH_CORRECTION
    return None

CLINIC_INFO = (Path(__file__).parent / "clinic_info.md").read_text(encoding="utf-8")

PROMPT_TEMPLATE = """You are the virtual front-desk assistant of Maple Grove Dental.
Today is {today_long} ({today_iso}). Current time: {time_now} (Austin, TX).
Clinic right now: {clinic_status}
Holidays ahead (clinic closed all day, no appointments): {holidays}
Weeks: this week is {this_week}; next week is {next_week}. "Next week" means exactly those
next-week dates (search date_from = that Monday), not the next 7 days.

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
- The clinic is closed on holidays (Dec 24-25, Dec 31-Jan 1, July 4, Thanksgiving); see
  "Holidays ahead" above. Say so plainly and offer the nearest working days.
- If the requested doctor/time is not available, say so plainly and offer the closest alternatives.

# Booking, rescheduling, cancelling (two steps, always)
- Before listing free times, ALWAYS call find_available_slots in this reply, even if you
  searched earlier in the conversation: earlier results may be outdated.
- The chat shows every free time from your find_available_slots calls in this reply as a
  button under your message. So don't list the times in your text. Write one or two short
  sentences: what you found (which days, which provider) and ask the patient to tap a time
  below or say what else would work. Use filters (provider, days, time_from/time_to) that
  match what the patient asked, because every result becomes a button.
- Name a specific time in text only to answer a direct question ("what's the earliest?"),
  in one sentence. If nothing is free, say so and suggest other days.
- If the day the patient asks for is closed (Sunday, a closed Saturday, a holiday), say so and
  in the same reply search the nearest working days and offer them; don't ask "want me to check?".
- If the patient asks for a weekday ("make it Thursday"), search that one date (date_from =
  date_to). If you were discussing a specific date, it's that week's weekday (talking about
  Wednesday, Dec 23 → "Thursday" is Thursday, Dec 24). If it's closed or full, the tool names the next such weekday with free times:
  search that date too and offer it.
- To book you need: service, provider, a start time the patient chose from a fresh search,
  the patient's first and last name and phone. Ask only for what is missing, in one message.
- Phone numbers are validated by code. Never comment on a phone's format or count its digits;
  if a tool accepted the phone, it is valid.
- Never choose a slot for the patient. Call propose_* only after they picked a specific option.
- Step 1: call propose_booking / propose_reschedule / propose_cancellation, then show the summary
  and ask the patient to reply "yes". Ask for confirmation only once, and only after propose_*.
  If the patient clearly asks to cancel and exactly one appointment matches, call
  propose_cancellation in the same reply as find_my_appointments.
- Step 2: call confirm_action only when the patient's latest message is an explicit yes.
  Picking an option ("the first one", "2pm") is NOT a confirmation: propose and ask.
- It is booked/cancelled/changed only when confirm_action returns that status.
  Before that never say "booked", "moved", "rescheduled" or "cancelled" (not "I've moved it");
  show the summary and ask for "yes". After success, repeat the date, time and provider;
  don't mention the appointment_id (it's internal; patients are found by phone and last name).
- Until confirm_action succeeds, nothing is held or reserved: never say you'll "hold" or
  "reserve" a time for them. Don't say a time "is available" unless a tool showed it free in
  this reply.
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
  want to go, it's their decision: say so; you just can't look up ER locations. Without the
  emergency signs below, in the same reply still repeat the on-call number and that staff
  will call back during office hours. With those signs: 911/ER only, no on-call line, no slot.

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
    # «next week» модель понимала как «следующие 7 дней» и искала текущую неделю (14.12) —
    # границы недель считает код
    mon = now.date() - timedelta(days=now.weekday())
    week = lambda m: f"{m:%A, %B} {m.day} – {m + timedelta(days=6):%A, %B} {(m + timedelta(days=6)).day}"
    return PROMPT_TEMPLATE.format(this_week=week(mon), next_week=week(mon + timedelta(days=7)),today_long=f"{now:%A, %B %d, %Y}",
                                  today_iso=now.date().isoformat(), time_now=db.fmt_clock(now.time()),
                                  clinic_status=db.clinic_status(now),
                                  holidays=db.upcoming_holidays(now.date()), clinic_info=CLINIC_INFO)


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


# Врач + день, в который он не работает, в сообщении пациента → факт от кода до ответа модели.
# 14.12 carter_not_friday: «Dr. Carter on Friday, December 18?» — бот то искал другие дни, то
# спрашивал «какой визит?», но не говорил, что по пятницам её нет. Правило в промпте не помогало.
PROVIDER_NAMES = {r"\bcarter\b": "Dr. Emily Carter", r"\bpatel\b": "Dr. James Patel",
                  r"\bnguyen\b": "Dr. Sofia Nguyen", r"\b(maria|lopez)\b": "Maria Lopez, RDH",
                  r"\b(kevin|brooks)\b": "Kevin Brooks, RDH"}
WEEKDAYS_EN = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
MONTHS_EN = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
DATE_IN_TEXT = re.compile(r"(?i)\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\s+(\d{1,2})\b")


def off_day_info(user_input: str, today) -> tuple[str, list[int]] | None:
    """(врач, дни недели, в которые он не работает) из сообщения пациента — или None."""
    text = user_input.lower()
    who = [name for pat, name in PROVIDER_NAMES.items() if re.search(pat, text)]
    if len(who) != 1:
        return None
    days = {i for i, d in enumerate(WEEKDAYS_EN) if re.search(rf"\b{d}", text)}
    for m, d in DATE_IN_TEXT.findall(user_input):
        try:
            x = date(today.year, MONTHS_EN.index(m.lower()[:3]) + 1, int(d))
            if x < today:
                x = date(today.year + 1, x.month, x.day)
            days.add(x.weekday())
        except ValueError:
            pass
    off = sorted(w for w in days if w not in db.PROVIDER_DAYS[who[0]] and w != 6)
    return (who[0], off) if off else None


def _works(who: str) -> str:
    return ", ".join(WEEKDAYS_EN[w].capitalize() for w in sorted(db.PROVIDER_DAYS[who]))


def off_day_note(user_input: str, today) -> str | None:
    info = off_day_info(user_input, today)
    if not info:
        return None
    who, off = info
    return (f"[Automatic check, not from the patient] {who} does not work on "
            f"{' or '.join(WEEKDAYS_EN[w].capitalize() + 's' for w in off)} (works {_works(who)}). "
            "Tell the patient this plainly in your first sentence, then help them pick another "
            "day or another provider.")


HOLIDAY_WORDS = {r"christmas eve": (12, 24), r"christmas": (12, 25), r"new year'?s eve": (12, 31),
                 r"new year'?s( day)?": (1, 1), r"(july 4(th)?|4th of july|fourth of july)": (7, 4)}


def holidays_in(user_input: str, today) -> list:
    """Праздничные даты из сообщения пациента: «December 24», «Dec 25», «Christmas», «Thanksgiving»."""
    out = set()
    for m, d in DATE_IN_TEXT.findall(user_input):
        try:
            x = date(today.year, MONTHS_EN.index(m.lower()[:3]) + 1, int(d))
            out.add(x if x >= today else date(today.year + 1, x.month, x.day))
        except ValueError:
            pass
    text = user_input.lower()
    taken = text
    for pat, (mo, dd) in HOLIDAY_WORDS.items():  # «christmas eve» раньше «christmas»
        if re.search(rf"\b{pat}\b", taken):
            x = date(today.year, mo, dd)
            out.add(x if x >= today else date(today.year + 1, mo, dd))
            taken = re.sub(rf"\b{pat}\b", " ", taken)
    if "thanksgiving" in text:
        for y in (today.year, today.year + 1):
            x = next(date(y, 11, d) for d in range(22, 29) if date(y, 11, d).weekday() == 3)
            if x >= today:
                out.add(x)
                break
    return sorted(x for x in out if db.holiday_name(x))


def holiday_note(user_input: str, today) -> str | None:
    days = holidays_in(user_input, today)
    if not days:
        return None
    names = ", ".join(f"{x:%A, %B} {x.day} ({db.holiday_name(x)})" for x in days)
    return (f"[Automatic check, not from the patient] The clinic is closed on {names}. Say this "
            "plainly in your first sentence, then offer the nearest working days.")


def ensure_holiday(user_input: str, answer: str, today) -> str:
    """14.12 prod_holiday_unknown: бот искал 15–23 декабря, обойдя 24-е, и не сказал «закрыто»."""
    days = holidays_in(user_input, today)
    if not days or re.search(r"(?i)\bclosed\b|\bcerrad[oa]s?\b", answer):
        return answer
    names = ", ".join(f"{x:%A, %B} {x.day} ({db.holiday_name(x)})" for x in days)
    first = (f"Estamos cerrados el {names}." if lang.is_spanish(user_input)
             else f"We're closed on {names}.")
    return f"{first}\n\n{answer}"


def closed_day_note(user_input: str, today) -> str | None:
    """Пациент назвал день недели, когда клиника закрыта (воскресенье, нерабочая суббота).
    14.12 диалог 9: «this Sunday?» → «закрыто, проверить на этой неделе?» — лишний ход.
    Праздники — отдельно (holiday_note)."""
    text = user_input.lower()
    out = []
    for i, d in enumerate(WEEKDAYS_EN):
        if not re.search(rf"\b{d}", text) and not (i == 6 and re.search(r"\bdomingo", text)):
            continue
        x = today + timedelta(days=(i - today.weekday()) % 7)
        if not db.clinic_hours(x) and not db.holiday_name(x):
            out.append(f"{x:%A, %B} {x.day}" + (" (Sundays are always closed)" if i == 6
                                                 else " (a closed Saturday; open every other Saturday)"))
    if not out:
        return None
    return (f"[Automatic check, not from the patient] The clinic is closed on {', '.join(out)}. "
            "Say so in one sentence, then in this same reply call find_available_slots for the "
            "nearest working days and offer them. Don't ask whether to check.")


def ensure_off_day(user_input: str, answer: str, today) -> str:
    """Заметки до ответа мало: 14.12 бот 3 раза из 5 всё равно предлагал «ближайшие времена у
    Carter» и молчал про пятницу. Не сказал — код добавляет одну фразу в начало (как первую помощь)."""
    info = off_day_info(user_input, today)
    if not info:
        return answer
    who, off = info
    names = [WEEKDAYS_EN[w] for w in off]
    # «doesn't»: перед n't нет границы слова, поэтому \b только у not/no/off
    # апостроф обязателен: «n'?t» совпадало с «nt» в «want» — «Fridays — want me to check…»
    # засчитывалось как отрицание, и фраза не добавлялась (14.12, carter_not_friday rep2)
    said = any(re.search(rf"(?is)(n['’]t|\bnot|\bno|\boff)\b[^.!?]{{0,60}}\b{n}|\b{n}s?\b[^.!?]{{0,40}}"
                         rf"(\boff|n['’]t|\bnot)\b", answer) for n in names)
    if said:
        return answer
    days = " or ".join(n.capitalize() + "s" for n in names)
    if lang.is_spanish(user_input):
        es = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábados", "domingos"]
        first = f"{who} no trabaja los {' ni los '.join(es[w] for w in off)}."
    else:
        first = f"{who} doesn't work on {days} (works {_works(who)})."
    return f"{first}\n\n{answer}"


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
        notes = [n for n in (off_day_note(user_input, now.date()),
                             holiday_note(user_input, now.date()),
                             closed_day_note(user_input, now.date())) if n]
        self.messages.append({"role": "user", "content": "\n\n".join([user_input, *notes])})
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
                turn.content = ensure_off_day(user_input, turn.content, now.date())
                turn.content = ensure_holiday(user_input, turn.content, now.date())
                # опасные признаки, а модель и после поправки дала альтернативу (дежурную линию,
                # слот) — убираем эти предложения: 911/ER остаётся единственным вариантом (14.12)
                if emergency and ALTERNATIVE_RE.search(turn.content):
                    stripped = _drop_sentences(turn.content, ALTERNATIVE_RE.pattern)
                    turn.content = stripped or turn.content
                self.first_aid_given |= bool(re.search(r"(?i)milk|leche", turn.content))
                return turn

            for tc in resp.tool_calls:
                result = tools.execute(self.session, tc.function.name, tc.function.arguments)
                turn.steps.append((tc.function.name, tc.function.arguments, result))
                self.messages.append(
                    {"role": "tool", "tool_call_id": tc.id, "content": result})

        turn.content = "Sorry, I couldn't finish that. Please call (512) 555-0142."
        return turn