"""Состояния дела, маршруты и переходы между ними (plan.md 5.3, шаг 3.4).

Таблица переходов ниже — единственное описание того, куда может уйти дело.
Переход проверяет target_state(), а состояние меняет только apply(): он сверяется
с таблицей и оставляет по каждому переходу строку в state_events. Перехода нет в
таблице — InvalidTransition, API отвечает 409, и ничего не меняется (G10, T1).

Кто вправе запустить переход, решает access.py; соединение и транзакцию готовит
вызывающий код (routes.py, agent.py) — сама машина состояний базу не открывает.
"""

import sqlite3

ROUTES = (
    "RECOMMEND_APPROVE",
    "RECOMMEND_DENY",
    "NEED_MORE_INFORMATION",
    "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED",
)

# Те же маршруты по именам — для кода, который с ними работает
APPROVE, DENY, CLARIFY, MANUAL_REVIEW, DUPLICATE = ROUTES

STATES = (
    "OPEN",
    "AWAITING_MANAGER",
    "MANUAL_REVIEW",
    "WAITING_CUSTOMER",
    "RETURN_AUTHORIZED",
    "RETURN_DENIED",
    "CLOSED_DUPLICATE",
)

# Терминальные состояния — дело закрыто. Возвратные ждут участника:
# WAITING_CUSTOMER — ответа клиента, MANUAL_REVIEW — решения менеджера.
TERMINAL_STATES = ("RETURN_AUTHORIZED", "RETURN_DENIED", "CLOSED_DUPLICATE")
RETURN_STATES = ("WAITING_CUSTOMER", "MANUAL_REVIEW")

# Действие, которое меняет состояние, и кто его выполняет, — столбцы trigger_name
# и actor таблицы state_events.
ACTORS = {
    "import": "seed",
    "analyze": "server",
    "decision": "manager",
    "customer_reply": "customer",
}

# Таблица переходов: действие → «из» → «в» → маршруты, с которыми переход разрешён.
# ANY — переход от маршрута не зависит. None вместо «из» — дело только появилось
# в базе. Анализ переводит дело по маршруту модели, решение менеджера — по
# итоговому маршруту; импорт и ответ клиента от маршрута не зависят.
ANY = None

TRANSITIONS: dict[str, dict[str | None, dict[str, tuple[str, ...] | None]]] = {
    "import": {None: {"OPEN": ANY}},
    "analyze": {
        "OPEN": {
            "AWAITING_MANAGER": (
                "RECOMMEND_APPROVE",
                "RECOMMEND_DENY",
                "NEED_MORE_INFORMATION",
                "DUPLICATE_OR_PROCESSED",
            ),
            "MANUAL_REVIEW": ("MANUAL_REVIEW",),
        },
    },
    "decision": {
        "AWAITING_MANAGER": {
            "RETURN_AUTHORIZED": ("RECOMMEND_APPROVE",),
            "RETURN_DENIED": ("RECOMMEND_DENY",),
            "WAITING_CUSTOMER": ("NEED_MORE_INFORMATION",),
            "CLOSED_DUPLICATE": ("DUPLICATE_OR_PROCESSED",),
            "MANUAL_REVIEW": ("MANUAL_REVIEW",),
        },
        # Переданное менеджеру дело он решает сам: подтвердить повтор здесь нельзя
        "MANUAL_REVIEW": {
            "RETURN_AUTHORIZED": ("RECOMMEND_APPROVE",),
            "RETURN_DENIED": ("RECOMMEND_DENY",),
            "WAITING_CUSTOMER": ("NEED_MORE_INFORMATION",),
        },
    },
    "customer_reply": {"WAITING_CUSTOMER": {"OPEN": ANY}},
}


class InvalidTransition(Exception):
    """Перехода нет в таблице; текст исключения — в ответ 409."""


def can_transition(from_state: str | None, to_state: str) -> bool:
    """Есть ли в таблице действие, которое переводит дело из from_state в to_state."""
    return any(to_state in targets.get(from_state, {}) for targets in TRANSITIONS.values())


def target_state(from_state: str | None, trigger_name: str, final_route: str | None = None) -> str:
    """Состояние «в» по таблице; InvalidTransition, если такого перехода в ней нет."""
    targets = TRANSITIONS.get(trigger_name, {}).get(from_state)
    if targets is None:
        raise InvalidTransition(
            f"действие «{trigger_name}» недоступно для дела в состоянии {from_state}"
        )
    if final_route is not None and final_route not in ROUTES:
        raise InvalidTransition(f"маршрут {final_route} неизвестен")
    for to_state, routes in targets.items():
        if routes is ANY or final_route in routes:
            return to_state
    raise InvalidTransition(f"маршрут {final_route} недопустим для дела в состоянии {from_state}")


def apply(
    connection: sqlite3.Connection,
    case_id: str,
    trigger_name: str,
    created_at: str,
    *,
    final_route: str | None = None,
    decision_id: int | None = None,
) -> dict:
    """Переводит дело по таблице и записывает событие состояния; возвращает событие.

    Состояние «из» берётся из базы в момент вызова: переход сверяется с таблицей
    по тому, в чём дело сейчас, а не по тому, что помнит вызывающий код.
    Вызывать только внутри db.transaction() — новое состояние и событие
    подтверждаются или откатываются вместе с остальными записями действия.
    decision_id обязателен для действия decision и недопустим для остальных.
    """
    if (decision_id is not None) != (trigger_name == "decision"):
        raise ValueError("decision_id обязателен для действия decision и только для него")
    if not connection.in_transaction:
        raise RuntimeError("apply() вызывается только внутри db.transaction()")
    row = connection.execute("SELECT state FROM cases WHERE case_id = ?", (case_id,)).fetchone()
    if row is None:
        raise LookupError(f"дела {case_id} нет в базе")
    event = {
        "case_id": case_id,
        "created_at": created_at,
        "from_state": row[0],
        "to_state": target_state(row[0], trigger_name, final_route),
        "trigger_name": trigger_name,
        "actor": ACTORS[trigger_name],
        "decision_id": decision_id,
    }
    connection.execute(
        "UPDATE cases SET state = ? WHERE case_id = ?", (event["to_state"], case_id)
    )
    columns = ", ".join(event)
    placeholders = ", ".join("?" * len(event))
    connection.execute(
        f"INSERT INTO state_events ({columns}) VALUES ({placeholders})", tuple(event.values())
    )
    return event
