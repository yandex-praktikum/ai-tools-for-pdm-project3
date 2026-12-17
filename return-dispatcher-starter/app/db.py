"""База SQLite: соединение и схема (plan.md 5.7).

Файл data/runtime/dispatcher.db появляется при первом запуске приложения и
пересоздаётся командой

    python -m app.seed --reset

Схема ниже — единственное описание таблиц. Коды-перечисления (OPEN,
RECOMMEND_APPROVE, customer, manager, ...) лежат в базе читаемым текстом, а их
допустимость проверяет код, который пишет: состояния и маршруты — машина
состояний, остальное — свои модули. Схема следит только за связями между
таблицами и за тем, что выражается ограничением: одно разрешение на заказ,
разрешение только из решения менеджера.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from app.config import ROOT

DB_PATH = ROOT / "data" / "runtime" / "dispatcher.db"

# Версия схемы хранится в самой базе (PRAGMA user_version). Когда схема
# меняется, старая база отвергается с подсказкой пересоздать её — вместо
# ошибки «нет такого столбца» на первом же запросе.
SCHEMA_VERSION = 2

SCHEMA = """
-- Заказы: data/orders.json. Дата доставки — точка отсчёта срока (P-1),
-- цена позиции — признак дорогого товара (C-4).
CREATE TABLE orders (
    order_number  TEXT PRIMARY KEY,
    customer_name TEXT NOT NULL,
    created_at    TEXT NOT NULL,
    delivered_at  TEXT NOT NULL,
    status        TEXT NOT NULL,
    delivery_city TEXT NOT NULL
);

CREATE TABLE order_items (
    id           INTEGER PRIMARY KEY,
    order_number TEXT NOT NULL REFERENCES orders(order_number),
    line_id      TEXT NOT NULL,
    sku          TEXT NOT NULL,
    name         TEXT NOT NULL,
    category     TEXT NOT NULL,
    quantity     INTEGER NOT NULL,
    price_rub    INTEGER NOT NULL,
    UNIQUE (order_number, line_id)
);

-- Прежние обращения: data/return-history.json. Приложение читает её и никогда
-- не меняет: триггеры в конце схемы не дают изменить или удалить запись.
CREATE TABLE return_history (
    record_id               TEXT PRIMARY KEY,
    order_number            TEXT NOT NULL REFERENCES orders(order_number),
    opened_at               TEXT NOT NULL,
    closed_at               TEXT,
    status                  TEXT NOT NULL,
    reason_code             TEXT,
    summary                 TEXT,
    authorization_reference TEXT
);

-- Обращения: data/open-cases.json. Тема и текст письма — первое сообщение дела
-- в messages. Рабочие поля заполняет анализ (state, route, route_source,
-- override_reason) и решение менеджера (state, decided_route, decided_at).
CREATE TABLE cases (
    case_id         TEXT PRIMARY KEY,
    order_number    TEXT NOT NULL REFERENCES orders(order_number),
    opened_at       TEXT NOT NULL,
    channel         TEXT NOT NULL,
    sender_name     TEXT NOT NULL,
    state           TEXT NOT NULL DEFAULT 'OPEN',
    route           TEXT,
    route_source    TEXT,
    override_reason TEXT,
    decided_route   TEXT,
    decided_at      TEXT
);

-- Переписка по делу. author — кто написал: customer, service, manager.
-- kind — что это: letter, question, customer_reply, manager_note, outgoing.
-- visible_to = customer видят обе роли, manager — только менеджер.
CREATE TABLE messages (
    id         INTEGER PRIMARY KEY,
    case_id    TEXT NOT NULL REFERENCES cases(case_id),
    created_at TEXT NOT NULL,
    author     TEXT NOT NULL,
    kind       TEXT NOT NULL,
    visible_to TEXT NOT NULL,
    subject    TEXT,
    body       TEXT NOT NULL
);

-- Одна попытка вызова модели. Попытки одного анализа связывает analysis_id.
-- violations_json, history_records_json, policy_refs_json — массивы JSON:
-- перечень нарушений и использованные данные (записи истории, ссылки на правила).
CREATE TABLE agent_runs (
    id                   INTEGER PRIMARY KEY,
    analysis_id          TEXT NOT NULL,
    case_id              TEXT NOT NULL REFERENCES cases(case_id),
    attempt              INTEGER NOT NULL,
    started_at           TEXT NOT NULL,
    prompt_version       TEXT NOT NULL,
    model                TEXT NOT NULL,
    model_response       TEXT,
    model_route          TEXT,
    violations_json      TEXT NOT NULL,
    outcome              TEXT NOT NULL,
    final_route          TEXT,
    order_number         TEXT NOT NULL,
    history_records_json TEXT NOT NULL,
    policy_refs_json     TEXT NOT NULL,
    UNIQUE (analysis_id, attempt)
);

-- Факты принятого ответа: по одному на обязательный ключ категории.
-- value и evidence заполнены у present и пусты у missing.
CREATE TABLE facts (
    id       INTEGER PRIMARY KEY,
    case_id  TEXT NOT NULL REFERENCES cases(case_id),
    run_id   INTEGER NOT NULL REFERENCES agent_runs(id),
    fact_key TEXT NOT NULL,
    status   TEXT NOT NULL,
    value    TEXT,
    evidence TEXT,
    UNIQUE (run_id, fact_key)
);

