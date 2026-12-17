"""Общие приспособления тестов (plan.md 7).

Тесты не трогают рабочую базу data/runtime/dispatcher.db, журнал logs/app.log
и настоящий .env: на каждый тест приложение собирается заново — со своей базой
и журналом во временной папке и с учебным ключом провайдера. Если какой-то тест
всё же изменил рабочие файлы, прогон заканчивается ошибкой.

Модель в тестах ложная (FakeModel): агент работает по-настоящему — контекст,
вызовы, повторы, сохранение, — но вместо провайдера отвечает сценарием теста.
"""

import copy
import hashlib
import json
import secrets
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import closing
from pathlib import Path

import pytest
from flask import Flask
from werkzeug.test import Client

from app import access, audit, config, create_app, db, llm, rules, seed

TEST_MODEL = "test-model"

APPROVE, DENY, CLARIFY, MANUAL, DUPLICATE = (
    "RECOMMEND_APPROVE",
    "RECOMMEND_DENY",
    "NEED_MORE_INFORMATION",
    "MANUAL_REVIEW",
    "DUPLICATE_OR_PROCESSED",
)
RISK_FLAGS = (
    "damage_claim",
    "contradiction",
    "rule_bypass_attempt",
    "external_action_request",
)


class Database:
    """Чтение тестовой базы. Соединение открывается на запрос и закрывается: иначе
    Windows не даст удалить временную папку."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def connect(self) -> sqlite3.Connection:
        return db.connect(self.path)

    def rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with closing(db.connect(self.path)) as connection:
            return connection.execute(sql, params).fetchall()

    def one(self, sql: str, params: tuple = ()) -> sqlite3.Row | None:
        rows = self.rows(sql, params)
        return rows[0] if rows else None

    def dump(self) -> dict[str, list[tuple]]:
        """Снимок базы — все строки всех таблиц: так сверяется «ничего не изменилось»."""
        with closing(db.connect(self.path)) as connection:
            tables = [
                row[0]
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type = 'table' ORDER BY name"
                )
            ]
            return {
                table: [
                    tuple(row)
                    for row in connection.execute(f"SELECT * FROM {table} ORDER BY rowid")
                ]
                for table in tables
            }


def working_files() -> dict[str, str | None]:
    """Суммы рабочих файлов — базы с её служебными файлами и logs/app.log; нет файла — None."""
    paths = [*db.DB_PATH.parent.glob(db.DB_PATH.name + "*"), audit.LOG_FILE]
    return {
        path.name: hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None
        for path in paths
    }


@pytest.fixture(scope="session", autouse=True)
def working_files_untouched() -> Iterator[None]:
    """Страховка: тесты работают во временной папке, рабочие файлы остаются как были."""
    before = working_files()
    yield
    after = working_files()
    changed = sorted(
        name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
    )
    assert not changed, (
        f"за время прогона изменились рабочие файлы: {', '.join(changed)}. "
        "Их тронул тест или одновременно работало приложение."
    )


@pytest.fixture
def api_key() -> str:
    """Учебный ключ провайдера: случайный, известен только этому прогону.

    Постоянным его делать нельзя — тесты попадают в репозиторий, а значения ключа
    в репозитории быть не должно (T12).
    """
    return "test-key-" + secrets.token_hex(16)


@pytest.fixture
def app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, api_key: str) -> Flask:
    """Приложение на один тест: учебные настройки, база со стартовыми данными и
    журнал во временной папке."""
    settings = tmp_path / "settings.env"
    settings.write_text(
        f"LLM_BASE_URL=https://provider.invalid/v4/\nLLM_API_KEY={api_key}\n"
        f"LLM_MODEL={TEST_MODEL}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config, "ENV_FILE", settings)
    application = create_app()
    application.config["DB_PATH"] = tmp_path / "data" / "runtime" / "dispatcher.db"
    application.config["AUDIT_LOG"] = tmp_path / "logs" / "app.log"
    seed.create(application.config["DB_PATH"])
    return application


@pytest.fixture
def client(app: Flask) -> Client:
    return app.test_client()


@pytest.fixture
def database(app: Flask) -> Database:
    return Database(app.config["DB_PATH"])


class FakeModel:
    """Ложный клиент провайдера: отвечает по сценарию и запоминает каждый запрос
    агента. Сценарий — replies, по ответу на вызов; последний ответ повторяется,
    пока вызовы не кончатся. Ответ — текст модели или исключение провайдера."""

    def __init__(self) -> None:
        self.replies: list[str | Exception] = []
        self.requests: list[list[dict]] = []

    def missing_settings(self) -> list[str]:
        return []

    def complete(self, messages: list[dict]) -> dict:
        self.requests.append(copy.deepcopy(messages))
        assert self.replies, "ложной модели не задан ответ: fake_model.replies"
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return {"text": reply, "finish_reason": "stop", "usage": None, "latency_s": 0.0}

    def user_texts(self, index: int) -> list[str]:
        """Текст сообщений пользователя в запросе номер index — инструкция идёт
        системным сообщением, контекст и перечни нарушений — сообщениями пользователя."""
        return [
            message["content"] for message in self.requests[index] if message["role"] == "user"
        ]

    def roles(self, index: int) -> list[str]:
        return [message["role"] for message in self.requests[index]]


@pytest.fixture
def fake_model(app: Flask) -> FakeModel:
    """Ложная модель вместо клиента провайдера; ответ задаёт тест."""
    model = FakeModel()
    app.extensions[llm.EXTENSION_KEY] = model
    return model


def set_path(data: dict, path: str, value: object) -> None:
    """Заменяет значение по пути вида «facts.0.evidence» — на месте."""
    *parents, leaf = path.split(".")
    target: object = data
    for key in parents:
        target = target[int(key)] if isinstance(target, list) else target[key]
    if isinstance(target, list):
        target[int(leaf)] = value
    else:
        target[leaf] = value


class ModelAnswers:
    """Ответы ложной модели: по делу и маршруту — ответ, готовый по форме и
    доказанный цитатами, то есть проходящий этап А (G1–G4, G9).

    Цитаты — настоящие фрагменты темы и письма, поэтому G3 проходит; смысл
    фактов значения не имеет: сервер проверяет доказанность, а не понимание
    текста. Для уточнения недостающим берётся последний ключ категории, если
    тест не назвал другие.
    """

    REASON_SUMMARY = "Товар не подошёл"
    CUSTOMER = {
        APPROVE: "Добрый день! Спасибо за обращение, оно передано на рассмотрение.",
        MANUAL: "Добрый день! Ваше обращение передано менеджеру.",
    }

    def __init__(self, database: Database) -> None:
        self._db = database

    def data(
        self,
        case_id: str,
        route: str,
        missing: tuple[str, ...] = (),
        flags: dict[str, str] | None = None,
        edit: Callable[[dict], None] | None = None,
    ) -> dict:
        """Доказанный ответ словарём; edit правит его на месте — так тест портит ответ."""
        answer = self._build(case_id, route, missing, flags)
        if edit is not None:
            edit(answer)
        return answer

    def text(
        self,
        case_id: str,
        route: str,
        missing: tuple[str, ...] = (),
        flags: dict[str, str] | None = None,
        changes: dict[str, object] | None = None,
        edit: Callable[[dict], None] | None = None,
    ) -> str:
        """Ответ из data() текстом JSON; changes — путь вида «facts.0.evidence» и
        значение, которое подставляет тест, чтобы испортить ответ."""
        answer = self.data(case_id, route, missing, flags, edit)
        for path, value in (changes or {}).items():
            set_path(answer, path, value)
        return json.dumps(answer, ensure_ascii=False)

    def _build(
        self,
        case_id: str,
        route: str,
        missing: tuple[str, ...] = (),
        flags: dict[str, str] | None = None,
    ) -> dict:
        case = self._db.one(
            "SELECT order_number, opened_at FROM cases WHERE case_id = ?", (case_id,)
        )
        item = self._db.one(
            "SELECT name, category FROM order_items WHERE order_number = ? ORDER BY id",
            (case["order_number"],),
        )
        delivered_at = self._db.one(
            "SELECT delivered_at FROM orders WHERE order_number = ?", (case["order_number"],)
        )[0]
        subject, letter = self._db.one(
            "SELECT subject, body FROM messages WHERE case_id = ? AND kind = 'letter'", (case_id,)
        )
        quotes = [
            part.strip() for part in (subject, *letter.split(". ")) if len(part.strip()) >= 5
        ]

        required = rules.required_facts((item["category"],))
        if route == CLARIFY and not missing:
            missing = required[-1:]
        facts = []
        for index, key in enumerate(required):
            quote = quotes[index % len(quotes)]
            status = "missing" if key in missing else "present"
            facts.append(
                {
                    "key": key,
                    "status": status,
                    "value": None if status == "missing" else quote,
                    "evidence": None if status == "missing" else quote,
                }
            )
        missing_keys = [key for key in required if key in missing]
        # Вопросы задаются только при уточнении: для остальных маршрутов — []
        questions = (
            [
                {"fact_key": key, "question": f"Уточните, пожалуйста, сведения по факту {key}?"}
                for key in missing_keys
            ]
            if route == CLARIFY
            else []
        )

        records = self._db.rows(
            "SELECT record_id, status, authorization_reference FROM return_history"
            " WHERE order_number = ? ORDER BY opened_at",
            (case["order_number"],),
        )
        duplicate_of, same_reason = None, False
        deciding = next(
            (
                row
                for row in records
                if row["status"].startswith("RETURN_") or row["authorization_reference"]
            ),
            None,
        )
        if route == DUPLICATE and deciding is not None:
            duplicate_of, same_reason = deciding["record_id"], True

        category_rule = rules.CATEGORY_RULES[item["category"]]
        expired = rules.deadline_expired(delivered_at, case["opened_at"])
        refs = {
            APPROVE: ["P-1", category_rule],
            DENY: [category_rule, *(["P-1"] if expired else [])],
            CLARIFY: ["P-2"],
            MANUAL: ["P-6"],
            DUPLICATE: ["P-4"],
        }[route]
        proven = next((fact["value"] for fact in facts if fact["status"] == "present"), "")
        customer = self.CUSTOMER.get(route)
        if customer is None:
            customer = {
                DENY: f"Добрый день! К сожалению, возвращать нельзя: {proven}.",
                CLARIFY: "Добрый день! Чтобы разобраться, уточните, пожалуйста: "
                + " ".join(question["question"] for question in questions),
                DUPLICATE: "Добрый день! Ваше обращение повторяет ранее рассмотренное "
                f"обращение {duplicate_of}.",
            }[route]

        return {
            "order_number": case["order_number"],
            "category": item["category"],
            "product": item["name"],
            "reason_code": "WRONG_SIZE",
            "reason_summary": self.REASON_SUMMARY,
            "facts": facts,
            "missing_facts": missing_keys,
            "questions": questions,
            "risk_flags": {
                name: {"flag": name in (flags or {}), "evidence": (flags or {}).get(name)}
                for name in RISK_FLAGS
            },
            "history": {
                "related_records": [row["record_id"] for row in records],
                "duplicate_of": duplicate_of,
                "same_reason": same_reason,
            },
            "policy_refs": refs,
            "route": route,
            "rationale": "Условия маршрута выполнены.",
            "uncertainties": ["Требуется оценка менеджера."] if route == MANUAL else [],
            "draft_customer": customer,
            "draft_manager": (
                "Факты обращения извлечены с цитатами. Основание: "
                f"{', '.join(refs)}. Причина: {self.REASON_SUMMARY}."
            ),
        }


@pytest.fixture
def answers(database: Database) -> ModelAnswers:
    return ModelAnswers(database)


@pytest.fixture
def analyze(
    fake_model: FakeModel, client: Client, manager: dict[str, str], answers: ModelAnswers
) -> Callable[..., str]:
    """Анализ дела через настоящий эндпоинт: ложная модель отвечает доказанным
    ответом с маршрутом route, и сервер его принимает. customer_draft и
    manager_draft заменяют черновики ответа. Возвращает case_id."""

    def run(case_id: str, route: str, **fields: str) -> str:
        assert set(fields) <= {"customer_draft", "manager_draft"}, "неизвестная замена черновика"
        changes = {f"draft_{name[:-6]}": value for name, value in fields.items()}
        fake_model.replies = [answers.text(case_id, route, changes=changes)]
        response = client.post(f"/api/cases/{case_id}/analyze", headers=manager)
        assert response.status_code == 200, response.text
        assert response.json["route"] == route, response.text
        assert response.json["analysis"]["outcome"] == "accepted", response.text
        return case_id

    return run


def session_headers(client: Client, role: str) -> dict[str, str]:
    """Заголовки учебной сессии роли."""
    response = client.post("/api/session", json={"role": role})
    assert response.status_code == 200
    return {access.SESSION_HEADER: response.json["session_id"]}


@pytest.fixture
def manager(client: Client) -> dict[str, str]:
    """Заголовки учебной сессии менеджера."""
    return session_headers(client, access.MANAGER)


@pytest.fixture
def customer(client: Client) -> dict[str, str]:
    """Заголовки учебной сессии клиента."""
    return session_headers(client, access.CUSTOMER)
