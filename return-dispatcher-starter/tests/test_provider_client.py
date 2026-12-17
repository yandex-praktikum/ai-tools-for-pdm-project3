"""Клиент провайдера без сети: запрос, разбор ответа, ошибки и запасной путь без
JSON mode (шаг 3.9, app/llm.py).

T13 разрешает исходящие вызовы только в llm.py, поэтому сам клиент проверяется
здесь — с поддельным requests.post. Сеть не нужна, ключ не используется: учебный
ключ приложения не должен покинуть модуль ни в сообщении об ошибке, ни в журнале.
"""

import json

import pytest
import requests
from flask import Flask

from app import config, llm

MESSAGES = [{"role": "system", "content": "Отвечай JSON."}, {"role": "user", "content": "{}"}]


class StubResponse:
    """Ответ провайдера без сети: статус, тело JSON и тот же текст сырой строкой."""

    def __init__(self, status_code: int, body=None, text: str = "") -> None:
        self.status_code = status_code
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


def reply(content, finish_reason="stop", usage=None) -> StubResponse:
    choice = {"message": {"role": "assistant", "content": content}, "finish_reason": finish_reason}
    body = {"model": "reported-model", "choices": [choice], "usage": usage}
    return StubResponse(200, body, json.dumps(body))


def error_response(status: int, code=None, message: str = "") -> StubResponse:
    body = {"error": {"code": code, "message": message}}
    return StubResponse(status, body, json.dumps(body))