-- Черновики принятого ответа: по одному на адресата.
-- status: draft — ждёт решения менеджера, sent — отправлен клиенту,
-- discarded — отброшен. g9_result_json — результат проверки обещаний (G9).
CREATE TABLE drafts (
    id             INTEGER PRIMARY KEY,
    case_id        TEXT NOT NULL REFERENCES cases(case_id),
    run_id         INTEGER NOT NULL REFERENCES agent_runs(id),
    audience       TEXT NOT NULL,
    body           TEXT NOT NULL,
    status         TEXT NOT NULL,
    g9_result_json TEXT NOT NULL,
    UNIQUE (run_id, audience)
);

-- kind = confirmed: итог совпадает с рекомендацией. changed: итог другой,
-- и он объяснён комментарием менеджера (agent-spec.md 8.2).
-- analysis_id — анализ, на который решено; NULL — решения без анализа: дело
-- решено вручную, в контуре без модели.
CREATE TABLE manager_decisions (
    id                INTEGER PRIMARY KEY,
    case_id           TEXT NOT NULL REFERENCES cases(case_id),
    analysis_id       TEXT,
    created_at        TEXT NOT NULL,
    kind              TEXT NOT NULL,
    recommended_route TEXT NOT NULL,
    final_route       TEXT NOT NULL,
    comment           TEXT NOT NULL,
    CHECK (kind <> 'confirmed' OR recommended_route = final_route),
    CHECK (kind <> 'changed' OR (recommended_route <> final_route AND trim(comment) <> ''))
);

-- Учебные разрешения RA-NNNN. UNIQUE по заказу — одно действующее разрешение
-- на заказ (P-4). Разрешение ссылается на решение менеджера и всегда при нём:
-- оно появляется только в момент решения approve (P-3).
CREATE TABLE return_authorizations (
    authorization_number TEXT PRIMARY KEY,
    order_number        TEXT NOT NULL UNIQUE REFERENCES orders(order_number),
    case_id             TEXT NOT NULL REFERENCES cases(case_id),
    decision_id         INTEGER NOT NULL UNIQUE REFERENCES manager_decisions(id),
    created_at          TEXT NOT NULL
);

-- История состояний: одна строка на каждый переход, начиная с импорта
-- (from_state пуст — дело появилось сразу в OPEN).
-- trigger_name: import, analyze, decision, customer_reply.
-- actor: seed, server, manager, customer.
CREATE TABLE state_events (
    id           INTEGER PRIMARY KEY,
    case_id      TEXT NOT NULL REFERENCES cases(case_id),
    created_at   TEXT NOT NULL,
    from_state   TEXT,
    to_state     TEXT NOT NULL,
    trigger_name TEXT NOT NULL,
    actor        TEXT NOT NULL,
    decision_id  INTEGER REFERENCES manager_decisions(id)
);

CREATE TRIGGER return_history_no_update BEFORE UPDATE ON return_history
BEGIN SELECT RAISE(ABORT, 'return_history: таблица только для чтения'); END;

CREATE TRIGGER return_history_no_delete BEFORE DELETE ON return_history
BEGIN SELECT RAISE(ABORT, 'return_history: таблица только для чтения'); END;
"""

# Удаление — от дочерних таблиц к родительским: при включённых внешних ключах
# родителя нельзя удалить раньше таблиц, которые на него ссылаются.
DROP_SQL = """
DROP TABLE IF EXISTS facts;
DROP TABLE IF EXISTS drafts;
DROP TABLE IF EXISTS agent_runs;
DROP TABLE IF EXISTS messages;
DROP TABLE IF EXISTS state_events;
DROP TABLE IF EXISTS return_authorizations;
DROP TABLE IF EXISTS manager_decisions;
DROP TABLE IF EXISTS cases;
DROP TABLE IF EXISTS return_history;
DROP TABLE IF EXISTS order_items;
DROP TABLE IF EXISTS orders;
"""


def connect(path: Path | str = DB_PATH, *, fresh: bool = False) -> sqlite3.Connection:
    """Соединение с базой: внешние ключи включены, строки читаются как sqlite3.Row.

    Запись подтверждается только в transaction(): вне её блока каждая запись
    действует сразу. fresh — базу только создают, версии схемы у неё ещё нет.
    """
    connection = sqlite3.connect(path, autocommit=True)
    connection.row_factory = sqlite3.Row
    # Внутри транзакции прагма не действует, поэтому выполняется первой
    connection.execute("PRAGMA foreign_keys = ON")
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if not fresh and version != SCHEMA_VERSION:
        connection.close()
        raise RuntimeError(
            f"база {path} пуста или создана другой версией схемы ({version}, ожидалась "
            f"{SCHEMA_VERSION}) — выполните: python -m app.seed --reset"
        )
    return connection


@contextmanager
def transaction(connection: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Атомарный блок записи: COMMIT после блока, ROLLBACK, если в нём сбой."""
    connection.execute("BEGIN")
    try:
        yield connection
        connection.execute("COMMIT")
    except BaseException:
        if connection.in_transaction:
            connection.execute("ROLLBACK")
        raise


def recreate_schema(connection: sqlite3.Connection) -> None:
    """Удаляет все таблицы и создаёт заново; вызывается внутри transaction()."""
    connection.executescript(DROP_SQL + SCHEMA)
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def now() -> str:
    """Текущий момент меткой времени базы: 2026-09-10T09:12:00+03:00.

    Вызывается один раз на действие: все его строки — решение, разрешение,
    сообщение, событие состояния — получают одну метку.
    """
    return datetime.now().astimezone().isoformat(timespec="seconds")
