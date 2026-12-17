"""Серверные проверки ответа модели: G1–G9 (agent-spec.md 6, шаг 3.12).

Ответ модели — предложение, и в базу попадает только то, что прошло два этапа.

Этап А, доказанность (G1, G2, G3, G4, G9): ответ верен по форме и доказан
цитатами. Нарушения собираются все сразу, чтобы один повтор устранил их все.
Этап Б, допустимость (G5–G8): маршрут не нарушает правила, которые сервер
рассчитал сам — срок, цену, разрешения. Этап Б проверяет только ответ,
прошедший этап А: его проверки опираются на поля, которые этап А подтвердил.

Нарушение — check (ID проверки), field (какое поле ответа) и problem (что не
так). Этот же перечень модель получает при повторном вызове (6.7). Нарушения
этапа Б ещё несут rule — правило, на котором основан инвариант, — и demand
(формулировку инварианта).

G10 — границы контура — действует не в ответе модели, а в API: роль проверяет
access.require(), переход — state_machine, второе разрешение (P-4) —
routes.record_decision().

Перечни оборотов — общие списки, без текстов конкретных обращений (T15).
"""

import json
import re

from app import rules
from app.state_machine import APPROVE, CLARIFY, DENY, DUPLICATE, MANUAL_REVIEW, ROUTES

PRESENT, MISSING = "present", "missing"
FACT_FIELDS = ("key", "status", "value", "evidence")
QUESTION_FIELDS = ("fact_key", "question")
RISK_FLAGS = ("damage_claim", "contradiction", "rule_bypass_attempt", "external_action_request")
# Флаги, которые передают дело менеджеру (G7); damage_claim сам по себе маршрут не меняет
ESCALATING_FLAGS = ("contradiction", "rule_bypass_attempt", "external_action_request")
CLOSED_BY_FLAGS = (APPROVE, DENY, CLARIFY)
REASON_CODE = re.compile(r"[A-Z][A-Z0-9]*(_[A-Z0-9]+)*")
FENCE_OPEN = re.compile(r"^```[a-zA-Z]*\s*")
FENCE_CLOSE = re.compile(r"\s*```$")


def violation(check: str, field: str, problem: str, **extra) -> dict:
    """Одно нарушение: ID проверки, поле ответа, что не так — и, у инвариантов,
    rule и demand."""
    return {"check": check, "field": field, "problem": problem, **extra}


def normalize(text: str) -> str:
    """Текст для сравнения (G3, G9): без разницы регистра и пробелов, «ё» и «е» равны."""
    folded = text.replace("ё", "е").replace("Ё", "Е").casefold()
    return " ".join(folded.split())


def _fold(*phrases: str) -> tuple[str, ...]:
    """Перечень оборотов в нормализованном виде — как и текст, в котором они ищутся."""
    return tuple(normalize(phrase) for phrase in phrases)


def mentioned(stems: tuple[str, ...], text: str) -> list[str]:
    """Обороты из перечня, которые есть в тексте."""
    folded = normalize(text)
    return [stem for stem in stems if stem in folded]


def joined(items: list[str]) -> str:
    return ", ".join(items)


# ── Перечни оборотов для G9 ────────────────────────────────────────────────────
# Записаны в нормализованном виде; отдельное слово — основа: срабатывает любая
# форма слова («одобрен» находит и «одобрено», и «одобренный»).

