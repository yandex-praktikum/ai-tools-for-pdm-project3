"""API приложения: семь эндпоинтов plan.md 5.8 (шаги 3.5 и 3.11).

Роль сеанса сервер проверяет в каждом эндпоинте по заголовку X-Session-Id
(access.py, G10). Очередь и карточка уходят наружу только через проекции
access.py: клиентская собрана из разрешённых полей, менеджерские поля в неё
не попадают. Данные дела читает и собирает cases.py, анализ проводит agent.py.

    POST /api/session, любая роль                 {"role": "customer" | "manager"}
    GET  /api/queue, обе роли                     очередь дел в проекции роли
    GET  /api/cases/<id>, обе роли                карточка дела в проекции роли
    POST /api/cases/<id>/analyze, manager         запуск агента по делу
    POST /api/cases/<id>/decision, manager        {"route", "comment", "customer_text"}
    POST /api/cases/<id>/customer-reply, customer {"text"}
    POST /api/admin/reset, manager                сброс базы к стартовым данным

Ошибка — JSON {"error": "текст"}: 400 — неверный запрос, 403 — не та роль,
404 — дела нет, 409 — нет перехода в таблице состояний либо нарушен P-4,
503 — модель не подключена (не заполнен .env), 502 и 504 — сбой провайдера.

Состояние меняет только state_machine.apply() и только внутри db.transaction()
вместе с остальными записями действия: сбой посередине оставляет дело как было.
"""

import re
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager

from flask import Blueprint, Flask, Response, abort, current_app, jsonify, request

from app import access, agent, audit, cases, db, llm, state_machine
from app.agent import DISCARDED, DRAFT, SENT

api = Blueprint("api", __name__, url_prefix="/api")

# Учебные номера разрешений: RA-5887 в стартовых данных, дальше — выданные приложением
AUTHORIZATION_NUMBER = re.compile(r"RA-(\d+)")

# Класс сбоя провайдера → ответ менеджеру; остальные классы — 502
PROVIDER_STATUS = {"config": 503, "timeout": 504}

AUTHORIZATION_NUMBERS_SQL = """
SELECT authorization_number FROM return_authorizations
UNION
SELECT authorization_reference FROM return_history
 WHERE authorization_reference IS NOT NULL
"""

CUSTOMER_DRAFT_SQL = """
SELECT id, body
  FROM drafts
 WHERE case_id = ? AND audience = 'customer' AND status = ?
 ORDER BY id DESC
 LIMIT 1
"""

ANALYSIS_SQL = """
SELECT analysis_id
  FROM agent_runs
 WHERE case_id = ?
 ORDER BY id DESC
 LIMIT 1
"""

DECISION_INSERT_SQL = """
INSERT INTO manager_decisions
    (case_id, analysis_id, created_at, kind, recommended_route, final_route, comment)
VALUES (?, ?, ?, ?, ?, ?, ?)
"""

AUTHORIZATION_INSERT_SQL = """
INSERT INTO return_authorizations
    (authorization_number, order_number, case_id, decision_id, created_at)
VALUES (?, ?, ?, ?, ?)
"""


@contextmanager
def open_connection() -> Iterator[sqlite3.Connection]:
    """Соединение с базой приложения на время запроса; закрывается и при сбое в блоке."""
    with closing(db.connect(current_app.config["DB_PATH"])) as connection:
        yield connection


def json_body() -> dict:
    """Тело запроса — JSON-объект; иначе 400."""
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        abort(400, description="тело запроса должно быть JSON-объектом")
    return body


def text_field(body: dict, name: str) -> str:
    """Строковое поле тела запроса без пробелов по краям; нет поля — пустая строка."""
    value = body.get(name)
    if value is None:
        return ""
    if not isinstance(value, str):
        abort(400, description=f"поле {name} должно быть строкой")
    return value.strip()


def required_text(body: dict, name: str, problem: str) -> str:
    """Обязательное строковое поле; пустое — 400 с текстом problem."""
    value = text_field(body, name)
    if not value:
        abort(400, description=problem)
    return value


def require_case(connection: sqlite3.Connection, case_id: str) -> sqlite3.Row:
    """Строка дела; дела нет — 404."""
    case = cases.case_row(connection, case_id)
    if case is None:
        abort(404, description=f"дела {case_id} нет")
    return case


