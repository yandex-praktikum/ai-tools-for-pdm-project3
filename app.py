"""Flask entry point, role projections and SQLite state transitions."""
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import secrets
import sqlite3

import click
from dotenv import dotenv_values
from flask import Flask, abort, g, jsonify, request, send_from_directory, session
from werkzeug.exceptions import HTTPException

from model_api import DEFAULT_MODEL, DEFAULT_YANDEX_MODEL, ModelError, prepare_analysis, redact
from policy import APPROVE, DENY, DUPLICATE, MANUAL, MORE, STARTER, assess, facts_from_letters, get_return_policy

ROOT = Path(__file__).resolve().parent
SCHEMA = """
CREATE TABLE IF NOT EXISTS orders (id TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS return_history (
    id TEXT PRIMARY KEY, order_number TEXT NOT NULL, payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY, order_number TEXT NOT NULL, payload TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('OPEN', 'READY', 'APPROVED', 'DENIED', 'AWAITING_CUSTOMER', 'MANUAL_REVIEW', 'DUPLICATE')),
    revision TEXT NOT NULL, analysis_id INTEGER REFERENCES analyses(id), decision TEXT, decision_note TEXT,
    public_reply TEXT
);
CREATE TABLE IF NOT EXISTS analyses (
    id INTEGER PRIMARY KEY, case_id TEXT NOT NULL REFERENCES cases(id), payload TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY, case_id TEXT NOT NULL REFERENCES cases(id),
    author TEXT NOT NULL CHECK(author IN ('client', 'manager')), body TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS authorizations (
    case_id TEXT PRIMARY KEY REFERENCES cases(id), reference TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS authorized_items (
    order_number TEXT NOT NULL, line_id TEXT NOT NULL,
    case_id TEXT NOT NULL REFERENCES authorizations(case_id),
    PRIMARY KEY (order_number, line_id)
);
CREATE TABLE IF NOT EXISTS audit (
    id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, case_id TEXT NOT NULL REFERENCES cases(id),
    actor TEXT NOT NULL, event TEXT NOT NULL, before_state TEXT, after_state TEXT NOT NULL, details TEXT NOT NULL
);
CREATE TRIGGER IF NOT EXISTS authorization_requires_manager_decision
BEFORE INSERT ON authorizations
WHEN NOT EXISTS (
    SELECT 1 FROM cases WHERE id = NEW.case_id AND state = 'APPROVED' AND decision = 'RECOMMEND_APPROVE'
)
BEGIN
    SELECT RAISE(ABORT, 'manager confirmation required');
END;
"""
STATES = {APPROVE: "APPROVED", DENY: "DENIED", MORE: "AWAITING_CUSTOMER",
          MANUAL: "MANUAL_REVIEW", DUPLICATE: "DUPLICATE"}
DECISIONS = {
    APPROVE: (APPROVE, DENY, MANUAL),
    DENY: (DENY, MANUAL),
    MORE: (MORE, MANUAL),
    MANUAL: (MANUAL,),
    DUPLICATE: (DUPLICATE,),
}


def encode(value):
    return json.dumps(value, ensure_ascii=False)


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def revision():
    return secrets.token_hex(12)


def record_event(db, case_id, actor, event, before, after, details):
    db.execute(
        """INSERT INTO audit (created_at, case_id, actor, event, before_state, after_state, details)
        VALUES (?, ?, ?, ?, ?, ?, ?)""",
        (now(), case_id, actor, event, before, after, encode(details)),
    )


