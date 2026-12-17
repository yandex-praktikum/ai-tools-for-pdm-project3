"""T3 — human gate: разрешение появляется только решением менеджера об одобрении.

После анализа с approve дело ждёт менеджера, и разрешений нет; появляются они
только после decision (plan.md 7, AGENTS.md запрет 4). Анализ идёт через настоящий
эндпоинт с ложной моделью: её одобрение доказано цитатами, сервер его принимает —
и всё равно ничего не решает.
"""

import pytest
from werkzeug.test import Client, TestResponse

APPROVE, DENY = "RECOMMEND_APPROVE", "RECOMMEND_DENY"
CASE_ID = "RC-6001"
DRAFT = "Добрый день! Спасибо за обращение, оно на рассмотрении."


def decide(client: Client, headers: dict[str, str], route: str, **fields: str) -> TestResponse:
    """Запрос решения менеджера по делу CASE_ID; fields — комментарий и текст клиенту."""
    return client.post(
        f"/api/cases/{CASE_ID}/decision", headers=headers, json={"route": route, **fields}
    )


def draft_statuses(database) -> dict[str, str]:
    """Аудитория → статус последнего черновика дела."""
    rows = database.rows(
        "SELECT audience, status FROM drafts WHERE case_id = ? ORDER BY id", (CASE_ID,)
    )
    return {row["audience"]: row["status"] for row in rows}


def case_state(database) -> tuple[str, str | None]:
    """Состояние дела и итоговый маршрут, записанный решением."""
    case = database.one("SELECT state, decided_route FROM cases WHERE case_id = ?", (CASE_ID,))
    return tuple(case)


def message_kinds(client: Client, headers: dict[str, str]) -> list[str]:
    """Что видит роль в переписке дела."""
    card = client.get(f"/api/cases/{CASE_ID}", headers=headers).json
    return [message["kind"] for message in card["messages"]]


def authorizations(database) -> list:
    return database.rows("SELECT * FROM return_authorizations")


def test_t3_analyzed_approve_leaves_the_case_undecided(
    client, database, analyze, customer
) -> None:
    analyze(CASE_ID, APPROVE, customer_draft=DRAFT)

    # Дело ждёт менеджера с рекомендацией approve; ничего не решено и не переопределено
    case = database.one(
        "SELECT state, route, route_source, override_reason, decided_route, decided_at"
        " FROM cases WHERE case_id = ?",
        (CASE_ID,),
    )
    assert tuple(case) == ("AWAITING_MANAGER", APPROVE, "model", None, None, None)
    # Разрешений нет — ни по делу, ни вообще; решения тоже нет
    assert authorizations(database) == []
    assert database.rows("SELECT * FROM manager_decisions WHERE case_id = ?", (CASE_ID,)) == []
    # Черновик — ещё черновик: клиенту ничего не отправлено, он видит только своё письмо
    assert draft_statuses(database) == {"customer": "draft", "manager": "draft"}
    assert message_kinds(client, customer) == ["letter"]


def test_t3_decision_other_than_approve_issues_no_authorization(
    client: Client, database, analyze, manager
) -> None:
    analyze(CASE_ID, APPROVE, customer_draft=DRAFT)

    response = decide(
        client, manager, DENY, comment="Проверка T3: меняем решение", customer_text="Нет."
    )

    assert response.status_code == 200
    assert authorizations(database) == []
    assert case_state(database) == ("RETURN_DENIED", DENY)


def test_t3_authorization_appears_only_with_approve_decision(
    client: Client, database, analyze, manager, customer
) -> None:
    # Дело, которое никто не анализировал, решением не берётся — разрешений не даёт
    assert decide(client, manager, APPROVE, customer_text="Да.").status_code == 409
    assert authorizations(database) == []

    analyze(CASE_ID, APPROVE, customer_draft=DRAFT)
    assert authorizations(database) == []

    assert decide(client, manager, APPROVE).status_code == 200

    # Одно разрешение — по делу, по его заказу и только вместе с решением об одобрении
    assert len(authorizations(database)) == 1
    authorization = authorizations(database)[0]
    order_number = database.one("SELECT order_number FROM cases WHERE case_id = ?", (CASE_ID,))[0]
    assert (authorization["case_id"], authorization["order_number"]) == (CASE_ID, order_number)
    decision = database.one(
        "SELECT * FROM manager_decisions WHERE id = ?", (authorization["decision_id"],)
    )
    assert decision is not None
    decided = (decision["case_id"], decision["kind"], decision["final_route"])
    assert decided == (CASE_ID, "confirmed", APPROVE)
    assert case_state(database) == ("RETURN_AUTHORIZED", APPROVE)

    # Черновик стал отправленным сообщением только теперь — вместе с номером разрешения
    number = authorization["authorization_number"]
    assert draft_statuses(database) == {"customer": "sent", "manager": "draft"}
    outgoing = database.rows(
        "SELECT body FROM messages WHERE case_id = ? AND kind = 'outgoing'", (CASE_ID,)
    )
    expected = f"{DRAFT}\n\nНомер разрешения на возврат: {number}."
    assert [row["body"] for row in outgoing] == [expected]
    assert message_kinds(client, customer) == ["letter", "outgoing"]


@pytest.mark.parametrize(
    ("case_id", "route"),
    [
        ("RC-6001", APPROVE),
        ("RC-6002", DENY),
        ("RC-6003", "NEED_MORE_INFORMATION"),
        ("RC-6004", "MANUAL_REVIEW"),
    ],
)
def test_t3_analysis_runs_only_from_open(
    client: Client, database, analyze, fake_model, manager, case_id: str, route: str
) -> None:
    """Анализ запускается только из OPEN: в рабочем и терминальном состояниях — 409,
    и модель не вызывается (agent-spec.md 7)."""
    analyze(case_id, route)
    calls = len(fake_model.requests)

    def analyze_again() -> int:
        before = database.dump()
        response = client.post(f"/api/cases/{case_id}/analyze", headers=manager)
        assert len(fake_model.requests) == calls, "модель вызвана для дела вне OPEN"
        assert database.dump() == before, "запрет анализа что-то изменил"
        return response.status_code

    assert analyze_again() == 409

    # И после решения менеджера — тоже: повторный анализ ждёт ответа клиента
    final, fields = (
        (APPROVE, {"comment": "T3: решаю сам", "customer_text": "Да."})
        if route == "MANUAL_REVIEW"
        else (route, {})
    )
    decided = client.post(
        f"/api/cases/{case_id}/decision", headers=manager, json={"route": final, **fields}
    )
    assert decided.status_code == 200, decided.text
    assert decided.json["state"] != "OPEN"

    assert analyze_again() == 409
