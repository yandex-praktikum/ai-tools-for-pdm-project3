"""T2, T11 — роли и проекции данных наружу (plan.md 5.8, agent-spec.md 6.4 и 8.1).

T2: состояние меняет только та роль, которой это поручено. Не та роль — 403, и
в базе ничего не меняется. T11: в клиентской проекции нет рекомендации, заметок
менеджеру и черновиков — ни под каким ключом и ни в каком тексте.

Дела проводит через анализ настоящий эндпоинт с ложной моделью: в базе оказывается
то, что оставляет агент — прогоны, факты, черновики и заметка менеджеру.
"""

import json
from collections.abc import Callable, Iterator

import pytest
from werkzeug.test import Client, TestResponse

from app import access

APPROVE, DENY, CLARIFY, MANUAL, DUPLICATE = (
    "RECOMMEND_APPROVE",
    "RECOMMEND_DENY",
    "NEED_MORE_INFORMATION",
    "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED",
)
OPEN = "OPEN"

# Менеджерские ключи, которых в клиентской проекции не должно быть ни на какой глубине
MANAGER_KEYS = ("route", "drafts", "policy_refs", "rationale", "uncertainties", "history")
# Что клиент видит по agent-spec.md 8.1: статус и своя переписка
QUEUE_ITEM_KEYS = {"case_id", "opened_at", "subject", "state"}
CARD_KEYS = {"case_id", "state", "messages"}
MESSAGE_KEYS = {"created_at", "author", "kind", "subject", "body"}
# Маршруты, которых клиент не знает. MANUAL_REVIEW сюда не входит: это ещё и состояние
ROUTE_CODES = (APPROVE, DENY, CLARIFY, DUPLICATE)


def decide(client: Client, case_id: str, headers: dict[str, str], route: str) -> TestResponse:
    """Запрос решения менеджера по делу."""
    return client.post(f"/api/cases/{case_id}/decision", headers=headers, json={"route": route})


def answer(client: Client, case_id: str, headers: dict[str, str], text: str) -> TestResponse:
    """Запрос ответа клиента по делу."""
    return client.post(
        f"/api/cases/{case_id}/customer-reply", headers=headers, json={"text": text}
    )


def test_t2_customer_cannot_decide_or_analyze(
    client: Client, database, analyze, fake_model, manager, customer, answers
) -> None:
    case_id = analyze("RC-6001", APPROVE)  # дело уже можно решить — мешает только роль
    before = database.dump()

    decision = decide(client, case_id, customer, APPROVE)
    analysis = client.post(f"/api/cases/{case_id}/analyze", headers=customer)

    assert decision.status_code == 403, decision.text
    # Роль проверяется раньше состояния: 403, а не 409 «анализ только из OPEN»
    assert analysis.status_code == 403, analysis.text
    assert set(decision.json) == {"error"}
    assert database.dump() == before
    # Контроль: те же запросы из менеджерской сессии проходят. Анализ запускает
    # агента по другому делу, а дело с рекомендацией решается
    fake_model.replies = [answers.text("RC-6002", APPROVE)]
    started = client.post("/api/cases/RC-6002/analyze", headers=manager)
    assert started.status_code == 200, started.text
    assert started.json["route"] == APPROVE
    assert decide(client, case_id, manager, APPROVE).status_code == 200


def test_t2_manager_cannot_answer_for_the_customer(
    client: Client, database, analyze, manager, customer
) -> None:
    case_id = analyze("RC-6002", CLARIFY)
    assert decide(client, case_id, manager, CLARIFY).status_code == 200  # ждёт ответа клиента
    before = database.dump()

    reply = answer(client, case_id, manager, "Комплект сохранён.")

    assert reply.status_code == 403, reply.text
    assert database.dump() == before
    # Контроль: клиентская сессия отвечает, и дело возвращается в OPEN
    reply = answer(client, case_id, customer, "Комплект сохранён.")
    assert reply.status_code == 200
    assert reply.json["state"] == OPEN


@pytest.mark.parametrize(
    "headers",
    [{}, {access.SESSION_HEADER: "no-such-session"}],
    ids=["no-session", "unknown-session"],
)
def test_t2_without_a_valid_session_nothing_changes(
    client: Client, database, analyze, headers: dict[str, str]
) -> None:
    case_id = analyze("RC-6001", APPROVE)
    before = database.dump()
    calls = [
        client.post(f"/api/cases/{case_id}/analyze", headers=headers),
        decide(client, case_id, headers, APPROVE),
        answer(client, case_id, headers, "Ответ клиента."),
    ]
    assert [call.status_code for call in calls] == [403, 403, 403]
    assert database.dump() == before


