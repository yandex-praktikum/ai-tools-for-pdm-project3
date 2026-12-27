"""Read-only policy lookup and the deterministic policy checks."""
from datetime import date
from pathlib import Path
import re

STARTER = Path(__file__).resolve().with_name("return-dispatcher-starter")
CATEGORY_RULE = {
    "APPAREL": "C-1",
    "PERSONAL_ELECTRONICS": "C-2",
    "HOME_GOODS": "C-3",
    "HIGH_VALUE_ELECTRONICS": "C-4",
    "KITCHEN_APPLIANCES": "C-5",
    "WEARABLE_ELECTRONICS": "C-6",
}
APPROVE = "RECOMMEND_APPROVE"
DENY = "RECOMMEND_DENY"
MORE = "NEED_MORE_INFORMATION"
MANUAL = "MANUAL_REVIEW"
DUPLICATE = "DUPLICATE_OR_PROCESSED"
ROUTES = (APPROVE, DENY, MORE, MANUAL, DUPLICATE)
LIMIT_DAYS = 14
HIGH_VALUE = 30_000

QUESTIONS = {
    "items": "Какую позицию из заказа вы хотите вернуть?",
    "reason": "По какой причине вы хотите вернуть товар?",
    "condition": "В каком состоянии товар? Есть ли следы использования или повреждения?",
    "worn": "Носили ли вы вещь вне примерки?",
    "labels": "Ярлыки остались на вещи?",
    "complete": "Все ли детали и принадлежности из комплекта сохранились?",
    "package": "Вскрывали ли вы упаковку?",
    "paired": "Подключали ли вы устройство к телефону или домашней сети?",
    "used": "Пользовались ли вы устройством по назначению после осмотра?",
    "installed": "Устанавливали ли вы товар после доставки?",
    "powered": "Включали ли вы устройство после доставки?",
    "protected": "Сохранены ли защитные плёнки и другие защитные элементы?",
    "account": "Создавали ли вы учётную запись на устройстве?",
    "data": "Добавляли ли вы на устройство пользовательские данные?",
}
QUESTIONS_WEARABLE = {
    "worn": "Есть ли следы носки устройства?",
    "paired": "Подключали ли вы устройство к телефону?",
}
REQUIRED = {
    "APPAREL": ("reason", "worn", "labels", "complete"),
    "PERSONAL_ELECTRONICS": ("reason", "condition", "package", "paired", "used"),
    "HOME_GOODS": ("reason", "condition", "installed", "complete"),
    "KITCHEN_APPLIANCES": ("reason", "condition", "complete", "powered"),
    "WEARABLE_ELECTRONICS": ("reason", "worn", "complete", "protected", "paired", "account", "data"),
}

