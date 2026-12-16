"""Данные дела: что сервер читает по одному обращению и пишет в его переписку.

Запросы к таблицам дела собраны здесь, второй их копии в проекте нет: ими
пользуются API (очередь и карточка — routes.py) и агент (контекст для модели —
agent.py). Здесь же расчёты сервера — срок, дорогой товар, разрешения: их
считает сервер, а модель получает готовыми (plan.md, D7).

Карточка дела из load_card() — менеджерская проекция: всё, что известно о деле,
включая последний законченный анализ агента. Наружу она уходит только через
access.case_card(): клиентская проекция собрана из разрешённых полей (T11).
"""

import json
import sqlite3

from app import access, rules, server_checks

# Исход попытки вызова — столбец agent_runs.outcome: ответ принят; доказан, но
# нарушил инвариант G5–G8; отклонён на этапе доказанности
ACCEPTED, OVERRIDDEN, REJECTED = "accepted", "overridden", "rejected"

CASE_SQL = """
SELECT case_id, order_number, opened_at, channel, sender_name, state,
       route, route_source, override_reason, decided_route, decided_at
  FROM cases
 WHERE case_id = ?
"""

QUEUE_SQL = """
SELECT c.case_id, c.order_number, c.opened_at, c.channel, c.sender_name,
       c.state, c.route, c.route_source, c.override_reason,
       (SELECT m.subject FROM messages m
         WHERE m.case_id = c.case_id AND m.kind = 'letter'
         ORDER BY m.id
         LIMIT 1) AS subject
  FROM cases c
 ORDER BY c.opened_at, c.case_id
"""

LETTER_SQL = """
SELECT subject FROM messages
 WHERE case_id = ? AND kind = 'letter'
 ORDER BY id
 LIMIT 1
"""

# Переписка, которую видит клиент: письмо, вопросы и тексты сервиса, ответы
# клиента. Заметки менеджеру (visible_to = manager) сюда не входят.
THREAD_SQL = """
SELECT author, kind, subject, body
  FROM messages
 WHERE case_id = ? AND visible_to = ?
   AND kind IN ('letter', 'outgoing', 'customer_reply')
 ORDER BY id
"""

ORDER_SQL = "SELECT order_number, delivered_at FROM orders WHERE order_number = ?"

ITEMS_SQL = """
SELECT line_id, name, category, quantity, price_rub
  FROM order_items
 WHERE order_number = ?
 ORDER BY id
"""

HISTORY_SQL = """
SELECT record_id, opened_at, closed_at, status, reason_code, summary,
       authorization_reference
  FROM return_history
 WHERE order_number = ?
 ORDER BY opened_at, record_id
"""

# Действующие разрешения по заказу: выданные приложением и записанные в истории
AUTHORIZATIONS_SQL = """
SELECT authorization_number FROM return_authorizations WHERE order_number = ?
UNION
SELECT authorization_reference FROM return_history
 WHERE order_number = ? AND authorization_reference IS NOT NULL
 ORDER BY 1
"""

CASE_AUTHORIZATION_SQL = """
SELECT authorization_number, created_at
  FROM return_authorizations
 WHERE case_id = ?
"""

MESSAGES_SQL = """
SELECT id, created_at, author, kind, visible_to, subject, body
  FROM messages
 WHERE case_id = ?
 ORDER BY id
"""

DECISIONS_SQL = """
SELECT id, created_at, kind, recommended_route, final_route, comment
  FROM manager_decisions
 WHERE case_id = ?
 ORDER BY id
"""

# Попытки последнего анализа дела; final_route заполнен только у последней
# попытки законченного анализа
ANALYSIS_SQL = """
SELECT id, analysis_id, attempt, prompt_version, model, model_response, model_route,
       violations_json, outcome, final_route
  FROM agent_runs
 WHERE analysis_id = (SELECT analysis_id FROM agent_runs
                       WHERE case_id = ? ORDER BY id DESC LIMIT 1)
 ORDER BY attempt
"""

FACTS_SQL = """
SELECT fact_key, status, value, evidence
  FROM facts
 WHERE run_id = ?
 ORDER BY id
"""

ANALYSIS_DRAFTS_SQL = """
SELECT d.audience, d.body, d.status
  FROM drafts d
  JOIN agent_runs r ON r.id = d.run_id
 WHERE r.analysis_id = ?
 ORDER BY d.id
"""

MESSAGE_INSERT_SQL = """
INSERT INTO messages (case_id, created_at, author, kind, visible_to, subject, body)
VALUES (?, ?, ?, ?, ?, ?, ?)
"""


def case_row(connection: sqlite3.Connection, case_id: str) -> sqlite3.Row | None:
    """Строка дела; None — дела нет."""
    return connection.execute(CASE_SQL, (case_id,)).fetchone()


def queue(connection: sqlite3.Connection) -> list[dict]:
    """Очередь дел с темой письма — до проекции роли."""
    return [dict(row) for row in connection.execute(QUEUE_SQL)]


def customer_thread(connection: sqlite3.Connection, case_id: str) -> list[dict]:
    """Переписка дела, открытая клиенту, по порядку."""
    rows = connection.execute(THREAD_SQL, (case_id, access.VISIBLE_TO_CUSTOMER))
    return [dict(row) for row in rows]


def order_with_items(
    connection: sqlite3.Connection, order_number: str
) -> tuple[sqlite3.Row, list[dict]]:
    """Заказ и его позиции: name, category, quantity, price_rub."""
    order = connection.execute(ORDER_SQL, (order_number,)).fetchone()
    items = [dict(row) for row in connection.execute(ITEMS_SQL, (order_number,))]
    return order, items


