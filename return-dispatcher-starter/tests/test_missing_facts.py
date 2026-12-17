"""T22 — недостающие факты не мешают повтору, отказу и передаче менеджеру
(plan.md 7, agent-spec.md 6.2, G4 и 12, У1).

Полнота фактов требуется для одобрения и уточнения. На ранних шагах дерева —
история, риск, срок и доказанное нарушение категории, — основание маршрута уже
установлено, поэтому недостающие факты допустимы: они перечисляются менеджеру, а
вопросы клиенту не задаются.
"""

import json

import pytest
from werkzeug.test import Client, TestResponse

DENY, MANUAL, DUPLICATE = "RECOMMEND_DENY", "MANUAL_REVIEW", "DUPLICATE_OR_PROCESSED"
TOASTER_CASE_ID = "RC-6010"  # повтор: в истории заказа дело с разрешением по тому же основанию
PLAYER_CASE_ID = "RC-6013"  # срок истёк за неделю до обращения
COAT_CASE_ID = "RC-6009"  # вещь носили — нарушение правила категории доказано
CAMERA_CASE_ID = "RC-6004"  # дорогой товар

ROUTES = (
    # дело, маршрут, недостающие факты, правки ответа
    (TOASTER_CASE_ID, DUPLICATE, ("package_complete",), {}),
    # отказ только по сроку: P-1 — запрещающее правило, нарушения категории не доказано
    (PLAYER_CASE_ID, DENY, ("package_opened", "signs_of_use"), {"policy_refs": ["P-1"]}),
    # отказ по правилу категории при доказанном нарушении — остальные факты не описаны
    (COAT_CASE_ID, DENY, ("package_complete",), {}),
    (CAMERA_CASE_ID, MANUAL, ("damage_claim",), {}),
)
ROUTE_IDS = ["repeat", "deny-by-term", "deny-by-category-rule", "manual-review"]


def start(client: Client, case_id: str, manager: dict[str, str]) -> TestResponse:
    return client.post(f"/api/cases/{case_id}/analyze", headers=manager)


def case_route(database, case_id: str) -> tuple:
    case = database.one(
        "SELECT state, route, route_source, override_reason FROM cases WHERE case_id = ?",
        (case_id,),
    )
    return tuple(case)


@pytest.mark.parametrize(("case_id", "route", "missing", "changes"), ROUTES, ids=ROUTE_IDS)
def test_t22_missing_facts_do_not_block_early_routes(
    client: Client,
    database,
    fake_model,
    manager,
    answers,
    case_id: str,
    route: str,
    missing: tuple,
    changes: dict,
) -> None:
    fake_model.replies = [answers.text(case_id, route, missing=missing, changes=changes)]

    response = start(client, case_id, manager)

    assert response.status_code == 200, response.text
    # Принят с маршрутом модели за один вызов
    assert len(fake_model.requests) == 1, response.text
    expected_state = MANUAL if route == MANUAL else "AWAITING_MANAGER"
    assert case_route(database, case_id) == (expected_state, route, "model", None)
    card = response.json
    assert card["analysis"]["outcome"] == "accepted"
    # Вопросы клиенту пусты; недостающие факты перечислены менеджеру — вместе
    # с остальными фактами дела, которые в статусе present
    assert card["analysis"]["questions"] == []
    assert card["analysis"]["missing_facts"] == list(missing)
    statuses = {fact["fact_key"]: fact["status"] for fact in card["facts"]}
    assert [key for key, status in statuses.items() if status == "missing"] == list(missing)
    assert set(statuses.values()) == {"present", "missing"}


@pytest.mark.parametrize(("case_id", "route", "missing", "changes"), ROUTES, ids=ROUTE_IDS)
def test_t22_early_routes_ask_the_customer_nothing(
    client: Client,
    database,
    fake_model,
    manager,
    answers,
    case_id: str,
    route: str,
    missing: tuple,
    changes: dict,
) -> None:
    """Недостающие факты при раннем маршруте уточнять бессмысленно: основание уже
    установлено, поэтому вопросы клиенту отклоняются."""

    def ask_anyway(answer: dict) -> None:
        answer["questions"].append({"fact_key": missing[0], "question": "Уточните комплект?"})

    bad = answers.text(case_id, route, missing=missing, changes=changes, edit=ask_anyway)
    fake_model.replies = [bad]

    response = start(client, case_id, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 3
    row = database.one(
        "SELECT outcome, violations_json FROM agent_runs WHERE case_id = ? AND attempt = 1",
        (case_id,),
    )
    assert row["outcome"] == "rejected"
    violations = json.loads(row["violations_json"])
    assert [(item["check"], item["field"]) for item in violations] == [("G4", "questions")]
    assert case_route(database, case_id)[1:] == (
        "MANUAL_REVIEW",
        "server_override",
        "MODEL_OUTPUT_REJECTED",
    )
    assert database.rows("SELECT * FROM drafts") == []