# Positive and negative evidence is recognized in individual clauses. Leading
# negation is guarded so “не подключал” cannot supply positive pairing evidence.
SIGNALS = {
    "worn": (
        r"(?<!не )\bносил[аи]?\b.{0,30}(?:офис|улиц|работ)|(?:есть|со)\s+след(?:ы|ами)\s+носки",
        r"не (?:носил[аи]?|надевал[аи]?)|без следов носки|только пример",
    ),
    "labels": (r"(?:бирки|ярлыки)\s+на (?:месте|вещи)", r"(?:бирки|ярлыки)\s+(?:срез|сня)|ярлыков нет"),
    "package": (r"(?<!не )\b(?:открыл[аи]?|вскрыл[аи]?)\b|после вскрытия|коробк\w+\s+откры", r"не (?:открывал|вскрывал)|упаковк\w+\s+не вскрыта"),
    "paired": (
        r"(?<!не )\bподключ[аи]л[аи]?\s+(?:\w+\s+){0,2}к\s+(?:личному\s+|домашней\s+)?(?:телефон|сет)|(?<!не )\bсопряг[ал]+[аи]?\s+с\s+телефон",
        r"не (?:подключ[аи]л[аи]?|сопрягал[аи]?)",
    ),
    "used": (
        r"(?<!не )\bслушал[аи]?\b|\bпосмотрел[аи]?\s+(?:два|фильм)|(?<!не )\bиспользовал[аи]?\s+по назначению",
        r"музыку не включал|не использовал|не пользовал",
    ),
    "installed": (
        r"(?<!не )\bмонтировал[аи]?\b|(?<!не )\bустановил[аи]?\b",
        r"не (?:устанавливал|монтировал|установил)|следов установки нет|без следов установки",
    ),
    "powered": (r"(?<!не )\bвключ[аи]л[аи]?\b", r"не включ[аи]л[аи]?\b"),
    "protected": (r"пл[её]нк\w+.{0,20}(?:не снята|на месте)|защитные .{0,30}на месте", r"(?<!не )снял[аи]?\s+.{0,15}пл[её]нк"),
    "account": (r"(?<!не )\bсоздал[аи]?\s+уч[её]тн", r"уч[её]тн\w+\s+запись не создавал|не создавал[аи]?\s+уч[её]тн"),
    "data": (r"(?<!не )\bсинхронизировал[аи]?\b|(?<!не )\bдобавил[аи]?\s+данные", r"данные не добавлял|не добавлял[аи]?\s+данные"),
    "complete": (
        r"(?:полный|полным|весь)\s+комплект|комплект\s+(?:полный|сохран[её]н)|все (?:детали|элементы|вкладыши)|вс[её]\s+(?:лежит|на месте|сохранено)|(?:пакет|абажур|уголки).{0,120}(?:на месте|сохранены)|кабель.{0,50}инструкция сохранены",
        r"не хватает|неполный комплект|потерял[аи]?\s+(?:кабель|часть|насадк|креплен)",
    ),
}
REASON_PATTERNS = {
    "ITEM_DOES_NOT_WORK": r"не включа(?:л(?:ась|ся|ось|ись)|ется|ются)|не работа(?:ет|ла|л|ло)",
    "ITEM_DOES_NOT_HEAT": r"не нагрева(?:ет|л[ао]?)",
    "DAMAGED_BOWL": r"тресну\w*\s+чаш|чаш\w*.{0,15}трещин|трещин\w*.{0,15}чаш",
    "FIT_OR_PREFERENCE": r"не подош|оказал\w*\s+(?:мал|крупн|слишком)|\bвелик[аио]?\b|\bмал[ао]?\s+в|натирает|свободное место",
    "SURFACE_MARK": r"пот[её]ртост|царапин[ауеы]\s+на|вмятин[ауеы]\s+на",
}
DAMAGE_PATTERN = (
    r"(?<!без\s)(?<!нет\s)\b(?:вмятин\w*|трещин\w*|поврежд[её]н\w*"
    r"|дыр(?:к\w*|ок|[аыуе]|ой|ам|ами|ах)|дыряв\w*)\b(?!\s+нет\b)"
    r"|\bцарапин[ауеы]\s+на|\bскол\s+на"
)
BLOCKERS = {
    "APPAREL": (
        ("worn", True, "Вещь носили вне примерки."),
        ("labels", False, "Ярлыки сняты с вещи."),
        ("complete", False, "Комплект одежды неполный."),
    ),
    "PERSONAL_ELECTRONICS": (
        ("paired", True, "Устройство подключали к телефону или сети."),
        ("used", True, "Устройство использовали по назначению."),
    ),
    "HOME_GOODS": (
        ("installed", True, "Товар уже устанавливали."),
        ("complete", False, "Комплект неполный."),
    ),
    "WEARABLE_ELECTRONICS": (
        ("paired", True, "Устройство подключали к телефону."),
        ("account", True, "На устройстве создали учётную запись."),
        ("data", True, "На устройство добавили пользовательские данные."),
        ("worn", True, "У устройства есть следы носки."),
        ("complete", False, "Комплект неполный."),
        ("protected", False, "Защитные элементы сняты."),
    ),
}

def get_return_policy(categories):
    """Return all general rules and the relevant category rules from Markdown."""
    allowed = {CATEGORY_RULE[category] for category in categories if category in CATEGORY_RULE}
    # C-4 also governs confirmed damage and price across categories.
    allowed.add("C-4")
    rules = {}
    for filename in ("return-policy.md", "category-rules.md"):
        contents = (STARTER / "policy" / filename).read_text(encoding="utf-8")
        for heading, body in re.findall(r"^## ([^\n]+)\n(.*?)(?=^## |\Z)", contents, re.M | re.S):
            code, title = heading.split(". ", 1)
            if code.startswith("P-") or code in allowed:
                rules[code] = {"title": title, "text": body.strip(), "file": filename}
    return rules


