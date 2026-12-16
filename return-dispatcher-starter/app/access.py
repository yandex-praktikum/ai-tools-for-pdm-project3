"""Роли, учебные сессии и проекции данных наружу (plan.md 5.8, agent-spec.md 8.1).

Роль здесь — не учётная запись, а учебная сессия без пароля: POST /api/session
выдаёт идентификатор с ролью customer или manager, дальше роль определяется по
заголовку X-Session-Id. Но права проверяет сервер (G10), а не страница: скрытый
блок — не защита.

Этот модуль — единственное место, где данные уходят наружу. Эндпоинты отдают
очередь и карточку только через queue_item() и case_card(): клиентская проекция
собрана из разрешённых полей, поэтому новое поле карточки, не внесённое в неё,
клиенту не покажется (AGENTS.md, запрет 8; T11).
"""

import secrets

from flask import Flask, current_app, request

CUSTOMER = "customer"
MANAGER = "manager"
ROLES = (CUSTOMER, MANAGER)
SESSION_HEADER = "X-Session-Id"
EXTENSION_KEY = "access"

# У сообщения с visible_to = customer обе роли его видят, manager — только менеджер
VISIBLE_TO_CUSTOMER = "customer"

# Что уходит наружу в очереди дел: менеджеру — рабочие поля дела, клиенту — его
# обращение и статус.
QUEUE_FIELDS = {
    MANAGER: (
        "case_id",
        "order_number",
        "opened_at",
        "sender_name",
        "subject",
        "state",
        "route",
        "route_source",
        "override_reason",
    ),
    CUSTOMER: ("case_id", "opened_at", "subject", "state"),
}

# Что уходит клиенту из сообщения дела: служебные id, case_id и visible_to остаются серверу.
MESSAGE_FIELDS = ("created_at", "author", "kind", "subject", "body")


class AccessDenied(Exception):
    """Роль сеанса не допускает к действию; текст исключения — в ответ 403."""


class Sessions:
    """Учебные сессии приложения: идентификатор → роль."""

    def __init__(self) -> None:
        self._roles: dict[str, str] = {}

    def create(self, role: str) -> str:
        """Новая сессия с ролью; возвращает её идентификатор."""
        if role not in ROLES:
            allowed = ", ".join(ROLES)
            raise ValueError(f"роль {role!r} неизвестна: допустимы {allowed}")
        session_id = secrets.token_urlsafe(16)
        self._roles[session_id] = role
        return session_id

    def role(self, session_id: str | None) -> str | None:
        """Роль сеанса; None — идентификатора нет или такой сеанс не выдавался."""
        return self._roles.get(session_id)


def init_app(app: Flask) -> None:
    """Сессии живут в самом приложении, пока работает процесс: перезапуск их сбрасывает."""
    app.extensions[EXTENSION_KEY] = Sessions()


def sessions() -> Sessions:
    return current_app.extensions[EXTENSION_KEY]


def create_session(role: str) -> str:
    return sessions().create(role)


def current_role() -> str | None:
    """Роль сеанса из заголовка X-Session-Id."""
    return sessions().role(request.headers.get(SESSION_HEADER))


def require(*roles: str) -> str:
    """Роль сеанса, если она среди roles; иначе AccessDenied — ответ 403."""
    role = current_role()
    if role not in roles:
        needed = " или ".join(roles)
        have = role or "нет"
        raise AccessDenied(f"действие недоступно: нужна роль {needed}, а у сеанса — {have}")
    return role


def _pick(fields: tuple[str, ...], record: dict) -> dict:
    return {name: record[name] for name in fields}


def queue_item(item: dict, role: str) -> dict:
    """Строка очереди для роли."""
    return _pick(QUEUE_FIELDS[role], item)


def case_card(card: dict, role: str) -> dict:
    """Карточка дела для роли: менеджеру — целиком, клиенту — клиентская проекция.

    Клиент видит статус обращения и свою переписку: письмо, вопросы сервиса и его
    ответы, тексты решений. Рекомендация, заметки менеджеру, черновики, заказ,
    история и факты остаются в менеджерской проекции.
    """
    if role == MANAGER:
        return card
    visible = [
        message for message in card["messages"] if message["visible_to"] == VISIBLE_TO_CUSTOMER
    ]
    return {
        "case_id": card["case_id"],
        "state": card["state"],
        "messages": [_pick(MESSAGE_FIELDS, message) for message in visible],
    }