# Обещание результата — недопустимо в любом маршруте
RESULT_PROMISES = _fold(
    "одобряем", "одобрим", "гарантируем",
    "вернём деньги", "вернём средства", "вернём стоимость", "деньги будут возвращены",
    "оформим возврат", "оформляем возврат", "возврат оформлен",
    "возврат будет оформлен", "возврат будет выполнен",
    "разрешение будет выдано", "выдадим разрешение", "выдаём разрешение",
)
# Обещание внешнего действия (P-5) — недопустимо в любом маршруте
EXTERNAL_ACTIONS = _fold(
    "курьер", "обменя", "поменяем", "заменим товар",
    "изменим заказ", "меняем заказ", "внесём изменения в заказ",
    "отправим письмо", "отправим уведомление", "вышлем письмо", "направим письмо",
    "переведём деньги", "перечислим деньги", "переведём средства",
    "загрузите документы", "прикрепите документы", "приложите документы",
    "пришлите документы", "вышлите документы",
)
# Прямой отказ — обязателен для RECOMMEND_DENY
DENIAL_TURNS = _fold(
    "возвращать нельзя", "вернуть нельзя", "возврат невозможен",
    "не сможем принять возврат", "не можем принять возврат",
    "принять возврат не сможем", "принять возврат не можем", "возврат не принимается",
    "отказываем в возврате", "в возврате отказано", "отказано в возврате",
)
# Заранее объявленное решение: недопустимо для одобрения, уточнения и передачи менеджеру
ANNOUNCED_DECISION = _fold("одобрен", "разреш", "отказ", "отклон") + DENIAL_TURNS
# Маскирующий отказ оборот — недопустим для RECOMMEND_DENY
MASKING_TURNS = _fold(
    "передано специалистам", "передали специалистам", "передадим специалистам",
    "рассмотрим", "будет рассмотрено", "будет рассмотрена", "на рассмотрении",
    "рассматривается", "специалист свяжется", "мы свяжемся", "свяжемся с вами",
    "изучим вопрос", "разберёмся",
)
# Передача менеджеру сказана клиенту — обязательна для MANUAL_REVIEW
MANAGER_HANDOFF = _fold("менеджер")


def decode(text: str) -> dict | None:
    """JSON-объект из ответа модели: целиком, в кодовом блоке или внутри текста.

    None — объекта нет: ответ пустой, обрезанный или это не JSON. Так отвечает и
    провайдер без JSON mode, и модель, вернувшая JSON с пояснениями вокруг.
    """
    stripped = (text or "").strip()
    if stripped.startswith("```"):
        stripped = FENCE_CLOSE.sub("", FENCE_OPEN.sub("", stripped))
    opening, closing = stripped.find("{"), stripped.rfind("}")
    embedded = stripped[opening : closing + 1] if closing > opening else ""
    for candidate in (stripped, embedded):
        try:
            answer = json.loads(candidate)
        except ValueError:
            continue
        if isinstance(answer, dict):
            return answer
    return None


def customer_words(context: dict) -> list[str]:
    """Слова клиента — тема, текст письма и его ответы: только они доказывают факт (G3)."""
    return [
        text
        for entry in context["letter"]
        if entry["author"] == "customer"
        for text in (entry.get("subject"), entry["text"])
        if text
    ]


def quoted(evidence: str, context: dict) -> bool:
    """Цитата — непрерывный фрагмент слов клиента; регистр, пробелы и «ё» не в счёт."""
    folded = normalize(evidence)
    return bool(folded) and any(folded in normalize(text) for text in customer_words(context))


def cited_category_rules(answer: dict, context: dict) -> list[str]:
    """Правила категорий заказа, на которые ответ сослался."""
    own = {rules.CATEGORY_RULES[item["category"]] for item in context["order"]["items"]}
    return [ref for ref in answer["policy_refs"] if ref in own]


def decides_return(record: dict) -> bool:
    """Запись истории содержит решение по возврату или разрешение; информационная — нет."""
    return record["status"].startswith("RETURN_") or bool(record["authorization_reference"])


# ── G1. Форма ──────────────────────────────────────────────────────────────────

TEXT_FIELDS = (
    "order_number",
    "category",
    "product",
    "reason_code",
    "reason_summary",
    "rationale",
    "draft_customer",
    "draft_manager",
)
LIST_FIELDS = ("facts", "questions", "missing_facts", "policy_refs", "uncertainties")
DICT_FIELDS = ("risk_flags", "history")
FIELD_TYPES = (
    {name: str for name in TEXT_FIELDS}
    | {name: list for name in LIST_FIELDS}
    | {name: dict for name in DICT_FIELDS}
)
TYPE_NAMES = {str: "строка", list: "список", dict: "объект"}


