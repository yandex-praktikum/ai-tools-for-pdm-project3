"""T12 — секреты: значения ключа нет в базе, журнале и репозитории; .env игнорируется.

Две проверки. Учебный ключ: приложение работает с ним, и он не попадает в файлы
базы и журнала — даже когда секрет по ошибке оказался в записи журнала. Настоящий
ключ из .env: его нет в рабочей базе, в logs/ и в файлах, которые git может отдать
в репозиторий. Настоящий ключ читается внутри теста тем же загрузчиком, что читает
его приложение, и нигде не выводится: в утверждениях и сообщениях об ошибке —
только имена файлов.
"""

import json
import secrets
import subprocess
from pathlib import Path

import pytest
from dotenv import dotenv_values
from flask import Flask
from werkzeug.test import Client

from app import audit, config, db

MASK = audit.MASK


def files_holding(secret: str, paths: list[Path]) -> list[str]:
    """Пути файлов, где встречается значение; непрочитанный файл пропускается.

    Само значение никуда не выводится: функция не бросает исключений с данными
    файла, а возвращает только имена.
    """
    needle = secret.encode("utf-8")
    found = []
    for path in paths:
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if needle in data:
            found.append(path.as_posix())
    return found


def git(*args: str, cwd: Path = config.ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args], cwd=cwd, capture_output=True, encoding="utf-8", check=False
    )


class Repository:
    """Рабочая копия git, в которой лежит проект."""

    def __init__(self) -> None:
        self.top = Path(git("rev-parse", "--show-toplevel").stdout.strip())
        # Путь проекта от корня рабочей копии со слэшем на конце: return-dispatcher-starter/
        self.prefix = git("rev-parse", "--show-prefix").stdout.strip()

    def committable(self) -> list[str]:
        """Файлы, которые git может отдать в репозиторий: индекс и неотслеженные
        не игнорируемые, имена от корня рабочей копии."""
        listing = git("ls-files", "--cached", "--others", "--exclude-standard", "-z", cwd=self.top)
        return [name for name in listing.stdout.split("\0") if name]


@pytest.fixture
def repository() -> Repository:
    """Вне рабочей копии git проверки репозитория пропускаются."""
    try:
        inside = git("rev-parse", "--is-inside-work-tree")
    except FileNotFoundError:
        pytest.skip("в системе нет git")
    if inside.returncode != 0:
        pytest.skip("папка проекта не находится в рабочей копии git")
    return Repository()


def test_t12_key_stays_out_of_database_and_logs(
    app: Flask,
    client: Client,
    database,
    analyze,
    manager,
    api_key,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    assert app.config["LLM_API_KEY"] == api_key

    # Приложение поработало с этим ключом: анализ, решение, записи журнала
    analyze("RC-6001", "RECOMMEND_APPROVE")
    decided = client.post(
        "/api/cases/RC-6001/decision", headers=manager, json={"route": "RECOMMEND_APPROVE"}
    )
    assert decided.status_code == 200
    # Секрет, который вызывающий код по ошибке передал журналу: прямо, внутри
    # словаря, в списке — и значением переменной окружения с SECRET в имени
    env_secret = "env-secret-" + secrets.token_hex(8)
    monkeypatch.setenv("SERVICE_TEST_SECRET", env_secret)
    with app.app_context():
        audit.log(
            "probe",
            header=f"Authorization: Bearer {api_key}",
            nested={"token": api_key},
            items=[api_key],
            note=f"пароль: {env_secret}",
        )

    log_path = Path(app.config["AUDIT_LOG"])
    records = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert {"session_created", "decision", "probe"} <= {record["event"] for record in records}
    written = [record for record in records if record["event"] == "probe"]
    assert len(written) == 1
    assert written[0]["header"] == f"Authorization: Bearer {MASK}"
    assert written[0]["nested"] == {"token": MASK}
    assert written[0]["items"] == [MASK]
    assert written[0]["note"] == f"пароль: {MASK}"

    # Поиск работает: находит значение в файле, куда его записали
    probe_file = tmp_path / "probe.txt"
    probe_file.write_text(api_key, encoding="utf-8")
    assert files_holding(api_key, [probe_file]) == [probe_file.as_posix()]

    database_files = sorted(Path(app.config["DB_PATH"]).parent.glob("dispatcher.db*"))
    assert len(database_files) == 1 and database_files[0].stat().st_size > 0
    logs = [*log_path.parent.glob("*"), *audit.LOG_FILE.parent.glob("*")]
    assert files_holding(api_key, [*database_files, *logs]) == []
    assert files_holding(env_secret, logs) == []


def test_t12_env_is_ignored_and_stays_out_of_the_repository(repository, api_key) -> None:
    names = repository.committable()
    env = repository.prefix + ".env"

    # Файл с ключом игнорируется и не попадает ни в индекс, ни в кандидаты на коммит
    assert git("check-ignore", "-q", ".env").returncode == 0
    assert env not in names
    assert [name for name in names if Path(name).name.startswith(".env")] == [
        repository.prefix + ".env.example"
    ]
    # В репозитории лежит только шаблон — с пустым значением ключа
    assert not dotenv_values(config.ROOT / ".env.example").get("LLM_API_KEY")
    assert files_holding(api_key, [repository.top / name for name in names]) == []


def real_key_findings(repository: Repository) -> list[str] | None:
    """Где встречается настоящий ключ из .env: пути файлов; None — ключа нет.

    Ключ остаётся локальной переменной этой функции: в тексте теста и в отчёте
    pytest, даже с --showlocals, его не будет.
    """
    key = config.load_settings()["LLM_API_KEY"]
    if not key:
        return None
    files = [
        *db.DB_PATH.parent.glob(db.DB_PATH.name + "*"),
        *audit.LOG_FILE.parent.glob("*"),
        *(repository.top / name for name in repository.committable()),
    ]
    return files_holding(key, files)


def test_t12_real_key_is_absent_from_project_files(repository) -> None:
    found = real_key_findings(repository)
    if found is None:
        pytest.skip("в .env нет ключа — проверять нечего")
    assert found == [], f"ключ из .env найден в файлах: {', '.join(found)}"
