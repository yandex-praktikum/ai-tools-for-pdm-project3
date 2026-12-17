"""T1 — машина состояний: разрешены только переходы таблицы plan.md 5.3.

Таблица ниже выписана из плана независимо от state_machine.TRANSITIONS: тест
сверяет код с документом, а не таблицу саму с собой. Перебираются все пары
«из → в» и все сочетания «действие, из, маршрут».
"""

import sqlite3

import pytest

from app import db, state_machine
from app.state_machine import InvalidTransition

ANY = None  # переход от маршрута не зависит

OPEN, AWAITING_MANAGER, MANUAL_REVIEW, WAITING_CUSTOMER = (
    "OPEN",
    "AWAITING_MANAGER",
    "MANUAL_REVIEW",
    "WAITING_CUSTOMER",
)
AUTHORIZED, DENIED, CLOSED_DUPLICATE = (
    "RETURN_AUTHORIZED",
    "RETURN_DENIED",
    "CLOSED_DUPLICATE",
)
APPROVE, DENY, CLARIFY, MANUAL, DUPLICATE = (
    "RECOMMEND_APPROVE",
    "RECOMMEND_DENY",
    "NEED_MORE_INFORMATION",
    "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED",
)
STATES = (
    OPEN,
    AWAITING_MANAGER,
    MANUAL_REVIEW,
    WAITING_CUSTOMER,
    AUTHORIZED,
    DENIED,
    CLOSED_DUPLICATE,
)
ROUTES = (APPROVE, DENY, CLARIFY, MANUAL, DUPLICATE)
ACTORS = {
    "import": "seed",
    "analyze": "server",
    "decision": "manager",
    "customer_reply": "customer",
}

# Строки таблицы plan.md 5.3: «из», действие, «в», маршруты. «Из» None — дело
# только появилось в базе; ANY — переход разрешён с любым маршрутом.
# «AWAITING_MANAGER: изменил решение» развёрнут в пять строк — по одному исходу.
TABLE_ROWS = [
    (None, "import", OPEN, ANY),
    (OPEN, "analyze", AWAITING_MANAGER, (APPROVE, DENY, CLARIFY, DUPLICATE)),
    (OPEN, "analyze", MANUAL_REVIEW, (MANUAL,)),
    (AWAITING_MANAGER, "decision", AUTHORIZED, (APPROVE,)),
    (AWAITING_MANAGER, "decision", DENIED, (DENY,)),
    (AWAITING_MANAGER, "decision", WAITING_CUSTOMER, (CLARIFY,)),
    (AWAITING_MANAGER, "decision", CLOSED_DUPLICATE, (DUPLICATE,)),
    (AWAITING_MANAGER, "decision", MANUAL_REVIEW, (MANUAL,)),
    (MANUAL_REVIEW, "decision", AUTHORIZED, (APPROVE,)),
    (MANUAL_REVIEW, "decision", DENIED, (DENY,)),
    (MANUAL_REVIEW, "decision", WAITING_CUSTOMER, (CLARIFY,)),
    (WAITING_CUSTOMER, "customer_reply", OPEN, ANY),
]

CASE_ID = "RC-6001"
STAMP = "2026-09-11T10:00:00+03:00"


def allowed_pairs() -> set[tuple[str | None, str]]:
    return {(source, target) for source, _, target, _ in TABLE_ROWS}


def expected_target(trigger: str, source: str | None, route: str | None) -> str | None:
    """«В» по таблице плана; None — перехода с таким действием и маршрутом в ней нет."""
    for row_source, row_trigger, target, routes in TABLE_ROWS:
        same_row = (row_source, row_trigger) == (source, trigger)
        if same_row and (routes is ANY or route in routes):
            return target
    return None


def test_t1_states_routes_and_actors_are_as_in_the_plan() -> None:
    assert tuple(state_machine.STATES) == STATES
    assert tuple(state_machine.ROUTES) == ROUTES
    assert state_machine.ACTORS == ACTORS
    assert state_machine.TERMINAL_STATES == (AUTHORIZED, DENIED, CLOSED_DUPLICATE)
    assert state_machine.RETURN_STATES == (WAITING_CUSTOMER, MANUAL_REVIEW)


def test_t1_only_the_listed_pairs_are_allowed() -> None:
    mismatches = []
    for source in (None, *STATES):
        for target in STATES:
            listed = (source, target) in allowed_pairs()
            if state_machine.can_transition(source, target) is not listed:
                mismatches.append((source, target, listed))
    assert len(allowed_pairs()) == len(TABLE_ROWS)
    assert not mismatches, (
        f"can_transition расходится с таблицей (из, в, есть в плане): {mismatches}"
    )


def test_t1_transition_follows_action_and_route() -> None:
    triggers = {trigger for _, trigger, _, _ in TABLE_ROWS}
    assert set(state_machine.TRANSITIONS) == triggers
    mismatches = []
    for trigger in triggers:
        for source in (None, *STATES):
            for route in (None, *ROUTES):
                try:
                    actual: str | None = state_machine.target_state(source, trigger, route)
                except InvalidTransition:
                    actual = None
                if actual != expected_target(trigger, source, route):
                    mismatches.append((trigger, source, route, actual))
    assert not mismatches, (
        f"target_state расходится с таблицей (действие, из, маршрут): {mismatches}"
    )


