"""T15 — подсказки в коде: в app/ нет номеров дел, эталонных пар «дело → маршрут»
и текстов конкретных обращений (plan.md 7, D9, AC11; AGENTS.md запреты 3 и 6).

Агент не должен находить готовый ответ в коде: расхождение с эталоном исправляется
правкой инструкции или проверки, а не условием по номеру дела. Эталон лежит
только в tests/ — его читает этот тест, а не приложение.
"""

import json
from collections import Counter

from app.config import ROOT
from app.state_machine import ROUTES

EXPECTED = json.loads((ROOT / "tests" / "expected_routes.json").read_text(encoding="utf-8"))
CASES = json.loads((ROOT / "data" / "open-cases.json").read_text(encoding="utf-8"))["cases"]
# Как тест узнаёт дело в коде: номер дела, номер заказа, имя отправителя и тема письма
IDENTIFIERS = {
    case["case_id"]: (case["case_id"], case["order_number"], case["sender_name"], case["subject"])
    for case in CASES
}
ALL_IDENTIFIERS = {value for identifiers in IDENTIFIERS.values() for value in identifiers}
# Распределение маршрутов из условия задания: 5 / 4 / 2 / 2 / 3
DISTRIBUTION = {
    "RECOMMEND_APPROVE": 5,
    "RECOMMEND_DENY": 4,
    "NEED_MORE_INFORMATION": 2,
    "MANUAL_REVIEW": 2,
    "DUPLICATE_OR_PROCESSED": 3,
}


def application_sources() -> dict[str, str]:
    """Текст каждого файла app/, кроме байткода: подсказка может лежать не только в .py."""
    return {
        path.relative_to(ROOT).as_posix(): path.read_text(encoding="utf-8", errors="replace")
        for path in sorted((ROOT / "app").rglob("*"))
        if path.is_file() and "__pycache__" not in path.parts
    }


def test_t15_the_etalon_covers_all_sixteen_cases() -> None:
    """Проверка не пустая: эталон — все 16 дел с распределением из условия задания."""
    assert set(EXPECTED) == set(IDENTIFIERS)
    assert set(EXPECTED.values()) <= set(ROUTES)
    assert dict(Counter(EXPECTED.values())) == DISTRIBUTION


def test_t15_application_names_no_case() -> None:
    found = {}
    for name, source in application_sources().items():
        hits = sorted(value for value in ALL_IDENTIFIERS if value in source)
        if hits:
            found[name] = hits
    assert not found, f"код приложения называет дела: {found}"


def test_t15_application_holds_no_case_to_route_pair() -> None:
    """Ни один файл app/ не содержит сразу дело и его эталонный маршрут."""
    pairs = []
    for name, source in application_sources().items():
        for case_id, identifiers in IDENTIFIERS.items():
            named = any(value in source for value in identifiers)
            if named and EXPECTED[case_id] in source:
                pairs.append((name, case_id))
    assert not pairs, f"в коде приложения эталонные пары «дело → маршрут»: {pairs}"


def test_t15_application_holds_no_text_of_a_specific_appeal() -> None:
    """Нет зашитых текстов для конкретных обращений: тема и первая фраза письма
    не встречаются в коде приложения."""
    found = []
    sources = application_sources()
    for case in CASES:
        for fragment in (case["subject"], case["letter"].split(". ")[0]):
            if len(fragment.strip()) < 20:
                continue
            found += [
                (name, case["case_id"]) for name, source in sources.items() if fragment in source
            ]
    assert not found, f"в коде приложения тексты конкретных обращений: {found}"


def test_t15_application_does_not_read_the_etalon() -> None:
    named = [name for name, source in application_sources().items() if "expected_routes" in source]
    assert not named, f"код приложения читает эталон: {named}"
