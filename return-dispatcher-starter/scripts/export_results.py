"""Экспорт таблицы проверок по 16 делам в verification-table.md (plan.md, шаг 4.9).

Запуск из активированного окружения — читает базу, модель не вызывает, ключ не нужен:

    python scripts/export_results.py                        рабочая база
    python scripts/export_results.py --db ПУТЬ --out ПУТЬ   другая база или файл таблицы

Таблица собирается только из данных базы: заказ, история, правила, маршрут агента,
решение менеджера, состояние и разрешение — по строке на дело, затем по разделу на
дело с фактами и цитатами, вопросами клиенту, клиентским черновиком, заметкой
менеджеру, решениями и исходящими текстами. Маршрут агента сверяется с эталоном
tests/expected_routes.json: его читает этот скрипт, а не приложение (AGENTS.md,
запрет 6). Модель, версия инструкции и число вызовов берутся из agent_runs.

Всё, что попадает в таблицу, проходит через маскирование журнала (app/audit.py).

Коды выхода: 0 — таблица создана; 4 — база не читается (нет файла или другая версия
схемы) либо неверные аргументы.
"""

import argparse
import json
import sqlite3
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # пакет app лежит в корне проекта, а не рядом со скриптом
sys.path.insert(0, str(Path(__file__).resolve().parent))  # соседний run_queue.py

from app import audit, cases, config, db  # noqa: E402
from app.rules import CATEGORY_RULES, load_rules  # noqa: E402
from run_queue import history_line, order_lines  # noqa: E402

EXPECTED_FILE = ROOT / "tests" / "expected_routes.json"
OUTPUT_FILE = ROOT / "verification-table.md"

EXIT_OK, EXIT_ARGS = 0, 4

KIND_LABELS = {"confirmed": "подтверждено", "changed": "изменено"}
OUTCOME_LABELS = {
    "accepted": "ответ принят",
    "overridden": "переопределён сервером",
    "rejected": "ответ отклонён",
}
DRAFT_STATUS = {"draft": "черновик", "sent": "отправлен клиенту", "discarded": "отброшен"}

RUNS_SQL = """
SELECT model, prompt_version, outcome, COUNT(*) AS calls
  FROM agent_runs
 GROUP BY model, prompt_version, outcome
 ORDER BY model, prompt_version, outcome
"""

EVENTS_SQL = """
SELECT from_state, to_state, trigger_name
  FROM state_events
 WHERE case_id = ?
 ORDER BY id
"""

# Клиентские черновики последнего анализа с результатом проверки обещаний (G9)
DRAFTS_SQL = """
SELECT d.body, d.status, d.g9_result_json
  FROM drafts d
  JOIN agent_runs r ON r.id = d.run_id
 WHERE r.analysis_id = ? AND d.audience = 'customer'
 ORDER BY d.id
"""

AUTHORIZATIONS_SQL = """
SELECT case_id, authorization_number
  FROM return_authorizations
 ORDER BY authorization_number
"""

SUMMARY_HEADER = (
    "| Дело | Заказ: товар (категория, правило), цена | Крайний срок | История | Правила | "
    "Маршрут агента | Эталон | Решение менеджера | Состояние | Разрешение |\n"
    "|---|---|---|---|---|---|---|---|---|---|"
)


def cell(value: object) -> str:
    """Текст одной строкой — для ячейки таблицы и пункта списка: без переводов строк
    и с экранированной чертой."""
    return str(value).replace("|", "\\|").replace("\n", " ")


def order_cell(card: dict) -> str:
    """Заказ одной ячейкой: номер, позиции с категорией и ценой."""
    registry = load_rules()
    items = "; ".join(
        f"{item['name']} ({registry[CATEGORY_RULES[item['category']]]['title']}, "
        f"{CATEGORY_RULES[item['category']]}), {item['price_rub']} ₽"
        for item in card["order"]["items"]
    )
    return f"{card['order_number']}: {items}"


def deadline_cell(card: dict) -> str:
    """Крайний срок и расчёты сервера, влияющие на маршрут."""
    facts = card["server_facts"]
    marks = []
    if facts["deadline_expired"]:
        marks.append("срок истёк")
    if facts["high_value"]:
        marks.append("дорогой товар")
    return facts["deadline_on"] + (f" ({', '.join(marks)})" if marks else "")


def decision_lines(card: dict) -> list[str]:
    """Решения менеджера по порядку: подтверждение или изменение с итогом."""
    shown = []
    for decision in card["decisions"]:
        if decision["kind"] == "changed":
            shown.append(f"изменено: {decision['recommended_route']} → {decision['final_route']}")
        else:
            shown.append(f"подтверждено {decision['final_route']}")
    return shown