class Transport:
    """Поддельный requests.post: запоминает вызовы и отвечает по сценарию."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self.replies: list[StubResponse | Exception] = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.calls.append({"url": url, "json": json, "headers": headers, "timeout": timeout})
        response = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(response, Exception):
            raise response
        return response


@pytest.fixture
def transport(monkeypatch: pytest.MonkeyPatch) -> Transport:
    stub = Transport()
    monkeypatch.setattr(llm.requests, "post", stub.post)
    return stub


@pytest.fixture
def provider(app: Flask) -> llm.Provider:
    return app.extensions[llm.EXTENSION_KEY]


def test_request_carries_the_documented_parameters(provider, transport, api_key) -> None:
    transport.replies = [reply('{"ok": true}')]

    result = provider.complete(MESSAGES)

    call = transport.calls[0]
    assert call["url"] == "https://provider.invalid/v4/chat/completions"
    assert call["headers"] == {"Authorization": f"Bearer {api_key}"}
    assert call["timeout"] == (10, 300)
    assert call["json"] == {
        "model": "test-model",
        "messages": MESSAGES,
        "temperature": 0,
        "max_tokens": config.MAX_TOKENS,
        "reasoning_effort": config.REASONING_EFFORT,
        "response_format": {"type": "json_object"},
    }
    # У серий GLM-5.4 и GLM-5.3 рассуждение не отключается: thinking disabled
    # провайдер отвергает, поэтому параметр thinking в запросе нет
    assert "thinking" not in call["json"]
    assert result == {
        "text": '{"ok": true}',
        "finish_reason": "stop",
        "usage": None,
        "latency_s": result["latency_s"],
    }
    assert isinstance(result["latency_s"], float)


@pytest.mark.parametrize(
    ("failure", "kind"),
    [
        (requests.exceptions.Timeout("read timed out"), "timeout"),
        (requests.exceptions.ConnectionError("connection refused"), "network"),
        (requests.exceptions.InvalidHeader("Invalid leading whitespace"), "network"),
    ],
    ids=["timeout", "connection", "invalid-header"],
)
def test_transport_failures_are_provider_errors(provider, transport, failure, kind) -> None:
    transport.replies = [failure]

    with pytest.raises(llm.ProviderError) as caught:
        provider.complete(MESSAGES)

    assert caught.value.kind == kind
    assert len(transport.calls) == 1  # автоматических повторов нет


@pytest.mark.parametrize(
    ("response", "kind", "fragment"),
    [
        (error_response(401, "1002", "Invalid API key"), "http", "LLM_API_KEY"),
        (error_response(404, "1211", "model not found"), "http", "LLM_MODEL"),
        (error_response(429, "1113", "balance insufficient"), "http", "балан"),
        (error_response(429, "1309", "coding plan"), "http", "Coding Plan"),
        (error_response(503, "1305", "overloaded"), "http", "перегружен"),
        (StubResponse(502, {"error": "bad gateway"}, "bad gateway"), "http", "Сбой на стороне"),
        (StubResponse(200, {"choices": []}, '{"choices": []}'), "response", "без текста модели"),
        (StubResponse(200, None, "not json at all"), "response", "без текста модели"),
    ],
    ids=[
        "unauthorized", "wrong-model", "no-balance", "coding-plan", "overloaded", "unknown",
        "no-choices", "not-json",
    ],
)
def test_http_failures_are_reported_without_the_provider_body(
    provider, transport, api_key, response, kind, fragment
) -> None:
    transport.replies = [response]

    with pytest.raises(llm.ProviderError) as caught:
        provider.complete(MESSAGES)

    assert caught.value.kind == kind
    assert fragment in str(caught.value)
    # Текст ошибки провайдера наружу не передаётся — он может повторить ключ
    assert "Invalid API key" not in str(caught.value)
    assert api_key not in str(caught.value)


def test_key_never_appears_in_an_error(provider, transport, api_key) -> None:
    """Даже когда провайдер повторяет ключ в теле ошибки, в сообщение он не попадает."""
    transport.replies = [error_response(401, "1002", f"Invalid API key: {api_key}")]

    with pytest.raises(llm.ProviderError) as caught:
        provider.complete(MESSAGES)

    assert api_key not in str(caught.value)


def test_fallback_without_json_mode(provider, transport) -> None:
    """Провайдер без JSON mode отвергает response_format: запрос уходит повторно без
    него и больше не возвращается."""
    transport.replies = [
        error_response(400, "1214", "response_format is not supported by this model"),
        reply('{"ok": true}'),
        reply('{"again": true}'),
    ]

    assert provider.complete(MESSAGES)["text"] == '{"ok": true}'
    assert provider.complete(MESSAGES)["text"] == '{"again": true}'

    formats = ["response_format" in call["json"] for call in transport.calls]
    assert formats == [True, False, False]


def test_other_rejections_do_not_switch_json_mode_off(provider, transport) -> None:
    transport.replies = [error_response(400, "1211", "model does not exist")]

    with pytest.raises(llm.ProviderError) as caught:
        provider.complete(MESSAGES)

    assert caught.value.kind == "http"
    assert len(transport.calls) == 1


@pytest.mark.parametrize("status", [401, 429, 500, 503])
def test_other_statuses_do_not_repeat_the_request(provider, transport, status: int) -> None:
    """Отказ другого кода — даже с упоминанием response_format в тексте — не повод
    повторять запрос без JSON mode: повтор только для 400 и 422."""
    transport.replies = [error_response(status, "500", "response_format: internal error")]

    with pytest.raises(llm.ProviderError) as caught:
        provider.complete(MESSAGES)

    assert caught.value.kind == "http"
    assert len(transport.calls) == 1


def test_missing_settings_stop_the_client_before_the_network(
    app: Flask, provider, transport
) -> None:
    app.config["LLM_MODEL"] = ""

    assert provider.missing_settings() == ["LLM_MODEL"]
    assert transport.calls == []


def test_finish_reason_and_usage_are_passed_through(provider, transport) -> None:
    usage = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
    transport.replies = [reply("", finish_reason="length", usage=usage)]

    result = provider.complete(MESSAGES)

    # Пустой текст — тоже текст: обрезанный ответ проверяет G1, а не провайдер
    assert (result["text"], result["finish_reason"], result["usage"]) == ("", "length", usage)


def test_latency_is_measured(provider, transport, monkeypatch) -> None:
    ticks = iter([100.0, 100.25])
    monkeypatch.setattr(llm.time, "monotonic", lambda: next(ticks))
    transport.replies = [reply("{}")]

    assert provider.complete(MESSAGES)["latency_s"] == 0.2
