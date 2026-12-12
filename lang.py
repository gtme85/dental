"""Испанский или английский — по частым служебным словам и испанским буквам.

Клиника в Остине: второй язык пациентов — испанский. Оба языка на латинице, поэтому по
алфавиту (как раньше с кириллицей) их не различить — считаем слова-маркеры.
"""
import re

ES_WORDS = {
    "el", "la", "los", "las", "de", "del", "que", "y", "en", "un", "una", "por", "para", "con",
    "es", "está", "mi", "me", "le", "se", "su", "lo", "al", "pero", "muy", "tengo", "tiene",
    "quiero", "quisiera", "puede", "puedo", "hay", "cita", "hola", "gracias", "favor", "sí",
    "no", "qué", "cuánto", "cuándo", "dónde", "buenas", "buenos", "diente", "muela", "dolor",
}
EN_WORDS = {
    "the", "a", "an", "and", "of", "to", "in", "is", "are", "for", "with", "my", "i", "you",
    "it", "can", "do", "have", "what", "when", "how", "please", "thanks", "appointment", "tooth",
    "your", "we", "be", "on", "at", "this", "that", "no", "yes", "would", "like",
}


def is_spanish(text: str) -> bool:
    words = re.findall(r"[a-záéíóúñü]+", (text or "").lower())
    es = sum(w in ES_WORDS for w in words) + 2 * len(re.findall(r"[ñ¿¡áéíóú]", text or "", re.I))
    en = sum(w in EN_WORDS for w in words)
    return es > en


def letters(text: str) -> int:
    return len(re.findall(r"[A-Za-záéíóúñüÁÉÍÓÚÑÜ]", text or ""))