def next_authorization_number(connection: sqlite3.Connection) -> str:
    """Очередной учебный номер RA-NNNN: больше любого выданного — в истории и в приложении."""
    issued = [row[0] for row in connection.execute(AUTHORIZATION_NUMBERS_SQL)]
    matches = map(AUTHORIZATION_NUMBER.fullmatch, issued)
    numbers = [int(match.group(1)) for match in matches if match]
    return f"RA-{max(numbers, default=0) + 1:04d}"


def case_response(case_id: str, role: str) -> Response:
    """Карточка дела в проекции роли; дела нет — 404."""
    with open_connection() as connection:
        card = cases.load_card(connection, case_id)
    if card is None:
        abort(404, description=f"дела {case_id} нет")
    return jsonify(access.case_card(card, role))


@api.post("/session")
def create_session() -> Response:
    """Учебная сессия: идентификатор и роль customer или manager."""
    role = required_text(json_body(), "role", "не заполнено поле role")
    try:
        session_id = access.create_session(role)
    except ValueError as error:
        abort(400, description=str(error))
    audit.log("session_created", role=role)
    return jsonify({"session_id": session_id, "role": role})


@api.get("/queue")
def queue() -> Response:
    """Очередь дел; состав полей зависит от роли."""
    role = access.require(*access.ROLES)
    with open_connection() as connection:
        items = cases.queue(connection)
    return jsonify([access.queue_item(item, role) for item in items])


@api.get("/cases/<case_id>")
def get_case(case_id: str) -> Response:
    """Карточка дела: менеджеру — целиком, клиенту — клиентская проекция."""
    role = access.require(*access.ROLES)
    return case_response(case_id, role)


@api.post("/cases/<case_id>/analyze")
def analyze(case_id: str) -> Response:
    """Запуск агента по делу (agent-spec.md 1); ответ — карточка дела после анализа.

    Модель не ответила — 502 (таймаут — 504), не заполнен .env — 503: состояние
    дела не меняется, менеджер может запустить анализ снова.
    """
    access.require(access.MANAGER)
    with open_connection() as connection:
        require_case(connection, case_id)
        try:
            result = agent.analyze(connection, case_id)
        except llm.ProviderError as error:
            abort(PROVIDER_STATUS.get(error.kind, 502), description=str(error))
        card = cases.load_card(connection, case_id)
    audit.log("analyze_finished", case_id=case_id, **result)
    return jsonify(access.case_card(card, access.MANAGER))


@api.post("/cases/<case_id>/decision")
def decide(case_id: str) -> Response:
    """Решение менеджера (agent-spec.md 8.2–8.3); ответ — карточка дела после решения.

    route — итоговый маршрут. Совпал с рекомендацией дела — подтверждение;
    любой другой итог — изменение, ему нужен комментарий. Текст клиенту: при
    подтверждении — черновик модели, иначе — поле customer_text; для передачи
    менеджеру текст не нужен, клиент видит только статус.
    """
    access.require(access.MANAGER)
    body = json_body()
    final_route = required_text(body, "route", "не заполнено поле route")
    if final_route not in state_machine.ROUTES:
        listed = ", ".join(state_machine.ROUTES)
        abort(400, description=f"маршрут {final_route} неизвестен: допустимы {listed}")
    comment = text_field(body, "comment")
    customer_text = text_field(body, "customer_text")

    with open_connection() as connection:
        created_at = db.now()
        with db.transaction(connection):
            decision = record_decision(
                connection, case_id, final_route, comment, customer_text, created_at
            )
        card = cases.load_card(connection, case_id)
    audit.log("decision", case_id=case_id, **decision)
    return jsonify(access.case_card(card, access.MANAGER))


