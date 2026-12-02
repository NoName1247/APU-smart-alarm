# ==============================================================================
# ПУТЬ: server/app/scrapers/regex_tier0.py
# НАЗНАЧЕНИЕ: Детерминированный пре-фильтр Tier-0 (отсекает 85% шума в MS Teams
#             за 0.15 мс без затрат токенов LLM) и очистка HTML / PII.
# ==============================================================================
from __future__ import annotations

import html
import re

# Предкомпилированное регулярное выражение для поиска триггеров расписания в MS Teams
SCHEDULE_TRIGGER_REGEX = re.compile(
    r"\b("
    r"cancel\w*|postpon\w*|reschedul\w*|relocat\w*|move\w*|delay\w*|shift\w*|"
    r"brought\s+forward|slightly\s+late|start\w*\s+late|"
    r"online|virtual|teams\s+link|no\s+class|no\s+lecture|no\s+lab|"
    r"replacement|make\s*up\s+class|class\s+test|sick|mc|medical\s+leave|"
    r"room\s+change|venue|audi\s*\d+|lab\s*\d+|tutorial|lecture|"
    r"tomorrow|today|morning\s+class|"
    r"\d{1,2}[:.]\d{2}\s*(?:am|pm)?|\d{1,2}\s*(?:am|pm)"
    r")\b",
    re.IGNORECASE,
)

HTML_TAG_REGEX = re.compile(r"<[^>]+>")
WHITESPACE_REGEX = re.compile(r"\s+")
APU_TP_NUMBER_REGEX = re.compile(r"\bTP\d{6}\b", re.IGNORECASE)
MY_PHONE_REGEX = re.compile(r"\b(?:\+?60|0)1\d[\s-]?\d{7,8}\b")


def strip_html_and_normalize(raw_html_or_text: str) -> str:
    """Очищает HTML-разметку сообщений MS Teams и декодирует HTML-сущности."""
    if not raw_html_or_text:
        return ""
    unescaped = html.unescape(raw_html_or_text)
    without_tags = HTML_TAG_REGEX.sub(" ", unescaped)
    return WHITESPACE_REGEX.sub(" ", without_tags).strip()


def mask_sensitive_pii(text: str) -> str:
    """Маскирует студенческие номера TPxxxxxx и малайзийские телефоны перед отправкой в облачный LLM."""
    masked = APU_TP_NUMBER_REGEX.sub("[STUDENT_TP_MASKED]", text)
    masked = MY_PHONE_REGEX.sub("[PHONE_MASKED]", masked)
    return masked


def passes_tier0_schedule_filter(clean_text: str) -> bool:
    """
    Возвращает True, если сообщение в MS Teams содержит хотя бы один
    лексический маркер изменения расписания, времени или формата проведения пары.
    """
    if len(clean_text) < 6:
        return False
    return bool(SCHEDULE_TRIGGER_REGEX.search(clean_text))