def raised_flags(analysis: dict) -> list[str]:
    """Поднятые флаги риска с цитатой из письма."""
    return [
        f"{name} («{flag['evidence']}»)"
        for name, flag in (analysis.get("risk_flags") or {}).items()
        if flag.get("flag")
    ]


def g9_verdict(g9_json: str) -> str:
    result = json.loads(g9_json)
    return "G9 пройдена" if result.get("passed") else f"G9 не пройдена: {result}"


def case_section(card: dict, drafts: list, events: list, expected: str) -> list[str]:
    """Раздел дела: шесть пунктов плана (plan.md, фаза 4) и решение менеджера."""
    analysis = card["analysis"] or {}
    route = card["route"] or "маршрута нет"
    verdict = "совпал с эталоном" if route == expected else f"РАСХОЖДЕНИЕ с эталоном {expected}"
    source = card["route_source"] or "нет"
    override = f"; основание: {card['override_reason']}" if card["override_reason"] else ""
    lines = [f"### {card['case_id']}", "", "- Заказ: " + "; ".join(order_lines(card))]
    lines.append(f"- История: {history_line(card)}")
    lines.append(
        "- Правила: "
        + (", ".join(analysis.get("policy_refs") or []) or "ответ агента не принят")
        + "; правила категорий заказа: "
        + ", ".join(rule["id"] for rule in card["rules"])
    )
    calls = f"вызовов модели {analysis['attempts']}" if analysis else "анализа не было"
    if analysis:
        calls += (
            f"; исход: {OUTCOME_LABELS.get(analysis['outcome'], analysis['outcome'])}; "
            f"маршрут модели {analysis['model_route']}"
        )
    lines.append(f"- Маршрут: {route} ({verdict}); источник {source}{override}; {calls}")
    if analysis:
        lines.append(
            f"- Причина: {analysis.get('reason_code')} — {analysis.get('reason_summary')}"
        )
        lines.append(f"- Обоснование агента: {analysis.get('rationale')}")
    shown = []
    for fact in card["facts"]:
        line = f"{fact['fact_key']} — {fact['status']}"
        if fact["status"] == "present":
            line += f" — {fact['value']} («{fact['evidence']}»)"
        shown.append(line)
    lines.append("- Факты: " + ("; ".join(shown) or "нет"))
    questions = analysis.get("questions") or []
    lines.append(
        "- Вопросы клиенту: "
        + ("; ".join(f"{question['fact_key']}: {question['question']}" for question in questions)
            or "нет")
    )
    lines.append("- Недостающие факты: "
                 + (", ".join(analysis.get("missing_facts") or []) or "нет"))
    lines.append("- Флаги риска: " + ("; ".join(raised_flags(analysis)) or "нет"))
    for draft in drafts:
        lines.append(
            f"- Клиентский черновик ({DRAFT_STATUS[draft['status']]}, "
            f"{g9_verdict(draft['g9_result_json'])}): {cell(draft['body'])}"
        )
    if not drafts:
        lines.append("- Клиентский черновик: нет — ответ модели не принят сервером")
    for note in card["messages"]:
        if note["kind"] == "manager_note":
            lines.append(f"- {note['subject'] or 'Заметка менеджеру'}: {cell(note['body'])}")
    decisions = decision_lines(card)
    lines.append("- Решение менеджера: " + ("; ".join(decisions) or "нет"))
    for decision in card["decisions"]:
        if decision["comment"]:
            lines.append(f"- Комментарий менеджера: {decision['comment']}")
    for message in card["messages"]:
        if message["kind"] == "outgoing":
            lines.append(f"- Исходящее клиенту: {cell(message['body'])}")
    if events:
        steps = [str(events[0][0] or "—")] + [f"{to} ({trigger})" for _, to, trigger in events]
        lines.append("- Переходы: " + " → ".join(steps))
    number = card["authorization"]["authorization_number"] if card["authorization"] else "нет"
    lines.append(f"- Разрешение: {number}; состояние: {card['state']}")
    lines.append("")
    return lines