def record_decision(
    connection: sqlite3.Connection,
    case_id: str,
    final_route: str,
    comment: str,
    customer_text: str,
    created_at: str,
) -> dict:
    """Записывает решение и всё, что оно влечёт; только внутри db.transaction().

    Решение, разрешение, сообщение клиенту, статусы черновиков и событие
    состояния подтверждаются или откатываются вместе. Возвращает поля записи
    журнала.
    """
    case = require_case(connection, case_id)
    to_state = state_machine.target_state(case["state"], "decision", final_route)

    # Подтверждение — итог совпадает с рекомендацией дела; иначе это изменение,
    # и оно объяснено комментарием менеджера (то же правило — в CHECK таблицы).
    # Дело, переданное агентом, имеет рекомендацию MANUAL_REVIEW: любое решение
    # менеджера по нему — изменение
    confirmed = final_route == case["route"]
    kind = "confirmed" if confirmed else "changed"
    if kind == "changed" and not comment:
        abort(400, description="при изменении решения нужен комментарий менеджера")

    # P-4: по заказу с действующим разрешением второе не выдаётся — даже решением менеджера
    existing = cases.existing_authorizations(connection, case["order_number"])
    if to_state == "RETURN_AUTHORIZED" and existing:
        listed = ", ".join(existing)
        problem = f"по заказу {case['order_number']} уже есть разрешение {listed}"
        abort(409, description=f"{problem}: второе не выдаётся (P-4)")

    # Текст клиенту при передаче менеджеру не нужен: клиент видит только статус
    draft = None
    if confirmed:
        draft = connection.execute(CUSTOMER_DRAFT_SQL, (case_id, DRAFT)).fetchone()
    if to_state != "MANUAL_REVIEW" and draft is None and not customer_text:
        abort(400, description="нужен текст ответа клиенту: поле customer_text")

    analysis = connection.execute(ANALYSIS_SQL, (case_id,)).fetchone()
    decision_id = connection.execute(
        DECISION_INSERT_SQL,
        (
            case_id,
            analysis[0] if analysis else None,
            created_at,
            kind,
            case["route"],
            final_route,
            comment,
        ),
    ).lastrowid
    event = state_machine.apply(
        connection,
        case_id,
        "decision",
        created_at,
        final_route=final_route,
        decision_id=decision_id,
    )
    connection.execute(
        "UPDATE cases SET decided_route = ?, decided_at = ? WHERE case_id = ?",
        (final_route, created_at, case_id),
    )

    number = None
    if event["to_state"] == "RETURN_AUTHORIZED":
        number = next_authorization_number(connection)
        connection.execute(
            AUTHORIZATION_INSERT_SQL,
            (number, case["order_number"], case_id, decision_id, created_at),
        )

    if confirmed:
        if draft is not None:  # подтверждённый черновик модели отправлен клиенту
            connection.execute("UPDATE drafts SET status = ? WHERE id = ?", (SENT, draft["id"]))
    else:  # при изменении решения черновики модели отброшены
        connection.execute(
            "UPDATE drafts SET status = ? WHERE case_id = ? AND status = ?",
            (DISCARDED, case_id, DRAFT),
        )

    if to_state != "MANUAL_REVIEW":
        # Модель номера разрешения не знает — строку с ним дописывает сервер
        outgoing = draft["body"] if draft is not None else customer_text
        if number:
            outgoing += f"\n\nНомер разрешения на возврат: {number}."
        cases.add_message(
            connection, case_id, created_at, author="service", kind="outgoing", body=outgoing
        )
    return {
        "kind": kind,
        "recommended_route": case["route"],
        "final_route": final_route,
        "comment": comment,
        "authorization_number": number,
        "from_state": event["from_state"],
        "to_state": event["to_state"],
    }


@api.post("/cases/<case_id>/customer-reply")
def customer_reply(case_id: str) -> Response:
    """Ответ клиента на вопросы: дело возвращается в OPEN для повторного анализа."""
    access.require(access.CUSTOMER)
    text = required_text(json_body(), "text", "не заполнено поле text")

    with open_connection() as connection:
        created_at = db.now()
        with db.transaction(connection):
            require_case(connection, case_id)
            cases.add_message(
                connection,
                case_id,
                created_at,
                author="customer",
                kind="customer_reply",
                body=text,
            )
            event = state_machine.apply(connection, case_id, "customer_reply", created_at)
        card = cases.load_card(connection, case_id)
    audit.log(
        "customer_reply",
        case_id=case_id,
        from_state=event["from_state"],
        to_state=event["to_state"],
    )
    return jsonify(access.case_card(card, access.CUSTOMER))


@api.post("/admin/reset")
def reset() -> Response:
    """Сброс базы к стартовым данным; ответ — счётчики записей после сброса."""
    # Импорт здесь по той же причине, что в create_app(): иначе python -m app.seed
    # загрузит seed дважды и предупредит об этом
    from app import seed

    access.require(access.MANAGER)
    try:
        counts = seed.create(current_app.config["DB_PATH"])
    except seed.SeedError as error:
        abort(500, description=str(error))
    audit.log("reset")
    return jsonify(counts)


def init_app(app: Flask) -> None:
    """Подключает API к приложению."""
    app.register_blueprint(api)
