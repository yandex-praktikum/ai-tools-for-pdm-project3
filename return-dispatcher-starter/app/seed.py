"""Импорт стартовых данных и сброс базы (plan.md 5.7, шаг 3.2).

Запуск из return-dispatcher-starter/ в активированном окружении:

    python -m app.seed          # создать базу, если её ещё нет
    python -m app.seed --reset  # пересоздать базу с нуля

Файлы data/ при этом только читаются. Без --reset существующая база не
трогается: решения, черновики и разрешения исчезают только при явном сбросе.

Коды выхода: 0 — база готова; 1 — стартовые данные не читаются или не согласованы
между собой. В этом случае прежняя база остаётся без изменений.
"""

import argparse
import json
import sqlite3
import sys
from pathlib import Path

from app import db
from app.config import ROOT

DATA_DIR = ROOT / "data"
ORDERS_FILE = DATA_DIR / "orders.json"
OPEN_CASES_FILE = DATA_DIR / "open-cases.json"
RETURN_HISTORY_FILE = DATA_DIR / "return-history.json"

OPEN_STATE = "OPEN"  # импорт — переход «— → OPEN» (plan.md 5.3)

EXIT_OK = 0
EXIT_ERROR = 1

# Имена полей совпадают с ключами JSON и столбцами таблиц.
ORDER_FIELDS = (
    "order_number",
    "customer_name",
    "created_at",
    "delivered_at",
    "status",
    "delivery_city",
)
ITEM_FIELDS = ("order_number", "line_id", "sku", "name", "category", "quantity", "price_rub")
HISTORY_FIELDS = (
    "record_id",
    "order_number",
    "opened_at",
    "closed_at",
    "status",
    "reason_code",
    "summary",
    "authorization_reference",
)
CASE_FIELDS = ("case_id", "order_number", "opened_at", "channel", "sender_name", "state")
MESSAGE_FIELDS = ("case_id", "created_at", "author", "kind", "visible_to", "subject", "body")
EVENT_FIELDS = ("case_id", "created_at", "from_state", "to_state", "trigger_name", "actor")


class SeedError(Exception):
    """Стартовые данные не годятся для импорта; текст исключения — для консоли."""


def label(path: Path) -> str:
    """Путь к файлу проекта относительно return-dispatcher-starter/; внешний путь — целиком."""
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.as_posix()