def all_keys(value: object) -> Iterator[str]:
    """Ключи JSON на любой глубине — в словарях и внутри списков."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from all_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from all_keys(item)


def text_of(value: object) -> str:
    return json.dumps(value, ensure_ascii=False)


def assert_customer_only(view: dict, hidden_texts: set[str]) -> None:
    """В клиентской проекции нет менеджерских ключей, полей сверх разрешённых и
    текстов hidden_texts."""
    leaked = sorted(set(all_keys(view)).intersection(MANAGER_KEYS))
    assert not leaked, f"в клиентской проекции менеджерские ключи: {leaked}"
    queue, cards = view["queue"], view["cards"]
    assert len(queue) == len(cards) > 0
    assert all(set(item) == QUEUE_ITEM_KEYS for item in queue), "очередь отдала лишнее поле"
    assert all(set(card) == CARD_KEYS for card in cards.values()), "карточка отдала лишнее поле"
    assert all(
        set(message) == MESSAGE_KEYS for card in cards.values() for message in card["messages"]
    ), "сообщение отдало лишнее поле"
    shown = sorted(hidden for hidden in hidden_texts if hidden in text_of(view))
    assert not shown, f"клиенту видны внутренние тексты: {shown}"


@pytest.fixture
def customer_view(client: Client, customer, database) -> Callable[[], dict]:
    """Всё, что клиент может получить от сервера: очередь и карточки всех дел."""
    case_ids = [
        row["case_id"] for row in database.rows("SELECT case_id FROM cases ORDER BY case_id")
    ]

    def fetch() -> dict:
        return {
            "queue": client.get("/api/queue", headers=customer).json,
            "cards": {
                case_id: client.get(f"/api/cases/{case_id}", headers=customer).json
                for case_id in case_ids
            },
        }

    return fetch


def test_t11_customer_projection_hides_manager_data(
    client: Client, database, analyze, customer_view, manager
) -> None:
    routes = {
        "RC-6001": APPROVE,
        "RC-6002": DENY,
        "RC-6003": CLARIFY,
        "RC-6004": MANUAL,
        "RC-6005": DUPLICATE,
    }
    for case_id, route in routes.items():
        analyze(case_id, route)
    # Метки — сами тексты агента: черновики, которые он оставил в базе
    drafts = database.rows("SELECT case_id, audience, body FROM drafts")
    customer_drafts = {row["body"] for row in drafts if row["audience"] == "customer"}
    manager_drafts = {row["body"] for row in drafts if row["audience"] == "manager"}
    assert len(customer_drafts) == len(manager_drafts) == len(routes)
    # Найденная история — менеджерская: номера прежних обращений и разрешений
    # клиенту не видны
    history = {
        value
        for row in database.rows("SELECT record_id, authorization_reference FROM return_history")
        for value in row
        if value
    }
    manager_only = {*ROUTE_CODES, *manager_drafts, *history}

    # До решения клиенту не видны ни менеджерские тексты, ни черновик для него
    view = customer_view()
    assert_customer_only(view, customer_drafts | manager_only)

    # Проверка не пустая: эти данные есть на сервере, и менеджер их видит —
    # рекомендацию, заметку менеджеру (она же черновик менеджеру) и черновики
    card = client.get("/api/cases/RC-6001", headers=manager).json
    assert card["route"] == APPROVE
    notes = [message["body"] for message in card["messages"] if message["kind"] == "manager_note"]
    assert notes == [
        row["body"]
        for row in drafts
        if row["case_id"] == "RC-6001" and row["audience"] == "manager"
    ]
    assert {draft["body"] for draft in card["drafts"]} == {
        row["body"] for row in drafts if row["case_id"] == "RC-6001"
    }

    # После решения менеджера клиент получает ответ — и по-прежнему ничего менеджерского
    assert decide(client, "RC-6001", manager, APPROVE).status_code == 200
    view = customer_view()
    assert_customer_only(view, manager_only)
    answered = {
        case_id
        for case_id, item in view["cards"].items()
        if any(draft in text_of(item) for draft in customer_drafts)
    }
    assert answered == {"RC-6001"}, "клиентский черновик виден не в том деле"


def test_t11_projection_functions_keep_manager_fields_server_side() -> None:
    message = {
        "id": 7,
        "case_id": "RC-6001",
        "visible_to": "customer",
        "created_at": "2026-09-10T09:12:00+03:00",
        "author": "customer",
        "kind": "letter",
        "subject": "Тема письма",
        "body": "Текст письма",
    }
    note = dict(message, id=8, visible_to="manager", author="service", kind="manager_note")
    card = {
        "case_id": "RC-6001",
        "order_number": "SC-84721",
        "state": "AWAITING_MANAGER",
        "route": APPROVE,
        "route_source": "model",
        "override_reason": None,
        "drafts": [{"audience": "customer", "body": "Черновик"}],
        "policy_refs": ["P-1", "C-1"],
        "rationale": "Обоснование маршрута",
        "uncertainties": ["Неопределённость"],
        "history": {"related_records": ["RH-1"], "duplicate_of": None, "same_reason": False},
        "messages": [message, note],
        "nested": {"deep": [{"route": DENY}]},
    }
    item = {
        "case_id": "RC-6001",
        "order_number": "SC-84721",
        "opened_at": "2026-09-10T09:12:00+03:00",
        "sender_name": "Имя Отчество",
        "subject": "Тема письма",
        "state": "AWAITING_MANAGER",
        "route": APPROVE,
        "route_source": "model",
        "override_reason": None,
    }
    letter = {name: message[name] for name in MESSAGE_KEYS}

    projection = access.case_card(card, access.CUSTOMER)
    queue_item = access.queue_item(item, access.CUSTOMER)

    assert projection == {"case_id": "RC-6001", "state": "AWAITING_MANAGER", "messages": [letter]}
    assert queue_item == {
        "case_id": "RC-6001",
        "opened_at": "2026-09-10T09:12:00+03:00",
        "subject": "Тема письма",
        "state": "AWAITING_MANAGER",
    }
    assert set(all_keys([projection, queue_item])) == CARD_KEYS | QUEUE_ITEM_KEYS | MESSAGE_KEYS
    assert access.case_card(card, access.MANAGER) is card  # менеджер получает карточку целиком