def seed_documents(db, reset=False):
    inputs = []
    for filename, list_name in (("orders", "orders"), ("open-cases", "cases"), ("return-history", "history")):
        inputs.append(json.loads((STARTER / "data" / f"{filename}.json").read_text(encoding="utf-8"))[list_name])
    orders, cases, history = inputs
    db.executescript(SCHEMA)
    with db:
        db.execute("BEGIN IMMEDIATE")
        if reset:
            db.execute("UPDATE cases SET analysis_id = NULL")
            for table in ("authorized_items", "authorizations", "audit", "messages", "analyses",
                          "cases", "return_history", "orders"):
                db.execute(f"DELETE FROM {table}")
        if db.execute("SELECT id FROM cases LIMIT 1").fetchone():
            return
        db.executemany("INSERT INTO orders VALUES (?, ?)", [(o["order_number"], encode(o)) for o in orders])
        db.executemany("INSERT INTO return_history VALUES (?, ?, ?)",
                       [(h["record_id"], h["order_number"], encode(h)) for h in history])
        for case in cases:
            case_id = case["case_id"]
            db.execute("INSERT INTO cases (id, order_number, payload, state, revision) VALUES (?, ?, ?, ?, ?)",
                       (case_id, case["order_number"], encode(case), "OPEN", revision()))
            db.execute("INSERT INTO messages (case_id, author, body, created_at) VALUES (?, 'client', ?, ?)",
                       (case_id, case["letter"], case["opened_at"]))
            record_event(db, case_id, "server", "IMPORTED", None, "OPEN",
                         {"order_number": case["order_number"], "source": "open-cases.json"})


def get_order(db, order_number):
    row = db.execute("SELECT payload FROM orders WHERE id = ?", (order_number,)).fetchone()
    return json.loads(row["payload"]) if row else None


def get_return_history(db, order_number):
    rows = db.execute("SELECT payload FROM return_history WHERE order_number = ? ORDER BY id", (order_number,))
    return [json.loads(row["payload"]) for row in rows]


def get_case(db, case_id):
    row = db.execute("SELECT * FROM cases WHERE id = ?", (case_id,)).fetchone()
    if row is None:
        abort(404, "Обращение не найдено.")
    return row


def message_history(db, case_id):
    return [dict(row) for row in db.execute(
        "SELECT author, body, created_at FROM messages WHERE case_id = ? ORDER BY id", (case_id,)
    )]


def read_context(db, row):
    case = json.loads(row["payload"])
    messages = [message["body"] for message in message_history(db, row["id"]) if message["author"] == "client"]
    order = get_order(db, row["order_number"])
    history = get_return_history(db, row["order_number"])
    rules = get_return_policy({item["category"] for item in order["items"]} if order else set())
    return case, order, history, messages, rules


def current_analysis(db, case):
    if case["analysis_id"] is None:
        return None
    row = db.execute("SELECT payload FROM analyses WHERE id = ?", (case["analysis_id"],)).fetchone()
    return json.loads(row["payload"])


def check_revision(row, supplied, expected_state):
    if row["revision"] != supplied or row["state"] != expected_state:
        abort(409, "Дело уже изменилось или находится на другом этапе. Обновите карточку.")


def case_summary(row, manager):
    case = json.loads(row["payload"])
    summary = {
        "id": row["id"], "subject": case["subject"], "sender": case["sender_name"],
        "order_number": row["order_number"], "opened_at": case["opened_at"],
        "state": "OPEN" if row["state"] == "READY" and not manager else row["state"],
    }
    return summary


def case_detail(db, row, manager):
    summary = case_summary(row, manager)
    summary.update(revision=row["revision"], messages=message_history(db, row["id"]),
                   public_reply=row["public_reply"])
    auth = db.execute("SELECT reference, created_at FROM authorizations WHERE case_id = ?", (row["id"],)).fetchone()
    summary["authorization"] = dict(auth) if auth else None
    if not manager:
        return summary
    _, order, history, _, rules = read_context(db, row)
    history = [record for record in history if record["record_id"] != f"LOCAL-{row['id']}"]
    analysis = current_analysis(db, row)
    audit = [
        {**dict(event), "details": json.loads(event["details"])}
        for event in db.execute("SELECT * FROM audit WHERE case_id = ? ORDER BY id", (row["id"],))
    ]
    summary.update(order=order, history=history, rules=rules, analysis=analysis, audit=audit,
                   decision=row["decision"], decision_note=row["decision_note"],
                   available_decisions=list(DECISIONS[analysis["route"]]) if row["state"] == "READY" else [])
    return summary


