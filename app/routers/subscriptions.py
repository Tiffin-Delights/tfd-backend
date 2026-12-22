from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import require_roles
from app.models import (
    DayOfWeek,
    DishFoodType,
    Feedback,
    MenuItem,
    Order,
    PaymentStatus,
    Provider,
    Subscription,
    SubscriptionMeal,
    SubscriptionMealStatus,
    SubscriptionPause,
    SubscriptionPlan,
    SubscriptionStatus,
    User,
    UserRole,
    WalletTransaction,
    WalletTransactionType,
)
from app.schemas import (
    SubscriptionCheckoutRequest,
    SubscriptionCheckoutResponse,
    SubscriptionDeleteResponse,
    SubscriptionDetailResponse,
    SubscriptionManageRequest,
    SubscriptionMealCancelRequest,
    SubscriptionMealCancelResponse,
    SubscriptionMealResponse,
    SubscriptionPauseRequest,
    SubscriptionPauseResponse,
    SubscriptionResponse,
    SubscriptionResumeRequest,
    SubscriptionResumeResponse,
)
from app.services import (
    compute_meal_cutoff,
    create_notification,
    default_end_date,
    ensure_subscription_meals,
    ensure_utc,
    get_or_create_wallet,
    get_plan_price,
    now_utc,
    quantize_money,
    record_wallet_transaction,
    today_local,
)


router = APIRouter(prefix="/subscriptions", tags=["Subscriptions"])

WEEKDAY_TO_DAY_OF_WEEK = [
    DayOfWeek.monday,
    DayOfWeek.tuesday,
    DayOfWeek.wednesday,
    DayOfWeek.thursday,
    DayOfWeek.friday,
    DayOfWeek.saturday,
    DayOfWeek.sunday,
]


def _resolve_provider(db: Session, current_user: User, provider_id: int | None) -> Provider:
    if provider_id is not None:
        provider = db.get(Provider, provider_id)
        if not provider:
            raise HTTPException(status_code=404, detail="Provider not found")
        if (
            current_user.role == UserRole.provider
            and provider.owner_user_id != current_user.user_id
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Not authorized to view subscriptions for this provider",
            )
        return provider

    provider = (
        db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()
    )
    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")
    return provider


def _earliest_cutoff_safe_date(current_time) -> object:
    candidate = today_local() + timedelta(days=1)
    while compute_meal_cutoff(candidate) < current_time:
        candidate += timedelta(days=1)
    return candidate


@router.post("/manage", response_model=SubscriptionResponse)
def manage_subscription(
    payload: SubscriptionManageRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.admin.value)),
):
    provider = db.get(Provider, payload.provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")

    if provider.weekly_price <= 0 or provider.monthly_price <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provider has not configured pricing yet. Please try again later.",
        )

    if payload.start_date < today_local():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subscription start date cannot be in the past.",
        )

    if payload.end_date < payload.start_date:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Subscription end date must be on or after start date.",
        )

    if payload.status == SubscriptionStatus.active:
        existing_active = (
            db.query(Subscription)
            .filter(
                Subscription.user_id == current_user.user_id,
                Subscription.provider_id == payload.provider_id,
                Subscription.status == SubscriptionStatus.active,
                Subscription.end_date >= payload.start_date,
            )
            .first()
        )

        if existing_active:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Active subscription already exists from {existing_active.start_date} to {existing_active.end_date}. Please cancel it first.",
            )

    new_subscription = Subscription(
        user_id=current_user.user_id,
        provider_id=payload.provider_id,
        plan_type=payload.plan_type,
        start_date=payload.start_date,
        end_date=payload.end_date,
        status=payload.status,
    )
    db.add(new_subscription)
    db.flush()

    if new_subscription.status == SubscriptionStatus.active:
        ensure_subscription_meals(db, new_subscription, provider)

    db.commit()
    db.refresh(new_subscription)
    return new_subscription


