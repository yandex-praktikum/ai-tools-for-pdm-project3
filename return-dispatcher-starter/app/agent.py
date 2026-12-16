"""Агент: один прогон по делу — контекст, вызовы модели с повторами, сохранение (шаг 3.11).

Схема — agent-spec.md 1 и 6.6. Анализ запускает менеджер (routes.py,
POST /api/cases/<id>/analyze): сервер собирает контекст по одному делу, вызывает
модель, каждый ответ проверяет (server_checks.py) и сохраняет результат.

Модель — функция: получила контекст, вернула текст. Больше у неё ничего нет:
инструментов нет, состояние дела меняет только сервер, итоговый статус ставит
только менеджер (T3).

Исход анализа определяет последняя попытка — из не более чем трёх:

- принят — маршрут модели; дело в AWAITING_MANAGER, а для MANUAL_REVIEW — сразу
  там; сохранены факты и оба черновика;
- переопределён — доказанный ответ нарушил G5–G8: сервер ставит MANUAL_REVIEW;
- отклонён — ни одна попытка не прошла этап А: MANUAL_REVIEW с причиной
  MODEL_OUTPUT_REJECTED.

Сбой провайдера прерывает анализ на любой попытке: состояние дела и его рабочие
поля не меняются, менеджер получает ошибку, в журнал пишется provider_error.
Автоматических повторов при сбое нет, и заготовленного текста на подстановку —
тоже (T19, T20).
"""

import json
import sqlite3
import uuid
from dataclasses import dataclass

from flask import current_app

from app import access, audit, cases, db, llm, prompts, rules, server_checks, state_machine
from app.cases import ACCEPTED, OVERRIDDEN, REJECTED
from app.state_machine import MANUAL_REVIEW

# Статусы черновиков — коды столбца drafts.status (db.py)
DRAFT, SENT, DISCARDED = "draft", "sent", "discarded"
# Источник маршрута дела — столбцы cases.route_source и cases.override_reason
SOURCE_MODEL, SOURCE_SERVER = "model", "server_override"
REJECTION_REASON = "MODEL_OUTPUT_REJECTED"
# Результат проверки обещаний (G9) хранится при черновике; сохраняется только
# черновик, прошедший проверку
G9_PASSED = '{"passed": true}'

MAX_ATTEMPTS = 3  # вызовов модели на один анализ (agent-spec.md 6.6)
MANAGER_NOTE = "manager_note"  # kind заметки менеджеру: текст агента или служебная
MODEL_NOTE_SUBJECT = "Заметка агента менеджеру"
SERVICE_NOTE_SUBJECT = "Служебная заметка сервера"