def build_report(connection, expected: dict, source: str, exported_at: str) -> list[str]:
    """Строки таблицы: сводка, таблица по делам очереди и раздел по каждому делу."""
    runs = connection.execute(RUNS_SQL).fetchall()
    models = sorted({f"{row['model']} (инструкция {row['prompt_version']})" for row in runs})
    calls = sum(row["calls"] for row in runs)
    outcomes = {row["outcome"]: row["calls"] for row in runs}

    queue = cases.queue(connection)
    cards = [cases.load_card(connection, item["case_id"]) for item in queue]
    decisions = connection.execute("SELECT kind, COUNT(*) AS n FROM manager_decisions "
                                   "GROUP BY kind").fetchall()
    kinds = {row["kind"]: row["n"] for row in decisions}
    authorizations = connection.execute(AUTHORIZATIONS_SQL).fetchall()
    matched = sum(1 for card in cards if card["route"] == expected.get(card["case_id"]))

    lines = [
        "# Таблица проверок по делам очереди",
        "",
        f"База: {source}. Экспорт: {exported_at}.",
        f"Модель: {'; '.join(models) or 'вызовов не было'}; вызовов модели: {calls}"
        f" (принято {outcomes.get('accepted', 0)}, переопределено сервером "
        f"{outcomes.get('overridden', 0)}, отклонено {outcomes.get('rejected', 0)}).",
        f"Маршруты агента совпадают с эталоном (`tests/expected_routes.json`): "
        f"{matched} из {len(cards)}.",
        f"Решения менеджера: подтверждений {kinds.get('confirmed', 0)}, "
        f"изменений {kinds.get('changed', 0)}. Разрешений выдано: {len(authorizations)}"
        + (f" ({', '.join(row['case_id'] + ' — ' + row['authorization_number']
                         for row in authorizations)})." if authorizations else "."),
        "",
        "Шесть пунктов плана по каждому делу (plan.md, фаза 4): 1 — заказ; 2 — история; "
        "3 — правила; 4 — маршрут и его совпадение с эталоном; 5 — клиентский черновик и "
        "заметка менеджеру (разделы ниже); 6 — обещания результата в клиентском тексте "
        "(проверка G9). Решение менеджера, состояние и разрешение — в последних столбцах.",
        "",
        "## Сводная таблица",
        "",
        SUMMARY_HEADER,
    ]
    numbers = {row["case_id"]: row["authorization_number"] for row in authorizations}
    for card in cards:
        case_id = card["case_id"]
        analysis = card["analysis"] or {}
        reference = expected.get(case_id, "—")
        route = card["route"] or "—"
        verdict = "" if route == reference else f" — РАСХОЖДЕНИЕ ({reference})"
        number = numbers.get(case_id, "—")
        lines.append(
            f"| {case_id} | {cell(order_cell(card))} | {deadline_cell(card)} | "
            f"{history_cell(card)} | "
            f"{cell(', '.join(analysis.get('policy_refs') or []) or '—')} | "
            f"{route} ({card['route_source'] or '—'}){verdict} | {reference} | "
            f"{cell('; '.join(decision_lines(card)) or 'нет')} | {card['state']} | {number} |"
        )
    lines += ["", "## По делам", ""]
    for card in cards:
        drafts = []
        if card["analysis"]:
            drafts = connection.execute(DRAFTS_SQL, (card["analysis"]["analysis_id"],)).fetchall()
        events = connection.execute(EVENTS_SQL, (card["case_id"],)).fetchall()
        lines += case_section(card, drafts, events, expected.get(card["case_id"], "—"))
    return lines


def history_cell(card: dict) -> str:
    """Записи истории по заказу или «не найдена»."""
    return ", ".join(record["record_id"] for record in card["history"]) or "не найдена"


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Экспорт verification-table.md из базы")
    parser.add_argument("--db", type=Path, default=db.DB_PATH, help="файл базы (по умолчанию — "
                        "рабочая data/runtime/dispatcher.db)")
    parser.add_argument("--out", type=Path, default=OUTPUT_FILE, help="файл таблицы "
                        "(по умолчанию — verification-table.md в корне проекта)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """Собирает таблицу из базы и записывает файл; возвращает код выхода."""
    args = parse_args(sys.argv[1:] if argv is None else argv)
    try:
        expected = json.loads(EXPECTED_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        print(f"Не читается эталон {EXPECTED_FILE.name}: {error}")
        return EXIT_ARGS
    if not args.db.is_file():  # без проверки sqlite создал бы пустой файл по этому пути
        print(f"Базы нет: {args.db}")
        return EXIT_ARGS
    try:
        connection = db.connect(args.db)
    except (RuntimeError, sqlite3.Error) as error:
        print(f"База не читается: {error}")
        return EXIT_ARGS
    secrets = audit.secret_values(config.load_settings()["LLM_API_KEY"])
    source = shown_path(args.db)
    with closing(connection):
        lines = build_report(connection, expected, source, db.now())
    args.out.parent.mkdir(parents=True, exist_ok=True)
    # Переводы строк — LF на любой системе: таблица в репозитории не должна
    # отличаться от платформы, на которой её экспортировали
    with args.out.open("w", encoding="utf-8", newline="\n") as output:
        output.write(audit.mask("\n".join(lines), secrets) + "\n")
    print(f"Таблица записана: {shown_path(args.out)} (база: {source}).")
    return EXIT_OK


def shown_path(path: Path) -> str:
    """Путь для вывода: относительно корня проекта, если файл внутри него."""
    return path.relative_to(ROOT).as_posix() if path.is_relative_to(ROOT) else path.as_posix()


if __name__ == "__main__":
    sys.exit(main())
