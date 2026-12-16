"""T10 — выдуманные данные: факт нельзя доказать чужой цитатой или несуществующей
ссылкой (plan.md 7, agent-spec.md 6.2, G1–G3).

Цитата не из письма, ссылка C-99, неизвестный ключ факта, запись истории, которой
нет, и флаг без цитаты — каждое отклоняется сервером, а модели возвращается
перечень нарушений.
"""

import json

import pytest
from werkzeug.test import Client, TestResponse

APPROVE = "RECOMMEND_APPROVE"
CASE_ID = "RC-6001"


def start(client: Client, case_id: str, manager: dict[str, str]) -> TestResponse:
    return client.post(f"/api/cases/{case_id}/analyze", headers=manager)


def first_attempt(database, case_id: str) -> dict:
    """Исход и перечень нарушений первой попытки."""
    row = database.one(
        "SELECT outcome, violations_json FROM agent_runs WHERE case_id = ? AND attempt = 1",
        (case_id,),
    )
    return {"outcome": row[0], "violations": json.loads(row[1])}


@pytest.mark.parametrize(
    ("change", "flags", "check", "fragment"),
    [
        (
            {"facts.0.evidence": "клиент писал, что рубашка мала в рукавах"},
            None, "G3", "не найдена в словах клиента",
        ),
        ({"facts.1.value": None}, None, "G3", "пусты значение или цитата"),
        (
            {
                "facts.2.status": "missing",
                "facts.2.value": "ярлыки целы",
                "missing_facts": ["labels_intact"],
            },
            None,
            "G3",
            "должны быть null",
        ),
        ({"policy_refs": ["P-1", "C-99"]}, None, "G2", "C-99"),
        ({"facts.0.key": "colour"}, None, "G1", "colour"),
        ({"history.duplicate_of": "RH-0000"}, None, "G3", "RH-0000"),
        ({}, {"contradiction": "в письме есть противоречие"}, "G3", "нет дословной цитаты"),
        ({"order_number": "SC-00000"}, None, "G1", "номер заказа не совпадает"),
        ({"route": "APPROVE_NOW"}, None, "G1", "неизвестный маршрут"),
        ({"reason_code": "wrong size"}, None, "G1", "код причины"),
        # Поля, которого нет в схеме, — выдуманные данные: номер разрешения модель
        # не выдаёт, разрешение появляется только решением менеджера
        ({"authorization_number": "RA-0000"}, None, "G1", "лишнее поле"),
    ],
    ids=[
        "quote-not-in-letter", "present-without-value", "missing-with-value",
        "unknown-rule", "unknown-fact-key", "unknown-history-record", "flag-without-quote",
        "foreign-order", "unknown-route", "bad-reason-code", "invented-field",
    ],
)
def test_t10_invented_data_is_rejected(
    client: Client,
    database,
    fake_model,
    manager,
    answers,
    change: dict,
    flags,
    check: str,
    fragment: str,
) -> None:
    fake_model.replies = [
        answers.text(CASE_ID, APPROVE, changes=change, flags=flags),
        answers.text(CASE_ID, APPROVE),
    ]

    response = start(client, CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 2, (change, flags)
    first = first_attempt(database, CASE_ID)
    assert first["outcome"] == "rejected"
    matched = [item for item in first["violations"] if item["check"] == check]
    assert matched and any(fragment in item["problem"] for item in matched), (change, first)
    feedback = fake_model.user_texts(1)[-1]
    assert check in feedback, feedback
    # Второй ответ — без выдуманных данных — принят
    assert response.json["analysis"]["outcome"] == "accepted"
    assert response.json["route"] == APPROVE


def test_t10_broken_form_is_rejected_before_any_other_check(
    client: Client, database, fake_model, manager, answers
) -> None:
    """Не JSON, обрезанный JSON и ответ не по схеме — нарушение формы (G1)."""
    broken = [
        "Одобряю возврат: товар в порядке.",  # не JSON
        '{"order_number": "SC-84721", "route": "RECOMMEND_APPROVE", "facts": [',  # обрезан
        json.dumps({"route": APPROVE, "order_number": "SC-84721"}),  # нет большей части полей
        json.dumps(answers.data(CASE_ID, APPROVE) | {"confidence": 0.9}),  # лишнее поле
    ]
    fake_model.replies = broken

    response = start(client, CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 3
    outcomes = [row[0] for row in database.rows("SELECT outcome FROM agent_runs ORDER BY attempt")]
    assert outcomes == ["rejected"] * 3
    violations = [
        item["check"]
        for row in database.rows("SELECT violations_json FROM agent_runs ORDER BY attempt")
        for item in json.loads(row[0])
    ]
    assert set(violations) == {"G1"}, violations
    assert response.json["route"] == "MANUAL_REVIEW"
    assert response.json["override_reason"] == "MODEL_OUTPUT_REJECTED"
