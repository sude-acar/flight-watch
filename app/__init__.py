"""Flight Watch application factory.

Creates the Flask app, loads config from environment variables (.env),
connects the database and registers the API blueprints.
"""
import os

from dotenv import load_dotenv
from flask import Flask, jsonify
from sqlalchemy import exc as sa_exc
from sqlalchemy import text

from .models import db


def create_app(config=None):
    """Build and return a configured Flask app.

    `config` lets tests override settings (e.g. an in-memory database).
    """
    load_dotenv()
    app = Flask(__name__)
    instance = os.getenv("INSTANCE_CONNECTION_NAME")
    # Tests pass their own database URI; it must win over Cloud SQL from .env.
    if instance and not (config and "SQLALCHEMY_DATABASE_URI" in config):
        # Cloud SQL: connect through the Cloud SQL Python Connector, which opens
        # an encrypted, IAM-authorised connection (no IP allow-list, no proxy).
        app.config["SQLALCHEMY_DATABASE_URI"] = "postgresql+pg8000://"
        app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"creator": _cloud_sql_creator(instance),
                                                   **pool_options()}
    else:
        app.config["SQLALCHEMY_DATABASE_URI"] = os.getenv("DATABASE_URL", "sqlite:///flightwatch.db")
        if app.config["SQLALCHEMY_DATABASE_URI"].startswith("postgresql"):
            app.config["SQLALCHEMY_ENGINE_OPTIONS"] = pool_options()
    # Reuse a flight data fetch for this many seconds (0 = no cache).
    # OPENSKY_CACHE_SECONDS is the old name, still read for existing .env files.
    app.config["FLIGHT_CACHE_SECONDS"] = int(
        os.getenv("FLIGHT_CACHE_SECONDS") or os.getenv("OPENSKY_CACHE_SECONDS") or "15")
    if config:
        app.config.update(config)

    db.init_app(app)

    from .watches import bp as watches_bp
    app.register_blueprint(watches_bp)

    @app.get("/")
    def index():
        """Map page (app/static/index.html): a small UI on top of the API."""
        return app.send_static_file("index.html")

    # Liveness/readiness probe for Kubernetes; does not touch the database.
    @app.get("/healthz")
    def healthz():
        return jsonify(status="ok"), 200

    @app.get("/health")
    def health():
        """Is the app up and can it reach its database?

        Checked after a deploy to see which database the app is connected to
        (sqlite locally, postgresql on Cloud SQL). Kubernetes probes use /healthz.
        """
        try:
            db.session.execute(text("SELECT 1"))
        except Exception:
            return jsonify(status="error", database=db.engine.dialect.name), 503
        return jsonify(status="ok", database=db.engine.dialect.name), 200

    # Database full or pool exhausted: tell the client to retry instead of a 500.
    @app.errorhandler(sa_exc.TimeoutError)      # no free connection in our pool
    def pool_exhausted(_):
        """All of this worker's connections are busy (waited DB_POOL_TIMEOUT)."""
        return jsonify(error="database busy, try again"), 503, {"Retry-After": "5"}

    @app.errorhandler(sa_exc.DatabaseError)
    def database_error(exc):
        """PostgreSQL refused a new connection (53300: too many connections);
        any other database error stays a 500."""
        if "53300" in str(exc):
            return jsonify(error="database busy, try again"), 503, {"Retry-After": "5"}
        app.logger.exception("database error")
        return jsonify(error="internal server error"), 500

    # Return JSON (not HTML) for errors Flask raises itself, e.g. unknown URLs.
    @app.errorhandler(404)
    def not_found(_):
        """Unknown URL: answer with JSON instead of Flask's HTML page."""
        return jsonify(error="not found"), 404

    @app.errorhandler(405)
    def method_not_allowed(_):
        """Known URL but wrong HTTP method, e.g. PATCH /watches."""
        return jsonify(error="method not allowed"), 405

    @app.cli.command("init-db")
    def init_db():
        """Create the tables. Run once per new database: flask --app run init-db"""
        db.create_all()
        print(f"tables ready ({db.engine.dialect.name})")

    # On PostgreSQL (Cloud SQL) the app must not need the database to start: on
    # GKE a new pod that found no free connection crashed here (issue #5, fix 2).
    # Tables are created once with `init-db`. SQLite (local runs, tests) still
    # creates them on start, which is harmless there.
    if app.config["SQLALCHEMY_DATABASE_URI"].startswith("sqlite"):
        with app.app_context():
            db.create_all()

    return app


def pool_options():
    """Connection pool limits for PostgreSQL (Cloud SQL); not used for SQLite.

    Cloud SQL db-f1-micro allows 25 connections, of which ~14 are left for us
    (3 reserved for superusers, ~8 used by Cloud SQL itself). Every gunicorn
    worker has its own pool, so the total is
        pods x workers per pod x (DB_POOL_SIZE + DB_MAX_OVERFLOW)
    and must stay below that (see k8s/deployment.yaml and k8s/hpa.yaml).
    A request that waits longer than DB_POOL_TIMEOUT for a connection gets 503.
    """
    return {
        "pool_size": int(os.getenv("DB_POOL_SIZE", "2")),
        "max_overflow": int(os.getenv("DB_MAX_OVERFLOW", "0")),
        "pool_timeout": float(os.getenv("DB_POOL_TIMEOUT", "10")),
        "pool_pre_ping": True,     # drop connections Cloud SQL closed (e.g. after a restart)
        "pool_recycle": 1800,      # renew connections every 30 min
    }


def _cloud_sql_creator(instance):
    """Return a function that opens a new Cloud SQL connection (used by SQLAlchemy's pool)."""
    from google.cloud.sql.connector import Connector

    connector = Connector()

    def connect():
        """Open one connection to the Cloud SQL instance."""
        return connector.connect(
            instance, "pg8000",
            user=os.environ["DB_USER"],
            password=os.environ["DB_PASSWORD"],
            db=os.environ["DB_NAME"],
        )
    return connect
