"""Приложение «Агент-диспетчер по возвратам»: фабрика create_app.

Запуск из return-dispatcher-starter/ в активированном окружении:

    python -m flask --app app run --port 5000

Страница — templates/index.html по адресу /; API — routes.py, ошибки API
приходят ответом JSON {"error": "текст"}. Анализ дела вызывает модель: для него
нужен ключ в .env, без ключа приложение запускается, а анализ отвечает 503.
"""

from flask import Flask, Response, jsonify, render_template, request
from werkzeug.exceptions import HTTPException

from app import access, audit, db, llm, routes
from app.config import ROOT, load_settings
from app.state_machine import InvalidTransition


def create_app() -> Flask:
    """Собирает приложение: настройки из .env, шаблоны из templates/."""
    app = Flask(__name__, template_folder=ROOT / "templates")
    app.config.update(load_settings())
    # Кириллица в ответах API — буквами, а не escape-последовательностями
    app.json.ensure_ascii = False
    # Пути к базе и журналу — настройки: тесты и демонстрации подменяют их через app.config
    app.config["DB_PATH"] = db.DB_PATH
    app.config["AUDIT_LOG"] = audit.LOG_FILE
    access.init_app(app)
    audit.init_app(app)
    llm.init_app(app)
    routes.init_app(app)

    # Единственная страница приложения (plan.md 5.9): данные она получает только
    # через API, сервер в шаблон ничего не подставляет
    @app.get("/")
    def index() -> str:
        return render_template("index.html")

    # Нарушение прав роли или таблицы переходов — ошибка API, состояние не меняется (G10)
    @app.errorhandler(access.AccessDenied)
    def access_denied(error: access.AccessDenied) -> Response:
        return jsonify({"error": str(error)}), 403

    @app.errorhandler(InvalidTransition)
    def invalid_transition(error: InvalidTransition) -> Response:
        return jsonify({"error": str(error)}), 409

    # Остальные ошибки протокола HTTP по адресам /api/ (400, 404, 405, 503, ...)
    # — тем же JSON, что 403 и 409; вне API — обычный ответ Flask
    @app.errorhandler(HTTPException)
    def http_error(error: HTTPException) -> Response | HTTPException:
        if request.path.startswith("/api/"):
            return jsonify({"error": error.description}), error.code
        return error

    @app.before_request
    def create_database() -> None:
        """База появляется при первом запросе; существующую не трогает (plan.md 5.7)."""
        # Импорт здесь, а не в начале модуля: иначе python -m app.seed загрузит
        # seed дважды — как app.seed и как __main__ — и предупредит об этом
        from app import seed

        seed.ensure(app.config["DB_PATH"])

    return app