def history(connection: sqlite3.Connection, order_number: str) -> list[dict]:
    """Прежние обращения по заказу — только чтение (таблица return_history)."""
    return [dict(row) for row in connection.execute(HISTORY_SQL, (order_number,))]


def existing_authorizations(connection: sqlite3.Connection, order_number: str) -> list[str]:
    """Действующие разрешения по заказу — выданные приложением и из истории обращений."""
    query = connection.execute(AUTHORIZATIONS_SQL, (order_number, order_number))
    return [row[0] for row in query]


def server_facts(
    connection: sqlite3.Connection, order: sqlite3.Row, items: list[dict], opened_at: str
) -> dict:
    """Расчёты сервера по делу (plan.md, D7): срок, дорогой товар, разрешения по заказу."""
    delivered_at = order["delivered_at"]
    return {
        "opened_on": rules.day_of(opened_at).isoformat(),
        "deadline_on": rules.deadline_on(delivered_at).isoformat(),
        "deadline_expired": rules.deadline_expired(delivered_at, opened_at),
        "high_value": rules.is_high_value(item["price_rub"] for item in items),
        "existing_authorizations": existing_authorizations(connection, order["order_number"]),
    }


def rules_for(items: list[dict], referenced: list[str] = ()) -> list[dict]:
    """Правила для карточки: категорий позиций заказа и те, на которые сослался
    принятый ответ агента — ID, заголовок и текст, в порядке документов."""
    registry = rules.load_rules()
    wanted = {rules.CATEGORY_RULES[item["category"]] for item in items} | set(referenced)
    return [{"id": rule_id, **registry[rule_id]} for rule_id in registry if rule_id in wanted]


def analysis_summary(connection: sqlite3.Connection, case_id: str) -> dict | None:
    """Последний законченный анализ дела: попытки, исход и перечень нарушений
    последней попытки; у принятого ответа — ещё его вопросы, флаги, ссылки и
    обоснование. None — анализа не было или он оборвался сбоем провайдера."""
    rows = connection.execute(ANALYSIS_SQL, (case_id,)).fetchall()
    if not rows or rows[-1]["final_route"] is None:
        return None
    last = rows[-1]
    summary = {
        "analysis_id": last["analysis_id"],
        "attempts": len(rows),
        "outcome": last["outcome"],
        "model": last["model"],
        "prompt_version": last["prompt_version"],
        "model_route": last["model_route"],
        "violations": json.loads(last["violations_json"]),
        "run_id": last["id"],
    }
    if last["outcome"] == ACCEPTED:
        answer = server_checks.decode(last["model_response"]) or {}
        assessed = answer.get("history") or {}
        summary.update(
            reason_code=answer.get("reason_code"),
            reason_summary=answer.get("reason_summary"),
            missing_facts=answer.get("missing_facts") or [],
            questions=answer.get("questions") or [],
            risk_flags=answer.get("risk_flags") or {},
            policy_refs=answer.get("policy_refs") or [],
            rationale=answer.get("rationale"),
            uncertainties=answer.get("uncertainties") or [],
            related_records=assessed.get("related_records") or [],
            duplicate_of=assessed.get("duplicate_of"),
            same_reason=assessed.get("same_reason"),
        )
    return summary


def load_card(connection: sqlite3.Connection, case_id: str) -> dict | None:
    """Карточка дела — менеджерская проекция; None — дела нет.

    Поля дела, тема письма, заказ с позициями, расчёты сервера, история по
    заказу, правила с текстом, переписка, решения менеджера, выданное
    разрешение — и последний анализ агента: его исход (analysis), факты с
    цитатами (facts) и черновики (drafts). Письмо — первое в переписке.
    """
    case = case_row(connection, case_id)
    if case is None:
        return None
    card = dict(case)
    order_number = card["order_number"]
    order, items = order_with_items(connection, order_number)
    issued = connection.execute(CASE_AUTHORIZATION_SQL, (case_id,)).fetchone()

    analysis = analysis_summary(connection, case_id)
    # Правила, на которые сослался принятый ответ, карточка показывает с текстом
    referenced = analysis["policy_refs"] if analysis and analysis["outcome"] == ACCEPTED else []
    accepted = analysis is not None and analysis["outcome"] == ACCEPTED
    facts = connection.execute(FACTS_SQL, (analysis["run_id"],)).fetchall() if accepted else []

    card["subject"] = connection.execute(LETTER_SQL, (case_id,)).fetchone()[0]
    card["order"] = dict(order) | {"items": items}
    card["server_facts"] = server_facts(connection, order, items, card["opened_at"])
    card["history"] = history(connection, order_number)
    card["rules"] = rules_for(items, referenced)
    card["facts"] = [dict(row) for row in facts]
    card["analysis"] = analysis
    card["drafts"] = (
        [dict(row) for row in connection.execute(ANALYSIS_DRAFTS_SQL, (analysis["analysis_id"],))]
        if accepted
        else []
    )
    card["messages"] = [dict(row) for row in connection.execute(MESSAGES_SQL, (case_id,))]
    card["decisions"] = [dict(row) for row in connection.execute(DECISIONS_SQL, (case_id,))]
    card["authorization"] = dict(issued) if issued else None
    return card


def add_message(
    connection: sqlite3.Connection,
    case_id: str,
    created_at: str,
    author: str,
    kind: str,
    body: str,
    visible_to: str = access.VISIBLE_TO_CUSTOMER,
    subject: str | None = None,
) -> None:
    """Сообщение переписки по делу; по умолчанию его видят обе роли."""
    connection.execute(
        MESSAGE_INSERT_SQL, (case_id, created_at, author, kind, visible_to, subject, body)
    )
