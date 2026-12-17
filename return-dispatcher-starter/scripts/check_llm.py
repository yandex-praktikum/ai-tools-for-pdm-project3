"""Проверка связи с провайдером модели: один тестовый вызов к Z.AI.

Запуск из активированного окружения:

    python scripts/check_llm.py

Ключ читается из .env и нигде не выводится: текст попадает в консоль и в журнал
logs/check_llm.log только через mask().

Коды выхода: 0 — связь есть; 1 — не заполнен .env; 2 — провайдер недоступен или
отклонил запрос; 3 — ответ модели не получен как JSON-объект.
"""

import json
import os
import sys
import time
from datetime import datetime
from pathlib import Path

import requests
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"
LOG_PATH = "logs/check_llm.log"
LOG_FILE = ROOT / LOG_PATH

EXIT_OK = 0
EXIT_CONFIG = 1
EXIT_PROVIDER = 2
EXIT_BAD_JSON = 3

SETTING_NAMES = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")
SECRET_MARKERS = ("KEY", "TOKEN", "SECRET")
TIMEOUT = (10, 120)  # секунды: на подключение, на ответ

MESSAGES = [
    {
        "role": "system",
        "content": "Ты — ассистент проверки связи. Отвечай только JSON-объектом, без текста вне него.",
    },
    {
        "role": "user",
        "content": 'Верни JSON-объект {"status": "ok", "reply": "..."}; '
                   "вместо многоточия — одна короткая фраза на русском языке.",
    },
]

# Подсказки по HTTP-статусу и по бизнес-коду из тела ответа — docs.z.ai/api-reference/api-code
CODING_PLAN_HINT = "Ключ относится к подписке Coding Plan — нужен ключ обычного API Z.AI."
HTTP_HINTS = {
    400: "Провайдер отклонил запрос — проверьте LLM_MODEL и параметры вызова.",
    401: "Endpoint не принимает ключ. Проверьте LLM_API_KEY: нужен ключ обычного API Z.AI.",
    403: "У ключа нет доступа к этому API.",
    404: "По этому адресу нет chat/completions — проверьте LLM_BASE_URL.",
    429: "Действует лимит: баланс, частота запросов или лимит подписки; причину даёт бизнес-код.",
}
CODE_HINTS = {
    "1113": "На балансе нет средств — пополните его: https://z.ai/manage-apikey/billing",
    "1211": "Модели с таким названием провайдер не знает — проверьте LLM_MODEL.",
    "1302": "Превышена частота запросов — повторите позже.",
    "1305": "Провайдер временно перегружен — повторите позже.",
    "1309": CODING_PLAN_HINT,
    "1310": CODING_PLAN_HINT,
    "1311": CODING_PLAN_HINT,
    "1313": CODING_PLAN_HINT,
    "1315": CODING_PLAN_HINT,
}


class CheckError(Exception):
    """Сбой известного типа: exit_code — код выхода сценария, fields — что дописать в журнал."""

    def __init__(self, exit_code: int, problem: str, **fields):
        super().__init__(problem)
        self.exit_code = exit_code
        self.problem = problem
        self.fields = fields


def secret_values(env: dict[str, str | None]) -> list[str]:
    """Ключ из .env и значения переменных окружения с именами вида *KEY*, *TOKEN*, *SECRET*."""
    values = [env.get("LLM_API_KEY") or ""]
    for source in (os.environ, env):
        values += [
            value
            for name, value in source.items()
            if value and len(value) >= 8 and any(marker in name.upper() for marker in SECRET_MARKERS)
        ]
    return [value for value in values if value]


def mask(text: str, secrets: list[str]) -> str:
    for value in sorted(secrets, key=len, reverse=True):
        text = text.replace(value, "***")
    return text


def load_env() -> dict[str, str | None]:
    if not ENV_FILE.is_file():
        raise CheckError(EXIT_CONFIG, "нет файла .env — создайте его по образцу .env.example")
    return dotenv_values(ENV_FILE)


def read_settings(env: dict[str, str | None]) -> dict[str, str]:
    settings = {name: (env.get(name) or "").strip() for name in SETTING_NAMES}
    missing = [name for name, value in settings.items() if not value]
    if missing:
        raise CheckError(EXIT_CONFIG, f"в .env не заполнено: {', '.join(missing)}")
    return settings


