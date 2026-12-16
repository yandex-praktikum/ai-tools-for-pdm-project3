"""Настройки приложения: адрес провайдера, ключ и модель — из .env.

В app/ ключ читается здесь и только здесь (plan.md 5.10): приложение получает
готовые значения через app.config.

Файл читается напрямую, этот модуль ничего не пишет в os.environ. Переменные
окружения машины настройками не считаются: источник один — .env (AGENTS.md,
раздел 4).

Без ключа приложение запускается, но анализ дела недоступен. Поэтому
отсутствующий файл .env и пустые значения ошибкой не считаются: настройка без
значения — пустая строка, а пустой LLM_API_KEY значит «ключа нет».
"""

from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT / ".env"

SETTING_NAMES = ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")

# Параметры вызова модели — одни для каждого запроса (docs.z.ai: chat-completion
# и deep thinking, сверено 13.12.2026). У серий GLM-5.4 и GLM-5.3 рассуждение не
# отключается; глубина задаётся уровнем low, high или max, у провайдера по
# умолчанию max. Выбран high по решению пользователя 15.12.2026: на max отдельные
# вызовы живых прогонов занимали больше двух минут.
REASONING_EFFORT = "high"
# Лимит токенов ответа — с запасом на рассуждение и на JSON: обрезанный ответ не
# проходит G1
MAX_TOKENS = 32768


def load_settings() -> dict[str, object]:
    """Настройки приложения: из .env — адрес, ключ и модель (нет значения — пустая строка),
    параметрами вызова — константы этого модуля."""
    env = dotenv_values(ENV_FILE) if ENV_FILE.is_file() else {}
    settings = {name: (env.get(name) or "").strip() for name in SETTING_NAMES}
    return settings | {"LLM_REASONING_EFFORT": REASONING_EFFORT, "LLM_MAX_TOKENS": MAX_TOKENS}