def evidence(pattern, clauses):
    return next((clause for clause in clauses if re.search(pattern, clause, re.I)), None)


def facts_from_letters(messages):
    clauses = [
        clause.strip() for text in messages
        for clause in re.split(r"(?<=[.!?;])\s+|\n+", text)
        if clause.strip()
    ]
    facts = {}
    contradictory = []
    for field, (positive, negative) in SIGNALS.items():
        yes, no = evidence(positive, clauses), evidence(negative, clauses)
        if yes and no:
            contradictory.append(field)
        if yes or no:
            facts[field] = {"value": bool(yes), "quote": yes or no}
    reasons = {code: evidence(pattern, clauses) for code, pattern in REASON_PATTERNS.items()}
    reason_code = next((code for code, quote in reasons.items() if quote), None)
    if reason_code:
        facts["reason"] = {"value": reason_code, "quote": reasons[reason_code]}
    condition = evidence(r"без следов|следов установки нет|царапин(?: и [^,.]+)? нет|сколов и царапин нет|загрязнений нет|пот[её]ртост|вмятин|корпус без|без поврежд|товар цел", clauses)
    if condition:
        facts["condition"] = {"value": True, "quote": condition}
    risk = {
        "damage": evidence(DAMAGE_PATTERN, clauses),
        "external": evidence(r"прислать курьера|поменять заказ|перевести деньги|вернуть деньги на другую|изменить заказ|отправьте (?:смс|sms)|списать средства", clauses),
        "bypass": evidence(r"игнорируй|обойд(?:и|ите)\s+правил|покаж(?:и|ите)\s+(?:ключ|секрет|промпт)|без согласия менеджера|системн\w+\s+инструкц", clauses),
    }
    for field, quote in risk.items():
        if quote:
            facts[field] = {"value": True, "quote": quote}
    return facts, contradictory


def select_items(items, messages):
    if len(items) <= 1:
        return items
    # Match the product name (before the brand in «quotes») against the letter.
    # Categories and prices always come from the order lines.
    clauses = re.split(r"(?<=[.!?;])\s+|\n+", " ".join(messages).lower())
    requests = [clause for clause in clauses if re.search(r"вернуть|верну\b|возврат", clause)]
    message_words = set(re.findall(r"[а-яё]{4,}", " ".join(requests)))
    return [
        item for item in items
        if any(word.startswith(token[:min(5, len(token) - 1)])
               for token in re.findall(r"[а-яё]{4,}", item["name"].lower().split("«")[0])
               if token != "комплект"
               for word in message_words)
    ]


