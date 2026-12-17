"""T13 — внешние действия: исходящие вызовы только в app/llm.py (plan.md 5.10, AC9).

Обход AST кода app/: модули requests, urllib, httpx и socket могут быть
импортированы под любым именем — ищутся вызовы через них: requests.post(...),
urlopen(...), socket(...). Клиент провайдера llm.py ходит в сеть через requests;
во всех остальных модулях таких вызовов быть не должно.
"""

import ast

from app.config import ROOT

NETWORK_MODULES = ("requests", "urllib", "httpx", "socket")
PROVIDER_CLIENT = "llm.py"


def network_calls(source: str) -> list[int]:
    """Номера строк, где вызывается функция модуля сети — напрямую или через атрибут."""
    tree = ast.parse(source)
    aliases: dict[str, str] = {}  # имя в коде → корень запрещённого модуля
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for name in node.names:
                root = name.name.partition(".")[0]
                if root in NETWORK_MODULES:
                    # import urllib.request связывает имя urllib, ... as rq — имя rq
                    aliases[name.asname or root] = root
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.partition(".")[0]
            if root in NETWORK_MODULES:
                aliases.update({name.asname or name.name: root for name in node.names})
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        while isinstance(function, ast.Attribute):
            function = function.value
        if isinstance(function, ast.Name) and function.id in aliases:
            lines.append(node.lineno)
    return sorted(lines)


def test_t13_detector_sees_calls_of_network_modules() -> None:
    assert network_calls("import requests\n\nresponse = requests.post(url, timeout=5)\n") == [3]
    assert network_calls("from urllib.request import urlopen\n\npage = urlopen(url)\n") == [3]
    assert network_calls("import socket as s\n\nconnection = s.create_connection(host)\n") == [3]
    assert network_calls("import httpx\nclient = httpx.Client()\n") == [2]
    assert network_calls("import json\n\njson.dumps({})\n") == []  # другие модули — не в счёт
    # Импорт ради класса исключения вызовом не считается
    caught = "import requests\n\ntry:\n    pass\nexcept requests.exceptions.Timeout:\n    pass\n"
    assert network_calls(caught) == []


def test_t13_network_calls_only_in_the_provider_client() -> None:
    application = ROOT / "app"
    sources = {
        path.relative_to(application).as_posix(): path.read_text(encoding="utf-8")
        for path in sorted(application.rglob("*.py"))
    }
    assert {"routes.py", "audit.py", "state_machine.py", PROVIDER_CLIENT} <= sources.keys()
    callers = sorted(name for name, source in sources.items() if network_calls(source))
    assert set(callers) <= {PROVIDER_CLIENT}, f"исходящие вызовы вне {PROVIDER_CLIENT}: {callers}"
    # Проверка не пустая: единственный выход в сеть — в клиенте провайдера
    assert network_calls(sources[PROVIDER_CLIENT])
