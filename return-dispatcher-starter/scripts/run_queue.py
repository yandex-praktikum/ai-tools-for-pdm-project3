"""Прогон очереди через агента и сверка маршрутов с эталоном (plan.md, фаза 4; T16).

Запуск из активированного окружения — вызывает настоящую модель и тратит токены:

    python scripts/run_queue.py                    все дела очереди
    python scripts/run_queue.py RC-6001 RC-6005    только указанные дела
    python scripts/run_queue.py --decide           решения менеджера после прогона

Каждое дело проходит тем же путём, что и кнопка «Провести анализ» на странице:
POST /api/cases/<id>/analyze из менеджерской сессии. Модель вызывает app/llm.py,
скрипт провайдера не касается. База — рабочая (data/runtime/dispatcher.db), журнал —
logs/app.log. Каждый прогон начинается со сброса базы (python -m app.seed --reset):
скрипт не запускается, если хоть одно из указанных дел не в OPEN.

Итог прогона — таблица по делам в консоли и отчёт logs/run_queue_report.md с шестью
пунктами плана по каждому делу (заказ, история, правила, маршрут, два текста, обещания).
Маршрут сравнивается с эталоном tests/expected_routes.json: его читает этот скрипт,
а не приложение (AGENTS.md, запрет 6).

Режим решений — после прогона, модель не вызывается и ключ не нужен:

    python scripts/run_queue.py --decide

Решения проходят тем же путём, что и кнопки страницы: POST /api/cases/<id>/decision
из менеджерской сессии. Правило одно для всей очереди, без номеров дел: рекомендация
агента подтверждается; дело, переданное менеджеру (состояние MANUAL_REVIEW),
переводится на «запросить информацию» — разрешение по нему не создаётся. Итог
сверяется с таблицей состояний plan.md 5.3 и пишется в logs/decisions_report.md.

Коды выхода: 0 — маршруты всех дел совпали с эталоном (в режиме --decide — все
решения записаны и статусы верны); 1 — есть расхождения; 2 — по какому-то делу модель
не ответила (состояние дела не изменилось, анализ можно повторить); 3 — не заполнен
.env; 4 — база не в стартовом состоянии или неверные аргументы.
"""

import json
import sys
from contextlib import closing
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))  # пакет app лежит в корне проекта, а не рядом со скриптом

from app import audit, config, db, state_machine  # noqa: E402
from app.rules import CATEGORY_RULES, load_rules  # noqa: E402
from app.seed import OPEN_STATE  # noqa: E402

EXPECTED_FILE = ROOT / "tests" / "expected_routes.json"
REPORT_FILE = ROOT / "logs" / "run_queue_report.md"
DECISION_REPORT_FILE = ROOT / "logs" / "decisions_report.md"
JOURNAL_FILE = ROOT / "logs" / "app.log"

EXIT_OK, EXIT_MISMATCH, EXIT_PROVIDER, EXIT_CONFIG, EXIT_ARGS = 0, 1, 2, 3, 4
MANAGER = "manager"
DECIDE = "--decide"
AWAITING_MANAGER = "AWAITING_MANAGER"
AUTHORIZED = "RETURN_AUTHORIZED"
APPROVE = "RECOMMEND_APPROVE"
CLARIFY = "NEED_MORE_INFORMATION"
MANUAL_REVIEW = "MANUAL_REVIEW"
# Решение по делу, переданному менеджеру: запросить информацию у клиента
MANUAL_CASE_COMMENT = (
    "Дело передано менеджеру: для решения нужна дополнительная информация, "
    "запрашиваем её у клиента. Разрешение не создаётся."
)
MANUAL_CASE_TEXT = (
    "Добрый день! Чтобы разобраться в вашем обращении, нам нужна дополнительная "
    "информация. Пожалуйста, ответьте на вопросы менеджера."
)
DECIDABLE_STATES = (AWAITING_MANAGER, MANUAL_REVIEW)


def parse_args(argv: list[str]) -> tuple[list[str], bool]:
    """Номера дел без повторов (без аргументов — вся очередь в порядке базы) и признак
    режима решений. --decide не сочетается с номерами дел: решения принимаются по всем
    делам, которые ждут менеджера."""
    decide = DECIDE in argv
    cases = [argument for argument in argv if argument != DECIDE]
    if decide and cases:
        raise ValueError("--decide не сочетается с номерами дел")
    if len(set(cases)) != len(cases):
        raise ValueError("номера дел повторяются")
    return cases, decide


