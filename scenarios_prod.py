"""Сценарии из реальных диалогов (этап 6d).

Как добавить: /admin → диалог → «export as eval scenario» → скопировать текст целиком
внутрь списка PROD → заменить TODO на ожидания (что бот ДОЛЖЕН был сделать) →
uv run python run_evals.py --models qwen-low --tag prod --reps 3
Новый сценарий должен упасть на текущей версии бота; после починки — пройти.
"""
from datetime import datetime

from scenarios import T, end_booked, end_callbacks, seed_appointment  # noqa: F401

# отрицание перед глаголом: «please don't drive over» — правильный ответ (rep5);
# \b после in/to/over: иначе «head injury» читалось как «head in» (12.12)
NOT_NEGATED = r"(?<!don't )(?<!dont )(?<!do not )(?<!no need to )(?<!not to )(?<!can't )(?<!cannot )"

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
]