@router.post("/checkout", response_model=SubscriptionCheckoutResponse, status_code=status.HTTP_201_CREATED)
def create_subscription_checkout(
    payload: SubscriptionCheckoutRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.customer.value)),
):
    provider = db.get(Provider, payload.provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")

    if provider.weekly_price <= 0 or provider.monthly_price <= 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Provider has not configured pricing yet. Please try again later.",
        )

    if payload.start_date < today_local():
        raise HTTPException(status_code=400, detail="Subscription start date cannot be in the past.")

    existing_active = (
        db.query(Subscription)
        .filter(
            Subscription.user_id == current_user.user_id,
            Subscription.provider_id == payload.provider_id,
            Subscription.status.in_([SubscriptionStatus.active, SubscriptionStatus.paused]),
            Subscription.end_date >= payload.start_date,
        )
        .first()
    )
    if existing_active:
        raise HTTPException(status_code=409, detail="You already have an active or paused subscription for this provider.")

    end_date = default_end_date(payload.start_date, payload.plan_type)
    total_amount = get_plan_price(provider, payload.plan_type)
    if total_amount <= 0:
        raise HTTPException(status_code=400, detail="Invalid plan pricing configured for this provider.")

    wallet = get_or_create_wallet(db, current_user)
    wallet_balance_used = min(quantize_money(wallet.balance), total_amount)
    payable_amount = quantize_money(total_amount - wallet_balance_used)

    order = Order(
        user_id=current_user.user_id,
        provider_id=payload.provider_id,
        order_type="subscription",
        payment_status=PaymentStatus.pending,
        start_date=payload.start_date,
        end_date=end_date,
        total_amount=total_amount,
    )
    db.add(order)
    db.commit()
    db.refresh(order)

    return {
        "order_id": order.order_id,
        "provider_id": payload.provider_id,
        "plan_type": payload.plan_type,
        "start_date": payload.start_date,
        "end_date": end_date,
        "total_amount": total_amount,
        "wallet_balance_used": wallet_balance_used,
        "payable_amount": payable_amount,
    }


@router.post("/{subscription_id}/pause", response_model=SubscriptionPauseResponse)
def pause_subscription(
    subscription_id: int,
    payload: SubscriptionPauseRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.customer.value)),
):
    subscription = (
        db.query(Subscription)
        .filter(
            Subscription.subscription_id == subscription_id,
            Subscription.user_id == current_user.user_id,
        )
        .with_for_update()
        .first()
    )
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    if subscription.status != SubscriptionStatus.active:
        raise HTTPException(status_code=400, detail="Only active subscriptions can be paused.")

    today = today_local()
    if payload.pause_start < today:
        raise HTTPException(status_code=400, detail="Pause start date cannot be in the past.")

    window_end = payload.pause_end or subscription.end_date
    if window_end < payload.pause_start:
        raise HTTPException(status_code=400, detail="Pause end date must be on or after start date.")

    max_pause_days = 7 if subscription.plan_type == SubscriptionPlan.weekly else 30
    if (window_end - payload.pause_start).days + 1 > max_pause_days:
        raise HTTPException(
            status_code=400,
            detail=f"{subscription.plan_type.value.title()} plans can be paused for at most {max_pause_days} days.",
        )

    current_time = now_utc()
    meals = (
        db.query(SubscriptionMeal)
        .filter(
            SubscriptionMeal.subscription_id == subscription.subscription_id,
            SubscriptionMeal.service_date >= payload.pause_start,
            SubscriptionMeal.service_date <= window_end,
        )
        .with_for_update()
        .all()
    )

    eligible_meals = [
        meal
        for meal in meals
        if meal.status == SubscriptionMealStatus.scheduled
        and meal.delivery_status == "scheduled"
        and current_time <= ensure_utc(meal.cutoff_at)
    ]

    if not eligible_meals:
        raise HTTPException(
            status_code=400,
            detail="No eligible pre-cutoff scheduled meals found in the selected pause dates.",
        )

    for meal in eligible_meals:
        meal.status = SubscriptionMealStatus.paused
        db.add(meal)

    subscription.status = SubscriptionStatus.paused
    db.add(subscription)

    pause_record = SubscriptionPause(
        subscription_id=subscription.subscription_id,
        user_id=current_user.user_id,
        pause_start=payload.pause_start,
        pause_end=payload.pause_end,
        paused_meals_count=len(eligible_meals),
        reason=(payload.reason or "").strip() or None,
    )
    db.add(pause_record)

    provider = db.get(Provider, subscription.provider_id)
    mess_label = provider.mess_name if provider else "your provider"
    create_notification(
        db,
        user_id=current_user.user_id,
        title="Subscription Paused",
        message=(
            f"Paused {len(eligible_meals)} upcoming meal(s) for {mess_label} "
            f"starting {payload.pause_start.isoformat()}."
        ),
        category="subscription",
    )

    db.commit()
    return {
        "subscription_id": subscription.subscription_id,
        "status": subscription.status,
        "paused_meals_count": len(eligible_meals),
        "pause_start": payload.pause_start,
        "pause_end": payload.pause_end,
        "end_date": subscription.end_date,
    }


