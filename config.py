import os

# Load dotenv if present
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

basedir = os.path.abspath(os.path.dirname(__file__))

_DEV_SECRET_KEY = "dev-secret-key-change-in-production"
_DEV_JWT_SECRET_KEY = "baseline-society-jwt-secret-key-32-chars-minimum-prod"


def _parse_bool_env(name: str, default: bool = False) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("true", "1", "t", "yes")


def _normalize_db_url(raw_url: str | None) -> str | None:
    if not raw_url:
        return None
    db_url = raw_url.strip().strip("'\"")
    if db_url.startswith("postgres://"):
        return db_url.replace("postgres://", "postgresql+psycopg://", 1)
    if db_url.startswith("postgresql://") and not db_url.startswith("postgresql+"):
        return db_url.replace("postgresql://", "postgresql+psycopg://", 1)
    return db_url


class Config:
    """Base application configuration."""

    SECRET_KEY = os.environ.get("SECRET_KEY") or _DEV_SECRET_KEY
    JWT_SECRET_KEY = os.environ.get("JWT_SECRET_KEY") or _DEV_JWT_SECRET_KEY
    JWT_ACCESS_TOKEN_EXPIRES = 3600  # 60 minutes
    JWT_REFRESH_TOKEN_EXPIRES = 30 * 86400  # 30 days

    db_url = _normalize_db_url(os.environ.get("DATABASE_URL"))
    SQLALCHEMY_DATABASE_URI = db_url or "sqlite:///" + os.path.join(
        basedir, "instance", "tournaments.db"
    )
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    if db_url and db_url.startswith("postgresql"):
        SQLALCHEMY_ENGINE_OPTIONS = {
            "pool_pre_ping": True,
            "connect_args": {"prepare_threshold": None},
        }

    # Session & Cookie Security (OWASP ASVS SEC-023, SEC-024, SEC-025, SEC-083)
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = os.environ.get("FLASK_ENV") == "production" or bool(
        os.environ.get("VERCEL")
    )
    PERMANENT_SESSION_LIFETIME = 86400 * 7  # 7 days max session lifetime

    # CSRF Configuration - keep tokens valid for the full duration of the session
    WTF_CSRF_ENABLED = True
    WTF_CSRF_TIME_LIMIT = None

    # Upload folder in 'app/web/static/uploads'
    UPLOAD_FOLDER = os.path.join(basedir, "app", "web", "static", "uploads")
    MAX_CONTENT_LENGTH = 16 * 1024 * 1024  # 16MB max file size

    # Email & SMTP Configuration
    MAIL_SERVER = os.environ.get("MAIL_SERVER")
    MAIL_PORT = int(os.environ.get("MAIL_PORT") or 587)
    MAIL_USE_TLS = _parse_bool_env("MAIL_USE_TLS", True)
    MAIL_USE_SSL = _parse_bool_env("MAIL_USE_SSL", False)
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD")
    MAIL_DEFAULT_SENDER = (
        os.environ.get("MAIL_DEFAULT_SENDER")
        or "The Baseline Society <thebaselinesociety.app@gmail.com>"
    )
    MAIL_CONFIRMATION_EMAIL = (
        os.environ.get("MAIL_CONFIRMATION_EMAIL") or "thebaselinesociety.app@gmail.com"
    )
    MAIL_SUPPRESS_SEND = _parse_bool_env("MAIL_SUPPRESS_SEND", False)
    ENFORCE_PRIVILEGED_2FA = _parse_bool_env(
        "ENFORCE_PRIVILEGED_2FA",
        os.environ.get("FLASK_ENV") == "production"
        or os.environ.get("APP_ENV") in ("production", "staging", "uat")
        or bool(os.environ.get("VERCEL")),
    )
    SUPERADMIN_EMAIL = os.environ.get("SUPERADMIN_EMAIL") or "rahilmehta.ict19@gmail.com"
    BASE_URL = (
        os.environ.get("BASE_URL")
        or os.environ.get("APP_URL")
        or "https://the-baseline-society.vercel.app"
    )


class DevelopmentConfig(Config):
    DEBUG = True


class TestingConfig(Config):
    TESTING = True
    WTF_CSRF_ENABLED = False
    MAIL_SUPPRESS_SEND = True
    ENFORCE_PRIVILEGED_2FA = False
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"
    SQLALCHEMY_ENGINE_OPTIONS = {}


class ProductionConfig(Config):
    DEBUG = False
    SESSION_COOKIE_SECURE = True
    ENFORCE_PRIVILEGED_2FA = _parse_bool_env("ENFORCE_PRIVILEGED_2FA", True)


CONFIG_MAP = {
    "development": DevelopmentConfig,
    "testing": TestingConfig,
    "production": ProductionConfig,
}


def get_config(env: str | None = None) -> type[Config]:
    target = (env or os.environ.get("APP_ENV") or os.environ.get("FLASK_ENV") or "").strip().lower()
    return CONFIG_MAP.get(target, Config)


def _is_placeholder_secret(val: str | None) -> bool:
    if not val or len(val) < 32:
        return True
    lowered = val.lower()
    return any(
        marker in lowered
        for marker in (
            "dev-secret",
            "change-in-production",
            "change-me",
            "placeholder",
            "uat-secret",
            "replace-me",
        )
    )


def validate_production_config(app) -> None:
    """Fail closed in deployed environments if default/placeholder secrets are active."""
    app_env = (os.environ.get("APP_ENV") or os.environ.get("FLASK_ENV") or "").strip().lower()
    is_deployed = app_env in ("production", "staging", "uat") or bool(os.environ.get("VERCEL"))
    if not is_deployed or app.config.get("TESTING"):
        return

    secret_key = app.config.get("SECRET_KEY")
    jwt_secret = app.config.get("JWT_SECRET_KEY")
    if secret_key == _DEV_SECRET_KEY or _is_placeholder_secret(secret_key):
        raise RuntimeError("Refusing to start in deployed environment with weak/placeholder SECRET_KEY.")
    if jwt_secret == _DEV_JWT_SECRET_KEY or _is_placeholder_secret(jwt_secret):
        raise RuntimeError("Refusing to start in deployed environment with weak/placeholder JWT_SECRET_KEY.")