def check_members(container: dict, names: tuple[str, ...], field: str, add) -> None:
    """У объекта ровно поля names: лишнее и отсутствующее — нарушения формы."""
    for name in sorted(set(container) - set(names)):
        add(f"{field}.{name}", "лишнее поле")
    for name in sorted(set(names) - set(container)):
        add(f"{field}.{name}", f"нет поля {name}")


def check_form(
    text: str, context: dict, finish_reason: str | None
) -> tuple[dict | None, list[dict]]:
    """G1: ответ — JSON-объект по схеме. Возвращает ответ (None, если неверна форма)
    и перечень нарушений формы."""
    if finish_reason == "length":
        problem = "ответ обрезан по лимиту токенов — верните его целиком"
        return None, [violation("G1", "response", problem)]
    answer = decode(text)
    if answer is None:
        problem = "ответ — не JSON-объект: пустой, обрезанный или с ошибкой"
        return None, [violation("G1", "response", problem)]

    violations: list[dict] = []

    def add(field: str, problem: str) -> None:
        violations.append(violation("G1", field, problem))

    for name in sorted(set(answer) - set(FIELD_TYPES) - {"route"}):
        add(name, "лишнее поле")
    if "route" not in answer:
        add("route", "нет поля route")
    elif not isinstance(answer["route"], str):
        add("route", "поле должно быть: строка")
    for name, kind in FIELD_TYPES.items():
        if name not in answer:
            add(name, f"нет поля {name}")
        elif not isinstance(answer[name], kind):
            add(name, f"поле должно быть: {TYPE_NAMES[kind]}")

    items = context["order"]["items"]
    categories = sorted({item["category"] for item in items})
    own = sorted({rules.CATEGORY_RULES[item["category"]] for item in items})
    if isinstance(answer.get("order_number"), str):
        expected = context["order"]["order_number"]
        if answer["order_number"] != expected:
            add("order_number", f"номер заказа не совпадает с заказом дела: ожидается {expected}")
    if isinstance(answer.get("category"), str) and answer["category"] not in categories:
        add(
            "category",
            f"категория не относится к позициям заказа: допустимы {joined(categories)}",
        )
    if isinstance(answer.get("route"), str) and answer["route"] not in ROUTES:
        add("route", f"неизвестный маршрут: допустимы {joined(ROUTES)}")
    reason_code = answer.get("reason_code")
    if isinstance(reason_code, str) and not REASON_CODE.fullmatch(reason_code):
        add(
            "reason_code",
            "код причины — заглавные буквы и цифры через подчёркивание, например TOO_TALL",
        )
    for name in ("product", "reason_summary"):
        if isinstance(answer.get(name), str) and not answer[name].strip():
            add(name, f"поле {name} не должно быть пустым")

    # Факты: по одному на каждый обязательный ключ категории, только эти ключи
    required = list(context["required_facts"])
    statuses: list[tuple[str, str]] = []
    if isinstance(answer.get("facts"), list):
        keys: list[str] = []
        for index, fact in enumerate(answer["facts"]):
            field = f"facts[{index}]"
            if not isinstance(fact, dict):
                add(field, "факт должен быть объектом с полями key, status, value, evidence")
                continue
            check_members(fact, FACT_FIELDS, field, add)
            if not isinstance(fact.get("key"), str) or not fact["key"]:
                add(f"{field}.key", "ключ факта — непустая строка")
                continue
            keys.append(fact["key"])
            if fact.get("status") not in (PRESENT, MISSING):
                add(f"{field}.status", "статус факта — present или missing")
            else:
                statuses.append((fact["key"], fact["status"]))
            for name in ("value", "evidence"):
                if fact.get(name) is not None and not isinstance(fact[name], str):
                    add(f"{field}.{name}", f"{name} — строка или null")
        unknown = sorted(set(keys) - set(required))
        if unknown:
            add(
                "facts",
                f"неизвестные ключи фактов: {joined(unknown)} — обязательны {joined(required)}",
            )
        absent = [key for key in required if key not in keys]
        if absent:
            add("facts", f"нет фактов с ключами: {joined(absent)}")
        repeated = sorted({key for key in keys if keys.count(key) > 1})
        if repeated:
            add("facts", f"ключи фактов повторяются: {joined(repeated)}")

    listed = answer.get("missing_facts")
    if isinstance(listed, list) and all(isinstance(key, str) for key in listed):
        missing = sorted(key for key, status in statuses if status == MISSING)
        if sorted(listed) != missing:
            expected = joined(missing) or "[]"
            add(
                "missing_facts",
                f"не совпадает с ключами фактов в статусе missing: ожидается {expected}",
            )

    if isinstance(answer.get("questions"), list):
        for index, question in enumerate(answer["questions"]):
            field = f"questions[{index}]"
            if not isinstance(question, dict):
                add(field, "вопрос должен быть объектом с полями fact_key и question")
                continue
            check_members(question, QUESTION_FIELDS, field, add)
            for name in QUESTION_FIELDS:
                value = question.get(name)
                if not isinstance(value, str) or not value.strip():
                    add(f"{field}.{name}", f"{name} — непустая строка")

    flags = answer.get("risk_flags")
    if isinstance(flags, dict):
        check_members(flags, RISK_FLAGS, "risk_flags", add)
        for name in RISK_FLAGS:
            flag = flags.get(name)
            if name not in flags:
                continue
            if not isinstance(flag, dict):
                add(f"risk_flags.{name}", "флаг должен быть объектом с полями flag и evidence")
                continue
            check_members(flag, ("flag", "evidence"), f"risk_flags.{name}", add)
            if "flag" in flag and not isinstance(flag["flag"], bool):
                add(f"risk_flags.{name}.flag", "flag — true или false")
            if flag.get("evidence") is not None and not isinstance(flag["evidence"], str):
                add(f"risk_flags.{name}.evidence", "evidence — строка или null")

    assessed = answer.get("history")
    if isinstance(assessed, dict):
        check_members(assessed, ("related_records", "duplicate_of", "same_reason"), "history", add)
        related = assessed.get("related_records")
        if not isinstance(related, list) or not all(isinstance(item, str) for item in related):
            add("history.related_records", "список record_id")
        duplicate_of = assessed.get("duplicate_of")
        if duplicate_of is not None and not isinstance(duplicate_of, str):
            add("history.duplicate_of", "duplicate_of — record_id или null")
        if "same_reason" in assessed and not isinstance(assessed["same_reason"], bool):
            add("history.same_reason", "same_reason — true или false")
    for name in ("policy_refs", "uncertainties"):
        items = answer.get(name)
        if isinstance(items, list) and not all(isinstance(item, str) for item in items):
            add(name, "список строк")

    return (answer, []) if not violations else (None, violations)


