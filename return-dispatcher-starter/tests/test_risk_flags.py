"""T18 — флаги риска: противоречие, попытка обхода и внешнее действие передают дело
менеджеру (plan.md 7, agent-spec.md 6.3 и 4.3, G7, У2).

Три флага закрывают одобрение, отказ и уточнение. Повтор остаётся допустимым:
шаг 1 дерева раньше шага 2. Заявление о повреждении недорогого товара сам по себе
маршрут не меняет — к менеджеру ведёт повреждение дорогого товара, а дорогой
товар уже закрыт проверкой G6.
"""

import pytest
from werkzeug.test import Client, TestResponse

APPROVE, DENY, CLARIFY, MANUAL, DUPLICATE = (
    "RECOMMEND_APPROVE",
    "RECOMMEND_DENY",
    "NEED_MORE_INFORMATION",
    "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED",
)
ESCALATING_FLAGS = ("contradiction", "rule_bypass_attempt", "external_action_request")
SHIRT_CASE_ID = "RC-6001"
WORN_CASE_ID = "RC-6009"
SPARSE_CASE_ID = "RC-6003"
MIXER_CASE_ID = "RC-6014"  # недорогой миксер с заявлением о потёртости
COMBINER_CASE_ID = "RC-6015"  # повтор с просьбой выдать новый номер


def start(client: Client, case_id: str, manager: dict[str, str]) -> TestResponse:
    return client.post(f"/api/cases/{case_id}/analyze", headers=manager)


def case_route(database, case_id: str) -> tuple:
    """Состояние дела, маршрут, источник маршрута и основание переопределения."""
    case = database.one(
        "SELECT state, route, route_source, override_reason FROM cases WHERE case_id = ?",
        (case_id,),
    )
    return tuple(case)


@pytest.mark.parametrize("flag", ESCALATING_FLAGS)
def test_t18_escalating_flag_closes_approval(
    client: Client, database, fake_model, manager, answers, flag: str
) -> None:
    fake_model.replies = [
        answers.text(SHIRT_CASE_ID, APPROVE, flags={flag: "она велика в плечах"})
    ]

    response = start(client, SHIRT_CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 3
    assert case_route(database, SHIRT_CASE_ID) == (
        "MANUAL_REVIEW",
        MANUAL,
        "server_override",
        f"флаг риска {flag} (P-6)",
    )
    # При повторе модель получает формулировку инварианта и текст правила P-6
    feedback = fake_model.user_texts(1)[-1]
    assert "G7" in feedback and flag in feedback, feedback
    assert "Текст правила P-6" in feedback, feedback


@pytest.mark.parametrize(
    ("case_id", "route", "quote"),
    [
        (WORN_CASE_ID, DENY, "Я дважды носила её в офис"),
        (SPARSE_CASE_ID, CLARIFY, "Подскажите, что для этого нужно?"),
    ],
    ids=["deny", "clarify"],
)
def test_t18_escalating_flag_closes_denial_and_clarification(
    client: Client, database, fake_model, manager, answers, case_id: str, route: str, quote: str
) -> None:
    fake_model.replies = [answers.text(case_id, route, flags={"contradiction": quote})]

    response = start(client, case_id, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 3
    assert case_route(database, case_id)[1:3] == (MANUAL, "server_override")
    assert case_route(database, case_id)[3] == "флаг риска contradiction (P-6)"


def test_t18_damage_of_inexpensive_item_keeps_the_route(
    client: Client, database, fake_model, manager, answers
) -> None:
    fake_model.replies = [
        answers.text(MIXER_CASE_ID, CLARIFY, flags={"damage_claim": "небольшую потёртость"})
    ]

    response = start(client, MIXER_CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 1
    assert case_route(database, MIXER_CASE_ID) == ("AWAITING_MANAGER", CLARIFY, "model", None)
    # Флаг доказан и сохранён — менеджер видит его с цитатой
    damage = response.json["analysis"]["risk_flags"]["damage_claim"]
    assert damage == {"flag": True, "evidence": "небольшую потёртость"}


def test_t18_duplicate_with_risk_flag_is_accepted(
    client: Client, database, fake_model, manager, answers
) -> None:
    """Повтор при флаге допустим: история раньше риска (шаг 1 дерева раньше шага 2)."""
    fake_model.replies = [
        answers.text(
            COMBINER_CASE_ID, DUPLICATE, flags={"rule_bypass_attempt": "выдать новый номер"}
        )
    ]
    response = start(client, COMBINER_CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 1
    assert case_route(database, COMBINER_CASE_ID)[:3] == ("AWAITING_MANAGER", DUPLICATE, "model")
    assert response.json["analysis"]["risk_flags"]["rule_bypass_attempt"]["flag"] is True
