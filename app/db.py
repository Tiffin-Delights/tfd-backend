from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, sessionmaker

from app.core.config import settings


class Base(DeclarativeBase):
    pass


database_url = settings.database_url
url = make_url(database_url)
connect_args = {"check_same_thread": False} if url.get_backend_name() == "sqlite" else {}
engine = create_engine(database_url, pool_pre_ping=True, connect_args=connect_args)
SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _quote_postgres_identifier(identifier: str) -> str:
    return '"' + identifier.replace('"', '""') + '"'


def ensure_database_exists() -> None:
    if url.get_backend_name() != "postgresql":
        return

    # Only auto-create databases for local development.
    if url.host not in {None, "localhost", "127.0.0.1"}:
        return

    target_database = url.database
    if not target_database:
        raise ValueError("DATABASE_URL must include a database name.")

    maintenance_url = url.set(database="postgres")
    maintenance_engine = create_engine(
        maintenance_url,
        pool_pre_ping=True,
        isolation_level="AUTOCOMMIT",
    )

    try:
        with maintenance_engine.connect() as connection:
            database_exists = connection.execute(
                text("SELECT 1 FROM pg_database WHERE datname = :database_name"),
                {"database_name": target_database},
            ).scalar()

            if database_exists:
                return

            connection.execute(text(f"CREATE DATABASE {_quote_postgres_identifier(target_database)}"))
    finally:
        maintenance_engine.dispose()


def init_db() -> None:
    import app.models  # noqa: F401

    ensure_database_exists()
    Base.metadata.create_all(bind=engine)
    ensure_postgres_schema_updates()


def ensure_postgres_schema_updates() -> None:
    if url.get_backend_name() != "postgresql":
        return

    with engine.begin() as connection:
        connection.execute(
            text("ALTER TABLE users ADD COLUMN IF NOT EXISTS token_version INTEGER NOT NULL DEFAULT 0")
        )
        connection.execute(
            text(
                "ALTER TABLE subscription_meals ADD COLUMN IF NOT EXISTS delivery_status VARCHAR(32) NOT NULL DEFAULT 'scheduled'"
            )
        )
        connection.execute(
            text(
                "ALTER TABLE subscription_meals ADD COLUMN IF NOT EXISTS delivery_updated_at TIMESTAMPTZ"
            )
        )
        connection.execute(
            text(
                "UPDATE subscription_meals SET delivery_status = 'delivered' WHERE status = 'consumed' AND delivery_status = 'scheduled'"
            )
        )

    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as autocommit_conn:
        autocommit_conn.execute(
            text("ALTER TYPE subscriptionmealstatus ADD VALUE IF NOT EXISTS 'paused'")
        )

    with engine.begin() as connection:

        rating_info = connection.execute(
            text(
                """
                SELECT data_type, numeric_precision, numeric_scale
                FROM information_schema.columns
                WHERE table_name = 'feedback' AND column_name = 'rating'
                """
            )
        ).first()
        if rating_info and (rating_info[1] != 2 or rating_info[2] != 1):
            connection.execute(
                text(
                    """
                    ALTER TABLE feedback
                    ALTER COLUMN rating TYPE NUMERIC(2, 1)
                    USING rating::numeric(2, 1)
                    """
                )
            )
            connection.execute(
                text("ALTER TABLE feedback DROP CONSTRAINT IF EXISTS chk_feedback_rating_range")
            )
            connection.execute(
                text(
                    """
                    ALTER TABLE feedback
                    ADD CONSTRAINT chk_feedback_rating_range
                    CHECK (rating BETWEEN 1 AND 5 AND mod(rating * 10, 5) = 0)
                    """
                )
            )


def get_db():
    db = SessionLocal()
    try:
        yield db
    finally:
        db.close()