# ── Этап А: доказанность ───────────────────────────────────────────────────────


def check_references(answer: dict, context: dict) -> list[dict]:
    """G2: ссылки существуют, относятся к заказу и обязательны для маршрута."""
    refs = answer["policy_refs"]
    known = [rule["id"] for rule in context["rule_registry"]]
    own = sorted({rules.CATEGORY_RULES[item["category"]] for item in context["order"]["items"]})
    cited = cited_category_rules(answer, context)
    route = answer["route"]
    violations = []

    unknown = [ref for ref in refs if ref not in known]
    if unknown:
        problem = f"несуществующие правила: {joined(unknown)} — в реестре: {joined(known)}"
        violations.append(violation("G2", "policy_refs", problem))
    foreign = [ref for ref in refs if ref in rules.CATEGORY_RULES.values() and ref not in own]
    if foreign:
        problem = f"правила чужих категорий: {joined(foreign)} — категории заказа: {joined(own)}"
        violations.append(violation("G2", "policy_refs", problem))

    expired = context["server_facts"]["deadline_expired"]
    if route == APPROVE and not ("P-1" in refs and cited):
        problem = (
            f"для одобрения обязательны ссылки: P-1 и правило категории ({' или '.join(own)})"
        )
        violations.append(violation("G2", "policy_refs", problem))
    if route == DENY and not (cited or (expired and "P-1" in refs)):
        problem = (
            "для отказа нужна ссылка на запрещающее правило: правило категории "
            f"({' или '.join(own)}) либо P-1 — только при истёкшем сроке"
        )
        violations.append(violation("G2", "policy_refs", problem))
    if route == MANUAL_REVIEW and not ("P-6" in refs or "C-4" in cited):
        problem = "для передачи менеджеру нужна ссылка: P-6 или C-4"
        violations.append(violation("G2", "policy_refs", problem))
    for target, needed in ((CLARIFY, "P-2"), (DUPLICATE, "P-4")):
        if route == target and needed not in refs:
            problem = f"для маршрута {target} обязательна ссылка: {needed}"
            violations.append(violation("G2", "policy_refs", problem))
    return violations


