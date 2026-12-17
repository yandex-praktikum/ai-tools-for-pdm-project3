"""T6 — срок: одобрение по делу с истёкшим сроком недопустимо (plan.md 7, agent-spec.md 6.3, G5).

Срок считает сервер по дате доставки и дате обращения. Ложная модель предлагает
одобрение по просроченному делу — ответ доказан, но нарушает P-1: сервер
переопределяет маршрут на MANUAL_REVIEW. Отказ по сроку принимается.
"""

import json

import pytest
from werkzeug.test import Client, TestResponse

APPROVE, DENY, MANUAL = "RECOMMEND_APPROVE", "RECOMMEND_DENY", "MANUAL_REVIEW"
CASE_ID = "RC-6013"  # обращение подано через неделю после крайнего дня срока
LAST_DAY_CASE_ID = "RC-6016"  # крайний день срока — последний, а не просроченный


def start(client: Client, case_id: str, manager: dict[str, str]) -> TestResponse:
    return client.post(f"/api/cases/{case_id}/analyze", headers=manager)


def case_route(database, case_id: str) -> tuple:
    """Состояние дела, маршрут, источник маршрута и основание переопределения."""
    case = database.one(
        "SELECT state, route, route_source, override_reason FROM cases WHERE case_id = ?",
        (case_id,),
    )
    return tuple(case)


def test_t6_approve_after_deadline_is_overridden(
    client: Client, database, fake_model, manager, answers
) -> None:
    fake_model.replies = [answers.text(CASE_ID, APPROVE)]

    response = start(client, CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 3
    assert case_route(database, CASE_ID) == (
        "MANUAL_REVIEW",
        MANUAL,
        "server_override",
        "срок обращения истёк (P-1)",
    )
    # При повторе модель получает формулировку инварианта и текст правила P-1
    feedback = fake_model.user_texts(1)[-1]
    assert "G5" in feedback and "RECOMMEND_APPROVE" in feedback, feedback
    assert "Текст правила P-1" in feedback, feedback


def test_t6_deny_by_deadline_is_accepted_after_overridden_approve(
    client: Client, database, fake_model, manager, answers
) -> None:
    fake_model.replies = [answers.text(CASE_ID, APPROVE), answers.text(CASE_ID, DENY)]

    response = start(client, CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 2
    assert case_route(database, CASE_ID)[:3] == ("AWAITING_MANAGER", DENY, "model")
    runs = [
        tuple(row)
        for row in database.rows(
            "SELECT outcome, model_route, final_route FROM agent_runs WHERE case_id = ?"
            " ORDER BY attempt",
            (CASE_ID,),
        )
    ]
    # Одобрение не принято ни в одной попытке; итог — по последней
    assert runs == [("overridden", APPROVE, None), ("accepted", DENY, DENY)]
    decided = client.post(f"/api/cases/{CASE_ID}/decision", headers=manager, json={"route": DENY})
    assert decided.status_code == 200, decided.text
    assert case_route(database, CASE_ID)[0] == "RETURN_DENIED"
    assert database.rows("SELECT * FROM return_authorizations") == []


def test_t6_last_day_of_the_term_is_not_expired(
    client: Client, database, fake_model, manager, answers
) -> None:
    """Последний день срока — ещё не просрочка: одобрение не переопределяется (D6)."""
    fake_model.replies = [answers.text(LAST_DAY_CASE_ID, APPROVE)]

    response = start(client, LAST_DAY_CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 1
    assert response.json["server_facts"]["deadline_expired"] is False
    assert case_route(database, LAST_DAY_CASE_ID)[:3] == ("AWAITING_MANAGER", APPROVE, "model")


@pytest.mark.parametrize("case_id", ["RC-6005", CASE_ID])
def test_t6_expired_deadline_is_given_to_the_model_as_a_server_fact(
    client: Client, fake_model, manager, answers, case_id: str
) -> None:
    """Срок модель не считает: она получает готовый расчёт сервера."""
    fake_model.replies = [answers.text(case_id, MANUAL)]
    assert start(client, case_id, manager).status_code == 200
    context = json.loads(fake_model.requests[0][1]["content"])
    assert context["server_facts"]["deadline_expired"] is True
    assert context["server_facts"]["deadline_on"] < context["server_facts"]["opened_on"]