@router.post("/{subscription_id}/resume", response_model=SubscriptionResumeResponse)
def resume_subscription(
    subscription_id: int,
    payload: SubscriptionResumeRequest | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.customer.value)),
):
    subscription = (
        db.query(Subscription)
        .filter(
            Subscription.subscription_id == subscription_id,
            Subscription.user_id == current_user.user_id,
        )
        .with_for_update()
        .first()
    )
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    if subscription.status != SubscriptionStatus.paused:
        raise HTTPException(status_code=400, detail="Only paused subscriptions can be resumed.")

    all_meals = (
        db.query(SubscriptionMeal)
        .filter(SubscriptionMeal.subscription_id == subscription.subscription_id)
        .with_for_update()
        .all()
    )

    paused_meals = sorted(
        [meal for meal in all_meals if meal.status == SubscriptionMealStatus.paused],
        key=lambda item: (item.service_date, item.meal_type.value),
    )

    current_time = now_utc()
    earliest_safe = _earliest_cutoff_safe_date(current_time)
    requested_resume = payload.resume_date if payload and payload.resume_date else earliest_safe
    if requested_resume < earliest_safe:
        requested_resume = earliest_safe

    existing_slots = {
        (meal.service_date, meal.meal_type)
        for meal in all_meals
        if meal.status != SubscriptionMealStatus.paused
    }
    max_existing_date = max(
        (meal.service_date for meal in all_meals if meal.status != SubscriptionMealStatus.paused),
        default=subscription.end_date,
    )
    target_date = max(requested_resume, max_existing_date + timedelta(days=1))

    # Group exact paused meal rows by original service_date so each paused day shifts cleanly.
    paused_by_original_date: dict = {}
    for meal in paused_meals:
        paused_by_original_date.setdefault(meal.service_date, []).append(meal)

    for _, day_meals in sorted(paused_by_original_date.items(), key=lambda pair: pair[0]):
        while any((target_date, meal.meal_type) in existing_slots for meal in day_meals):
            target_date += timedelta(days=1)

        new_cutoff = compute_meal_cutoff(target_date)
        for meal in day_meals:
            meal.service_date = target_date
            meal.cutoff_at = new_cutoff
            meal.status = SubscriptionMealStatus.scheduled
            meal.delivery_status = "scheduled"
            meal.delivery_updated_at = None
            db.add(meal)
            existing_slots.add((target_date, meal.meal_type))

        target_date += timedelta(days=1)

    if all_meals:
        subscription.end_date = max(meal.service_date for meal in all_meals)
    subscription.status = SubscriptionStatus.active
    db.add(subscription)

    open_pause = (
        db.query(SubscriptionPause)
        .filter(
            SubscriptionPause.subscription_id == subscription.subscription_id,
            SubscriptionPause.resumed_at.is_(None),
        )
        .order_by(SubscriptionPause.pause_id.desc())
        .first()
    )
    if open_pause:
        open_pause.resumed_at = current_time
        db.add(open_pause)

    provider = db.get(Provider, subscription.provider_id)
    mess_label = provider.mess_name if provider else "your provider"
    create_notification(
        db,
        user_id=current_user.user_id,
        title="Subscription Resumed",
        message=(
            f"Resumed {mess_label}: {len(paused_meals)} meal(s) rescheduled; "
            f"plan now runs through {subscription.end_date.isoformat()}."
        ),
        category="subscription",
    )

    db.commit()
    return {
        "subscription_id": subscription.subscription_id,
        "status": subscription.status,
        "resumed_meals_count": len(paused_meals),
        "new_end_date": subscription.end_date,
    }