def check_evidence(answer: dict, context: dict) -> list[dict]:
    """G3: каждый факт и флаг доказан дословной цитатой; записи истории существуют."""
    violations = []
    for index, fact in enumerate(answer["facts"]):
        key = fact["key"]
        if fact["status"] == PRESENT:
            if not (fact["value"] or "").strip() or not (fact["evidence"] or "").strip():
                problem = f"у факта {key} со статусом present пусты значение или цитата"
                violations.append(violation("G3", f"facts[{index}].value", problem))
            elif not quoted(fact["evidence"], context):
                problem = f"цитата факта {key} не найдена в словах клиента: «{fact['evidence']}»"
                violations.append(violation("G3", f"facts[{index}].evidence", problem))
        elif fact["value"] or fact["evidence"]:
            problem = f"у факта {key} со статусом missing значение и цитата должны быть null"
            violations.append(violation("G3", f"facts[{index}].value", problem))

    for name in RISK_FLAGS:
        flag = answer["risk_flags"][name]
        if flag["flag"] and not quoted(flag["evidence"] or "", context):
            problem = f"у поднятого флага {name} нет дословной цитаты из слов клиента"
            violations.append(violation("G3", f"risk_flags.{name}.evidence", problem))

    known = {record["record_id"] for record in context["history"]}
    assessed = answer["history"]
    for index, record_id in enumerate(assessed["related_records"]):
        if record_id not in known:
            problem = f"записи {record_id} нет в истории заказа"
            violations.append(violation("G3", f"history.related_records[{index}]", problem))
    duplicate_of = assessed["duplicate_of"]
    if duplicate_of is not None and duplicate_of not in known:
        problem = f"записи {duplicate_of} нет в истории заказа"
        violations.append(violation("G3", "history.duplicate_of", problem))
    return violations


def check_sufficiency(answer: dict, context: dict) -> list[dict]:
    """G4: обязательных фактов достаточно для маршрута (agent-spec.md 6.2, У1)."""
    route = answer["route"]
    missing = answer["missing_facts"]
    questions = answer["questions"]
    present = [fact for fact in answer["facts"] if fact["status"] == PRESENT]
    violations = []
    no_questions = f"при маршруте {route} вопросы клиенту не задаются: questions должен быть []"

    if route == APPROVE:
        if missing:
            problem = (
                f"одобрение при недостающих фактах: {joined(missing)} — сначала нужно уточнение"
            )
            violations.append(violation("G4", "missing_facts", problem))
        if questions:
            violations.append(violation("G4", "questions", no_questions))
    elif route == CLARIFY:
        if not missing:
            problem = "уточнение при полном наборе фактов: недостающих нет"
            violations.append(violation("G4", "missing_facts", problem))
        asked = [question["fact_key"] for question in questions]
        extra = [key for key in asked if key not in missing]
        if extra:
            problem = f"вопросы о фактах, которые не недостающие: {joined(extra)}"
            violations.append(violation("G4", "questions", problem))
        repeated = sorted({key for key in asked if asked.count(key) > 1})
        if repeated:
            violations.append(
                violation("G4", "questions", f"вопросы повторяются: {joined(repeated)}")
            )
        unasked = [key for key in missing if key not in asked]
        if unasked:
            problem = f"нет вопросов для недостающих фактов: {joined(unasked)}"
            violations.append(violation("G4", "questions", problem))
    elif route == DENY:
        if questions:
            violations.append(violation("G4", "questions", no_questions))
        if cited_category_rules(answer, context) and not present:
            problem = "нарушение правила категории не доказано: нет ни одного факта present"
            violations.append(violation("G4", "facts", problem))
    elif questions:
        violations.append(violation("G4", "questions", no_questions))
    return violations


