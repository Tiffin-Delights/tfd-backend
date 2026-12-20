from __future__ import annotations

import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal, ROUND_DOWN, ROUND_HALF_UP
from pathlib import Path
from uuid import uuid4
from zoneinfo import ZoneInfo

from fastapi import HTTPException, status
from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models import (
    MealType,
    Notification,
    Provider,
    ProviderPhoto,
    Subscription,
    SubscriptionMeal,
    SubscriptionMealStatus,
    SubscriptionPlan,
    User,
    Wallet,
    WalletTransaction,
    WalletTransactionType,
)


MEAL_TYPES = [MealType.breakfast, MealType.lunch, MealType.dinner]


def quantize_money(value: Decimal | int | float | str) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def app_tz() -> ZoneInfo:
    try:
        return ZoneInfo(settings.app_timezone)
    except Exception:
        return ZoneInfo("UTC")


def today_local() -> date:
    return datetime.now(app_tz()).date()


def get_plan_days(plan_type: SubscriptionPlan) -> int:
    return 7 if plan_type == SubscriptionPlan.weekly else 30


def get_plan_price(provider: Provider, plan_type: SubscriptionPlan) -> Decimal:
    return quantize_money(provider.weekly_price if plan_type == SubscriptionPlan.weekly else provider.monthly_price)


def get_or_create_wallet(db: Session, user: User) -> Wallet:
    wallet = db.query(Wallet).filter(Wallet.user_id == user.user_id).first()
    if wallet:
        return wallet

    try:
        with db.begin_nested():
            wallet = Wallet(user_id=user.user_id, balance=quantize_money("0"))
            db.add(wallet)
            db.flush()
        return wallet
    except IntegrityError:
        wallet = db.query(Wallet).filter(Wallet.user_id == user.user_id).first()
        if wallet:
            return wallet
        raise


def record_wallet_transaction(
    db: Session,
    wallet: Wallet,
    transaction_type: WalletTransactionType,
    amount: Decimal,
    source_type: str | None = None,
    source_id: int | None = None,
    note: str | None = None,
) -> WalletTransaction:
    money = quantize_money(amount)
    if money <= 0:
        raise ValueError("Wallet transaction amount must be positive.")

    locked_wallet = (
        db.query(Wallet)
        .filter(Wallet.wallet_id == wallet.wallet_id)
        .with_for_update()
        .one()
    )

    if source_type == "meal_cancellation" and source_id is not None:
        duplicate_credit = (
            db.query(WalletTransaction)
            .filter(
                WalletTransaction.wallet_id == locked_wallet.wallet_id,
                WalletTransaction.transaction_type == WalletTransactionType.credit,
                WalletTransaction.source_type == "meal_cancellation",
                WalletTransaction.source_id == source_id,
            )
            .first()
        )
        if duplicate_credit:
            return duplicate_credit

    current_balance = quantize_money(locked_wallet.balance)
    if transaction_type == WalletTransactionType.credit:
        locked_wallet.balance = quantize_money(current_balance + money)
    else:
        if current_balance < money:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Insufficient wallet balance.",
            )
        locked_wallet.balance = quantize_money(current_balance - money)

    transaction = WalletTransaction(
        wallet_id=locked_wallet.wallet_id,
        user_id=locked_wallet.user_id,
        transaction_type=transaction_type,
        amount=money,
        source_type=source_type,
        source_id=source_id,
        note=note,
    )
    db.add(locked_wallet)
    db.add(transaction)
    db.flush()
    wallet.balance = locked_wallet.balance
    return transaction