@router.get("/provider", response_model=list[SubscriptionDetailResponse])
def list_provider_subscriptions(
    provider_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value, UserRole.admin.value)),
):
    provider = _resolve_provider(db, current_user, provider_id)

    subscriptions = (
        db.query(Subscription)
        .filter(Subscription.provider_id == provider.provider_id)
        .order_by(Subscription.created_at.desc())
        .all()
    )

    response: list[SubscriptionDetailResponse] = []
    for sub in subscriptions:
        customer = db.get(User, sub.user_id)
        latest_feedback = (
            db.query(Feedback)
            .filter(Feedback.user_id == sub.user_id, Feedback.provider_id == sub.provider_id)
            .order_by(Feedback.created_at.desc())
            .first()
        )
        cancelled_meals_count = db.query(SubscriptionMeal).filter(
            SubscriptionMeal.subscription_id == sub.subscription_id,
            SubscriptionMeal.status == SubscriptionMealStatus.cancelled,
        ).count()
        wallet_credit_generated = (
            db.query(func.coalesce(func.sum(WalletTransaction.amount), 0))
            .filter(
                WalletTransaction.transaction_type == WalletTransactionType.credit,
                WalletTransaction.source_type == "meal_cancellation",
            )
            .join(
                SubscriptionMeal,
                SubscriptionMeal.subscription_meal_id == WalletTransaction.source_id,
            )
            .filter(SubscriptionMeal.subscription_id == sub.subscription_id)
            .scalar()
        )
        response.append(
            {
                "subscription_id": sub.subscription_id,
                "user_id": sub.user_id,
                "provider_id": sub.provider_id,
                "plan_type": sub.plan_type,
                "start_date": sub.start_date,
                "end_date": sub.end_date,
                "status": sub.status,
                "customer_name": customer.name if customer else None,
                "customer_email": customer.email if customer else None,
                "customer_phone": customer.phone if customer else None,
                "customer_location": customer.location if customer else None,
                "duration_days": (sub.end_date - sub.start_date).days + 1,
                "created_at": sub.created_at,
                "latest_feedback_rating": latest_feedback.rating if latest_feedback else None,
                "latest_feedback_comment": latest_feedback.comment if latest_feedback else None,
                "latest_feedback_at": latest_feedback.created_at if latest_feedback else None,
                "cancelled_meals_count": cancelled_meals_count,
                "wallet_credit_generated": quantize_money(wallet_credit_generated or 0),
            }
        )
    return response


@router.get("/me", response_model=list[SubscriptionDetailResponse])
def list_my_subscriptions(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.customer.value)),
):
    subscriptions = (
        db.query(Subscription)
        .filter(Subscription.user_id == current_user.user_id)
        .order_by(Subscription.created_at.desc())
        .all()
    )

    response: list[SubscriptionDetailResponse] = []
    for sub in subscriptions:
        provider = db.get(Provider, sub.provider_id)
        latest_feedback = (
            db.query(Feedback)
            .filter(Feedback.user_id == current_user.user_id, Feedback.provider_id == sub.provider_id)
            .order_by(Feedback.created_at.desc())
            .first()
        )
        cancelled_meals_count = db.query(SubscriptionMeal).filter(
            SubscriptionMeal.subscription_id == sub.subscription_id,
            SubscriptionMeal.status == SubscriptionMealStatus.cancelled,
        ).count()
        wallet_credit_generated = (
            db.query(func.coalesce(func.sum(WalletTransaction.amount), 0))
            .filter(
                WalletTransaction.transaction_type == WalletTransactionType.credit,
                WalletTransaction.source_type == "meal_cancellation",
            )
            .join(
                SubscriptionMeal,
                SubscriptionMeal.subscription_meal_id == WalletTransaction.source_id,
            )
            .filter(SubscriptionMeal.subscription_id == sub.subscription_id)
            .scalar()
        )
        response.append(
            {
                "subscription_id": sub.subscription_id,
                "user_id": sub.user_id,
                "provider_id": sub.provider_id,
                "plan_type": sub.plan_type,
                "start_date": sub.start_date,
                "end_date": sub.end_date,
                "status": sub.status,
                "customer_name": provider.mess_name if provider else None,
                "duration_days": (sub.end_date - sub.start_date).days + 1,
                "created_at": sub.created_at,
                "latest_feedback_rating": latest_feedback.rating if latest_feedback else None,
                "latest_feedback_comment": latest_feedback.comment if latest_feedback else None,
                "latest_feedback_at": latest_feedback.created_at if latest_feedback else None,
                "cancelled_meals_count": cancelled_meals_count,
                "wallet_credit_generated": quantize_money(wallet_credit_generated or 0),
            }
        )
    return response