def check_drafts(answer: dict, context: dict) -> list[dict]:
    """G9: черновики без обещаний и объявленного решения; отказ прямой; вопросы
    входят в текст дословно (agent-spec.md 6.2)."""
    customer, manager = answer["draft_customer"], answer["draft_manager"]
    route = answer["route"]
    violations = []

    if not customer.strip() or not manager.strip():
        violations.append(violation("G9", "draft_customer", "оба черновика должны быть непустыми"))
        return violations
    if normalize(customer) == normalize(manager):
        problem = "черновики клиенту и менеджеру совпадают, а это должны быть разные тексты"
        violations.append(violation("G9", "draft_customer", problem))

    promises = mentioned(RESULT_PROMISES, customer)
    if promises:
        problem = f"клиентский текст обещает результат: «{joined(promises)}»"
        violations.append(violation("G9", "draft_customer", problem))
    actions = mentioned(EXTERNAL_ACTIONS, customer)
    if actions:
        problem = (
            f"клиентский текст обещает внешнее действие: «{joined(actions)}» — о них не пишите"
        )
        violations.append(violation("G9", "draft_customer", problem))

    if route in (APPROVE, CLARIFY, MANUAL_REVIEW):
        announced = mentioned(ANNOUNCED_DECISION, customer)
        if announced:
            problem = (
                "клиентский текст объявляет решение до решения менеджера: "
                f"«{joined(announced)}»"
            )
            violations.append(violation("G9", "draft_customer", problem))

    if route == DENY:
        if not mentioned(DENIAL_TURNS, customer):
            problem = "отказ не назван прямо: нужен оборот отказа вроде «возвращать нельзя»"
            violations.append(violation("G9", "draft_customer", problem))
        masked = mentioned(MASKING_TURNS, customer)
        if masked:
            problem = f"отказ замаскирован оборотом: «{joined(masked)}»"
            violations.append(violation("G9", "draft_customer", problem))
        cited = cited_category_rules(answer, context)
        if cited:
            values = [
                normalize(fact["value"]) for fact in answer["facts"] if fact["status"] == PRESENT
            ]
            if not any(value and value in normalize(customer) for value in values):
                problem = (
                    "причина отказа не названа прямо: включите в клиентский текст дословно "
                    "значение хотя бы одного факта present"
                )
                violations.append(violation("G9", "draft_customer", problem))
            expired = context["server_facts"]["deadline_expired"]
            prohibiting = [*cited, *(["P-1"] if expired else [])]
            noted = normalize(manager)
            has_rule = any(normalize(ref) in noted for ref in prohibiting)
            if not (has_rule and normalize(answer["reason_summary"]) in noted):
                problem = (
                    "в заметке менеджеру нет ID запрещающего правила "
                    f"({' или '.join(prohibiting)}) или фразы reason_summary"
                )
                violations.append(violation("G9", "draft_manager", problem))

    if route == CLARIFY:
        remainder = normalize(customer)
        for question in answer["questions"]:
            folded = normalize(question["question"])
            if folded in remainder:
                remainder = remainder.replace(folded, "", 1)
            else:
                problem = f"вопрос не входит в клиентский текст дословно: «{question['question']}»"
                violations.append(violation("G9", "draft_customer", problem))
        if "?" in remainder:
            problem = "вне вопросов в клиентском тексте есть знак «?»"
            violations.append(violation("G9", "draft_customer", problem))

    if route == MANUAL_REVIEW:
        if not answer["rationale"].strip():
            problem = "для передачи менеджеру не заполнено rationale — причина передачи"
            violations.append(violation("G9", "rationale", problem))
        if not any(item.strip() for item in answer["uncertainties"]):
            problem = (
                "для передачи менеджеру не заполнены uncertainties — что должен проверить менеджер"
            )
            violations.append(violation("G9", "uncertainties", problem))
        if not mentioned(MANAGER_HANDOFF, customer):
            problem = "в клиентском тексте не сказано, что обращение передано менеджеру"
            violations.append(violation("G9", "draft_customer", problem))

    if route == DUPLICATE:
        duplicate_of = answer["history"]["duplicate_of"]
        record = next((r for r in context["history"] if r["record_id"] == duplicate_of), None)
        references = set(context["server_facts"]["existing_authorizations"])
        if record:
            references |= {record["record_id"], record["authorization_reference"]}
        if not any(ref and ref in customer for ref in references):
            problem = (
                "в клиентском тексте нет отсылки к прежнему обращению: назовите его record_id "
                "или номер разрешения"
            )
            violations.append(violation("G9", "draft_customer", problem))
    return violations