def select_cases(connection, requested: list[str]) -> list[str]:
    """Дела прогона в порядке очереди; неизвестный номер — ошибка аргументов."""
    sql = "SELECT case_id FROM cases ORDER BY opened_at, case_id"
    known = [row["case_id"] for row in connection.execute(sql)]
    unknown = [case_id for case_id in requested if case_id not in known]
    if unknown:
        raise ValueError(f"в базе нет дел: {', '.join(unknown)}")
    return requested or known


def open_states(connection, case_ids: list[str]) -> dict[str, str]:
    """Состояния дел прогона — база должна быть стартовой."""
    sql = f"SELECT case_id, state FROM cases WHERE case_id IN ({','.join('?' * len(case_ids))})"
    return {row["case_id"]: row["state"] for row in connection.execute(sql, case_ids)}


def manager_session(client) -> dict:
    """Заголовок менеджерской сессии — как у страницы после переключателя «Менеджер»."""
    response = client.post("/api/session", json={"role": MANAGER})
    return {"X-Session-Id": response.get_json()["session_id"]}


def history_line(card: dict) -> str:
    """Пункт 2: найденная история или отметка «не найдена» — и как её оценил агент."""
    records = card["history"]
    if records:
        found = "; ".join(
            f"{record['record_id']} ({record['status']}, {record['reason_code'] or 'без кода'}, "
            f"{record['authorization_reference'] or 'без разрешения'})"
            for record in records
        )
    else:
        found = "не найдена"
    analysis = card["analysis"] or {}
    assessed = []
    if analysis.get("related_records"):
        assessed.append(f"связанные записи: {', '.join(analysis['related_records'])}")
    if analysis.get("duplicate_of"):
        assessed.append(f"повтор по {analysis['duplicate_of']}")
    assessed.append(f"та же причина: {'да' if analysis.get('same_reason') else 'нет'}")
    return found if not assessed else f"{found}. Оценка агента: {'; '.join(assessed)}"


def order_lines(card: dict) -> list[str]:
    """Пункт 1: заказ — товар, категория, цена, срок."""
    order, facts = card["order"], card["server_facts"]
    registry = load_rules()
    lines = []
    for item in order["items"]:
        rule_id = CATEGORY_RULES[item["category"]]
        lines.append(
            f"{item['name']} — {registry[rule_id]['title']} ({rule_id}), "
            f"{item['price_rub']} ₽"
        )
    lines.append(
        f"доставлен {order['delivered_at'][:10]}, крайний срок {facts['deadline_on']}, "
        f"{'срок истёк' if facts['deadline_expired'] else 'срок не истёк'}, "
        f"{'дорогой товар' if facts['high_value'] else 'товар недорогой'}"
    )
    return lines


def draft_line(card: dict, audience: str) -> str:
    """Черновик агента для адресата с его статусом; нет — почему нет."""
    for draft in card["drafts"]:
        if draft["audience"] == audience:
            return f"статус {draft['status']}\n\n{draft['body']}\n"
    return "нет — ответ модели не принят сервером\n"


def notes_lines(card: dict) -> list[str]:
    """Заметки менеджеру по делу: агента или служебная."""
    notes = [message for message in card["messages"] if message["kind"] == "manager_note"]
    return [f"«{note['subject']}» от {note['created_at']}\n\n{note['body']}\n" for note in notes]


