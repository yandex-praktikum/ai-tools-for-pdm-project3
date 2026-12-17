"""Клиент провайдера модели — единственный модуль с исходящими HTTP-вызовами (шаг 3.9).

Один запрос — один вызов complete(): OpenAI-совместимый /chat/completions, ответ
модели текстом. Что решается здесь и больше нигде:

- адрес, ключ и название модели берутся из настроек приложения в момент вызова.
  Ключ не покидает этот модуль: в сообщениях об ошибках и в журнале его нет (T12);
- параметры вызова: temperature 0, response_format json_object, лимит токенов и
  глубина рассуждения из app/config.py; таймаут 10 секунд на соединение и 300
  секунд на ответ — с запасом на рассуждение: при живых прогонах 15.12.2026 один
  вызов занял 186 секунд, и лимит 120 секунд обрывал его таймаутом;
- запасной путь без JSON mode: провайдеру, который отвергает response_format,
  запрос уходит повторно без него — один раз за жизнь процесса. JSON извлекается
  из текста ответа в server_checks.decode() и проходит ту же проверку G1.

Сбой — ProviderError с классом (kind) и текстом: сеть, таймаут, отказ HTTP, ответ
без текста модели. Тексты исключений и тела ответов провайдера наружу не
передаются — только статус, бизнес-код и подсказка: тело ошибки может повторить
ключ.
"""

import time

import requests
from flask import Flask, current_app

from app import config

EXTENSION_KEY = "llm"

# Секунд: на подключение, на ответ
TIMEOUT = (10, 300)
TEMPERATURE = 0
JSON_MODE = {"type": "json_object"}

# HTTP-статусы, которыми провайдер отвергает параметры запроса, и чем он
# объясняет отказ именно от response_format — ищется в его ответе
REJECTED_REQUEST = (400, 422)
JSON_MODE_MARKERS = ("response_format", "json_object", "json mode")

# Подсказки по HTTP-статусу и бизнес-коду из тела ответа — docs.z.ai, api-code
CODING_PLAN_HINT = "Ключ относится к подписке Coding Plan — нужен ключ обычного API Z.AI."
HTTP_HINTS = {
    400: "Провайдер не принял запрос — проверьте LLM_MODEL и параметры вызова.",
    401: "Endpoint не принимает ключ. Проверьте LLM_API_KEY: нужен ключ обычного API Z.AI.",
    403: "У ключа нет доступа к этому API.",
    404: "По этому адресу нет chat/completions — проверьте LLM_BASE_URL.",
    429: "Действует лимит: баланс, частота запросов или лимит подписки.",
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


class ProviderError(Exception):
    """Модель не ответила. kind — класс сбоя: config, network, timeout, http, response;
    текст — для менеджера и журнала, без ключа."""

    def __init__(self, kind: str, problem: str) -> None:
        super().__init__(problem)
        self.kind = kind


def describe_http_error(response: requests.Response) -> str:
    """Отказ провайдера: статус, бизнес-код и подсказка — без тела ответа."""
    status = response.status_code
    try:
        body = response.json()
    except ValueError:
        body = None
    error = body.get("error") if isinstance(body, dict) else None
    code = str(error.get("code", "")) if isinstance(error, dict) else ""
    hint = CODE_HINTS.get(code) or HTTP_HINTS.get(status, "Сбой на стороне провайдера.")
    return f"провайдер отклонил запрос: HTTP {status}, код {code or '—'}. {hint}"


class Provider:
    """Клиент провайдера одного приложения; настройки читает из app.config при вызове."""

    def __init__(self, app_config) -> None:
        self._config = app_config
        # Сбрасывается, если провайдер отверг response_format: дальше — без JSON mode
        self._json_mode = True

    def missing_settings(self) -> list[str]:
        """Настройки без значения — анализ без них не запускается."""
        return [name for name in config.SETTING_NAMES if not self._config.get(name)]

    def complete(self, messages: list[dict]) -> dict:
        """Один запрос к провайдеру; возвращает текст модели и метаданные вызова:

        text, finish_reason, usage (токены) и latency_s. Сбой — ProviderError.
        """
        settings = {name: self._config.get(name) for name in config.SETTING_NAMES}
        payload = {
            "model": settings["LLM_MODEL"],
            "messages": messages,
            "temperature": TEMPERATURE,
            "max_tokens": self._config.get("LLM_MAX_TOKENS", config.MAX_TOKENS),
            "reasoning_effort": self._config.get("LLM_REASONING_EFFORT", config.REASONING_EFFORT),
        }
        if self._json_mode:
            payload["response_format"] = JSON_MODE
        headers = {"Authorization": f"Bearer {settings['LLM_API_KEY']}"}
        url = settings["LLM_BASE_URL"].rstrip("/") + "/chat/completions"

        started = time.monotonic()
        response = self._send(url, payload, headers)
        return self._read(response, round(time.monotonic() - started, 1))

    def _send(self, url: str, payload: dict, headers: dict) -> requests.Response:
        """POST к провайдеру с ответом 200; иначе ProviderError."""
        try:
            response = self._post(url, payload, headers)
            if "response_format" in payload and self._rejects_json_mode(response):
                self._json_mode = False  # запасной путь для провайдера без JSON mode
                plain = {
                    name: value for name, value in payload.items() if name != "response_format"
                }
                response = self._post(url, plain, headers)
        except requests.exceptions.Timeout:
            raise ProviderError("timeout", f"провайдер не ответил за {TIMEOUT[1]} с") from None
        except requests.exceptions.RequestException as error:
            problem = f"провайдер недоступен ({type(error).__name__})"
            raise ProviderError("network", problem) from None
        if response.status_code != 200:
            raise ProviderError("http", describe_http_error(response))
        return response

    def _post(self, url: str, payload: dict, headers: dict) -> requests.Response:
        return requests.post(url, json=payload, headers=headers, timeout=TIMEOUT)

    def _rejects_json_mode(self, response: requests.Response) -> bool:
        """Провайдер отверг запрос из-за response_format: так бывает у API без JSON mode."""
        if response.status_code not in REJECTED_REQUEST:
            return False
        explanation = response.text.lower()
        return any(marker in explanation for marker in JSON_MODE_MARKERS)

    def _read(self, response: requests.Response, latency_s: float) -> dict:
        """Текст модели из ответа 200; пустая строка content — тоже текст: её
        проверяет G1, а не провайдер."""
        try:
            body = response.json()
        except ValueError:
            body = None
        choices = body.get("choices") if isinstance(body, dict) else None
        choice = choices[0] if isinstance(choices, list) and choices else None
        message = choice.get("message") if isinstance(choice, dict) else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            raise ProviderError("response", "провайдер вернул ответ без текста модели")
        return {
            "text": content,
            "finish_reason": choice.get("finish_reason"),
            "usage": body.get("usage"),
            "latency_s": latency_s,
        }


def init_app(app: Flask) -> None:
    """Клиент провайдера приложения; тесты подменяют его ложным через app.extensions."""
    app.extensions[EXTENSION_KEY] = Provider(app.config)


def client() -> Provider:
    """Клиент провайдера текущего приложения."""
    return current_app.extensions[EXTENSION_KEY]
