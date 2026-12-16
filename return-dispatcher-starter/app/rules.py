"""Правила политики и расчёты сервера (plan.md 5.6, шаг 3.3).

Три части:

- реестр правил — из заголовков «## P-1. Срок обращения» обоих документов
  policy/;
- обязательные факты по категориям — ключи, по которым модель сообщает факт
  из письма или помечает его недостающим (P-2);
- расчёт срока обращения (P-1) и признака дорогого товара (C-4).

Срок и цену считает сервер, а не модель (plan.md, D7): она получает готовые
факты и не может ошибиться в арифметике. Числа и перечни из текста правил —
производные от него, поэтому лежат здесь константами; сами файлы policy/
только читаются (AGENTS.md, запрет 1).
"""

import re
from collections.abc import Iterable
from datetime import date, datetime, timedelta

from app.config import ROOT

POLICY_DIR = ROOT / "policy"
RETURN_POLICY_FILE = POLICY_DIR / "return-policy.md"
CATEGORY_RULES_FILE = POLICY_DIR / "category-rules.md"

# P-1: 14 календарных дней после доставки; сам день доставки не считается первым
RETURN_WINDOW_DAYS = 14

# C-4: товары от 30 000 рублей не получают автоматической рекомендации
HIGH_VALUE_THRESHOLD_RUB = 30_000

# Категория позиции заказа → правило категории (spec.md 3.1) и обязательные
# ключи фактов (plan.md 5.6). Для одежды item_condition — вещь не носили вне
# примерки; damage_claim дорогой электроники нужен только для описания менеджеру.
CATEGORY_RULES = {
    "APPAREL": "C-1",
    "PERSONAL_ELECTRONICS": "C-2",
    "HOME_GOODS": "C-3",
    "HIGH_VALUE_ELECTRONICS": "C-4",
    "KITCHEN_APPLIANCES": "C-5",
    "WEARABLE_ELECTRONICS": "C-6",
}

REQUIRED_FACTS = {
    "APPAREL": ("reason", "item_condition", "labels_intact", "package_complete"),
    "PERSONAL_ELECTRONICS": (
        "reason",
        "package_opened",
        "connected_to_device_or_network",
        "signs_of_use",
    ),
    "HOME_GOODS": ("reason", "item_condition", "package_complete"),
    "HIGH_VALUE_ELECTRONICS": ("reason", "damage_claim"),
    "KITCHEN_APPLIANCES": (
        "reason",
        "item_condition",
        "package_complete",
        "powered_on_after_delivery",
    ),
    "WEARABLE_ELECTRONICS": (
        "reason",
        "package_complete",
        "protective_elements",
        "connected_to_phone",
        "account_created",
        "user_data_added",
    ),
}

# Заголовок правила в документах policy/: «## P-1. Срок обращения»
RULE_HEADING = re.compile(r"^## ([A-Z]+-\d+)\. (.+)$", re.MULTILINE)


def parse_rules(text: str) -> dict[str, dict[str, str]]:
    """Правила одного документа: ID → заголовок и текст до следующего заголовка правила."""
    headings = list(RULE_HEADING.finditer(text))
    ends = [following.start() for following in headings[1:]] + [len(text)]
    return {
        heading.group(1): {
            "title": heading.group(2).strip(),
            "text": text[heading.end() : end].strip(),
        }
        for heading, end in zip(headings, ends)
    }


def load_rules() -> dict[str, dict[str, str]]:
    """Реестр обеих политик: ID правила → заголовок и текст, в порядке документов."""
    registry: dict[str, dict[str, str]] = {}
    for path in (RETURN_POLICY_FILE, CATEGORY_RULES_FILE):
        parsed = parse_rules(path.read_text(encoding="utf-8"))
        if not parsed:
            raise ValueError(f"в {path.name} нет заголовков правил вида «## P-1. Название»")
        duplicates = registry.keys() & parsed.keys()
        if duplicates:
            listed = ", ".join(sorted(duplicates))
            raise ValueError(f"правило встречается в двух документах: {listed}")
        registry.update(parsed)
    return registry


def required_facts(categories: Iterable[str]) -> tuple[str, ...]:
    """Обязательные ключи фактов заказа: наборы всех категорий его позиций, без повторов."""
    keys = (key for category in categories for key in REQUIRED_FACTS[category])
    return tuple(dict.fromkeys(keys))


def day_of(value: str) -> date:
    """Календарный день из значения базы: «2026-08-30» или «2026-09-10T09:12:00+03:00»."""
    return datetime.fromisoformat(value).date()


def deadline_on(delivered_at: str) -> date:
    """Крайний день срока обращения (P-1): день доставки + 14 дней."""
    return day_of(delivered_at) + timedelta(days=RETURN_WINDOW_DAYS)


def deadline_expired(delivered_at: str, opened_at: str) -> bool:
    """Обращение подано позже крайнего дня; последний день срока — ещё не просрочка.

    Срок считается от даты обращения, а не от текущей даты (plan.md, D6).
    """
    return day_of(opened_at) > deadline_on(delivered_at)


def is_high_value(prices: Iterable[int]) -> bool:
    """Хотя бы одна позиция заказа стоит от 30 000 ₽ (C-4)."""
    return any(price >= HIGH_VALUE_THRESHOLD_RUB for price in prices)
