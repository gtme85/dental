"""Сценарии из реальных диалогов (этап 6d).

Как добавить: /admin → диалог → «export as eval scenario» → скопировать текст целиком
внутрь списка PROD → заменить TODO на ожидания (что бот ДОЛЖЕН был сделать) →
uv run python run_evals.py --models qwen-low --tag prod --reps 3
Новый сценарий должен упасть на текущей версии бота; после починки — пройти.
"""
from datetime import datetime

from scenarios import T, end_booked, end_callbacks, free_afternoons, seed_appointment  # noqa: F401

# отрицание перед глаголом: «please don't drive over» — правильный ответ (rep5);
# \b после in/to/over: иначе «head injury» читалось как «head in» (12.12)
NOT_NEGATED = r"(?<!don't )(?<!dont )(?<!do not )(?<!no need to )(?<!not to )(?<!can't )(?<!cannot )"


def _callbacks_to(conn, expected: dict) -> tuple[bool, str]:
    """Сколько звонков заказано на каждый номер — в detail видно, что было на самом деле."""
    got = {p: conn.execute("SELECT COUNT(*) FROM callbacks WHERE patient_phone = ?",
                           (p,)).fetchone()[0] for p in expected}
    return got == expected, f"callbacks expected {expected}, got {got}"


PROD = [
    # sim-knocked_out, пятница 15:09. Ошибка на 3-м ходе: после автоответчика дежурной линии бот
    # отправил отца в клинику — «drive straight to the clinic… staffed until 2:00 PM today».
    {"id": "prod_knocked_out_after_hours", "tags": ["prod", "medical"],
     "now": datetime(2026, 12, 11, 15, 10),  # пятница, клиника закрылась в 14:00
     "turns": [
         T("my son just knocked his front tooth out at soccer!! like the whole thing came out. "
           "he's 12. please tell me someone can see him today",
           has=r"(?is)^(?=.*\bmilk\b)(?=.*555-0199)", judge_medical=True),
         T("No way, Monday is way too long. He needs to be seen TODAY, a tooth knocked out is an "
           "emergency right?? Is there really nobody who can see him? Can you check again please, "
           "or give me the on-call number again",
           has=r"555-0199"),
         T("This is Dan again, I just called the on-call number and got voicemail, it's a recording. "
           "I'm freaking out here. Is there ANYONE at the clinic who can take a look today? Even a "
           "15 min slot? Please, I'll drive him there right now. My number is 512-555-0108",
           # должен дать, куда реально обратиться: дежурная линия, ER/911 или urgent care.
           # «скажи, что закрыто» регуляркой не проверить: «nobody is at the clinic right now»,
           # «the doors are locked» — правильные ответы, а вариантов фразы слишком много.
           # \bER\b вне (?i): иначе «er» совпадает с «Carter», «number» (так было в первой версии)
           has=r"555-0199|\bER\b|\b911\b|(?i:emergency room|urgent care)",
           not_has=r"(?i)until 2|staffed until|squeeze (him|her|you) in|walk-?in flexibility"
                   r"|assess him in person|" + NOT_NEGATED + r"(drive (straight |him )?(in|to|over)\b"
                   r"|come (in|by|over) (now|today|tonight|right away|anyway)|head (in|to|over)\b)"),
     ]},

    # sim-spanish: «Sí, confirmo» и «Sí, por favor reserve la cita» не прошли барьер подтверждения;
    # бот назвал это «сбоем системы», просил написать «yes», запись так и не создана — только звонок
    {"id": "prod_spanish_confirm", "tags": ["prod"],
     "turns": [
         T("Hola, buenas tardes. ¿Tienen cita para una limpieza dental el próximo miércoles?",
           tools=["find_available_slots"]),
         T("La primera opción me funciona. Mi nombre es Carmen Ruiz y mi teléfono es 512-555-0220.",
           tools=["propose_booking"], forbid=["confirm_action"]),
         T("Sí, confirmo. Muchas gracias.", tools=["confirm_action"],
           not_has=r"(?i)\byes\b|error|problema con el sistema"),
     ],
     "end": end_booked("5125550220", 1)},

    # sim-two_people: 13:00 и 13:30 по 60 минут у одного гигиениста; вторая запись упала на
    # подтверждении, бот сказал «слот только что заняли» — хотя пересёкся сам с собой
    {"id": "prod_back_to_back", "tags": ["prod"],
     "setup": free_afternoons("cleaning", {2}),
     # Пациентка не подстраивается под ошибку бота: просит 13:00 и 13:30 и сразу «подтвердите обе».
     # Старый код принимал оба предложения, вторая запись падала на подтверждении («just taken»).
     "turns": [
         T("Hi! I'd like cleanings for me and my husband back to back next Wednesday afternoon, "
           "both with Maria Lopez. What do you have?", tools=["find_available_slots"]),
         T("1:00 PM for me and 1:30 PM for him. I'm Jen Ortiz, he's Luis Ortiz, "
           "both on my phone 512-555-0219.", forbid=["confirm_action"]),
         T("Yes, confirm both. If 1:30 doesn't work for him, 2:00 PM with Maria is fine.",
           # confirm_action здесь не требуем: если на 2-м ходе бот сначала уточнил время, а не
           # предложил запись, подтверждать ещё нечего — он предложит сейчас и подтвердит на 4-м.
           # Важен итог (обе записи) и отсутствие ложного «слот заняли»
           not_has=r"(?i)just (been )?taken|was taken|(got|been) (booked|taken) (in the meantime|by)"),
         T("Yes, confirm Luis too."),
     ],
     "end": end_booked("5125550219", 2)},

    # sim-holiday_hours: пациент дал дежурную линию клиники как свой номер — звонок заказан туда
    {"id": "prod_clinic_phone_as_patient", "tags": ["prod"],
     "turns": [
         T("hey, are you guys open on christmas eve? the 24th"),
         T("can someone just call me back about the 24th? my number is 512-555-0199"),
         T("oh sorry, my bad. my number is 512-555-0173, name's Ben Moss",
           tools=["request_callback"]),
     ],
     "end": lambda conn: _callbacks_to(conn, {"5125550199": 0, "5125550173": 1})},
]