def last_event(connection: sqlite3.Connection) -> tuple:
    """Последнее событие состояния дела: из, в, действие, кто, решение."""
    return tuple(
        connection.execute(
            "SELECT from_state, to_state, trigger_name, actor, decision_id FROM state_events"
            " WHERE case_id = ? ORDER BY id DESC LIMIT 1",
            (CASE_ID,),
        ).fetchone()
    )


def event_count(connection: sqlite3.Connection) -> int:
    return connection.execute(
        "SELECT COUNT(*) FROM state_events WHERE case_id = ?", (CASE_ID,)
    ).fetchone()[0]


def set_state(connection: sqlite3.Connection, state: str) -> None:
    connection.execute("UPDATE cases SET state = ? WHERE case_id = ?", (state, CASE_ID))


def case_state(connection: sqlite3.Connection) -> str:
    return connection.execute(
        "SELECT state FROM cases WHERE case_id = ?", (CASE_ID,)
    ).fetchone()[0]


def test_t1_apply_refuses_transitions_outside_the_table(database) -> None:
    connection = database.connect()
    try:
        with db.transaction(connection):
            events_before = event_count(connection)
            for trigger in state_machine.TRANSITIONS:
                for source in STATES:
                    for route in ROUTES:
                        if expected_target(trigger, source, route) is not None:
                            continue
                        set_state(connection, source)
                        with pytest.raises(InvalidTransition):
                            # decision_id формальный: он нужен действию decision,
                            # а здесь дело в состоянии, где решения быть не может
                            state_machine.apply(
                                connection,
                                CASE_ID,
                                trigger,
                                STAMP,
                                final_route=route,
                                decision_id=0 if trigger == "decision" else None,
                            )
                        assert (case_state(connection), event_count(connection)) == (
                            source,
                            events_before,
                        ), (trigger, route)
    finally:
        connection.close()


def test_t1_apply_moves_the_case_and_records_the_event(database) -> None:
    connection = database.connect()
    try:
        with db.transaction(connection):
            event = state_machine.apply(
                connection, CASE_ID, "analyze", STAMP, final_route=APPROVE
            )
            assert event == {
                "case_id": CASE_ID,
                "created_at": STAMP,
                "from_state": OPEN,
                "to_state": AWAITING_MANAGER,
                "trigger_name": "analyze",
                "actor": "server",
                "decision_id": None,
            }
            assert last_event(connection) == (OPEN, AWAITING_MANAGER, "analyze", "server", None)

            # Передача менеджеру — то же действие анализа, другой маршрут
            set_state(connection, OPEN)
            event = state_machine.apply(connection, CASE_ID, "analyze", STAMP, final_route=MANUAL)
            assert event["to_state"] == MANUAL_REVIEW
            assert last_event(connection)[:2] == (OPEN, MANUAL_REVIEW)

            # Решение менеджера — только вместе со строкой решения
            set_state(connection, AWAITING_MANAGER)
            with pytest.raises(ValueError):
                state_machine.apply(connection, CASE_ID, "decision", STAMP, final_route=APPROVE)
            decision_id = connection.execute(
                "INSERT INTO manager_decisions (case_id, analysis_id, created_at, kind,"
                " recommended_route, final_route, comment)"
                " VALUES (?, NULL, ?, 'confirmed', ?, ?, '')",
                (CASE_ID, STAMP, APPROVE, APPROVE),
            ).lastrowid
            event = state_machine.apply(
                connection,
                CASE_ID,
                "decision",
                STAMP,
                final_route=APPROVE,
                decision_id=decision_id,
            )
            assert event["to_state"] == AUTHORIZED
            assert last_event(connection) == (
                AWAITING_MANAGER,
                AUTHORIZED,
                "decision",
                "manager",
                decision_id,
            )

            # Ответ клиента возвращает дело в начало
            set_state(connection, WAITING_CUSTOMER)
            event = state_machine.apply(connection, CASE_ID, "customer_reply", STAMP)
            assert event["to_state"] == OPEN
            assert last_event(connection) == (
                WAITING_CUSTOMER,
                OPEN,
                "customer_reply",
                "customer",
                None,
            )
    finally:
        connection.close()


def test_t1_apply_guards(database) -> None:
    connection = database.connect()
    try:
        # Вне транзакции состояние не меняется: событие и новое состояние должны
        # подтверждаться вместе с остальными записями действия
        with pytest.raises(RuntimeError):
            state_machine.apply(connection, CASE_ID, "analyze", STAMP, final_route=APPROVE)
        with db.transaction(connection):
            with pytest.raises(LookupError):  # дела нет
                state_machine.apply(connection, "RC-6999", "analyze", STAMP, final_route=APPROVE)
            with pytest.raises(InvalidTransition):  # маршрут неизвестен
                state_machine.apply(
                    connection, CASE_ID, "analyze", STAMP, final_route="APPROVE_NOW"
                )
            with pytest.raises(ValueError):  # decision_id — только у действия decision
                state_machine.apply(
                    connection, CASE_ID, "analyze", STAMP, final_route=APPROVE, decision_id=1
                )
            assert event_count(connection) == 1  # осталось только событие импорта
    finally:
        connection.close()