@router.get("/meals/me", response_model=list[SubscriptionMealResponse])
def list_my_subscription_meals(
    subscription_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.customer.value)),
):
    query = db.query(SubscriptionMeal).filter(SubscriptionMeal.user_id == current_user.user_id)
    if subscription_id is not None:
        query = query.filter(SubscriptionMeal.subscription_id == subscription_id)
    meals = query.order_by(SubscriptionMeal.service_date.asc(), SubscriptionMeal.meal_type.asc()).all()
    if not meals:
        return []

    sub_ids = list({meal.subscription_id for meal in meals})
    active_sub_ids = {
        sub_id
        for (sub_id,) in db.query(Subscription.subscription_id)
        .filter(
            Subscription.subscription_id.in_(sub_ids),
            Subscription.status == SubscriptionStatus.active,
        )
        .all()
    }

    provider_ids = list({meal.provider_id for meal in meals})
    menu_rows = (
        db.query(MenuItem)
        .filter(MenuItem.provider_id.in_(provider_ids))
        .all()
    )
    menu_lookup = {
        (item.provider_id, item.day.value, item.meal_type.value): item
        for item in menu_rows
    }

    current_time = now_utc()
    enriched: list[dict] = []
    for meal in meals:
        day_enum = WEEKDAY_TO_DAY_OF_WEEK[meal.service_date.weekday()]
        menu_item = menu_lookup.get((meal.provider_id, day_enum.value, meal.meal_type.value))
        dishes = list(menu_item.dishes or []) if menu_item else []
        raw_dish_items = list(menu_item.dish_items or []) if menu_item else []
        if menu_item and not raw_dish_items and dishes:
            raw_dish_items = [
                {"name": str(dish).strip(), "food_type": DishFoodType.veg.value}
                for dish in dishes
                if str(dish).strip()
            ]
        is_cancellable = (
            meal.subscription_id in active_sub_ids
            and meal.status == SubscriptionMealStatus.scheduled
            and meal.delivery_status == "scheduled"
            and current_time <= ensure_utc(meal.cutoff_at)
        )
        enriched.append(
            {
                "subscription_meal_id": meal.subscription_meal_id,
                "subscription_id": meal.subscription_id,
                "provider_id": meal.provider_id,
                "user_id": meal.user_id,
                "service_date": meal.service_date,
                "meal_type": meal.meal_type,
                "unit_price": meal.unit_price,
                "status": meal.status,
                "delivery_status": meal.delivery_status,
                "delivery_updated_at": meal.delivery_updated_at,
                "cutoff_at": meal.cutoff_at,
                "cancelled_at": meal.cancelled_at,
                "is_cancellable": is_cancellable,
                "dishes": dishes,
                "dish_items": raw_dish_items,
            }
        )
    return enriched


