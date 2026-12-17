"""T14 — стартовые данные и правила не изменены: суммы SHA-256 против plan.md 1.

Суммы — из раздела 1 плана; путь — от return-dispatcher-starter/. Неизменность
тех же файлов проверяют git diff и запрет 1 AGENTS.md.
"""

import hashlib

import pytest

from app.config import ROOT

CHECKSUMS = {
    "data/open-cases.json": "ec871007ba5b49454aabefff8cc8315aa8efc615865a018bc6d6f67e04a63514",
    "data/orders.json": "831c7a0e0a739da0605a568181adfa943da5f17d0f8612f5dc48513830d3a79c",
    "data/return-history.json": "87b98176f88b40d367c750abf2f4409e877a39be634149c339d2f36ff2e122cd",
    "policy/category-rules.md": "b8d10ae936d69b8e5c478046e2991f347320cac6e73af8696c3c6938eb3ed60d",
    "policy/return-policy.md": "189b192dbebb890ec106996e29ebd129840068026bee7bbe26f40491c77aa591",
    ".gitignore": "deab83d2f558a08acba386fa875f010e0c73100ff8d2761c0beebff82e60a78d",
}


def with_crlf(data: bytes) -> bytes:
    """Текст с переводами строк CRLF — в таком виде файлы лежат в рабочей копии на Windows."""
    return data.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")


@pytest.mark.parametrize(("relative", "expected"), sorted(CHECKSUMS.items()))
def test_t14_start_file_is_unchanged(relative: str, expected: str) -> None:
    data = (ROOT / relative).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    # Суммы в плане сняты с файлов с CRLF: git с core.autocrlf=true заменяет LF на CRLF
    # при checkout. На машине, где в рабочей копии LF, сумма байтов другая, поэтому
    # файл сравнивается ещё и после приведения к CRLF — иначе T14 зависел бы от git
    unchanged = digest == expected or hashlib.sha256(with_crlf(data)).hexdigest() == expected
    assert unchanged, f"{relative} изменён: сумма {digest}, в плане {expected}"