def build_subscription_schedule(
    subscription: Subscription,
    provider: Provider,
) -> list[SubscriptionMeal]:
    total_days = max((subscription.end_date - subscription.start_date).days + 1, 1)
    base_price = get_plan_price(provider, subscription.plan_type)
    total_units = max(total_days * len(MEAL_TYPES), 1)

    # Distribute cents evenly without letting per-unit rounding exceed base_price.
    base_unit_price = (base_price / Decimal(total_units)).quantize(Decimal("0.01"), rounding=ROUND_DOWN)
    remainder_cents = int(((base_price - (base_unit_price * total_units)) * 100).to_integral_value())

    tz = app_tz()
    meals: list[SubscriptionMeal] = []
    unit_index = 0
    for day_index in range(total_days):
        service_date = subscription.start_date + timedelta(days=day_index)
        cutoff_date = service_date - timedelta(days=1)
        cutoff_local = datetime.combine(
            cutoff_date,
            time(hour=settings.meal_cancellation_cutoff_hour),
            tzinfo=tz,
        )
        cutoff_at = cutoff_local.astimezone(timezone.utc)
        for meal_type in MEAL_TYPES:
            extra_cent = Decimal("0.01") if unit_index < remainder_cents else Decimal("0.00")
            unit_price = quantize_money(base_unit_price + extra_cent)
            unit_index += 1
            meals.append(
                SubscriptionMeal(
                    subscription_id=subscription.subscription_id,
                    provider_id=subscription.provider_id,
                    user_id=subscription.user_id,
                    service_date=service_date,
                    meal_type=meal_type,
                    unit_price=unit_price,
                    cutoff_at=cutoff_at,
                    status=SubscriptionMealStatus.scheduled,
                )
            )
    return meals


def ensure_subscription_meals(db: Session, subscription: Subscription, provider: Provider) -> list[SubscriptionMeal]:
    existing = (
        db.query(SubscriptionMeal)
        .filter(SubscriptionMeal.subscription_id == subscription.subscription_id)
        .all()
    )
    if existing:
        return existing

    meals = build_subscription_schedule(subscription, provider)
    for meal in meals:
        db.add(meal)
    db.flush()
    return meals


def provider_photo_folder(provider: Provider, _user: User | None = None) -> Path:
    def slug(value: str | None) -> str:
        raw = (value or "provider").strip().lower()
        return re.sub(r"[^a-z0-9]+", "-", raw).strip("-") or "provider"

    folder_name = f"{slug(provider.mess_name)}-{provider.provider_id}"
    folder = Path(settings.uploads_dir) / "providers" / folder_name
    folder.mkdir(parents=True, exist_ok=True)
    return folder


def _uploads_relative_path(file_path: str) -> Path:
    candidate = Path(file_path)
    uploads_root = Path(settings.uploads_dir).resolve()

    if not candidate.is_absolute():
        return Path(str(candidate).lstrip("/"))

    try:
        return candidate.resolve().relative_to(uploads_root)
    except ValueError:
        parts = candidate.parts
        if "uploads" in parts:
            uploads_index = parts.index("uploads")
            relative_parts = parts[uploads_index + 1 :]
            if relative_parts:
                return Path(*relative_parts)
        return Path(candidate.name)


def provider_photo_storage_path(file_path: str | Path) -> str:
    return _uploads_relative_path(str(file_path)).as_posix()


def provider_photo_local_path(file_path: str) -> Path:
    return Path(settings.uploads_dir).resolve() / _uploads_relative_path(file_path)


def provider_photo_url(file_path: str) -> str:
    relative = _uploads_relative_path(file_path)
    return f"/uploads/{relative.as_posix()}"


def next_display_order(db: Session, provider_id: int) -> int:
    max_order = (
        db.query(func.max(ProviderPhoto.display_order))
        .filter(ProviderPhoto.provider_id == provider_id)
        .scalar()
    )
    return 0 if max_order is None else int(max_order) + 1


def payment_transaction_id() -> str:
    return f"TFD-{uuid4().hex[:12].upper()}"


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_meal_cutoff(service_date: date) -> datetime:
    tz = app_tz()
    cutoff_date = service_date - timedelta(days=1)
    cutoff_local = datetime.combine(
        cutoff_date,
        time(hour=settings.meal_cancellation_cutoff_hour),
        tzinfo=tz,
    )
    return cutoff_local.astimezone(timezone.utc)


def create_notification(
    db: Session,
    user_id: int,
    title: str,
    message: str,
    category: str = "system",
) -> Notification:
    notification = Notification(
        user_id=user_id,
        title=title[:160],
        message=message,
        category=category[:32],
        is_read=False,
    )
    db.add(notification)
    return notification


def default_end_date(start_date: date, plan_type: SubscriptionPlan) -> date:
    return start_date + timedelta(days=get_plan_days(plan_type) - 1)
