import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from app.core.config import INSECURE_DEFAULT_SECRETS, settings
from app.routers import auth, feedback, menu, notifications, orders, payments, providers, subscriptions, users
from app.db import engine, init_db


logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI):
    if settings.secret_key in INSECURE_DEFAULT_SECRETS:
        logger.warning("Using default SECRET_KEY; override it via .env before deploying.")
    init_db()
    yield


app = FastAPI(title=settings.app_name, lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.frontend_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/")
def root():
    return {"message": "Tiffin backend is running"}


@app.get("/health")
def health_check():
    try:
        with engine.connect() as connection:
            connection.execute(text("SELECT 1"))
        return {"status": "ok", "database": "connected"}
    except SQLAlchemyError:
        return {"status": "degraded", "database": "unavailable"}


uploads_dir = Path(settings.uploads_dir)
uploads_dir.mkdir(parents=True, exist_ok=True)
app.mount("/uploads", StaticFiles(directory=str(uploads_dir)), name="uploads")

api_routers = [
    auth.router,
    users.router,
    providers.router,
    menu.router,
    orders.router,
    subscriptions.router,
    payments.router,
    feedback.router,
    notifications.router,
]

for router in api_routers:
    app.include_router(router, prefix=settings.api_prefix)

# Keep legacy unversioned routes working for deployed clients that still call
# `/auth/...`, `/users/...`, etc. Hide these aliases from OpenAPI so the docs
# stay focused on the canonical versioned API.
for router in api_routers:
    app.include_router(router, include_in_schema=False)