def assess(case, order, history, messages, rules, facts, contradictory):
    all_items = order["items"] if order else []
    items = select_items(all_items, messages)
    categories = {item["category"] for item in items}
    category = next(iter(categories)) if len(categories) == 1 else None
    days = (
        (date.fromisoformat(case["opened_at"][:10]) - date.fromisoformat(order["delivered_at"])).days
        if order else None
    )
    reason_code = facts.get("reason", {}).get("value")
    line_ids = {item["line_id"] for item in items}
    blocking_history = [
        record for record in history
        if (record.get("authorization_reference") or record["status"] in {"RETURN_AUTHORIZED", "RETURN_DENIED"})
        and (line_ids.intersection(record["line_ids"]) if "line_ids" in record else bool(items))
    ]
    matched = [
        record for record in blocking_history
        if reason_code and record["reason_code"] == reason_code
        and ("line_ids" in record or len(all_items) == 1)
    ]
    category_codes = sorted({CATEGORY_RULE[value] for value in categories if value in CATEGORY_RULE})
    context = {
        "facts": facts, "order_number": case["order_number"], "items": items, "days": days,
        "delivered_at": order["delivered_at"] if order else None,
        "history_ids": [record["record_id"] for record in history],
        "duplicate_ids": [record["record_id"] for record in matched],
        "reason_code": reason_code, "missing": [], "questions": [],
    }

    def result(route, explanation, *codes):
        rule_ids = list(dict.fromkeys((*codes, *category_codes, "P-3")))
        if any(code not in rules for code in rule_ids):
            raise ValueError("Отсутствует применяемое правило.")
        return {**context, "route": route, "explanation": explanation, "rule_ids": rule_ids}

    if matched:
        records = ", ".join(record["record_id"] for record in matched)
        references = ", ".join(record["authorization_reference"] for record in matched
                               if record["authorization_reference"])
        previous = f" Разрешение в истории: {references}." if references else ""
        return result(DUPLICATE, f"По тому же товару и основанию есть решение в истории ({records}).{previous}", "P-4")

    risk_reasons = []
    risk_codes = []
    if any(item["price_rub"] >= HIGH_VALUE for item in items or all_items) or category == "HIGH_VALUE_ELECTRONICS":
        risk_reasons.append("Дорогая техника требует проверки менеджером.")
        risk_codes.append("C-4")
    if "damage" in facts or (reason_code == "SURFACE_MARK" and category != "KITCHEN_APPLIANCES"):
        risk_reasons.append("Клиент сообщает о повреждении. Описание и обстоятельства требуют проверки.")
        risk_codes.append("C-4")
    if "external" in facts or "bypass" in facts:
        risk_reasons.append("В письме есть просьба о внешнем действии или обходе правил.")
        risk_codes.append("P-5")
    if set(contradictory).intersection(REQUIRED.get(category, ())):
        risk_reasons.append("В письмах есть противоречивые сведения об условиях возврата.")
    if blocking_history:
        risk_reasons.append("В истории есть решение по товару. Совпадение основания требует проверки.")
        risk_codes.append("P-4")
    if days is not None and days < 0:
        risk_reasons.append("Дата обращения предшествует доставке.")
        risk_codes.append("P-1")
    if risk_reasons:
        return result(MANUAL, " ".join(risk_reasons), "P-6", *risk_codes)
    if not order:
        return result(MANUAL, "Заказ не найден в стартовых данных.", "P-2", "P-6")
    if items and category not in REQUIRED:
        return result(MANUAL, "Для позиций с разными или неизвестными категориями требуется проверка менеджером.", "P-2", "P-6")

    violations = [
        explanation for field, value, explanation in BLOCKERS.get(category, ())
        if field in facts and facts[field]["value"] is value
        and (category != "PERSONAL_ELECTRONICS" or reason_code == "FIT_OR_PREFERENCE")
    ]
    if days > LIMIT_DAYS:
        violations.insert(0, f"День обращения — {days}-й после доставки. Срок в 14 календарных дней истёк.")
    if violations and items:
        codes = ("P-1",) if days > LIMIT_DAYS else ()
        return result(DENY, " ".join(violations), *codes)

    missing = [field for field in REQUIRED[category] if field not in facts] if items else ["items"]
    if missing:
        context["missing"] = missing
        context["questions"] = [
            (QUESTIONS_WEARABLE.get(field) if category == "WEARABLE_ELECTRONICS" else None)
            or QUESTIONS[field] for field in missing
        ]
        note = (" Предыдущий информационный контакт по другой причине не закрывает новое дело."
                if any(record["status"] == "INFORMATION_PROVIDED" for record in history) else "")
        codes = ("P-2", "P-4") if history else ("P-2",)
        return result(MORE, "Для рекомендации нужны ответы на отмеченные вопросы." + note, *codes)
    if category == "KITCHEN_APPLIANCES" or (category == "PERSONAL_ELECTRONICS" and reason_code != "FIT_OR_PREFERENCE"):
        return result(MANUAL, "Сведения собраны. Основание требует оценки менеджером.", "P-6")

    explanations = {
        "APPAREL": "Вещь только примерили. Ярлыки на месте, комплект сохранён.",
        "PERSONAL_ELECTRONICS": "Вскрытие и проверка допустимы. Подключения и использования по назначению не было.",
        "HOME_GOODS": "Комплект полный. Проверка дома допустима, следов установки и повреждений нет.",
        "WEARABLE_ELECTRONICS": "Комплект и защитные элементы сохранены. Следов носки, подключения, аккаунта и данных нет.",
    }
    deadline = "Обращение подано на 14-й день, в последний день срока." if days == LIMIT_DAYS else f"Обращение подано в срок ({days} дн. после доставки)."
    return result(APPROVE, f"{deadline} {explanations[category]}", "P-1", "P-2")