def describe_http_error(response: requests.Response) -> str:
    status = response.status_code
    try:
        code = str(response.json().get("error", {}).get("code", ""))
    except (ValueError, AttributeError):
        code = ""
    hint = CODE_HINTS.get(code) or HTTP_HINTS.get(status, "Сбой на стороне провайдера.")
    return f"HTTP {status}, код {code or '—'}. {hint} Ответ провайдера: {response.text[:300]}"


def call_llm(settings: dict[str, str]) -> dict:
    """Один тестовый вызов; бросает CheckError, если ответа модели нет."""
    url = settings["LLM_BASE_URL"].rstrip("/") + "/chat/completions"
    payload = {
        "model": settings["LLM_MODEL"],
        "messages": MESSAGES,
        "temperature": 0,
        "response_format": {"type": "json_object"},
    }
    started = time.monotonic()
    try:
        response = requests.post(
            url,
            json=payload,
            headers={"Authorization": f"Bearer {settings['LLM_API_KEY']}"},
            timeout=TIMEOUT,
        )
    except requests.exceptions.Timeout:
        raise CheckError(EXIT_PROVIDER, f"провайдер не ответил за {TIMEOUT[1]} с", url=url) from None
    except requests.exceptions.RequestException as error:
        raise CheckError(EXIT_PROVIDER, f"провайдер недоступен: {error}", url=url) from None

    fields = {
        "url": url,
        "http_status": response.status_code,
        "latency_s": round(time.monotonic() - started, 1),
    }
    if response.status_code != 200:
        raise CheckError(EXIT_PROVIDER, describe_http_error(response), **fields)

    try:
        body = response.json()
    except ValueError:
        body = None
    choices = body.get("choices") if isinstance(body, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    content = ((choice.get("message") or {}).get("content") or "").strip()
    fields.update(
        response_model=body.get("model") if isinstance(body, dict) else None,
        finish_reason=choice.get("finish_reason"),
        usage=body.get("usage") if isinstance(body, dict) else None,
        content=content[:500],
    )
    try:
        answer = json.loads(content)
    except ValueError:
        answer = None
    if not isinstance(answer, dict):
        raise CheckError(
            EXIT_BAD_JSON,
            "ответ модели — не JSON-объект: JSON mode у этого провайдера или модели не сработал",
            **fields,
        )
    return {**fields, "answer": answer}


def write_log(record: dict, secrets: list[str]) -> None:
    LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with LOG_FILE.open("a", encoding="utf-8") as log:
        log.write(mask(json.dumps(record, ensure_ascii=False), secrets) + "\n")


def print_report(record: dict, secrets: list[str]) -> None:
    lines = ["Проверка связи с провайдером модели"]
    if record.get("url"):
        lines.append(f"Endpoint: {record['url']}")
    if record.get("model"):
        lines.append(f"Модель: {record['model']}; ключ задан, не выводится")
    if record["result"] == "ok":
        usage = record.get("usage") or {}
        lines += [
            f"Ответ получен за {record['latency_s']} с (HTTP 200)",
            f"Ответ модели: {json.dumps(record['answer'], ensure_ascii=False)}",
            "JSON mode работает",
            f"Токены: запрос {usage.get('prompt_tokens')}, "
            f"ответ {usage.get('completion_tokens')}, всего {usage.get('total_tokens')}",
            "ИТОГ: связь с провайдером установлена",
        ]
    else:
        lines.append(f"ИТОГ: {record['message']}")
        if record.get("content"):
            lines.append(f"Текст ответа модели: {record['content']}")
    lines.append(f"Журнал: {LOG_PATH}")
    for line in lines:
        print(mask(line, secrets))


def main() -> int:
    secrets: list[str] = []
    record: dict = {
        "ts": datetime.now().astimezone().isoformat(timespec="seconds"),
        "event": "check_llm",
    }
    try:
        env = load_env()
        secrets = secret_values(env)
        settings = read_settings(env)
        record["model"] = settings["LLM_MODEL"]
        record.update(call_llm(settings))
        record["result"] = "ok"
        code = EXIT_OK
    except CheckError as error:
        record.update(error.fields)
        record.update(result="error", message=error.problem)
        code = error.exit_code
    write_log(record, secrets)
    print_report(record, secrets)
    return code


if __name__ == "__main__":
    sys.exit(main())