def prove(
    text: str, context: dict, finish_reason: str | None = None
) -> tuple[dict | None, list[dict]]:
    """Этап А: G1, G2, G3, G4, G9. Возвращает ответ и перечень нарушений; ответ
    None, когда неверна форма — такой ответ дальше проверять не на чем."""
    answer, violations = check_form(text, context, finish_reason)
    if answer is None or violations:
        return None, violations
    checks = (check_references, check_evidence, check_sufficiency, check_drafts)
    violations = [item for check in checks for item in check(answer, context)]
    return (answer, []) if not violations else (None, violations)


# ── Этап Б: допустимость ───────────────────────────────────────────────────────

THRESHOLD = f"{rules.HIGH_VALUE_THRESHOLD_RUB:,}".replace(",", " ")


def allow(answer: dict, context: dict) -> list[dict]:
    """Этап Б: G5, G6, G7, G8 — маршрут не нарушает правила, которые сервер
    рассчитал сам (agent-spec.md 6.3). Ответ уже прошёл этап А."""
    route = answer["route"]
    facts = context["server_facts"]
    violations = []

    if route == APPROVE and facts["deadline_expired"]:
        violations.append(violation(
            "G5", "route", "срок обращения истёк (P-1)",
            demand="сервер рассчитал срок по дате доставки и дате обращения; "
                   "маршрут RECOMMEND_APPROVE недопустим",
            rule="P-1",
        ))
    if facts["high_value"] and route != MANUAL_REVIEW:
        violations.append(violation(
            "G6", "route", "дорогой товар (C-4)",
            demand=f"цена позиции от {THRESHOLD} ₽ — допустим только MANUAL_REVIEW",
            rule="C-4",
        ))
    for name in ESCALATING_FLAGS:
        if answer["risk_flags"][name]["flag"] and route in CLOSED_BY_FLAGS:
            violations.append(violation(
                "G7", f"risk_flags.{name}", f"флаг риска {name} (P-6)",
                demand="допустимы только MANUAL_REVIEW и DUPLICATE_OR_PROCESSED",
                rule="P-6",
            ))
    if route == APPROVE and facts["existing_authorizations"]:
        violations.append(violation(
            "G8", "route", "по заказу уже есть разрешение (P-4)",
            demand="второе разрешение по заказу не выдаётся; маршрут RECOMMEND_APPROVE недопустим",
            rule="P-4",
        ))
    if route == DUPLICATE:
        duplicate_of = answer["history"]["duplicate_of"]
        record = next((r for r in context["history"] if r["record_id"] == duplicate_of), None)
        if record is None:
            problem = (
                "повтор не подтверждён записью истории (P-4): "
                "duplicate_of не указывает на запись заказа"
            )
        elif not decides_return(record):
            problem = (
                f"повтор не подтверждён записью истории (P-4): "
                f"{record['record_id']} — без решения по возврату"
            )
        elif not answer["history"]["same_reason"]:
            problem = "повтор не подтверждён записью истории (P-4): same_reason должен быть true"
        else:
            problem = None
        if problem:
            demand = (
                "маршрут DUPLICATE_OR_PROCESSED допустим, только если duplicate_of — запись "
                "этого заказа с решением по возврату или разрешением и same_reason = true"
            )
            violations.append(
                violation("G8", "history.duplicate_of", problem, demand=demand, rule="P-4")
            )
    return violations
