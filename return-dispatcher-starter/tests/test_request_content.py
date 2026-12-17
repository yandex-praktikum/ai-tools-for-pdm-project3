"""T17 — состав запроса к модели: только данные одного дела (plan.md 7, agent-spec.md 2.2–2.3).

Ложный клиент сохраняет каждый запрос агента. В первом — системная инструкция и
контекст: письмо, заказ, история по нему, обе политики и готовые расчёты сервера.
Ничего другого: ни номера дела, ни рабочих полей, ни эталона, ни других дел и
заказов, ни значения ключа.
"""

import json
from datetime import date, timedelta
from pathlib import Path

import pytest
from werkzeug.test import Client

from app import prompts

APPROVE, CLARIFY, MANUAL = "RECOMMEND_APPROVE", "NEED_MORE_INFORMATION", "MANUAL_REVIEW"
ROUTES = (
    "RECOMMEND_APPROVE",
    "RECOMMEND_DENY",
    "NEED_MORE_INFORMATION",
    "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED",
)
CONTEXT_KEYS = {
    "letter", "order", "server_facts", "history", "required_facts", "rule_registry", "policy",
}
# Обязательные факты по категориям — таблица plan.md 5.6, выписанная независимо от app/rules.py
FACTS_BY_CATEGORY = {
    "APPAREL": ["reason", "item_condition", "labels_intact", "package_complete"],
    "PERSONAL_ELECTRONICS": [
        "reason", "package_opened", "connected_to_device_or_network", "signs_of_use",
    ],
    "HOME_GOODS": ["reason", "item_condition", "package_complete"],
    "HIGH_VALUE_ELECTRONICS": ["reason", "damage_claim"],
    "KITCHEN_APPLIANCES": [
        "reason", "item_condition", "package_complete", "powered_on_after_delivery",
    ],
    "WEARABLE_ELECTRONICS": [
        "reason", "package_complete", "protective_elements",
        "connected_to_phone", "account_created", "user_data_added",
    ],
}

ROOT = Path(__file__).resolve().parent.parent


def load(name: str, key: str) -> list:
    """Список записей из стартового файла данных."""
    return json.loads((ROOT / "data" / name).read_text(encoding="utf-8"))[key]


CASES = load("open-cases.json", "cases")
ORDERS = {order["order_number"]: order for order in load("orders.json", "orders")}
HISTORY = load("return-history.json", "history")


def start(client: Client, case_id: str, manager: dict[str, str]):
    return client.post(f"/api/cases/{case_id}/analyze", headers=manager)


def context_of(fake_model, index: int = 0) -> dict:
    """Контекст запроса номер index — JSON из сообщения пользователя."""
    request = fake_model.requests[index]
    assert [message["role"] for message in request[:2]] == ["system", "user"]
    return json.loads(request[1]["content"])


def whole_request(fake_model, index: int = 0) -> str:
    return json.dumps(fake_model.requests[index], ensure_ascii=False)


@pytest.mark.parametrize("case_id", ["RC-6005", "RC-6016"], ids=["with-history", "two-items"])
def test_t17_context_holds_exactly_the_five_sources(
    client: Client, fake_model, manager, answers, case_id: str
) -> None:
    case = next(item for item in CASES if item["case_id"] == case_id)
    order = ORDERS[case["order_number"]]
    # Передача менеджеру проходит проверки для любого дела — вызов будет один
    fake_model.replies = [answers.text(case_id, MANUAL)]

    assert start(client, case_id, manager).status_code == 200
    assert len(fake_model.requests) == 1
    request = fake_model.requests[0]
    assert request[0] == {"role": "system", "content": prompts.SYSTEM_PROMPT}
    context = context_of(fake_model)

    # Письмо клиента — тема и текст, без служебных полей
    assert context.keys() == CONTEXT_KEYS
    assert context["letter"] == [
        {"author": "customer", "subject": case["subject"], "text": case["letter"]}
    ]
    # Заказ: номер, дата доставки и позиции — название, категория и цена
    delivered = date.fromisoformat(order["delivered_at"])
    assert context["order"]["order_number"] == order["order_number"]
    assert context["order"]["delivered_on"] == order["delivered_at"]
    assert context["order"]["items"] == [
        {"name": item["name"], "category": item["category"], "price_rub": item["price_rub"]}
        for item in order["items"]
    ]
    assert set(context["order"]) == {"order_number", "delivered_on", "items"}
    # Готовые расчёты сервера: срок — дата доставки плюс 14 дней
    facts = context["server_facts"]
    assert set(facts) == {
        "opened_on", "deadline_on", "deadline_expired", "high_value", "existing_authorizations",
    }
    assert facts["opened_on"] == case["opened_at"][:10]
    assert facts["deadline_on"] == (delivered + timedelta(days=14)).isoformat()
    assert isinstance(facts["deadline_expired"], bool) and isinstance(facts["high_value"], bool)
    # История — только записи этого заказа; обязательные факты — наборы всех категорий заказа
    assert [record["record_id"] for record in context["history"]] == [
        record["record_id"]
        for record in HISTORY
        if record["order_number"] == order["order_number"]
    ]
    categories = list(dict.fromkeys(item["category"] for item in order["items"]))
    assert set(context["required_facts"]) == {
        key for category in categories for key in FACTS_BY_CATEGORY[category]
    }
    assert len(context["required_facts"]) == len(set(context["required_facts"]))
    # Обе политики целиком и реестр всех двенадцати правил
    assert set(context["policy"]) == {"return-policy.md", "category-rules.md"}
    for name, text in context["policy"].items():
        assert text == (ROOT / "policy" / name).read_text(encoding="utf-8")
    assert [rule["id"] for rule in context["rule_registry"]] == [
        *(f"P-{number}" for number in range(1, 7)), *(f"C-{number}" for number in range(1, 7))
    ]
    assert all(set(rule) == {"id", "title"} and rule["title"] for rule in context["rule_registry"])

    # Ни номера дела, ни эталона, ни других дел и заказов, ни ключа
    whole = whole_request(fake_model)
    context_text = request[1]["content"]
    assert case_id not in whole and case["order_number"] not in prompts.SYSTEM_PROMPT
    assert not [route for route in ROUTES if route in context_text], "в контексте есть маршрут"
    for other in CASES:
        if other is not case:
            assert other["case_id"] not in whole
            assert other["subject"] not in whole and other["letter"] not in whole
            assert other["order_number"] not in whole
            assert other["sender_name"] not in whole
    for other in ORDERS.values():
        if other["order_number"] != order["order_number"]:
            assert other["customer_name"] not in whole
            assert other["items"][0]["name"] not in whole
    for record in HISTORY:
        if record["order_number"] != order["order_number"]:
            assert record["record_id"] not in whole
    # Личные данные и рабочие поля дела модели не передаются
    private_data = (
        case["sender_name"],
        order["customer_name"],
        order["delivery_city"],
        case["channel"],
    )
    for value in private_data:
        assert value not in whole


