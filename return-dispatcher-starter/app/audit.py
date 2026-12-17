"""Журнал приложения и маскирование секретов (plan.md 5.10, agent-spec.md 9).

Журнал — JSON-строки в logs/app.log, по записи на событие (agent-spec.md 9):
session_created, analyze_started, model_call, analyze_finished, decision,
customer_reply, provider_error, reset. Запись добавляет вызывающий код:

    audit.log("decision", case_id=case_id, kind="confirmed")

Всё, что уходит в файл, проходит через маскирование: ключ провайдера и значения
переменных окружения с именами вида *KEY*, *TOKEN*, *SECRET* заменяются на ***
(T12). Заголовки и тело запроса к провайдеру журнал не получает никогда: модуль
о них не знает, а вызывающий код передаёт только метаданные вызова.
"""

import json
import os
import threading
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path

from flask import Flask, current_app

from app.config import ROOT

LOG_FILE = ROOT / "logs" / "app.log"
EXTENSION_KEY = "audit"

# Поля, которые каждая запись получает от журнала, а не от вызывающего кода
ENVELOPE = ("ts", "event")

# Значение переменной окружения, в имени которой есть такой фрагмент, — секрет
SECRET_MARKERS = ("KEY", "TOKEN", "SECRET")
# Минимальная длина такого значения: короткие встречаются в обычных словах журнала
MIN_SECRET_LENGTH = 8
MASK = "***"


def is_secret_name(name: str) -> bool:
    return any(marker in name.upper() for marker in SECRET_MARKERS)


def secret_values(api_key: str) -> list[str]:
    """Что маскировать: ключ провайдера — любой длины, переменные окружения
    с секретными именами — длиной от MIN_SECRET_LENGTH."""
    values = [api_key] if api_key else []
    values += [
        value
        for name, value in os.environ.items()
        if is_secret_name(name) and len(value) >= MIN_SECRET_LENGTH
    ]
    return values


def mask(text: str, secrets: list[str]) -> str:
    """Заменяет в тексте каждое значение секрета на ***; длинные — раньше коротких."""
    for value in sorted(secrets, key=len, reverse=True):
        text = text.replace(value, MASK)
    return text


def scrub(value: object, secrets: list[str]) -> object:
    """Значение записи без секретов: рекурсивно по словарям и спискам."""
    if isinstance(value, Mapping):
        return {mask(str(key), secrets): scrub(item, secrets) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [scrub(item, secrets) for item in value]
    if isinstance(value, str):
        return mask(value, secrets)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return mask(str(value), secrets)  # путь, дата, исключение — текстом


class Journal:
    """Журнал одного приложения: по JSON-строке на событие, в свой файл."""

    def __init__(self, config: Mapping[str, object]) -> None:
        self._config = config
        self._lock = threading.Lock()

    def log(self, event: str, **fields: object) -> None:
        """Добавляет запись; значения — словари, списки, строки и числа.

        Секреты убираются из значений до сборки JSON, а не из готовой строки:
        в JSON кавычки и слэши внутри секрета были бы экранированы и не совпали бы
        с исходным значением.
        """
        api_key = self._config.get("LLM_API_KEY") or ""
        now = datetime.now().astimezone().isoformat(timespec="seconds")
        secrets = secret_values(str(api_key))
        # ts и event задаёт журнал: одноимённые поля события игнорируются
        clean = {
            key: scrub(value, secrets) for key, value in fields.items() if key not in ENVELOPE
        }
        line = json.dumps({"ts": now, "event": event, **clean}, ensure_ascii=False) + "\n"
        path = Path(self._config["AUDIT_LOG"])
        with self._lock:
            path.parent.mkdir(parents=True, exist_ok=True)  # файл появляется с первой записью
            with path.open("a", encoding="utf-8") as log:
                log.write(line)


def init_app(app: Flask) -> None:
    """Журнал приложения пишет в файл из app.config["AUDIT_LOG"]."""
    app.extensions[EXTENSION_KEY] = Journal(app.config)


def log(event: str, **fields: object) -> None:
    """Записывает событие журнала; вызывается внутри контекста приложения."""
    current_app.extensions[EXTENSION_KEY].log(event, **fields)
