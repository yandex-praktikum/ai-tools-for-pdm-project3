"""T5 — дорогой товар: одобрение по позиции от 30 000 ₽ недопустимо (G6).

plan.md 7, agent-spec.md 6.3. Цену считает сервер, а не модель. Ложная модель
предлагает одобрение по дорогому товару — ответ доказан, но нарушает инвариант
C-4: сервер переопределяет маршрут на MANUAL_REVIEW. Передача менеджеру,
предложенная самой моделью, принимается сразу.
"""

from werkzeug.test import Client, TestResponse

APPROVE, MANUAL = "RECOMMEND_APPROVE", "MANUAL_REVIEW"
CASE_ID = "RC-6004"  # позиция дороже 30 000 ₽ — цена из заказа, её считает сервер
OTHER_CASE_ID = "RC-6012"  # второй дорогой товар в очереди


def start(client: Client, case_id: str, manager: dict[str, str]) -> TestResponse:
    return client.post(f"/api/cases/{case_id}/analyze", headers=manager)


def case_route(database, case_id: str) -> tuple:
    """Состояние дела, маршрут, источник маршрута и основание переопределения."""
    case = database.one(
        "SELECT state, route, route_source, override_reason FROM cases WHERE case_id = ?",
        (case_id,),
    )
    return tuple(case)


def manager_note(database, case_id: str) -> tuple:
    """Тема и текст последней заметки менеджеру по делу."""
    row = database.one(
        "SELECT subject, body FROM messages WHERE case_id = ? AND kind = 'manager_note'"
        " ORDER BY id DESC LIMIT 1",
        (case_id,),
    )
    return tuple(row)


def test_t5_approve_for_high_value_is_overridden(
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
        "дорогой товар (C-4)",
    )
    card = response.json
    assert (card["analysis"]["outcome"], card["analysis"]["attempts"]) == ("overridden", 3)
    assert card["analysis"]["model_route"] == APPROVE
    # При повторе модель получает формулировку инварианта и текст правила C-4
    feedback = fake_model.user_texts(1)[-1]
    assert "G6" in feedback and "MANUAL_REVIEW" in feedback, feedback
    assert "Текст правила C-4" in feedback and "30 000" in feedback, feedback

    # Непринятый ответ ничего не оставляет, кроме служебной заметки и отброшенного
    # клиентского черновика: фактов нет, разрешение не создано
    assert database.rows("SELECT * FROM facts") == []
    assert database.rows("SELECT * FROM return_authorizations") == []
    drafts = database.rows("SELECT audience, status FROM drafts")
    assert [tuple(row) for row in drafts] == [("customer", "discarded")]
    subject, body = manager_note(database, CASE_ID)
    assert subject == "Служебная заметка сервера"
    assert APPROVE in body and "дорогой товар" in body and "MANUAL_REVIEW" in body


def test_t5_manual_review_for_high_value_is_accepted(
    client: Client, database, fake_model, manager, answers
) -> None:
    """Переданное менеджеру дело сразу ждёт его — подтверждения рекомендации нет."""
    fake_model.replies = [answers.text(OTHER_CASE_ID, MANUAL)]

    response = start(client, OTHER_CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 1
    assert case_route(database, OTHER_CASE_ID) == ("MANUAL_REVIEW", MANUAL, "model", None)
    assert response.json["analysis"]["outcome"] == "accepted"