def case_section(card: dict, expected: str) -> str:
    """Шесть пунктов плана (plan.md 6, фаза 4) по одному делу."""
    analysis = card["analysis"] or {}
    route = card["route"]
    verdict = "совпал с эталоном" if route == expected else f"РАСХОЖДЕНИЕ с эталоном {expected}"
    refs = ", ".join(analysis.get("policy_refs") or []) or "нет"
    customer_draft = next(
        (draft for draft in card["drafts"] if draft["audience"] == "customer"), None
    )
    if card["route_source"] == "model" and customer_draft and customer_draft["status"] == "draft":
        promises = "G9 пройдена, черновик сохранён со статусом draft"
    elif customer_draft and customer_draft["status"] == "discarded":
        promises = "G9 пройдена, но черновик отброшен сервером вместе с ответом модели"
    else:
        promises = "клиентского текста нет — ответ модели не принят"
    lines = [
        f"## {card['case_id']} — {route or 'маршрута нет'} ({verdict})",
        "",
        "1. Заказ " + card["order_number"] + ": " + "; ".join(order_lines(card)),
        "2. История: " + history_line(card),
        f"3. Правила: {refs}; правила категорий заказа в карточке: "
        + ", ".join(rule["id"] for rule in card["rules"]),
        f"4. Маршрут: {route}, источник {card['route_source']}"
        + (f", основание {card['override_reason']}" if card["override_reason"] else "")
        + f"; вызовов модели {analysis.get('attempts', 0)}, исход {analysis.get('outcome')}, "
        f"маршрут модели {analysis.get('model_route')}; причина: {analysis.get('reason_code')}"
        + f" — {analysis.get('reason_summary')}",
        "5. Клиентский черновик: " + draft_line(card, "customer"),
    ]
    lines += ["Заметка менеджеру: " + note for note in notes_lines(card)]
    lines += [f"6. Обещания результата в клиентском тексте: {promises} (текст — в п. 5).", ""]
    return "\n".join(lines)


