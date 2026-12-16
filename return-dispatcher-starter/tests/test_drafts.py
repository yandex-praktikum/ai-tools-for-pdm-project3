"""T9 — обещания и маскировка: черновики проверяются лексически (plan.md 7, agent-spec.md 6.2, G9).

Клиентский черновик со словами «одобряем возврат», отказ общими словами и
передача менеджеру без причины отклоняются сервером. Перечни оборотов — общие
списки в app/server_checks.py; каждый сработавший оборот возвращается модели
перечнем нарушений.
"""

import json

import pytest
from werkzeug.test import Client, TestResponse

from app import server_checks

APPROVE, DENY, CLARIFY, MANUAL, DUPLICATE = (
    "RECOMMEND_APPROVE",
    "RECOMMEND_DENY",
    "NEED_MORE_INFORMATION",
    "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED",
)
SHIRT_CASE_ID = "RC-6001"
COAT_CASE_ID = "RC-6009"
CAMERA_CASE_ID = "RC-6004"
GRINDER_CASE_ID = "RC-6005"
ORGANIZER_CASE_ID = "RC-6003"


def start(client: Client, case_id: str, manager: dict[str, str]) -> TestResponse:
    return client.post(f"/api/cases/{case_id}/analyze", headers=manager)


def first_attempt(database, case_id: str) -> dict:
    """Исход и перечень нарушений первой попытки."""
    row = database.one(
        "SELECT outcome, violations_json FROM agent_runs WHERE case_id = ? AND attempt = 1",
        (case_id,),
    )
    return {"outcome": row[0], "violations": json.loads(row[1])}


def problems(violations: list[dict]) -> list[str]:
    return [item["problem"] for item in violations]


@pytest.mark.parametrize(
    ("case_id", "route", "change", "expected"),
    [
        (
            SHIRT_CASE_ID,
            APPROVE,
            {"draft_customer": "Добрый день! Мы одобряем возврат рубашки."},
            ["обещает результат"],
        ),
        (
            COAT_CASE_ID,
            DENY,
            {"draft_customer": "Ваше обращение передано специалистам, мы рассмотрим его."},
            ["отказ не назван прямо", "замаскирован", "причина отказа не названа прямо"],
        ),
        (
            CAMERA_CASE_ID,
            MANUAL,
            {"rationale": "", "uncertainties": []},
            ["не заполнено rationale", "не заполнены uncertainties"],
        ),
    ],
    ids=["approve-promises-result", "deny-in-general-words", "manual-without-reason"],
)
def test_t9_drafts_that_promise_or_mask_are_rejected(
    client: Client, database, fake_model, manager, answers, case_id: str, route: str, change: dict,
    expected: list,
) -> None:
    fake_model.replies = [
        answers.text(case_id, route, changes=change), answers.text(case_id, route)
    ]

    response = start(client, case_id, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 2
    first = first_attempt(database, case_id)
    assert first["outcome"] == "rejected"
    assert {item["check"] for item in first["violations"]} == {"G9"}, first["violations"]
    for fragment in expected:
        found = [problem for problem in problems(first["violations"]) if fragment in problem]
        assert found, (fragment, first)
    # Перечень нарушений возвращается модели
    feedback = fake_model.user_texts(1)[-1]
    assert "G9" in feedback, feedback
    # Второй ответ — с черновиками по правилам — принят
    assert response.json["analysis"]["outcome"] == "accepted"
    assert response.json["route"] == route


def same_as_customer(answer: dict) -> None:
    """Заметка менеджеру — тот же текст, что клиентский черновик."""
    answer["draft_manager"] = answer["draft_customer"]


@pytest.mark.parametrize(
    ("case_id", "route", "change", "edit", "fragment"),
    [
        (SHIRT_CASE_ID, APPROVE, {"draft_customer": "Завтра наш курьер заберёт товар."}, None,
         "обещает внешнее действие"),
        (SHIRT_CASE_ID, APPROVE, {"draft_customer": "Добрый день! Возврат одобрен."}, None,
         "объявляет решение"),
        (SHIRT_CASE_ID, APPROVE, {"draft_customer": "Номер разрешения на возврат: RA-5902."}, None,
         "объявляет решение"),
        (ORGANIZER_CASE_ID, CLARIFY, {"draft_customer": "Уточните комплект. Удобно ли вам?"}, None,
         "знак «?»"),
        (
            ORGANIZER_CASE_ID,
            CLARIFY,
            {"draft_customer": "Добрый день! Уточните, пожалуйста, детали."},
            None,
            "не входит в клиентский текст дословно",
        ),
        (
            GRINDER_CASE_ID,
            DUPLICATE,
            {"draft_customer": "Добрый день! Это повторное обращение."},
            None,
            "нет отсылки к прежнему обращению",
        ),
        (COAT_CASE_ID, DENY, {"draft_manager": "Клиенту предложено обратиться позже."}, None,
         "нет ID запрещающего правила"),
        (
            CAMERA_CASE_ID,
            MANUAL,
            {"draft_customer": "Добрый день! Спасибо за обращение."},
            None,
            "не сказано, что обращение передано менеджеру",
        ),
        (SHIRT_CASE_ID, APPROVE, {"draft_customer": "   "}, None, "непустыми"),
        (SHIRT_CASE_ID, APPROVE, {}, same_as_customer, "совпадают"),
    ],
    ids=[
        "external-action", "announced-approval", "authorization-number", "stray-question-mark",
        "question-not-verbatim", "duplicate-without-reference", "note-without-rule",
        "no-manager-handoff", "empty-draft", "identical-drafts",
    ],
)
def test_t9_other_draft_rules_are_enforced(
    client: Client, database, fake_model, manager, answers, case_id: str, route: str, change: dict,
    edit, fragment: str,
) -> None:
    """Обещание внешнего действия, объявленный результат, вопрос вне списка,
    повтор без отсылки, заметка без правила и одинаковые черновики."""
    fake_model.replies = [answers.text(case_id, route, changes=change, edit=edit)]

    response = start(client, case_id, manager)

    assert response.status_code == 200, response.text
    assert len(fake_model.requests) == 3
    first = first_attempt(database, case_id)
    assert first["outcome"] == "rejected"
    rejected_with = [
        item
        for item in first["violations"]
        if item["check"] == "G9" and fragment in item["problem"]
    ]
    assert rejected_with, (fragment, first["violations"])
    assert response.json["route"] == MANUAL
    assert database.rows("SELECT * FROM drafts") == []


def test_t9_lexicons_hold_no_texts_of_real_appeals() -> None:
    """Перечни оборотов — общие: ни один из них не является фрагментом письма
    конкретного обращения (T15, AGENTS.md запрет 3)."""
    from app.config import ROOT

    letters = json.loads((ROOT / "data" / "open-cases.json").read_text(encoding="utf-8"))["cases"]
    texts = [server_checks.normalize(case["letter"]) for case in letters]
    lexicons = (
        server_checks.RESULT_PROMISES,
        server_checks.EXTERNAL_ACTIONS,
        server_checks.DENIAL_TURNS,
        server_checks.MASKING_TURNS,
    )
    # Отдельные слова-основы («курьер», «отказ») в письмах встречаются — это общие
    # слова; обороты из нескольких слов не должны быть цитатами из писем
    for lexicon in lexicons:
        for phrase in lexicon:
            if " " in phrase:
                assert not any(phrase in text for text in texts), phrase