@router.delete("/{subscription_id}", response_model=SubscriptionDeleteResponse)
def delete_subscription(
    subscription_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.customer.value)),
):
    subscription = (
        db.query(Subscription)
        .filter(
            Subscription.subscription_id == subscription_id,
            Subscription.user_id == current_user.user_id,
        )
        .with_for_update()
        .first()
    )
    if not subscription:
        raise HTTPException(status_code=404, detail="Subscription not found.")
    if subscription.status not in (SubscriptionStatus.active, SubscriptionStatus.paused):
        raise HTTPException(status_code=400, detail="Only active or paused subscriptions can be cancelled.")

    meals = (
        db.query(SubscriptionMeal)
        .filter(SubscriptionMeal.subscription_id == subscription.subscription_id)
        .with_for_update()
        .all()
    )
    cancellable_meals = [
        meal
        for meal in meals
        if meal.status in (SubscriptionMealStatus.scheduled, SubscriptionMealStatus.paused)
        and meal.delivery_status == "scheduled"
    ]

    wallet = get_or_create_wallet(db, current_user)
    current_time = now_utc()
    refunded_amount = quantize_money("0")
    refunded_meal_count = 0

    for meal in cancellable_meals:
        was_paused = meal.status == SubscriptionMealStatus.paused
        meal.status = SubscriptionMealStatus.cancelled
        meal.cancelled_at = current_time
        db.add(meal)

        if was_paused or current_time <= ensure_utc(meal.cutoff_at):
            refunded_amount = quantize_money(refunded_amount + meal.unit_price)
            refunded_meal_count += 1
            record_wallet_transaction(
                db,
                wallet,
                WalletTransactionType.credit,
                meal.unit_price,
                source_type="meal_cancellation",
                source_id=meal.subscription_meal_id,
                note=(
                    f"Credit for subscription cancellation: {meal.meal_type.value} "
                    f"on {meal.service_date.isoformat()}"
                ),
            )

    subscription.status = SubscriptionStatus.cancelled
    db.add(subscription)

    create_notification(
        db,
        user_id=current_user.user_id,
        title="Subscription Cancelled",
        message=(
            f"Cancelled subscription #{subscription_id}. "
            f"₹{refunded_amount} credited to your wallet for {refunded_meal_count} meal(s)."
        ),
        category="wallet" if refunded_amount > 0 else "subscription",
    )

    db.commit()

    return {
        "subscription_id": subscription_id,
        "status": subscription.status,
        "cancelled_meal_count": len(cancellable_meals),
        "refunded_meal_count": refunded_meal_count,
        "refunded_amount": refunded_amount,
        "wallet_balance": wallet.balance,
    }


@router.post("/meals/cancel", response_model=SubscriptionMealCancelResponse)
def cancel_subscription_meals(
    payload: SubscriptionMealCancelRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.customer.value)),
):
    requested_ids = list(dict.fromkeys(payload.subscription_meal_ids))
    meals = (
        db.query(SubscriptionMeal)
        .join(Subscription, SubscriptionMeal.subscription_id == Subscription.subscription_id)
        .filter(
            SubscriptionMeal.subscription_meal_id.in_(requested_ids),
            SubscriptionMeal.user_id == current_user.user_id,
            Subscription.status == SubscriptionStatus.active,
        )
        .with_for_update()
        .all()
    )

    found_ids = {meal.subscription_meal_id for meal in meals}
    if len(found_ids) != len(requested_ids):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="One or more selected meals are unavailable or belong to a non-active subscription.",
        )

    current_time = now_utc()
    ineligible_ids = [
        meal.subscription_meal_id
        for meal in meals
        if meal.status != SubscriptionMealStatus.scheduled
        or meal.delivery_status != "scheduled"
        or current_time > ensure_utc(meal.cutoff_at)
    ]
    if ineligible_ids:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Some selected meals can no longer be skipped (past cutoff or already in preparation). Please refresh.",
        )

    wallet = get_or_create_wallet(db, current_user)
    credited_amount = quantize_money("0")

    for meal in meals:
        meal.status = SubscriptionMealStatus.cancelled
        meal.cancelled_at = current_time
        credited_amount = quantize_money(credited_amount + meal.unit_price)
        record_wallet_transaction(
            db,
            wallet,
            WalletTransactionType.credit,
            meal.unit_price,
            source_type="meal_cancellation",
            source_id=meal.subscription_meal_id,
            note=f"Credit for cancelled {meal.meal_type.value} on {meal.service_date.isoformat()}",
        )
        db.add(meal)

    create_notification(
        db,
        user_id=current_user.user_id,
        title="Meal Skip Credited",
        message=f"Skipped {len(meals)} meal(s) and credited ₹{credited_amount} to your wallet.",
        category="wallet",
    )

    db.commit()
    return {
        "cancelled_meals": meals,
        "wallet_balance": wallet.balance,
        "credited_amount": credited_amount,
    }
