"""T7 — достаточность фактов: рекомендация без обязательных фактов не проходит
(plan.md 7, agent-spec.md 6.2, G2 и G4).

Два отказа сервера на этапе доказанности: одобрение, когда части обязательных
фактов не хватает (G4), и отказ без запрещающего правила (G2). Каждый непринятый
ответ возвращается модели перечнем нарушений — с ID проверки, полем и тем, что
не так.
"""

import json

import pytest
from werkzeug.test import Client, TestResponse

APPROVE, DENY, CLARIFY = "RECOMMEND_APPROVE", "RECOMMEND_DENY", "NEED_MORE_INFORMATION"
SPARSE_CASE_ID = "RC-6003"  # в письме нет ни причины, ни состояния, ни комплекта
SUBJECT_QUOTE = "Возврат заказа SC-84804"  # тема письма этого дела — настоящая цитата
WORN_CASE_ID = "RC-6009"  # вещь носили, бирки срезаны — отказ по правилу категории


def start(client: Client, case_id: str, manager: dict[str, str]) -> TestResponse:
    return client.post(f"/api/cases/{case_id}/analyze", headers=manager)


def attempt(database, case_id: str, number: int) -> dict:
    """Строка прогона номер number по делу: исход, перечень нарушений."""
    row = database.one(
        "SELECT outcome, violations_json FROM agent_runs WHERE case_id = ? AND attempt = ?",
        (case_id, number),
    )
    return {"outcome": row[0], "violations": json.loads(row[1])}


def case_route(database, case_id: str) -> tuple:
    case = database.one(
        "SELECT state, route, route_source FROM cases WHERE case_id = ?", (case_id,)
    )
    return tuple(case)


def test_t7_approve_without_required_facts_is_rejected(
    client: Client, database, fake_model, manager, answers
) -> None:
    # Недостающие факты в ответе отмечены, но маршрут — одобрение
    incomplete = answers.text(
        SPARSE_CASE_ID, APPROVE, missing=("item_condition", "package_complete")
    )
    fake_model.replies = [incomplete, answers.text(SPARSE_CASE_ID, CLARIFY)]

    response = start(client, SPARSE_CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 2
    first = attempt(database, SPARSE_CASE_ID, 1)
    assert first["outcome"] == "rejected"
    assert [item["check"] for item in first["violations"]] == ["G4"]
    assert "item_condition" in first["violations"][0]["problem"]
    # Повторный вызов несёт перечень нарушений: ID проверки, поле и что не так
    feedback = fake_model.user_texts(1)[-1]
    assert "G4" in feedback and "missing_facts" in feedback, feedback
    assert "item_condition" in feedback and "package_complete" in feedback, feedback
    assert case_route(database, SPARSE_CASE_ID) == ("AWAITING_MANAGER", CLARIFY, "model")


def test_t7_deny_without_prohibiting_rule_is_rejected(
    client: Client, database, fake_model, manager, answers
) -> None:
    # Отказ со ссылкой на P-3 — оно не запрещающее
    fake_model.replies = [
        answers.text(WORN_CASE_ID, DENY, changes={"policy_refs": ["P-3"]}),
        answers.text(WORN_CASE_ID, DENY),
    ]

    response = start(client, WORN_CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 2
    first = attempt(database, WORN_CASE_ID, 1)
    assert first["outcome"] == "rejected"
    assert {item["check"] for item in first["violations"]} == {"G2"}
    feedback = fake_model.user_texts(1)[-1]
    assert "G2" in feedback and "policy_refs" in feedback, feedback
    assert "запрещающее правило" in feedback, feedback
    assert case_route(database, WORN_CASE_ID) == ("AWAITING_MANAGER", DENY, "model")


@pytest.mark.parametrize(
    ("case_id", "route", "refs", "case"),
    [
        (WORN_CASE_ID, DENY, ["P-1"], "deny-by-term"),  # срок не истёк — P-1 не запрещает
        ("RC-6001", APPROVE, ["P-1", "C-3"], "foreign-category"),  # правило чужой категории
        ("RC-6001", APPROVE, ["C-1"], "no-term"),  # для одобрения нужна ещё ссылка на P-1
        (SPARSE_CASE_ID, CLARIFY, ["P-1"], "no-p-2"),  # для уточнения нужна ссылка на P-2
    ],
)
def test_t7_route_needs_its_own_rule_references(
    client: Client,
    database,
    fake_model,
    manager,
    answers,
    case_id: str,
    route: str,
    refs: list,
    case: str,
) -> None:
    """Обязательные ссылки маршрута (agent-spec.md 6.2, У4) и правило категории
    только своей категории."""
    fake_model.replies = [
        answers.text(case_id, route, changes={"policy_refs": refs}),
        answers.text(case_id, route),
    ]

    assert start(client, case_id, manager).status_code == 200
    assert len(fake_model.requests) == 2, case
    assert {item["check"] for item in attempt(database, case_id, 1)["violations"]} == {"G2"}, case
    assert "G2" in fake_model.user_texts(1)[-1], case


def test_t7_denial_by_category_rule_needs_a_proven_violation(
    client: Client, database, fake_model, manager, answers
) -> None:
    """Отказ по правилу категории доказан фактом, а не одной ссылкой на правило."""
    all_missing = ("reason", "item_condition", "labels_intact", "package_complete")
    fake_model.replies = [
        answers.text(WORN_CASE_ID, DENY, missing=all_missing),
        answers.text(WORN_CASE_ID, DENY),
    ]

    assert start(client, WORN_CASE_ID, manager).status_code == 200
    assert len(fake_model.requests) == 2
    violations = attempt(database, WORN_CASE_ID, 1)["violations"]
    checks = [item["check"] for item in violations]
    assert "G4" in checks, checks
    assert any("не доказано" in item["problem"] for item in violations), violations


def complete_facts(answer: dict) -> None:
    """Все факты на месте — со значениями и цитатами из темы письма; вопросов нет."""
    for fact in answer["facts"]:
        if fact["status"] == "missing":
            fact.update(status="present", value=SUBJECT_QUOTE, evidence=SUBJECT_QUOTE)
    answer["missing_facts"] = []
    answer["questions"] = []
    answer["draft_customer"] = "Добрый день! Спасибо за обращение, оно на рассмотрении."


def test_t7_clarification_with_complete_facts_is_rejected(
    client: Client, database, fake_model, manager, answers
) -> None:
    """Уточнение при полном наборе фактов — нарушение G4: спрашивать не о чем."""
    fake_model.replies = [
        answers.text(SPARSE_CASE_ID, CLARIFY, edit=complete_facts),
        answers.text(SPARSE_CASE_ID, APPROVE),
    ]

    assert start(client, SPARSE_CASE_ID, manager).status_code == 200
    assert len(fake_model.requests) == 2
    first = attempt(database, SPARSE_CASE_ID, 1)
    assert first["outcome"] == "rejected"
    assert [(item["check"], item["field"]) for item in first["violations"]] == [
        ("G4", "missing_facts")
    ]
    assert case_route(database, SPARSE_CASE_ID) == ("AWAITING_MANAGER", APPROVE, "model")
