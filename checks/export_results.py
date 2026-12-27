"""Export the observed routes, drafts and decisions from the configured SQLite database."""
import argparse
import json
from pathlib import Path

from app import create_app

ROOT = Path(__file__).resolve().parents[1]
EXPECTED_PATH = Path(__file__).with_name("expected-routes.json")


def cell(value):
    return str(value).replace("|", r"\|").replace("\n", "<br>")


def fact_summary(analysis):
    preferred = ("reason", "damage", "external", "worn", "paired", "condition", "installed", "protected", "complete")
    quotes = dict.fromkeys(analysis["facts"][field]["quote"] for field in preferred if field in analysis["facts"])
    facts = " / ".join(f"«{quote}»" for quote in list(quotes)[:2])
    return facts or "В письме нет фактов о причине или состоянии товара."


def export(destination):
    expected = json.loads(EXPECTED_PATH.read_text(encoding="utf-8"))
    app = create_app()
    manager = app.test_client()
    manager.post("/api/session", json={"role": "manager"})
    records = manager.get("/api/cases").get_json()
    details = [manager.get(f"/api/cases/{record['id']}").get_json() for record in records]
    result = []
    matches = 0
    sources = {}
    note_fallbacks = []
    for case in details:
        analysis = case["analysis"]
        if not analysis:
            continue
        case_id = case["id"]
        reference = case["authorization"]["reference"] if case["authorization"] else "—"
        expected_route = expected.get(case_id, "—")
        matched = analysis["route"] == expected_route
        matches += matched
        source = analysis["source"]
        sources[source] = sources.get(source, 0) + 1
        context = f"{case['order_number']} · " + ", ".join(item["line_id"] for item in analysis["items"])
        context += f" · {analysis['days']} дн." if analysis["days"] is not None else ""
        history = ", ".join(analysis["history_ids"]) or "нет записей"
        origin = analysis.get("provider", source)
        if source == "model_rejected":
            origin += f" · серверный результат ({analysis['model_check']})"
        elif analysis["model_check"] == "accepted_with_note_fallback":
            origin += " · заметка по правилам сервера"
            note_fallbacks.append(case_id)
        actual = f"{analysis['route']}<br>{'Совпало' if matched else 'Расхождение'}<br>{origin}"
        result.append([
            case_id, context, f"{fact_summary(analysis)}<br>История: {history}",
            ", ".join(analysis["rule_ids"]), expected_route, actual,
            analysis["client_draft"], analysis["manager_draft"],
            f"{case['state']}<br>{case['decision'] or 'Ожидает менеджера'}<br>{reference}",
        ])

    labels = {"offline": "локальный серверный разбор", "openai": "предложение OpenAI прошло проверку",
              "yandex": "предложение YandexGPT прошло проверку",
              "model_rejected": "предложение OpenAI отклонено, сохранён серверный результат"}
    source_text = ", ".join(f"{labels[key]} — {count}" for key, count in sorted(sources.items())) or "результатов пока нет"
    permits = sum(case["authorization"] is not None for case in details)
    demo = any(event["actor"] == "demo_manager" for case in details for event in case["audit"])
    method = (
        "Часть решений подтверждена командой учебного прогона. Журнал помечает эти действия ролью demo_manager."
        if demo else "Таблица отражает текущие решения менеджера из SQLite."
    )
    note_summary = (f" В делах {', '.join(note_fallbacks)} заметку заменило пояснение сервера."
                    if note_fallbacks else "")
    lines = [
        "# Результаты обработки обращений", "",
        f"Обработано {len(result)} из {len(expected)} дел. С эталоном совпало {matches} из {len(expected)}. "
        f"Учебных разрешений в базе — {permits}.",
        "",
        f"Источник результатов — {source_text}.{note_summary} {method}",
        "",
        "| Дело | Заказ · позиции · срок | Факты и история | Правила | Эталон | Маршрут агента | Черновик для клиента | Заметка менеджеру | Состояние / решение / разрешение |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
        *("| " + " | ".join(cell(value) for value in row) + " |" for row in result),
        "",
    ]
    destination.write_text("\n".join(lines), encoding="utf-8")
    print(f"{matches}/{len(expected)} · {destination}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / "case-results.md")
    export(parser.parse_args().output)
