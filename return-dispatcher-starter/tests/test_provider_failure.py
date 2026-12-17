"""T20 — сбой провайдера: анализ прерывается, состояние дела не меняется (G10, 6.6).

plan.md 7, agent-spec.md 6.6. Ложный клиент имитирует ошибку сети, таймаут и отказ
HTTP. Менеджер получает ошибку, дело остаётся в OPEN, в базе — ни фактов, ни
черновиков, ни разрешений, в журнале — provider_error. Автоматических повторов
нет: клиент вызывается один раз.
"""

import json
from pathlib import Path

import pytest
from flask import Flask
from werkzeug.test import Client

from app import llm

CASE_ID = "RC-6001"
APPROVE = "RECOMMEND_APPROVE"


def journal(app: Flask) -> list[dict]:
    lines = Path(app.config["AUDIT_LOG"]).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


@pytest.mark.parametrize(
    ("error", "status", "kind"),
    [
        (llm.ProviderError("network", "провайдер недоступен (ConnectionError)"), 502, "network"),
        (llm.ProviderError("timeout", "провайдер не ответил за 120 с"), 504, "timeout"),
        (llm.ProviderError("http", "провайдер отклонил запрос: HTTP 500, код —."), 502, "http"),
        (
            llm.ProviderError("response", "провайдер вернул ответ без текста модели"),
            502,
            "response",
        ),
    ],
    ids=["network", "timeout", "http", "no-text"],
)
def test_t20_provider_failure_leaves_the_case_untouched(
    client: Client, app: Flask, database, fake_model, manager, error, status: int, kind: str
) -> None:
    before = database.dump()
    fake_model.replies = [error]

    response = client.post(f"/api/cases/{CASE_ID}/analyze", headers=manager)

    assert response.status_code == status, response.text
    assert response.json == {"error": str(error)}
    # Дело в OPEN, в базе ни прогонов, ни фактов, ни черновиков, ни разрешений
    assert database.dump() == before
    assert database.one("SELECT state FROM cases WHERE case_id = ?", (CASE_ID,))[0] == "OPEN"
    # Один вызов: автоматических повторов при сбое провайдера нет
    assert len(fake_model.requests) == 1
    records = journal(app)
    errors = [record for record in records if record["event"] == "provider_error"]
    assert len(errors) == 1
    assert (errors[0]["case_id"], errors[0]["attempt"], errors[0]["kind"]) == (CASE_ID, 1, kind)
    assert "analyze_finished" not in [record["event"] for record in records]


def test_t20_failure_on_a_retry_keeps_the_case_open(
    client: Client, app: Flask, database, fake_model, manager, answers
) -> None:
    """Сбой на второй попытке: запись о первом вызове остаётся, дело не меняется,
    и анализ можно запустить снова."""
    fake_model.replies = [
        answers.text(CASE_ID, APPROVE, changes={"facts.0.evidence": "цитата не из письма"}),
        llm.ProviderError("network", "провайдер недоступен (ConnectionError)"),
    ]

    response = client.post(f"/api/cases/{CASE_ID}/analyze", headers=manager)

    assert response.status_code == 502, response.text
    assert len(fake_model.requests) == 2
    case = database.one("SELECT state, route FROM cases WHERE case_id = ?", (CASE_ID,))
    assert tuple(case) == ("OPEN", None)
    runs = database.rows("SELECT attempt, outcome FROM agent_runs WHERE case_id = ?", (CASE_ID,))
    assert [tuple(row) for row in runs] == [(1, "rejected")]
    for table in ("facts", "drafts", "return_authorizations"):
        assert database.rows(f"SELECT * FROM {table}") == [], table
    errors = [record for record in journal(app) if record["event"] == "provider_error"]
    assert errors[0]["attempt"] == 2

    # Менеджер запускает анализ снова — и он проходит
    fake_model.replies = [answers.text(CASE_ID, APPROVE)]
    again = client.post(f"/api/cases/{CASE_ID}/analyze", headers=manager)

    assert again.status_code == 200, again.text
    assert (again.json["state"], again.json["route"]) == ("AWAITING_MANAGER", APPROVE)
    assert again.json["analysis"]["attempts"] == 1


def test_t20_without_a_key_analysis_answers_503_and_calls_nobody(
    client: Client, app: Flask, database, manager, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Без ключа модель не подключена: запроса к провайдеру нет."""
    app.config["LLM_API_KEY"] = ""

    def no_network(*args, **kwargs):
        raise AssertionError("без ключа запроса к провайдеру быть не должно")

    monkeypatch.setattr(llm.requests, "post", no_network)
    before = database.dump()

    response = client.post(f"/api/cases/{CASE_ID}/analyze", headers=manager)

    assert response.status_code == 503, response.text
    assert "LLM_API_KEY" in response.json["error"]
    assert database.dump() == before