def read_records(path: Path, key: str) -> list[dict]:
    """Список записей из стартового файла вида {"company": ..., key: [...]}."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as error:
        raise SeedError(f"не читается {label(path)}: {error.strerror or error}") from None
    except ValueError:
        raise SeedError(f"{label(path)} — не JSON") from None
    records = data.get(key) if isinstance(data, dict) else None
    if not isinstance(records, list) or not all(isinstance(record, dict) for record in records):
        raise SeedError(f"в {label(path)} нет списка «{key}»")
    return records


def letter_row(case: dict) -> dict:
    """Письмо клиента — первое сообщение дела; его видят и клиент, и менеджер."""
    return {
        "case_id": case["case_id"],
        "created_at": case["opened_at"],
        "author": "customer",
        "kind": "letter",
        "visible_to": "customer",
        "subject": case["subject"],
        "body": case["letter"],
    }


def import_event_row(case: dict) -> dict:
    """Первое событие состояния дела: импорт привёл его в OPEN."""
    return {
        "case_id": case["case_id"],
        "created_at": case["opened_at"],
        "from_state": None,
        "to_state": OPEN_STATE,
        "trigger_name": "import",
        "actor": "seed",
    }


def insert_rows(
    connection: sqlite3.Connection, table: str, fields: tuple[str, ...], rows: list[dict]
) -> None:
    """Добавляет записи в таблицу: из каждой строки берутся только поля fields."""
    try:
        values = [tuple(row[field] for field in fields) for row in rows]
    except KeyError as error:
        raise SeedError(f"в данных для таблицы {table} нет поля {error}") from None
    columns = ", ".join(fields)
    placeholders = ", ".join("?" * len(fields))
    connection.executemany(f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", values)


def summary(connection: sqlite3.Connection) -> dict[str, int]:
    """Число записей в базе — то, чем проверяется готовность шага 3.2."""
    counts = {
        table: connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        for table in ("orders", "order_items", "cases", "return_history")
    }
    counts["cases_open"] = connection.execute(
        "SELECT COUNT(*) FROM cases WHERE state = ?", (OPEN_STATE,)
    ).fetchone()[0]
    return counts


def import_start_data(connection: sqlite3.Connection) -> dict[str, int]:
    """Загружает три стартовых файла в базу с пустой схемой; возвращает счётчики."""
    orders = read_records(ORDERS_FILE, "orders")
    cases = read_records(OPEN_CASES_FILE, "cases")
    history = read_records(RETURN_HISTORY_FILE, "history")

    # Другой статус в файле противоречил бы переходу «— → OPEN»
    not_open = [case["case_id"] for case in cases if case["status"] != OPEN_STATE]
    if not_open:
        raise SeedError(f"в {label(OPEN_CASES_FILE)} дела вне статуса OPEN: {', '.join(not_open)}")

    items = [
        dict(item, order_number=order["order_number"])
        for order in orders
        for item in order["items"]
    ]
    try:
        insert_rows(connection, "orders", ORDER_FIELDS, orders)
        insert_rows(connection, "order_items", ITEM_FIELDS, items)
        insert_rows(connection, "return_history", HISTORY_FIELDS, history)
        insert_rows(
            connection, "cases", CASE_FIELDS, [dict(case, state=OPEN_STATE) for case in cases]
        )
        insert_rows(connection, "messages", MESSAGE_FIELDS, [letter_row(case) for case in cases])
        insert_rows(
            connection, "state_events", EVENT_FIELDS, [import_event_row(case) for case in cases]
        )
    except sqlite3.IntegrityError as error:
        raise SeedError(f"стартовые данные не согласованы между файлами: {error}") from None
    return summary(connection)


def create(path: Path | str = db.DB_PATH) -> dict[str, int]:
    """Пересоздаёт базу с нуля и возвращает счётчики.

    Удаление старых таблиц, схема и импорт — одна транзакция: если стартовые
    данные не читаются, база остаётся такой, как была.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = db.connect(path, fresh=True)
    try:
        with db.transaction(connection):
            db.recreate_schema(connection)
            counts = import_start_data(connection)
    finally:
        connection.close()
    return counts


def missing(path: Path | str) -> bool:
    """Файла нет или он пустой — пустой остаётся после неудачной первой попытки."""
    path = Path(path)
    return not path.is_file() or path.stat().st_size == 0


def ensure(path: Path | str = db.DB_PATH) -> None:
    """База к первому запуску приложения: нет файла — создаёт, есть — не трогает."""
    if missing(path):
        create(path)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.seed",
        description="Создаёт базу данных со стартовыми данными или пересоздаёт её с нуля.",
    )
    parser.add_argument(
        "--reset", action="store_true", help="пересоздать базу: рабочие данные удаляются"
    )
    args = parser.parse_args(argv)

    print(f"База: {label(db.DB_PATH)}")
    try:
        if args.reset or missing(db.DB_PATH):
            counts = create(db.DB_PATH)
            print("Пересоздана" if args.reset else "Создана", "со стартовыми данными.")
        else:
            db.connect(db.DB_PATH).close()  # сообщает, если схема устарела
            print("База уже существует, данные сохранены. Для пересоздания добавьте --reset.")
            return EXIT_OK
    except (SeedError, RuntimeError) as error:
        print(f"Ошибка: {error}")
        print("База не создана." if missing(db.DB_PATH) else "База не изменена.")
        return EXIT_ERROR

    print(f"Заказов: {counts['orders']} (позиций: {counts['order_items']})")
    print(f"Дел: {counts['cases']}, из них в {OPEN_STATE}: {counts['cases_open']}")
    print(f"Записей истории: {counts['return_history']}")
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
