"""T19 — три отклонения подряд: дело уходит менеджеру со служебной заметкой
(plan.md 7, agent-spec.md 6.6).

Ложная модель трижды возвращает ответ с нарушениями — цитата не из письма. Сервер
каждый раз возвращает ей перечень нарушений, а после третьей попытки передаёт дело
менеджеру: MANUAL_REVIEW, server_override, MODEL_OUTPUT_REJECTED. Ни клиентского
черновика, ни разрешения не появляется — заготовленного текста на подстановку нет.
"""

import json
from pathlib import Path

from werkzeug.test import Client

from app import prompts

APPROVE, MANUAL = "RECOMMEND_APPROVE", "MANUAL_REVIEW"
CASE_ID = "RC-6001"
NOTE_SQL = (
    "SELECT author, visible_to, subject, body FROM messages"
    " WHERE case_id = ? AND kind = 'manager_note'"
)


def journal(app) -> list[dict]:
    lines = (Path(app.config["AUDIT_LOG"])).read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines]


def test_t19_three_rejections_in_a_row_hand_the_case_to_the_manager(
    client: Client, app, database, fake_model, manager, customer, answers
) -> None:
    invented = answers.text(
        CASE_ID, APPROVE, changes={"facts.0.evidence": "цитата, которой нет в письме"}
    )
    fake_model.replies = [invented]

    response = client.post(f"/api/cases/{CASE_ID}/analyze", headers=manager)

    assert response.status_code == 200, response.text
    # Три вызова; второй и третий несут прежний ответ и перечень нарушений
    assert len(fake_model.requests) == 3
    for index in (1, 2):
        request = fake_model.requests[index]
        roles = [message["role"] for message in request]
        assert roles == ["system", "user"] + ["assistant", "user"] * index
        assert request[-2]["content"] == invented
        feedback = request[-1]["content"]
        assert "G3" in feedback and "facts[0].evidence" in feedback, feedback
        assert request[0] == fake_model.requests[0][0] and request[1] == fake_model.requests[0][1]
    assert fake_model.requests[0][0] == {"role": "system", "content": prompts.SYSTEM_PROMPT}

    case = database.one(
        "SELECT state, route, route_source, override_reason FROM cases WHERE case_id = ?",
        (CASE_ID,),
    )
    assert tuple(case) == ("MANUAL_REVIEW", MANUAL, "server_override", "MODEL_OUTPUT_REJECTED")
    runs = [
        tuple(row)
        for row in database.rows(
            "SELECT attempt, outcome, final_route FROM agent_runs WHERE case_id = ? ORDER BY id",
            (CASE_ID,),
        )
    ]
    # Итог определяет последняя попытка: final_route заполнен только у неё
    assert runs == [(1, "rejected", None), (2, "rejected", None), (3, "rejected", MANUAL)]

    # Ничего не подставляется: ни черновиков, ни фактов, ни разрешения
    assert database.rows("SELECT * FROM drafts") == []
    assert database.rows("SELECT * FROM facts") == []
    assert database.rows("SELECT * FROM return_authorizations") == []
    # Менеджеру — служебная заметка: что предлагала модель и что не прошло
    note = database.one(NOTE_SQL, (CASE_ID,))
    assert (note["author"], note["visible_to"]) == ("service", "manager")
    assert note["subject"] == "Служебная заметка сервера"
    assert "MODEL_OUTPUT_REJECTED" in note["body"] and "G3" in note["body"]
    assert APPROVE in note["body"]  # что предложила модель
    assert "клиентский текст не создавался" in note["body"].lower()
    # Клиент по-прежнему видит только своё письмо
    visible = client.get(f"/api/cases/{CASE_ID}", headers=customer).json["messages"]
    assert [message["kind"] for message in visible] == ["letter"]
    # Карточка менеджера: маршрут переопределён, ответ модели отклонён
    card = response.json
    assert card["route"] == MANUAL and card["override_reason"] == "MODEL_OUTPUT_REJECTED"
    assert (card["analysis"]["outcome"], card["analysis"]["attempts"]) == ("rejected", 3)
    assert card["analysis"]["model_route"] == APPROVE
    assert card["drafts"] == [] and card["facts"] == []
    # Журнал: три вызова модели и итог анализа
    events = [record["event"] for record in journal(app)]
    assert events.count("model_call") == 3 and events[-2:] == ["model_call", "analyze_finished"]