def analyze(db, case_id, supplied, *, mode, key, model, folder=None):
    row = get_case(db, case_id)
    check_revision(row, supplied, "OPEN")
    context = read_context(db, row)
    case, order, history, messages, rules = context
    facts, contradictory = facts_from_letters(messages)
    checked = assess(case, order, history, messages, rules, facts, contradictory)
    result = prepare_analysis(*context, checked, mode, key, model, folder=folder)
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = get_case(db, case_id)
        check_revision(row, supplied, "OPEN")
        if history != get_return_history(db, row["order_number"]):
            abort(409, "История заказа изменилась во время анализа. Запустите разбор снова.")
        analysis_id = db.execute("INSERT INTO analyses (case_id, payload) VALUES (?, ?)",
                                 (case_id, encode(result))).lastrowid
        db.execute("UPDATE cases SET state = 'READY', analysis_id = ?, revision = ? WHERE id = ?",
                   (analysis_id, revision(), case_id))
        record_event(db, case_id, "manager", "ANALYZED", "OPEN", "READY", {
            "analysis_id": analysis_id, "order_number": row["order_number"],
            "line_ids": [item["line_id"] for item in result["items"]],
            "source_files": ["open-cases.json", "orders.json", "return-history.json",
                             "return-policy.md", "category-rules.md"],
            "history_ids": result["history_ids"], "rules": result["rule_ids"], "route": result["route"],
            "message_count": len(messages), "mode": result["source"], "model_check": result["model_check"],
            "provider": result.get("provider"), "model": result["model"],
        })


def public_message(analysis, decision, reference):
    if decision == APPROVE:
        return f"Менеджер одобрил возврат. Номер учебного разрешения: {reference}."
    if decision == DENY:
        detail = f" {analysis['explanation']}" if analysis["route"] == DENY else ""
        return "Менеджер рассмотрел обращение и отклонил возврат." + detail
    if decision == MORE:
        return analysis["client_draft"]
    if decision == DUPLICATE:
        return "Менеджер сверил историю. По этому основанию уже есть решение. Действует результат предыдущего обращения."
    return "Менеджер принял обращение на дополнительную проверку. Статус можно отслеживать здесь."


def decide(db, case_id, supplied, decision, note, *, actor="manager"):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = get_case(db, case_id)
        check_revision(row, supplied, "READY")
        analysis = current_analysis(db, row)
        if decision not in DECISIONS[analysis["route"]]:
            abort(422, "Это решение недоступно для предложенного маршрута.")
        if decision != analysis["route"] and not note:
            abort(422, "Укажите причину изменения рекомендации.")
        reference = f"RA-DEMO-{case_id.removeprefix('RC-')}" if decision == APPROVE else None
        if reference:
            case, order, history, messages, rules = read_context(db, row)
            current = assess(case, order, history, messages, rules, *facts_from_letters(messages))
            if current["route"] != APPROVE or current["items"] != analysis["items"]:
                abort(409, "Условия выдачи разрешения изменились. Требуется проверка менеджером.")
        state = STATES[decision]
        reply = public_message(analysis, decision, reference)
        db.execute("""UPDATE cases SET state = ?, revision = ?, decision = ?, decision_note = ?,
                   public_reply = ? WHERE id = ?""", (state, revision(), decision, note, reply, case_id))
        if reference:
            db.execute("INSERT INTO authorizations VALUES (?, ?, ?)", (case_id, reference, now()))
            db.executemany("INSERT INTO authorized_items VALUES (?, ?, ?)",
                           [(row["order_number"], item["line_id"], case_id) for item in analysis["items"]])
        if decision in (APPROVE, DENY):
            entry = {
                "record_id": f"LOCAL-{case_id}", "order_number": row["order_number"], "status": "RETURN_AUTHORIZED"
                if decision == APPROVE else "RETURN_DENIED", "closed_at": now(),
                "reason_code": analysis["reason_code"], "authorization_reference": reference,
                "line_ids": [item["line_id"] for item in analysis["items"]],
                "summary": "Решение менеджера в учебном приложении.",
            }
            db.execute("INSERT INTO return_history VALUES (?, ?, ?)",
                       (entry["record_id"], row["order_number"], encode(entry)))
        db.execute("INSERT INTO messages (case_id, author, body, created_at) VALUES (?, 'manager', ?, ?)",
                   (case_id, reply, now()))
        record_event(db, case_id, actor, "DECIDED", "READY", state, {
            "route": analysis["route"], "decision": decision, "overridden": decision != analysis["route"],
            "authorization": reference, "analysis_id": row["analysis_id"],
        })


