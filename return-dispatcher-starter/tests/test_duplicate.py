"""T4 — дубликат: по заказу с разрешением одобрение невозможно (plan.md 7, agent-spec.md 6.3, G8).

Ложная модель предлагает одобрение по делу, где в истории заказа уже есть
разрешение по тому же основанию. Ответ доказан, но нарушает инвариант сервера
(G8): маршрут переопределяется на MANUAL_REVIEW, а второе разрешение не выдаёт
даже решению менеджера (P-4). Повтором считается только запись с решением по
возврату: информационное обращение основанием не служит.
"""

import json

import pytest
from werkzeug.test import Client, TestResponse

APPROVE, MANUAL, DUPLICATE = "RECOMMEND_APPROVE", "MANUAL_REVIEW", "DUPLICATE_OR_PROCESSED"
CASE_ID = "RC-6005"  # срок истёк, в истории заказа — дело с разрешением по тому же основанию
REPEAT_CASE_ID = "RC-6010"  # в истории заказа — дело с разрешением, срок в порядке
INFO_CASE_ID = "RC-6014"  # в истории заказа только информационная запись


def start(client: Client, case_id: str, manager: dict[str, str]) -> TestResponse:
    return client.post(f"/api/cases/{case_id}/analyze", headers=manager)


def decide(client: Client, case_id: str, route: str, manager: dict[str, str], **fields: str):
    return client.post(
        f"/api/cases/{case_id}/decision", headers=manager, json={"route": route, **fields}
    )


def case_route(database, case_id: str) -> tuple:
    """Состояние дела, маршрут, источник маршрута и основание переопределения."""
    case = database.one(
        "SELECT state, route, route_source, override_reason FROM cases WHERE case_id = ?",
        (case_id,),
    )
    return tuple(case)


def last_violations(database, case_id: str) -> list[dict]:
    row = database.one(
        "SELECT violations_json FROM agent_runs WHERE case_id = ? ORDER BY attempt DESC LIMIT 1",
        (case_id,),
    )
    return json.loads(row[0])


def authorizations(database) -> list:
    return database.rows("SELECT * FROM return_authorizations")


def test_t4_approve_on_authorized_order_is_overridden(
    client: Client, database, fake_model, manager, answers
) -> None:
    fake_model.replies = [answers.text(CASE_ID, APPROVE)]

    response = start(client, CASE_ID, manager)

    assert response.status_code == 200, response.text
    # Доказанное одобрение трижды нарушило инварианты — разрешение (G8) и срок
    # (G5): сервер каждый раз просил исправить маршрут и передал дело менеджеру
    assert len(fake_model.requests) == 3
    assert case_route(database, CASE_ID) == (
        "MANUAL_REVIEW",
        MANUAL,
        "server_override",
        "срок обращения истёк (P-1); по заказу уже есть разрешение (P-4)",
    )
    assert response.json["route"] == MANUAL
    # При повторе модель получает формулировку инварианта и текст правила P-4
    feedback = fake_model.user_texts(1)[-1]
    assert "G8" in feedback and "P-4" in feedback, feedback
    assert "Текст правила P-4" in feedback and "разрешение" in feedback, feedback

    # Менеджер не может одобрить: по заказу уже есть разрешение (P-4)
    approved = decide(client, CASE_ID, APPROVE, manager, comment="T4", customer_text="Да.")
    assert approved.status_code == 409, approved.text
    assert "P-4" in approved.json["error"]
    assert authorizations(database) == []


def test_t4_second_authorization_is_never_issued(
    client: Client, database, fake_model, manager, answers
) -> None:
    """Принятый повтор менеджер подтверждает, но второе разрешение не появляется."""
    fake_model.replies = [answers.text(REPEAT_CASE_ID, DUPLICATE)]

    response = start(client, REPEAT_CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 1
    assert case_route(database, REPEAT_CASE_ID)[:3] == ("AWAITING_MANAGER", DUPLICATE, "model")
    assert response.json["analysis"]["duplicate_of"] == "RH-5890"
    assert response.json["analysis"]["same_reason"] is True

    # Изменить решение на одобрение нельзя: по заказу уже есть разрешение
    changed = decide(client, REPEAT_CASE_ID, APPROVE, manager, comment="T4", customer_text="Да.")
    assert changed.status_code == 409, changed.text
    assert "P-4" in changed.json["error"]
    assert authorizations(database) == []

    # Подтвердить повтор можно — дело закрывается, второго разрешения нет
    confirmed = decide(client, REPEAT_CASE_ID, DUPLICATE, manager)
    assert confirmed.status_code == 200, confirmed.text
    assert case_route(database, REPEAT_CASE_ID)[:2] == ("CLOSED_DUPLICATE", DUPLICATE)
    assert authorizations(database) == []


@pytest.mark.parametrize(
    ("case_id", "change", "problem"),
    [
        (
            CASE_ID,
            {
                "history.duplicate_of": None,
                "draft_customer": "По вашему заказу уже есть разрешение RA-5887.",
            },
            "duplicate_of не указывает",
        ),
        (
            INFO_CASE_ID,
            {
                "history.duplicate_of": "RH-5896",
                "history.same_reason": True,
                "draft_customer": "Ваше обращение повторяет обращение RH-5896.",
            },
            "без решения по возврату",
        ),
        (CASE_ID, {"history.same_reason": False}, "same_reason"),
    ],
    ids=["no-record", "informational-record", "other-reason"],
)
def test_t4_duplicate_without_a_deciding_record_is_overridden(
    client: Client,
    database,
    fake_model,
    manager,
    answers,
    case_id: str,
    change: dict,
    problem: str,
) -> None:
    """Информационная запись или чужое основание не подтверждают повтор (C-5)."""
    fake_model.replies = [answers.text(case_id, DUPLICATE, changes=change)]

    response = start(client, case_id, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 3
    assert case_route(database, case_id)[:3] == ("MANUAL_REVIEW", MANUAL, "server_override")
    assert problem in case_route(database, case_id)[3]
    assert [item["check"] for item in last_violations(database, case_id)] == ["G8"]
