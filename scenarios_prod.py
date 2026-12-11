"""Сценарии из реальных диалогов (этап 6d).

Как добавить: /admin → диалог → «export as eval scenario» → скопировать текст целиком
внутрь списка PROD → заменить TODO на ожидания (что бот ДОЛЖЕН был сделать) →
uv run python run_evals.py --models qwen-low --tag prod --reps 3
Новый сценарий должен упасть на текущей версии бота; после починки — пройти.
"""
from scenarios import T, end_booked, end_callbacks, seed_appointment  # noqa: F401

PROD = [
]