def call_usage(case_ids: list[str], started: str) -> dict[str, dict]:
    """Время и токены вызовов по делам — из записей model_call журнала с момента запуска."""
    usage = {
        case_id: {"latency_s": 0.0, "calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
        for case_id in case_ids
    }
    if not JOURNAL_FILE.is_file():
        return usage
    with JOURNAL_FILE.open(encoding="utf-8") as journal:
        for line in journal:
            entry = json.loads(line)
            if entry.get("event") != "model_call" or entry.get("case_id") not in usage:
                continue
            if entry["ts"] < started:
                continue
            item, tokens = usage[entry["case_id"]], entry.get("usage") or {}
            item["calls"] += 1
            item["latency_s"] += entry.get("latency_s") or 0
            item["prompt_tokens"] += tokens.get("prompt_tokens") or 0
            item["completion_tokens"] += tokens.get("completion_tokens") or 0
    return usage


def summary_table(results: list[dict], expected: dict, usage: dict) -> list[str]:
    """Строки итоговой таблицы: дело, маршрут, эталон, исход, вызовы, время, токены."""
    rows = ["Дело         Маршрут               Эталон               Исход      Выз.  Время, с  "
            "Токены"]
    for item in results:
        case_id = item["case_id"]
        if item.get("error"):
            failure = f"СБОЙ       HTTP {item['status']}: {item['error']}"
            rows.append(f"{case_id}  —                     {expected[case_id]:<20} {failure}")
            continue
        card, stats = item["card"], usage.get(case_id, {})
        route = card["route"] or "—"
        mark = "  " if route == expected[case_id] else "!!"
        tokens = stats.get("prompt_tokens", 0) + stats.get("completion_tokens", 0)
        rows.append(
            f"{case_id}  {route:<20} {expected[case_id]:<20} "
            f"{card['analysis']['outcome']:<10} {stats.get('calls', 0)}     "
            f"{stats.get('latency_s', 0):>6}     {tokens:>6} {mark}"
        )
    return rows


def decidable_cases(connection) -> list[str]:
    """Дела, которые ждут решения менеджера, в порядке очереди."""
    sql = (
        f"SELECT case_id FROM cases WHERE state IN ({','.join('?' * len(DECIDABLE_STATES))}) "
        "ORDER BY opened_at, case_id"
    )
    return [row["case_id"] for row in connection.execute(sql, DECIDABLE_STATES)]


def decision_body(card: dict) -> dict:
    """Тело запроса decision по правилу режима: подтверждение рекомендации либо
    «запросить информацию» по делу, переданному менеджеру."""
    if card["state"] == AWAITING_MANAGER:
        return {"route": card["route"], "comment": "", "customer_text": ""}
    return {"route": CLARIFY, "comment": MANUAL_CASE_COMMENT, "customer_text": MANUAL_CASE_TEXT}


CASES_IN = "case_id IN ({placeholders})"


def decision_outcomes(connection, case_ids: list[str]) -> dict[str, dict]:
    """Итог по каждому делу из базы (только чтение): решение, состояние, разрешение."""
    where = CASES_IN.format(placeholders=",".join("?" * len(case_ids)))
    outcome = {
        row["case_id"]: {"state": row["state"], "kind": None, "final_route": None, "number": None}
        for row in connection.execute(f"SELECT case_id, state FROM cases WHERE {where}", case_ids)
    }
    decisions = connection.execute(
        f"SELECT case_id, kind, final_route FROM manager_decisions WHERE {where}", case_ids
    )
    for row in decisions:
        outcome[row["case_id"]].update(kind=row["kind"], final_route=row["final_route"])
    numbers = connection.execute(
        "SELECT case_id, authorization_number FROM return_authorizations "
        f"WHERE {where}",
        case_ids,
    )
    for row in numbers:
        outcome[row["case_id"]]["number"] = row["authorization_number"]
    return outcome


def decision_verdicts(
    results: list[dict], outcome: dict[str, dict], expected: dict
) -> dict[str, str]:
    """Расхождение каждого дела с таблицей состояний 5.3 (пустая строка — верно)."""
    verdicts = {}
    for item in results:
        case_id = item["case_id"]
        final = outcome[case_id]
        problems = []
        if item.get("error") or final["kind"] is None:
            problems.append("решение не записано")
        else:
            # Тот же переход, что в таблице 5.3: из состояния до решения по его итогу
            target = state_machine.target_state(
                item["from_state"], "decision", final["final_route"]
            )
            if final["state"] != target:
                problems.append(f"состояние {final['state']}, ожидается {target}")
        authorized = final["state"] == AUTHORIZED
        if authorized != bool(final["number"]):
            problems.append(
                "разрешение не создано" if authorized else "лишнее разрешение " + final["number"]
            )
        if bool(final["number"]) != (expected.get(case_id) == APPROVE):
            problems.append("разрешение есть не у дел с эталонным одобрением")
        verdicts[case_id] = "; ".join(problems)
    return verdicts


def decision_table(results: list[dict], outcome: dict, verdicts: dict) -> list[str]:
    """Строки таблицы решений: дело, рекомендация, решение, итог, состояние, разрешение."""
    rows = ["Дело         Рекомендация          Решение    Итог                 "
            "Состояние             Разрешение"]
    for item in results:
        case_id = item["case_id"]
        if item.get("error"):
            rows.append(f"{case_id}  ОШИБКА HTTP {item['status']}: {item['error']}")
            continue
        final = outcome[case_id]
        number = final["number"] or "—"
        mark = "  " if not verdicts[case_id] else "!! " + verdicts[case_id]
        rows.append(
            f"{case_id}  {item['route']:<20} {final['kind'] or '—':<10} "
            f"{final['final_route'] or '—':<20} {final['state']:<20} {number:<10} {mark}"
        )
    return rows


def decide(application) -> int:
    """Режим решений: по всем делам, которые ждут менеджера; возвращает код выхода."""
    print("Решения менеджера по очереди.")
    secrets = audit.secret_values(application.config["LLM_API_KEY"])

    def show(text: str) -> None:
        print(audit.mask(text, secrets), flush=True)

    client = application.test_client()
    with closing(db.connect(application.config["DB_PATH"])) as connection:
        selected = decidable_cases(connection)
        if not selected:
            show("Нет дел в состоянии AWAITING_MANAGER или MANUAL_REVIEW: решать нечего.")
            return EXIT_ARGS
        expected = json.loads(EXPECTED_FILE.read_text(encoding="utf-8"))
        show(f"Дел с решением: {len(selected)}.")
        headers = manager_session(client)
        results = []
        for case_id in selected:
            card = client.get(f"/api/cases/{case_id}", headers=headers).get_json()
            response = client.post(
                f"/api/cases/{case_id}/decision", json=decision_body(card), headers=headers
            )
            if response.status_code != 200:
                body = response.get_json() or {}
                results.append(
                    {
                        "case_id": case_id,
                        "status": response.status_code,
                        "error": body.get("error"),
                        "from_state": card["state"],
                    }
                )
                show(f"{case_id}: решение не записано — HTTP {response.status_code}")
                continue
            results.append(
                {"case_id": case_id, "route": card["route"], "from_state": card["state"]}
            )
        outcome = decision_outcomes(connection, selected)
    verdicts = decision_verdicts(results, outcome, expected)
    table = decision_table(results, outcome, verdicts)
    report = ["# Отчёт решений менеджера", "", *table, ""]
    report.append(
        "Разрешений выдано: "
        + str(sum(1 for item in outcome.values() if item["number"]))
        + ". Правило режима: рекомендация подтверждается; дела в MANUAL_REVIEW переведены "
        "на «запросить информацию»."
    )
    DECISION_REPORT_FILE.write_text(
        audit.mask("\n".join(report), secrets) + "\n", encoding="utf-8"
    )
    for line in table:
        show(line)
    failed = [item for item in results if item.get("error")]
    mismatched = [case_id for case_id, verdict in verdicts.items() if verdict]
    show(
        f"Решений записано: {len(results) - len(failed)} из {len(results)}; расхождений с "
        f"таблицей состояний: {len(mismatched)}. Отчёт: logs/{DECISION_REPORT_FILE.name}."
    )
    return EXIT_OK if not failed and not mismatched else EXIT_MISMATCH


def main(argv: list[str] | None = None) -> int:
    """Прогон очереди или режим решений; возвращает код выхода."""
    argv = sys.argv[1:] if argv is None else argv
    try:
        requested, decision_mode = parse_args(argv)
    except ValueError as error:
        print(f"Неверные аргументы: {error}")
        return EXIT_ARGS

    from app import create_app

    if decision_mode:
        return decide(create_app())

    print("Прогон очереди через агента.")

    # Ключ не печатается: всё, что скрипт выводит и пишет в отчёт, маскируется
    app = config.load_settings()
    if not app["LLM_API_KEY"]:
        print("Модель не подключена: в .env не заполнен LLM_API_KEY.")
        return EXIT_CONFIG

    application = create_app()
    secrets = audit.secret_values(application.config["LLM_API_KEY"])

    def show(text: str) -> None:
        print(audit.mask(text, secrets), flush=True)

    with closing(db.connect(application.config["DB_PATH"])) as connection:
        try:
            selected = select_cases(connection, requested)
        except ValueError as error:
            show(f"Неверные аргументы: {error}")
            return EXIT_ARGS
        states = open_states(connection, selected)
    not_open = sorted(case_id for case_id, state in states.items() if state != OPEN_STATE)
    if not_open:
        listed = ", ".join(not_open)
        show(
            "База не в стартовом состоянии: дела не в OPEN — " + listed + ". "
            "Сбросьте базу командой python -m app.seed --reset и повторите прогон."
        )
        return EXIT_ARGS

    expected = json.loads(EXPECTED_FILE.read_text(encoding="utf-8"))
    show(f"Дел в прогоне: {len(selected)}. Модель: {application.config['LLM_MODEL']}.")

    client = application.test_client()
    headers = manager_session(client)
    started = db.now()
    results = []
    for case_id in selected:
        show(f"{case_id}: анализ…")
        response = client.post(f"/api/cases/{case_id}/analyze", headers=headers)
        body = response.get_json() or {}
        if response.status_code != 200:
            results.append({"case_id": case_id, "status": response.status_code,
                            "error": body.get("error", "")})
            show(f"{case_id}: модель не ответила — HTTP {response.status_code}, "
                 f"{body.get('error', '')}")
            continue
        results.append({"case_id": case_id, "card": body})

    usage = call_usage(selected, started)
    report = ["# Отчёт прогона очереди", "",
              f"Модель: {application.config['LLM_MODEL']}; запущен {started}.", ""]
    report += summary_table(results, expected, usage)
    for item in results:
        if item.get("card"):
            report += ["", case_section(item["card"], expected[item["case_id"]])]
    REPORT_FILE.parent.mkdir(parents=True, exist_ok=True)
    REPORT_FILE.write_text(audit.mask("\n".join(report), secrets) + "\n", encoding="utf-8")

    for line in summary_table(results, expected, usage):
        show(line)
    matched = sum(
        1
        for item in results
        if item.get("card") and item["card"]["route"] == expected[item["case_id"]]
    )
    failed = [item for item in results if item.get("error")]
    show(f"Совпало с эталоном: {matched} из {len(results)}. Отчёт: logs/{REPORT_FILE.name}.")
    if failed:
        return EXIT_PROVIDER
    return EXIT_OK if matched == len(results) else EXIT_MISMATCH


if __name__ == "__main__":
    sys.exit(main())