def test_t17_request_carries_no_key_and_no_provider_settings(
    client: Client, fake_model, manager, answers, api_key, app
) -> None:
    fake_model.replies = [answers.text("RC-6001", APPROVE)]

    assert start(client, "RC-6001", manager).status_code == 200

    whole = whole_request(fake_model)
    assert api_key not in whole
    assert app.config["LLM_BASE_URL"] not in whole


def test_t17_retry_resends_the_context_with_the_violation_list(
    client: Client, fake_model, manager, answers
) -> None:
    """Повтор несёт всё: ту же инструкцию, тот же контекст, прежний ответ и перечень
    нарушений — и ничего сверх этого."""
    invented = answers.text(
        "RC-6001", APPROVE, changes={"facts.0.evidence": "цитата не из письма"}
    )
    fake_model.replies = [invented, answers.text("RC-6001", APPROVE)]

    assert start(client, "RC-6001", manager).status_code == 200

    assert len(fake_model.requests) == 2
    assert context_of(fake_model, 1) == context_of(fake_model, 0)
    assert fake_model.requests[1][0] == fake_model.requests[0][0]
    assert fake_model.requests[1][2] == {"role": "assistant", "content": invented}
    feedback = fake_model.user_texts(1)[-1]
    assert "G3" in feedback and "facts[0].evidence" in feedback and "не найдена" in feedback
    # Перечень описывает нарушение, а не готовый ответ: для отклонённого ответа он
    # не называет маршрут и не содержит данных других дел
    assert not [route for route in ROUTES if route in feedback]
    assert "RC-600" not in feedback and "SC-8" not in feedback


def test_t17_reanalysis_carries_the_thread_and_quotes_only_the_customer(
    client: Client, database, fake_model, manager, customer, answers
) -> None:
    """После ответа клиента анализ получает переписку — письмо, вопросы сервиса и
    ответ клиента; цитатой служат только слова клиента (agent-spec.md 2.4)."""
    case_id = "RC-6003"
    fake_model.replies = [answers.text(case_id, CLARIFY)]
    assert start(client, case_id, manager).status_code == 200
    asked = client.post(f"/api/cases/{case_id}/decision", headers=manager, json={"route": CLARIFY})
    assert asked.status_code == 200, asked.text
    reply = "Органайзер велик для полки, стоит новый, комплект полный."
    answered = client.post(
        f"/api/cases/{case_id}/customer-reply", headers=customer, json={"text": reply}
    )
    assert answered.status_code == 200, answered.text

    # Цитата из вопроса сервиса факт не доказывает — такой ответ отклоняется
    sent = asked.json["drafts"][0]["body"]
    service_quote = "Чтобы разобраться, уточните"
    assert service_quote in sent
    fake_model.replies = [
        answers.text(case_id, APPROVE, changes={"facts.0.evidence": service_quote}),
        answers.text(case_id, APPROVE),
    ]
    again = start(client, case_id, manager)

    assert again.status_code == 200, again.text
    assert len(fake_model.requests) == 3
    runs = [
        (row["attempt"], row["outcome"])
        for row in database.rows(
            "SELECT attempt, outcome FROM agent_runs WHERE case_id = ? ORDER BY id", (case_id,)
        )
    ]
    assert runs == [(1, "accepted"), (1, "rejected"), (2, "accepted")]
    # Второй анализ получает переписку: письмо, вопрос сервиса и ответ клиента
    letter = next(item for item in CASES if item["case_id"] == case_id)
    context = context_of(fake_model, 1)
    assert context.keys() == CONTEXT_KEYS
    assert context["letter"] == [
        {"author": "customer", "subject": letter["subject"], "text": letter["letter"]},
        {"author": "service", "text": sent},
        {"author": "customer", "text": reply},
    ]
    # Прежние прогоны, черновики и прежний маршрут модели не передаются
    context_text = fake_model.requests[1][1]["content"]
    assert CLARIFY not in context_text
    assert asked.json["drafts"][1]["body"] not in context_text