def clarify(db, case_id, supplied, body):
    with db:
        db.execute("BEGIN IMMEDIATE")
        row = get_case(db, case_id)
        check_revision(row, supplied, "AWAITING_CUSTOMER")
        db.execute("INSERT INTO messages (case_id, author, body, created_at) VALUES (?, 'client', ?, ?)",
                   (case_id, body, now()))
        db.execute("""UPDATE cases SET state = 'OPEN', revision = ?, analysis_id = NULL,
                   decision = NULL, decision_note = NULL, public_reply = NULL WHERE id = ?""",
                   (revision(), case_id))
        record_event(db, case_id, "client", "CLARIFIED", "AWAITING_CUSTOMER", "OPEN", {})


def create_app(test_config=None):
    environ = {**dotenv_values(ROOT / ".env"), **os.environ}
    mode = environ.get("DISPATCHER_MODE", "offline").strip().lower()
    app = Flask(__name__, static_folder=None)
    app.config.from_mapping(
        SECRET_KEY=secrets.token_hex(32), SESSION_COOKIE_SAMESITE="Strict",
        MAX_CONTENT_LENGTH=16_384, TRUSTED_HOSTS=["127.0.0.1", "localhost", "[::1]"],
        DATABASE=environ.get("DISPATCHER_DB") or str(ROOT / "runtime" / "dispatcher.sqlite3"),
        MODE=mode,
        MODEL=(environ.get("YANDEX_CLOUD_MODEL") or DEFAULT_YANDEX_MODEL) if mode == "yandex"
        else (environ.get("OPENAI_MODEL") or DEFAULT_MODEL),
        MODEL_KEY=environ.get("YANDEX_CLOUD_API_KEY" if mode == "yandex" else "OPENAI_API_KEY") or "",
        MODEL_FOLDER=environ.get("YANDEX_CLOUD_FOLDER") or "",
    )
    if test_config:
        app.config.update(test_config)
    if app.config["MODE"] not in {"offline", "yandex", "openai"}:
        raise ValueError("DISPATCHER_MODE: ожидается offline, yandex или openai.")

    def db():
        if "db" not in g:
            path = Path(app.config["DATABASE"])
            path.parent.mkdir(parents=True, exist_ok=True)
            g.db = sqlite3.connect(path, timeout=10)
            g.db.row_factory = sqlite3.Row
            g.db.execute("PRAGMA foreign_keys = ON")
        return g.db

    @app.teardown_appcontext
    def close_db(_error):
        if connection := g.pop("db", None):
            connection.close()

    with app.app_context():
        seed_documents(db())

    def body():
        data = request.get_json()
        if not isinstance(data, dict):
            abort(400, "Ожидается объект JSON.")
        return data

    def manager_only():
        if session.get("role") != "manager":
            abort(403, "Действие доступно в контуре менеджера.")

    @app.errorhandler(HTTPException)
    def http_error(error):
        return jsonify(error=error.description), error.code

    @app.errorhandler(ModelError)
    def model_error(error):
        return jsonify(error=str(error)), 503

    @app.after_request
    def protect_response(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        return response

    @app.get("/")
    def index():
        return send_from_directory(ROOT, "index.html")

    @app.get("/api/session")
    def get_session():
        role = session.get("role", "client")
        return jsonify(role=role, mode=app.config["MODE"] if role == "manager" else None)

    @app.post("/api/session")
    def set_role():
        role = body().get("role")
        if role not in ("client", "manager"):
            abort(400, "Выберите учебный контур.")
        session["role"] = role
        return get_session()

    @app.get("/api/cases")
    def cases():
        manager = session.get("role") == "manager"
        return jsonify([case_summary(row, manager) for row in db().execute("SELECT * FROM cases ORDER BY id")])

    @app.get("/api/cases/<case_id>")
    def detail(case_id):
        return jsonify(case_detail(db(), get_case(db(), case_id), session.get("role") == "manager"))

    @app.post("/api/cases/<case_id>/analyze")
    def analyze_case(case_id):
        manager_only()
        analyze(db(), case_id, body().get("revision"), mode=app.config["MODE"],
                key=app.config["MODEL_KEY"], model=app.config["MODEL"], folder=app.config["MODEL_FOLDER"])
        return detail(case_id)

    @app.post("/api/cases/<case_id>/decision")
    def decide_case(case_id):
        manager_only()
        data = body()
        choice, note = data.get("decision"), data.get("note", "")
        if not isinstance(choice, str) or choice not in STATES or not isinstance(note, str) or len(note) > 400:
            abort(400, "Проверьте решение и комментарий (до 400 символов).")
        decide(db(), case_id, data.get("revision"), choice, redact(note.strip(), ""))
        return detail(case_id)

    @app.post("/api/cases/<case_id>/clarify")
    def clarify_case(case_id):
        if session.get("role") == "manager":
            abort(403, "Ответ на уточнение доступен в контуре клиента.")
        data = body()
        message = data.get("message")
        if not isinstance(message, str) or not 1 <= len(message.strip()) <= 2000:
            abort(400, "Введите ответ длиной от 1 до 2000 символов.")
        clarify(db(), case_id, data.get("revision"), redact(message.strip(), ""))
        return detail(case_id)

    @app.cli.command("reset-data")
    @click.confirmation_option(prompt="Сбросить локальную историю и заново импортировать учебные данные?")
    def reset_command():
        """Restore the training queue from the original files."""
        seed_documents(db(), reset=True)
        click.echo("Учебные данные импортированы заново.")

    @app.cli.command("process-queue")
    @click.option("--confirm-demo-decisions", is_flag=True,
                  help="Записать симулированные решения менеджера для учебного прогона.")
    def process_queue(confirm_demo_decisions):
        """Process each open case and optionally record scripted demo decisions."""
        rows = db().execute("SELECT id FROM cases ORDER BY id").fetchall()
        for item in rows:
            case_id = item["id"]
            row = get_case(db(), case_id)
            if row["state"] == "OPEN":
                try:
                    analyze(db(), case_id, row["revision"], mode=app.config["MODE"],
                            key=app.config["MODEL_KEY"], model=app.config["MODEL"], folder=app.config["MODEL_FOLDER"])
                except ModelError as error:
                    raise click.ClickException(f"{case_id}: {error}") from None
                row = get_case(db(), case_id)
            analysis = current_analysis(db(), row)
            if analysis and row["state"] == "READY" and confirm_demo_decisions:
                decide(db(), case_id, row["revision"], analysis["route"], "", actor="demo_manager")
                row = get_case(db(), case_id)
            route = analysis["route"] if analysis else "–"
            source = analysis["source"] if analysis else "–"
            check = f" ({analysis['model_check']})" if source == "model_rejected" else ""
            click.echo(f"{case_id}  {route:25}  {row['state']:18}  {source}{check}")

    return app
