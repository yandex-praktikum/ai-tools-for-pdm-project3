# Клевер Маркет · Диспетчер возвратов

Учебное Flask-приложение с одной HTML-страницей и SQLite. Агент разбирает обращения, сверяет заказ и историю возвратов с политикой компании и готовит материалы для клиента и менеджера. Менеджер подтверждает итог на карточке дела.

## Запуск на Python 3.13

**macOS**

~~~sh
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m flask --app app run
~~~

**Windows PowerShell**

~~~powershell
py -3.13 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
.venv\Scripts\python.exe -m flask --app app run
~~~

Откройте [локальное приложение](http://127.0.0.1:5000). Стартовые данные импортируются при первом запуске. Выберите **Менеджер**, откройте дело и нажмите **Разобрать обращение**. После проверки выберите действие и нажмите **Подтвердить решение**. В режиме **Клиент** видно опубликованное решение. Здесь же можно ответить на уточнение, если менеджер его подтвердил.

## Подключение модели YandexGPT

Скопируйте `.env.example` в `.env`. Укажите режим `DISPATCHER_MODE=yandex`, идентификатор каталога в `YANDEX_CLOUD_FOLDER` и локальный ключ в `YANDEX_CLOUD_API_KEY`. Модель `yandexgpt-4-lite/latest` настраивается через `YANDEX_CLOUD_MODEL`. Перезапустите Flask после изменения настроек. Запросы используют лимиты и баланс проекта Yandex Cloud. [Пример вызова Responses API](https://aistudio.yandex.cloud/ru/docs/ai-studio/operations/generation/create-prompt)

Приложение отправляет в Responses API текст учебного обращения с маскированием имени из карточки, адресов электронной почты, российских телефонов и распознаваемых ключей. Также передаются позиции заказа, связанная история и политика. Сервер сопоставляет предложение модели со своими проверками. Источник результата отображается на карточке. В режиме `offline` используется только серверный разбор. При недоступности API дело остаётся открытым.

Для живого прогона в отдельной базе задайте `DISPATCHER_DB=runtime/yandex.sqlite3`. Адаптер также поддерживает `DISPATCHER_MODE=openai` с `OPENAI_API_KEY` и `OPENAI_MODEL`.

## Пакет сдачи

- [Требования и критерии](spec.md)
- [Правила для работы над проектом](AGENTS.md)
- [Дизайн агента, схема результата и API](agent-spec.md)
- [Карточка маршрутов](agent-decision-card.md) и [пример карточки дела](case-card.md)
- [Runbook](runbook.md) и [таблица проверок](verification.md)
- [Результаты 16 обращений](case-results.md)
- Интерфейс живого прогона через YandexGPT — [менеджер](output/playwright/01-manager.png), [клиент](output/playwright/02-client.png).
- Три последних дела после решения — [RC‑6014](output/playwright/03-rc-6014.png), [RC‑6015](output/playwright/04-rc-6015.png), [RC‑6016](output/playwright/05-rc-6016.png).

Стартовые JSON и Markdown скопированы без изменений. [Репозиторий курса](https://github.com/yandex-praktikum/ai-tools-for-pdm-project3/tree/af31e0b990bb13e4454101332602a3b5f94b0a32/return-dispatcher-starter)
