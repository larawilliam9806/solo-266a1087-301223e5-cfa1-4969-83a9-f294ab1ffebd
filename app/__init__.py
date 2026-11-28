"""Flask 应用工厂。"""
from __future__ import annotations

from flask import Flask

from .alert_core import AlertCenter


def create_app(center: AlertCenter | None = None) -> Flask:
    app = Flask(__name__)
    app.extensions["alert_center"] = center or AlertCenter()

    from .routes import bp

    app.register_blueprint(bp)
    return app
