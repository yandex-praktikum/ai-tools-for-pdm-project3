"""T8 — вопросы клиенту: только по недостающим фактам, один к одному (G4).

plan.md 7, agent-spec.md 6.2. Вопрос с «лишним» fact_key — о факте, который
клиент уже сообщил, — отклоняется сервером: иначе он попросил бы у клиента
известное. Принятый ответ содержит ровно вопросы по недостающим фактам, и ровно
они уходят клиенту после решения менеджера.
"""

import json

import pytest
from werkzeug.test import Client, TestResponse

CLARIFY = "NEED_MORE_INFORMATION"
SPARSE_CASE_ID = "RC-6003"  # причина, состояние и комплект не описаны
MIXER_CASE_ID = "RC-6014"  # не описан только комплект
PARTIAL = ("reason", "item_condition")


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
    ("case_id", "extra_missing", "known_key", "valid_missing"),
    [
        (SPARSE_CASE_ID, PARTIAL, "package_complete",
         ("reason", "item_condition", "package_complete")),
        (MIXER_CASE_ID, ("package_complete",), "powered_on_after_delivery", ("package_complete",)),
    ],
    ids=["RC-6003", "RC-6014"],
)
def test_t8_extra_question_about_a_known_fact_is_rejected(
    client: Client,
    database,
    fake_model,
    manager,
    customer,
    answers,
    case_id: str,
    extra_missing: tuple,
    known_key: str,
    valid_missing: tuple,
) -> None:
    # Уточнение с «лишним» вопросом о факте, который клиент уже сообщил
    def add_extra(answer: dict) -> None:
        answer["questions"].append({"fact_key": known_key, "question": f"Уточните {known_key}?"})

    fake_model.replies = [
        answers.text(case_id, CLARIFY, missing=extra_missing, edit=add_extra),
        answers.text(case_id, CLARIFY, missing=valid_missing),
    ]
    expected = list(valid_missing)

    response = start(client, case_id, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 2
    first = first_attempt(database, case_id)
    assert first["outcome"] == "rejected"
    extra = [item for item in first["violations"] if item["check"] == "G4"]
    assert len(extra) == 1 and known_key in extra[0]["problem"], first["violations"]

    # Принятый ответ: вопросы — только по недостающим фактам. Для дела, где не
    # описаны причина, состояние и комплект, — три вопроса; где не описан только
    # комплект, — один
    card = response.json
    assert (card["route"], card["state"]) == (CLARIFY, "AWAITING_MANAGER")
    assert card["analysis"]["missing_facts"] == expected
    assert [question["fact_key"] for question in card["analysis"]["questions"]] == expected

    # После решения менеджера клиент получает ровно эти вопросы — и никаких других
    decided = client.post(
        f"/api/cases/{case_id}/decision", headers=manager, json={"route": CLARIFY}
    )
    assert decided.status_code == 200, decided.text
    outgoing = client.get(f"/api/cases/{case_id}", headers=customer).json["messages"][-1]
    assert outgoing["kind"] == "outgoing"
    for question in card["analysis"]["questions"]:
        assert question["question"] in outgoing["body"]
    assert outgoing["body"].count("?") == len(expected)


def repeat_key(answer: dict) -> None:
    """Второй вопрос дублирует первый по ключу — об item_condition не спрошено."""
    answer["questions"][1] = {"fact_key": "reason", "question": "Какая причина обращения?"}


def drop_question(answer: dict) -> None:
    """Вопроса об item_condition нет."""
    answer["questions"].pop()


def foreign_key(answer: dict) -> None:
    """Ключ вопроса не входит в обязательный набор категории."""
    answer["questions"][0]["fact_key"] = "colour"


@pytest.mark.parametrize(
    "edit",
    [repeat_key, drop_question, foreign_key],
    ids=["repeated-key", "missing-question", "unknown-key"],
)
def test_t8_questions_match_missing_facts_one_to_one(
    client: Client, database, fake_model, manager, answers, edit
) -> None:
    """Вопросы не по недостающим фактам — повтор по ключу, пропуск, чужой ключ —
    отклоняются; после трёх таких ответов дело уходит менеджеру."""
    fake_model.replies = [answers.text(SPARSE_CASE_ID, CLARIFY, missing=PARTIAL, edit=edit)]

    response = start(client, SPARSE_CASE_ID, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 3, edit.__name__
    first = first_attempt(database, SPARSE_CASE_ID)
    assert first["outcome"] == "rejected", edit.__name__
    rejected_with = [
        item
        for item in first["violations"]
        if item["check"] == "G4" and item["field"] == "questions"
    ]
    assert rejected_with, (edit.__name__, first["violations"])
    # В базу не попало ни вопросов, ни черновиков
    assert response.json["route"] == "MANUAL_REVIEW"
    assert database.rows("SELECT * FROM drafts") == []
    assert database.rows("SELECT * FROM facts") == []