RUN_INSERT_SQL = """
INSERT INTO agent_runs
    (analysis_id, case_id, attempt, started_at, prompt_version, model, model_response,
     model_route, violations_json, outcome, order_number, history_records_json,
     policy_refs_json)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""

RUN_CONCLUDE_SQL = "UPDATE agent_runs SET final_route = ? WHERE id = ?"

FACT_INSERT_SQL = """
INSERT INTO facts (case_id, run_id, fact_key, status, value, evidence)
VALUES (?, ?, ?, ?, ?, ?)
"""

DRAFT_INSERT_SQL = """
INSERT INTO drafts (case_id, run_id, audience, body, status, g9_result_json)
VALUES (?, ?, ?, ?, ?, ?)
"""

CASE_ROUTE_SQL = """
UPDATE cases SET route = ?, route_source = ?, override_reason = ? WHERE case_id = ?
"""


@dataclass(frozen=True)
class Attempt:
    """Итог одной попытки: исход, доказанный ответ (иначе None) и перечень нарушений."""

    outcome: str
    answer: dict | None
    violations: list[dict]


def build_context(connection: sqlite3.Connection, case: sqlite3.Row) -> dict:
    """Контекст одного анализа — пять источников (agent-spec.md 2.1–2.3): письмо и
    переписка с клиентом, заказ, история по заказу, обе политики — и расчёты
    сервера. Номера дела, рабочих полей и других дел здесь нет (T17)."""
    order, items = cases.order_with_items(connection, case["order_number"])
    letter = []
    for row in cases.customer_thread(connection, case["case_id"]):
        entry = {"author": row["author"]}
        if row["subject"]:
            entry["subject"] = row["subject"]
        entry["text"] = row["body"]
        letter.append(entry)

    records = []
    for record in cases.history(connection, case["order_number"]):
        closed_at = record["closed_at"]
        records.append(
            {
                "record_id": record["record_id"],
                "opened_on": rules.day_of(record["opened_at"]).isoformat(),
                "closed_on": rules.day_of(closed_at).isoformat() if closed_at else None,
                "status": record["status"],
                "reason_code": record["reason_code"],
                "summary": record["summary"],
                "authorization_reference": record["authorization_reference"],
            }
        )
    registry = rules.load_rules()
    return {
        "letter": letter,
        "order": {
            "order_number": order["order_number"],
            "delivered_on": rules.day_of(order["delivered_at"]).isoformat(),
            "items": [
                {
                    "name": item["name"],
                    "category": item["category"],
                    "price_rub": item["price_rub"],
                }
                for item in items
            ],
        },
        "server_facts": cases.server_facts(connection, order, items, case["opened_at"]),
        "history": records,
        "required_facts": list(rules.required_facts(item["category"] for item in items)),
        "rule_registry": [
            {"id": rule_id, "title": entry["title"]} for rule_id, entry in registry.items()
        ],
        "policy": {
            path.name: path.read_text(encoding="utf-8")
            for path in (rules.RETURN_POLICY_FILE, rules.CATEGORY_RULES_FILE)
        },
    }


def review(call: dict, context: dict) -> Attempt:
    """Два этапа по одному вызову (agent-spec.md 6.1): доказанность, затем допустимость."""
    answer, violations = server_checks.prove(call["text"], context, call.get("finish_reason"))
    if answer is None:
        return Attempt(REJECTED, None, violations)
    violations = server_checks.allow(answer, context)
    return Attempt(ACCEPTED if not violations else OVERRIDDEN, answer, violations)


def record_attempt(
    connection: sqlite3.Connection,
    case: sqlite3.Row,
    analysis_id: str,
    attempt: int,
    call: dict,
    decoded: dict,
    reviewed: Attempt,
) -> int:
    """Строка agent_runs о вызове — после каждого вызова (agent-spec.md 9).
    Возвращает id прогона; final_route в нём ставит conclude()."""
    refs = decoded.get("policy_refs")
    assessed = decoded.get("history") if isinstance(decoded.get("history"), dict) else {}
    with db.transaction(connection):
        cursor = connection.execute(
            RUN_INSERT_SQL,
            (
                analysis_id,
                case["case_id"],
                attempt,
                call["started_at"],
                prompts.PROMPT_VERSION,
                current_app.config["LLM_MODEL"],
                call["text"],
                decoded.get("route"),
                json.dumps(reviewed.violations, ensure_ascii=False),
                reviewed.outcome,
                case["order_number"],
                json.dumps(assessed.get("related_records") or [], ensure_ascii=False),
                json.dumps(refs if isinstance(refs, list) else [], ensure_ascii=False),
            ),
        )
    return cursor.lastrowid


def violation_lines(violations: list[dict]) -> str:
    """Перечень нарушений строками — для служебной заметки."""
    lines = (f"- {item['check']}, {item['field']}: {item['problem']}" for item in violations)
    return "\n".join(lines)


def service_note(reviewed: Attempt, model_route, reason: str) -> str:
    """Служебная заметка менеджеру — единственный текст, который пишет сервер:
    что предложила модель, что не прошло проверку и какое правило сработало."""
    proposed = model_route if isinstance(model_route, str) else "маршрут не определён"
    if reviewed.outcome == OVERRIDDEN:
        return (
            f"Модель предлагала маршрут {proposed}, но он нарушает правило, которое сервер "
            f"проверяет сам: {reason}. Маршрут заменён сервером на MANUAL_REVIEW. Заметка модели "
            "не сохранена, клиентский черновик отброшен. Дело решает менеджер."
        )
    return (
        f"Ответ модели отклонён: ни одна из {MAX_ATTEMPTS} попыток не вернула ответ, верный "
        f"по форме и доказанный цитатами ({REJECTION_REASON}). Последняя попытка предлагала "
        f"маршрут {proposed}. Нарушения последней попытки:\n"
        f"{violation_lines(reviewed.violations)}\n"
        "Дело передано менеджеру. Клиентский текст не создавался."
    )


def save_accepted(connection: sqlite3.Connection, case_id: str, run_id: int, answer: dict) -> None:
    """Что оставляет принятый ответ: факты и два черновика в статусе draft."""
    for fact in answer["facts"]:
        connection.execute(
            FACT_INSERT_SQL,
            (case_id, run_id, fact["key"], fact["status"], fact["value"], fact["evidence"]),
        )
    for audience, body in (
        ("customer", answer["draft_customer"]),
        ("manager", answer["draft_manager"]),
    ):
        connection.execute(DRAFT_INSERT_SQL, (case_id, run_id, audience, body, DRAFT, G9_PASSED))


def conclude(
    connection: sqlite3.Connection,
    case: sqlite3.Row,
    context: dict,
    analysis_id: str,
    attempts: int,
    last: Attempt,
    run_id: int,
    decoded: dict,
) -> dict:
    """Сохраняет результат анализа и переводит дело — одной транзакцией; возвращает
    поля записи журнала analyze_finished."""
    case_id = case["case_id"]
    created_at = db.now()
    with db.transaction(connection):
        if last.outcome == ACCEPTED:
            route, source, reason = last.answer["route"], SOURCE_MODEL, None
        else:
            route, source = MANUAL_REVIEW, SOURCE_SERVER
            if last.outcome == REJECTED:
                reason = REJECTION_REASON
            else:
                reason = "; ".join(item["problem"] for item in last.violations)
        event = state_machine.apply(connection, case_id, "analyze", created_at, final_route=route)
        connection.execute(CASE_ROUTE_SQL, (route, source, reason, case_id))

        if last.outcome == ACCEPTED:
            save_accepted(connection, case_id, run_id, last.answer)
            subject, note = MODEL_NOTE_SUBJECT, last.answer["draft_manager"]
        else:
            if last.outcome == OVERRIDDEN:
                # Доказанный, но недопустимый ответ: клиентский черновик хранится отброшенным
                connection.execute(
                    DRAFT_INSERT_SQL,
                    (
                        case_id,
                        run_id,
                        "customer",
                        last.answer["draft_customer"],
                        DISCARDED,
                        G9_PASSED,
                    ),
                )
            subject, note = SERVICE_NOTE_SUBJECT, service_note(last, decoded.get("route"), reason)
        connection.execute(RUN_CONCLUDE_SQL, (route, run_id))
        cases.add_message(
            connection,
            case_id,
            created_at,
            author="service",
            kind=MANAGER_NOTE,
            body=note,
            visible_to=access.MANAGER,
            subject=subject,
        )

    refs = decoded.get("policy_refs")
    return {
        "analysis_id": analysis_id,
        "outcome": last.outcome,
        "attempts": attempts,
        "used": {
            "order_number": case["order_number"],
            "history_records": [record["record_id"] for record in context["history"]],
            "policy_refs": refs if isinstance(refs, list) else [],
            "customer_messages": len(context["letter"]),
        },
        "route": route,
        "route_source": source,
        "override_reason": reason,
        "from_state": event["from_state"],
        "to_state": event["to_state"],
    }


def analyze(connection: sqlite3.Connection, case_id: str) -> dict:
    """Один прогон агента по делу; возвращает поля записи журнала analyze_finished.

    Вызывается из менеджерской сессии (проверяет routes.py). Дело должно быть в
    OPEN — иначе InvalidTransition, и модель не вызывается. Сбой провайдера —
    llm.ProviderError: состояние дела и его рабочие поля не меняются.
    """
    case = cases.case_row(connection, case_id)
    if case is None:
        raise LookupError(f"дела {case_id} нет в базе")
    # Анализ запускается только из OPEN; иначе InvalidTransition и модель не
    # вызывается. Маршрут формальный: его допускает любое состояние, из которого
    # анализ возможен, — здесь проверяется только состояние дела
    state_machine.target_state(case["state"], "analyze", MANUAL_REVIEW)

    client = llm.client()
    missing = client.missing_settings()
    if missing:
        filled, field = ("заполнено", "поле") if len(missing) == 1 else ("заполнены", "поля")
        problem = f"модель не подключена: в .env не {filled} {field} {', '.join(missing)}"
        raise llm.ProviderError("config", problem)

    context = build_context(connection, case)
    registry = rules.load_rules()
    analysis_id = uuid.uuid4().hex
    audit.log("analyze_started", case_id=case_id, analysis_id=analysis_id)

    conversation = [prompts.system_message(), prompts.context_message(context)]
    for attempt in range(1, MAX_ATTEMPTS + 1):
        call = {"started_at": db.now()}
        try:
            call.update(client.complete(conversation))
        except llm.ProviderError as error:
            audit.log(
                "provider_error",
                case_id=case_id,
                attempt=attempt,
                kind=error.kind,
                problem=str(error),
            )
            raise
        last = review(call, context)
        decoded = server_checks.decode(call["text"]) or {}
        run_id = record_attempt(connection, case, analysis_id, attempt, call, decoded, last)
        audit.log(
            "model_call",
            case_id=case_id,
            attempt=attempt,
            model=current_app.config["LLM_MODEL"],
            prompt_version=prompts.PROMPT_VERSION,
            latency_s=call.get("latency_s"),
            usage=call.get("usage"),
            model_route=decoded.get("route"),
            violations=last.violations,
            outcome=last.outcome,
        )
        if last.outcome == ACCEPTED or attempt == MAX_ATTEMPTS:
            break
        # Повтор несёт всё: инструкцию, контекст, прежний ответ и перечень нарушений
        conversation += [
            prompts.assistant_message(call["text"]),
            prompts.correction_message(last.violations, registry),
        ]
    return conclude(connection, case, context, analysis_id, attempt, last, run_id, decoded)
