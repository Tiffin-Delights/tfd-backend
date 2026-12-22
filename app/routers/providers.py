from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP
import math
from pathlib import Path
from typing import Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from sqlalchemy import func
from sqlalchemy.orm import Session, selectinload

from app.core.config import settings
from app.db import get_db
from app.deps import get_current_user, require_roles
from app.models import (
    DayOfWeek,
    FavoriteProvider,
    Feedback,
    MenuItem,
    Order,
    Provider,
    ProviderFoodCategory,
    ProviderPhoto,
    Subscription,
    SubscriptionMeal,
    SubscriptionMealStatus,
    SubscriptionStatus,
    User,
    UserRole,
    WalletTransaction,
    WalletTransactionType,
)
from app.schemas import (
    DispatchBulkUpdateRequest,
    DispatchBulkUpdateResponse,
    DispatchMealItemResponse,
    DispatchStatusUpdateRequest,
    FavoriteResponse,
    ProviderCreateRequest,
    ProviderDashboardResponse,
    ProviderInsightsResponse,
    ProviderLocationUpdateRequest,
    ProviderPhotoResponse,
    ProviderPricingResponse,
    ProviderPricingUpdateRequest,
    ProviderResponse,
)
from app.services import (
    create_notification,
    next_display_order,
    now_utc,
    provider_photo_folder,
    provider_photo_local_path,
    provider_photo_storage_path,
    provider_photo_url,
    today_local,
)


router = APIRouter(prefix="/providers", tags=["Providers"])

ALLOWED_IMAGE_TYPES: dict[str, set[str]] = {
    ".jpg": {"image/jpeg", "image/jpg"},
    ".jpeg": {"image/jpeg", "image/jpg"},
    ".png": {"image/png"},
    ".webp": {"image/webp"},
}

DISPATCH_ORDER = {
    "scheduled": 0,
    "preparing": 1,
    "out_for_delivery": 2,
    "delivered": 3,
}

WEEKDAY_TO_DAY_OF_WEEK = [
    DayOfWeek.monday,
    DayOfWeek.tuesday,
    DayOfWeek.wednesday,
    DayOfWeek.thursday,
    DayOfWeek.friday,
    DayOfWeek.saturday,
    DayOfWeek.sunday,
]


def _detect_image_format(content: bytes) -> str | None:
    if len(content) >= 3 and content[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if len(content) >= 8 and content[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return "webp"
    return None


def _format_rating(value: Decimal | float | None) -> Decimal:
    if value in (None, ""):
        return Decimal("0.0")
    return Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def _to_decimal(value: float | Decimal | None, digits: str = "0.01") -> Decimal | None:
    if value is None:
        return None
    return Decimal(str(value)).quantize(Decimal(digits), rounding=ROUND_HALF_UP)


def _provider_insights_range(range_key: str) -> tuple[date, date]:
    today = today_local()

    if range_key == "this_week":
        return today - timedelta(days=today.weekday()), today
    if range_key == "this_month":
        return today.replace(day=1), today
    if range_key == "last_30_days":
        return today - timedelta(days=29), today

    raise HTTPException(status_code=400, detail="Unsupported insights range")


def _distance_km(
    provider_lat: Decimal | None,
    provider_lng: Decimal | None,
    customer_lat: Decimal | None,
    customer_lng: Decimal | None,
) -> Decimal | None:
    if None in (provider_lat, provider_lng, customer_lat, customer_lng):
        return None

    lat1 = math.radians(float(provider_lat))
    lng1 = math.radians(float(provider_lng))
    lat2 = math.radians(float(customer_lat))
    lng2 = math.radians(float(customer_lng))

    dlat = lat2 - lat1
    dlng = lng2 - lng1
    hav = math.sin(dlat / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin(dlng / 2) ** 2
    distance = 6371.0 * 2 * math.atan2(math.sqrt(hav), math.sqrt(1 - hav))
    return _to_decimal(distance)


def _serialize_provider(
    provider: Provider,
    rating_value: Decimal | float | None,
    customer_latitude: Decimal | None = None,
    customer_longitude: Decimal | None = None,
    review_count: int = 0,
    is_favorite: bool = False,
) -> ProviderResponse:
    distance = _distance_km(
        provider.service_latitude,
        provider.service_longitude,
        customer_latitude,
        customer_longitude,
    )
    return ProviderResponse(
        provider_id=provider.provider_id,
        owner_name=provider.owner_name,
        mess_name=provider.mess_name,
        city=provider.city,
        contact=provider.contact,
        provider_food_category=provider.provider_food_category,
        service_address_text=provider.service_address_text,
        service_place_id=provider.service_place_id,
        service_latitude=provider.service_latitude,
        service_longitude=provider.service_longitude,
        service_radius_km=provider.service_radius_km,
        rating=_format_rating(rating_value),
        review_count=int(review_count or 0),
        weekly_price=provider.weekly_price,
        monthly_price=provider.monthly_price,
        distance_km=distance,
        is_favorite=is_favorite,
        photo_urls=[
            provider_photo_url(photo.file_path)
            for photo in sorted(provider.photos, key=lambda item: (item.display_order, item.photo_id))
        ],
    )


def _resolve_provider_for_user(
    db: Session,
    current_user: User,
    provider_id: int | None = None,
    with_photos: bool = False,
) -> Provider:
    query = db.query(Provider)
    if with_photos:
        query = query.options(selectinload(Provider.photos))

    if provider_id is not None:
        provider = query.filter(Provider.provider_id == provider_id).first()
        if not provider:
            raise HTTPException(status_code=404, detail="Provider not found")
        if current_user.role == UserRole.provider and provider.owner_user_id != current_user.user_id:
            raise HTTPException(status_code=403, detail="Not authorized for this provider")
        return provider

    provider = query.filter(Provider.owner_user_id == current_user.user_id).first()
    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")
    return provider


@router.get("/public/top", response_model=list[ProviderResponse])
def list_public_top_providers(
    limit: int = Query(default=5, ge=1, le=10),
    diet_mode: str | None = Query(default=None, pattern="^(veg|nonveg)$"),
    db: Session = Depends(get_db),
):
    ratings_subquery = (
        db.query(
            Feedback.provider_id.label("provider_id"),
            func.avg(Feedback.rating).label("avg_rating"),
            func.count(Feedback.feedback_id).label("review_count"),
        )
        .group_by(Feedback.provider_id)
        .subquery()
    )

    computed_rating = func.coalesce(ratings_subquery.c.avg_rating, 0)
    review_count_col = func.coalesce(ratings_subquery.c.review_count, 0)
    results = (
        db.query(Provider, computed_rating.label("computed_rating"), review_count_col.label("review_count"))
        .options(selectinload(Provider.menu_items), selectinload(Provider.photos))
        .outerjoin(ratings_subquery, Provider.provider_id == ratings_subquery.c.provider_id)
        .order_by(computed_rating.desc(), review_count_col.desc(), Provider.provider_id.desc())
        .all()
    )

    providers: list[ProviderResponse] = []
    for provider, rating_value, rev_count in results:
        if diet_mode == "veg" and provider.provider_food_category != ProviderFoodCategory.pure_veg:
            continue

        providers.append(_serialize_provider(provider, rating_value, review_count=rev_count))
        if len(providers) >= limit:
            break

    return providers


@router.get("/public/{provider_id}", response_model=ProviderResponse)
def get_public_provider(
    provider_id: int,
    db: Session = Depends(get_db),
):
    ratings_subquery = (
        db.query(
            Feedback.provider_id.label("provider_id"),
            func.avg(Feedback.rating).label("avg_rating"),
            func.count(Feedback.feedback_id).label("review_count"),
        )
        .group_by(Feedback.provider_id)
        .subquery()
    )

    computed_rating = func.coalesce(ratings_subquery.c.avg_rating, 0)
    review_count_col = func.coalesce(ratings_subquery.c.review_count, 0)
    result = (
        db.query(Provider, computed_rating.label("computed_rating"), review_count_col.label("review_count"))
        .options(selectinload(Provider.menu_items), selectinload(Provider.photos))
        .outerjoin(ratings_subquery, Provider.provider_id == ratings_subquery.c.provider_id)
        .filter(Provider.provider_id == provider_id)
        .first()
    )

    if not result:
        raise HTTPException(status_code=404, detail="Provider not found")

    provider, rating_value, rev_count = result
    return _serialize_provider(provider, rating_value, review_count=rev_count)


@router.post("/create", response_model=ProviderResponse, status_code=status.HTTP_201_CREATED)
def create_provider(
    payload: ProviderCreateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value, UserRole.admin.value)),
):
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail="Deprecated endpoint. Provider profiles are created during provider registration via /api/v1/auth/register.",
    )


@router.get("", response_model=list[ProviderResponse])
def list_providers(
    city: str | None = Query(default=None),
    diet_mode: str | None = Query(default=None, pattern="^(veg|nonveg)$"),
    customer_latitude: Decimal | None = Query(default=None, ge=-90, le=90),
    customer_longitude: Decimal | None = Query(default=None, ge=-180, le=180),
    max_weekly_price: Decimal | None = Query(default=None, gt=0),
    min_rating: Decimal | None = Query(default=None, ge=0, le=5),
    sort_by: Literal["rating", "distance", "price_asc"] = Query(default="rating"),
    favorites_only: bool = Query(default=False),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    if (customer_latitude is None) != (customer_longitude is None):
        raise HTTPException(
            status_code=400,
            detail="Both customer_latitude and customer_longitude must be provided together.",
        )

    favorite_ids = {
        row[0]
        for row in db.query(FavoriteProvider.provider_id)
        .filter(FavoriteProvider.user_id == current_user.user_id)
        .all()
    }

    ratings_subquery = (
        db.query(
            Feedback.provider_id.label("provider_id"),
            func.avg(Feedback.rating).label("avg_rating"),
            func.count(Feedback.feedback_id).label("review_count"),
        )
        .group_by(Feedback.provider_id)
        .subquery()
    )

    computed_rating = func.coalesce(ratings_subquery.c.avg_rating, 0)
    review_count_col = func.coalesce(ratings_subquery.c.review_count, 0)

    query = (
        db.query(Provider, computed_rating.label("computed_rating"), review_count_col.label("review_count"))
        .options(selectinload(Provider.photos))
        .outerjoin(ratings_subquery, Provider.provider_id == ratings_subquery.c.provider_id)
    )
    if city:
        query = query.filter(Provider.city.ilike(f"%{city}%"))
    if diet_mode == "veg":
        query = query.filter(Provider.provider_food_category == ProviderFoodCategory.pure_veg)
    if max_weekly_price is not None:
        query = query.filter(Provider.weekly_price > 0, Provider.weekly_price <= max_weekly_price)
    if min_rating is not None:
        query = query.filter(computed_rating >= min_rating)

    results = query.all()

    providers: list[ProviderResponse] = []
    for provider, rating_value, rev_count in results:
        is_fav = provider.provider_id in favorite_ids
        if favorites_only and not is_fav:
            continue

        if customer_latitude is not None and customer_longitude is not None:
            distance = _distance_km(
                provider.service_latitude,
                provider.service_longitude,
                customer_latitude,
                customer_longitude,
            )
            if distance is None or provider.service_radius_km is None or distance > provider.service_radius_km:
                continue

        providers.append(
            _serialize_provider(
                provider,
                rating_value,
                customer_latitude=customer_latitude,
                customer_longitude=customer_longitude,
                review_count=rev_count,
                is_favorite=is_fav,
            )
        )

    if sort_by == "distance":
        providers.sort(
            key=lambda p: (
                p.distance_km is None,
                float(p.distance_km) if p.distance_km is not None else float("inf"),
                -float(p.rating),
                -p.review_count,
            )
        )
    elif sort_by == "price_asc":
        providers.sort(
            key=lambda p: (
                p.weekly_price <= 0,
                float(p.weekly_price) if p.weekly_price > 0 else float("inf"),
                -float(p.rating),
                -p.review_count,
            )
        )
    else:
        providers.sort(
            key=lambda p: (
                -float(p.rating),
                -p.review_count,
                -p.provider_id,
            )
        )

    return providers


@router.post("/{provider_id}/favorite", response_model=FavoriteResponse)
def add_favorite_provider(
    provider_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.customer.value)),
):
    provider = db.get(Provider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")

    existing = (
        db.query(FavoriteProvider)
        .filter(
            FavoriteProvider.user_id == current_user.user_id,
            FavoriteProvider.provider_id == provider_id,
        )
        .first()
    )
    if not existing:
        db.add(FavoriteProvider(user_id=current_user.user_id, provider_id=provider_id))
        db.commit()

    return {"provider_id": provider_id, "is_favorite": True}


@router.delete("/{provider_id}/favorite", response_model=FavoriteResponse)
def remove_favorite_provider(
    provider_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.customer.value)),
):
    (
        db.query(FavoriteProvider)
        .filter(
            FavoriteProvider.user_id == current_user.user_id,
            FavoriteProvider.provider_id == provider_id,
        )
        .delete(synchronize_session=False)
    )
    db.commit()
    return {"provider_id": provider_id, "is_favorite": False}


@router.get("/dispatch", response_model=list[DispatchMealItemResponse])
def get_provider_dispatch(
    service_date: date | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    provider = db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()
    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    target_date = service_date or today_local()
    rows = (
        db.query(SubscriptionMeal, User)
        .join(Subscription, SubscriptionMeal.subscription_id == Subscription.subscription_id)
        .join(User, SubscriptionMeal.user_id == User.user_id)
        .filter(
            SubscriptionMeal.provider_id == provider.provider_id,
            SubscriptionMeal.service_date == target_date,
            SubscriptionMeal.status != SubscriptionMealStatus.paused,
            Subscription.status != SubscriptionStatus.cancelled,
        )
        .order_by(SubscriptionMeal.meal_type.asc(), User.name.asc())
        .all()
    )

    day_enum = WEEKDAY_TO_DAY_OF_WEEK[target_date.weekday()]
    menu_rows = (
        db.query(MenuItem)
        .filter(MenuItem.provider_id == provider.provider_id, MenuItem.day == day_enum)
        .all()
    )
    dishes_by_meal = {item.meal_type.value: list(item.dishes or []) for item in menu_rows}

    return [
        {
            "subscription_meal_id": meal.subscription_meal_id,
            "subscription_id": meal.subscription_id,
            "user_id": user.user_id,
            "customer_name": user.name,
            "customer_phone": user.phone,
            "delivery_address": user.delivery_address or user.location_text or user.location,
            "service_date": meal.service_date,
            "meal_type": meal.meal_type,
            "status": meal.status,
            "delivery_status": meal.delivery_status,
            "delivery_updated_at": meal.delivery_updated_at,
            "dishes": dishes_by_meal.get(meal.meal_type.value, []),
        }
        for meal, user in rows
    ]


def _apply_dispatch_transition(
    db: Session,
    meal: SubscriptionMeal,
    next_status: str,
    provider_name: str,
    current_time,
    notified_customers: dict[int, list[str]],
) -> None:
    if meal.status in (SubscriptionMealStatus.cancelled, SubscriptionMealStatus.paused):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot update dispatch status for {meal.status.value} meal #{meal.subscription_meal_id}.",
        )

    current_rank = DISPATCH_ORDER.get(meal.delivery_status, 0)
    next_rank = DISPATCH_ORDER[next_status]
    if next_rank < current_rank:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Cannot move meal #{meal.subscription_meal_id} backward from {meal.delivery_status} to {next_status}.",
        )

    if next_rank == current_rank:
        return

    meal.delivery_status = next_status
    meal.delivery_updated_at = current_time
    if next_status == "delivered":
        meal.status = SubscriptionMealStatus.consumed
    db.add(meal)

    if next_status in ("out_for_delivery", "delivered"):
        notified_customers.setdefault(meal.user_id, []).append(
            f"{meal.meal_type.value} ({meal.service_date.isoformat()})"
        )


@router.patch("/dispatch/bulk", response_model=DispatchBulkUpdateResponse)
def bulk_update_dispatch_status(
    payload: DispatchBulkUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    provider = db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()
    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    query = (
        db.query(SubscriptionMeal)
        .join(Subscription, SubscriptionMeal.subscription_id == Subscription.subscription_id)
        .filter(
            SubscriptionMeal.provider_id == provider.provider_id,
            SubscriptionMeal.status == SubscriptionMealStatus.scheduled,
            Subscription.status == SubscriptionStatus.active,
        )
    )
    if payload.subscription_meal_ids:
        query = query.filter(SubscriptionMeal.subscription_meal_id.in_(payload.subscription_meal_ids))
    else:
        target_date = payload.service_date or today_local()
        query = query.filter(SubscriptionMeal.service_date == target_date)
        if payload.meal_type is not None:
            query = query.filter(SubscriptionMeal.meal_type == payload.meal_type)

    meals = query.with_for_update().all()
    if not meals:
        raise HTTPException(status_code=404, detail="No eligible meals found for dispatch update.")

    current_time = now_utc()
    notified_customers: dict[int, list[str]] = {}
    updated_count = 0
    for meal in meals:
        prev_status = meal.delivery_status
        _apply_dispatch_transition(
            db,
            meal,
            payload.delivery_status,
            provider.mess_name,
            current_time,
            notified_customers,
        )
        if meal.delivery_status != prev_status:
            updated_count += 1

    status_label = "Out for Delivery" if payload.delivery_status == "out_for_delivery" else "Delivered"
    for customer_id, meal_labels in notified_customers.items():
        create_notification(
            db,
            user_id=customer_id,
            title=f"Meal {status_label}",
            message=f"{provider.mess_name} marked {', '.join(meal_labels)} as {status_label.lower()}.",
            category="delivery",
        )

    db.commit()
    return {"updated_count": updated_count, "delivery_status": payload.delivery_status}


@router.patch("/dispatch/{meal_id}", response_model=DispatchMealItemResponse)
def update_dispatch_status(
    meal_id: int,
    payload: DispatchStatusUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    provider = db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()
    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    meal = (
        db.query(SubscriptionMeal)
        .filter(
            SubscriptionMeal.subscription_meal_id == meal_id,
            SubscriptionMeal.provider_id == provider.provider_id,
        )
        .with_for_update()
        .first()
    )
    if not meal:
        raise HTTPException(status_code=404, detail="Scheduled meal not found")

    current_time = now_utc()
    notified_customers: dict[int, list[str]] = {}
    _apply_dispatch_transition(
        db,
        meal,
        payload.delivery_status,
        provider.mess_name,
        current_time,
        notified_customers,
    )

    status_label = "Out for Delivery" if payload.delivery_status == "out_for_delivery" else "Delivered"
    for customer_id, meal_labels in notified_customers.items():
        create_notification(
            db,
            user_id=customer_id,
            title=f"Meal {status_label}",
            message=f"{provider.mess_name} marked {', '.join(meal_labels)} as {status_label.lower()}.",
            category="delivery",
        )

    db.commit()
    db.refresh(meal)
    customer = db.get(User, meal.user_id)
    day_enum = WEEKDAY_TO_DAY_OF_WEEK[meal.service_date.weekday()]
    menu_item = (
        db.query(MenuItem)
        .filter(
            MenuItem.provider_id == provider.provider_id,
            MenuItem.day == day_enum,
            MenuItem.meal_type == meal.meal_type,
        )
        .first()
    )
    return {
        "subscription_meal_id": meal.subscription_meal_id,
        "subscription_id": meal.subscription_id,
        "user_id": meal.user_id,
        "customer_name": customer.name if customer else "Customer",
        "customer_phone": customer.phone if customer else None,
        "delivery_address": (customer.delivery_address or customer.location_text or customer.location) if customer else None,
        "service_date": meal.service_date,
        "meal_type": meal.meal_type,
        "status": meal.status,
        "delivery_status": meal.delivery_status,
        "delivery_updated_at": meal.delivery_updated_at,
        "dishes": list(menu_item.dishes or []) if menu_item else [],
    }


@router.get("/profile", response_model=ProviderDashboardResponse)
def get_provider_profile(
    provider_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value, UserRole.admin.value)),
):
    provider = _resolve_provider_for_user(db, current_user, provider_id=provider_id, with_photos=True)

    active_subscriptions = db.query(Subscription).filter(
        Subscription.provider_id == provider.provider_id,
        Subscription.status == SubscriptionStatus.active,
    ).all()
    unique_customers = len(set(sub.user_id for sub in active_subscriptions))

    total_orders = db.query(Order).filter(Order.provider_id == provider.provider_id).count()
    menu_items_count = db.query(MenuItem).filter(MenuItem.provider_id == provider.provider_id).count()
    avg_rating = (
        db.query(func.avg(Feedback.rating))
        .filter(Feedback.provider_id == provider.provider_id)
        .scalar()
    )
    today = today_local()
    next_service_date = (
        db.query(func.min(SubscriptionMeal.service_date))
        .filter(
            SubscriptionMeal.provider_id == provider.provider_id,
            SubscriptionMeal.status == SubscriptionMealStatus.scheduled,
            SubscriptionMeal.service_date >= today,
        )
        .scalar()
    )
    upcoming_breakfast_count = db.query(SubscriptionMeal).filter(
        SubscriptionMeal.provider_id == provider.provider_id,
        SubscriptionMeal.service_date == next_service_date,
        SubscriptionMeal.meal_type == "breakfast",
        SubscriptionMeal.status == SubscriptionMealStatus.scheduled,
    ).count() if next_service_date else 0
    upcoming_lunch_count = db.query(SubscriptionMeal).filter(
        SubscriptionMeal.provider_id == provider.provider_id,
        SubscriptionMeal.service_date == next_service_date,
        SubscriptionMeal.meal_type == "lunch",
        SubscriptionMeal.status == SubscriptionMealStatus.scheduled,
    ).count() if next_service_date else 0
    upcoming_dinner_count = db.query(SubscriptionMeal).filter(
        SubscriptionMeal.provider_id == provider.provider_id,
        SubscriptionMeal.service_date == next_service_date,
        SubscriptionMeal.meal_type == "dinner",
        SubscriptionMeal.status == SubscriptionMealStatus.scheduled,
    ).count() if next_service_date else 0
    cancelled_breakfast_count = db.query(SubscriptionMeal).filter(
        SubscriptionMeal.provider_id == provider.provider_id,
        SubscriptionMeal.service_date == next_service_date,
        SubscriptionMeal.meal_type == "breakfast",
        SubscriptionMeal.status == SubscriptionMealStatus.cancelled,
    ).count() if next_service_date else 0
    cancelled_lunch_count = db.query(SubscriptionMeal).filter(
        SubscriptionMeal.provider_id == provider.provider_id,
        SubscriptionMeal.service_date == next_service_date,
        SubscriptionMeal.meal_type == "lunch",
        SubscriptionMeal.status == SubscriptionMealStatus.cancelled,
    ).count() if next_service_date else 0
    cancelled_dinner_count = db.query(SubscriptionMeal).filter(
        SubscriptionMeal.provider_id == provider.provider_id,
        SubscriptionMeal.service_date == next_service_date,
        SubscriptionMeal.meal_type == "dinner",
        SubscriptionMeal.status == SubscriptionMealStatus.cancelled,
    ).count() if next_service_date else 0
    cancelled_meals_count = db.query(SubscriptionMeal).filter(
        SubscriptionMeal.provider_id == provider.provider_id,
        SubscriptionMeal.status == SubscriptionMealStatus.cancelled,
    ).count()
    wallet_credit_issued = (
        db.query(func.coalesce(func.sum(WalletTransaction.amount), 0))
        .filter(
            WalletTransaction.transaction_type == WalletTransactionType.credit,
            WalletTransaction.source_type == "meal_cancellation",
        )
        .join(User, User.user_id == WalletTransaction.user_id)
        .join(SubscriptionMeal, SubscriptionMeal.subscription_meal_id == WalletTransaction.source_id)
        .filter(SubscriptionMeal.provider_id == provider.provider_id)
        .scalar()
    )

    return {
        "provider_id": provider.provider_id,
        "owner_user_id": provider.owner_user_id,
        "owner_name": provider.owner_name,
        "mess_name": provider.mess_name,
        "city": provider.city,
        "contact": provider.contact,
        "provider_food_category": provider.provider_food_category,
        "service_address_text": provider.service_address_text,
        "service_place_id": provider.service_place_id,
        "service_latitude": provider.service_latitude,
        "service_longitude": provider.service_longitude,
        "service_radius_km": provider.service_radius_km,
        "rating": _format_rating(avg_rating),
        "created_at": provider.created_at.isoformat() if provider.created_at else None,
        "active_customers": unique_customers,
        "total_orders": total_orders,
        "menu_items_count": menu_items_count,
        "next_service_date": next_service_date,
        "upcoming_breakfast_count": upcoming_breakfast_count,
        "upcoming_lunch_count": upcoming_lunch_count,
        "upcoming_dinner_count": upcoming_dinner_count,
        "cancelled_breakfast_count": cancelled_breakfast_count,
        "cancelled_lunch_count": cancelled_lunch_count,
        "cancelled_dinner_count": cancelled_dinner_count,
        "cancelled_meals_count": cancelled_meals_count,
        "wallet_credit_issued": _to_decimal(wallet_credit_issued or 0),
        "photos": [
            {
                "photo_id": photo.photo_id,
                "photo_url": provider_photo_url(photo.file_path),
                "display_order": photo.display_order,
                "is_primary": photo.is_primary,
                "created_at": photo.created_at,
            }
            for photo in sorted(provider.photos, key=lambda item: (item.display_order, item.photo_id))
        ],
    }


@router.get("/insights", response_model=ProviderInsightsResponse)
def get_provider_insights(
    range_key: str = Query("this_month", alias="range"),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    provider = db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()

    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    start_date, end_date = _provider_insights_range(range_key)

    orders_count = db.query(Order).filter(
        Order.provider_id == provider.provider_id,
        func.date(Order.created_at) >= start_date,
        func.date(Order.created_at) <= end_date,
    ).count()

    active_subscribers_count = (
        db.query(func.count(func.distinct(Subscription.user_id)))
        .filter(
            Subscription.provider_id == provider.provider_id,
            Subscription.status == SubscriptionStatus.active,
            Subscription.start_date <= end_date,
            Subscription.end_date >= start_date,
        )
        .scalar()
        or 0
    )

    provider_subscriptions = (
        db.query(Subscription)
        .filter(Subscription.provider_id == provider.provider_id)
        .order_by(Subscription.user_id.asc(), Subscription.start_date.asc(), Subscription.subscription_id.asc())
        .all()
    )

    subscriptions_by_user: dict[int, list[Subscription]] = {}
    for subscription in provider_subscriptions:
        subscriptions_by_user.setdefault(subscription.user_id, []).append(subscription)

    new_customers_by_day: dict[date, int] = {}
    not_renewed_by_day: dict[date, int] = {}
    new_customers_count = 0
    not_renewed_users: set[int] = set()
    ended_plans_count = 0
    renewed_count = 0

    for user_id, subscriptions in subscriptions_by_user.items():
        first_subscription = min(subscriptions, key=lambda item: item.created_at)
        first_created_date = first_subscription.created_at.date()
        if start_date <= first_created_date <= end_date:
            new_customers_count += 1
            new_customers_by_day[first_created_date] = new_customers_by_day.get(first_created_date, 0) + 1

        for index, subscription in enumerate(subscriptions):
            if subscription.status == SubscriptionStatus.cancelled:
                continue
            if not (start_date <= subscription.end_date <= end_date):
                continue

            ended_plans_count += 1
            has_future_plan = any(
                later_subscription.status != SubscriptionStatus.cancelled
                and later_subscription.start_date > subscription.end_date
                for later_subscription in subscriptions[index + 1 :]
            )
            if not has_future_plan:
                not_renewed_users.add(user_id)
                not_renewed_by_day[subscription.end_date] = not_renewed_by_day.get(subscription.end_date, 0) + 1
            else:
                renewed_count += 1

    average_rating_raw = (
        db.query(func.avg(Feedback.rating))
        .filter(
            Feedback.provider_id == provider.provider_id,
            func.date(Feedback.created_at) >= start_date,
            func.date(Feedback.created_at) <= end_date,
        )
        .scalar()
    )
    feedback_count = db.query(Feedback).filter(
        Feedback.provider_id == provider.provider_id,
        func.date(Feedback.created_at) >= start_date,
        func.date(Feedback.created_at) <= end_date,
    ).count()

    daily_trend = []
    current_day = start_date
    while current_day <= end_date:
        daily_trend.append(
            {
                "date": current_day,
                "new_customers_count": new_customers_by_day.get(current_day, 0),
                "not_renewed_count": not_renewed_by_day.get(current_day, 0),
            }
        )
        current_day += timedelta(days=1)

    return {
        "range_key": range_key,
        "start_date": start_date,
        "end_date": end_date,
        "orders_count": orders_count,
        "active_subscribers_count": int(active_subscribers_count),
        "new_customers_count": new_customers_count,
        "not_renewed_count": len(not_renewed_users),
        "ended_plans_count": ended_plans_count,
        "renewed_count": renewed_count,
        "average_rating": _format_rating(average_rating_raw),
        "feedback_count": feedback_count,
        "daily_trend": daily_trend,
    }


@router.put("/profile/location", response_model=ProviderResponse)
def update_provider_location(
    payload: ProviderLocationUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    provider = db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()

    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    provider.city = payload.city
    provider.service_address_text = payload.service_address_text
    provider.service_place_id = payload.service_place_id
    provider.service_latitude = payload.service_latitude
    provider.service_longitude = payload.service_longitude
    provider.service_radius_km = payload.service_radius_km
    current_user.location = payload.city[:120]

    db.add(provider)
    db.add(current_user)
    db.commit()
    db.refresh(provider)

    avg_rating = (
        db.query(func.avg(Feedback.rating))
        .filter(Feedback.provider_id == provider.provider_id)
        .scalar()
    )
    return _serialize_provider(provider, avg_rating)


@router.get("/pricing", response_model=ProviderPricingResponse)
def get_current_provider_pricing(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    provider = db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()

    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    return {
        "weekly_price": provider.weekly_price,
        "monthly_price": provider.monthly_price,
    }


@router.put("/pricing", response_model=ProviderPricingResponse)
def update_provider_pricing(
    payload: ProviderPricingUpdateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    provider = db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()

    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    provider.weekly_price = payload.weekly_price
    provider.monthly_price = payload.monthly_price
    db.commit()
    db.refresh(provider)

    return {
        "weekly_price": provider.weekly_price,
        "monthly_price": provider.monthly_price,
    }


@router.get("/{provider_id}/pricing", response_model=ProviderPricingResponse)
def get_provider_pricing(
    provider_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    provider = db.query(Provider).filter(Provider.provider_id == provider_id).first()

    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")

    return {
        "weekly_price": provider.weekly_price,
        "monthly_price": provider.monthly_price,
    }


@router.get("/photos", response_model=list[ProviderPhotoResponse])
def list_provider_photos(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    provider = db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()
    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    photos = (
        db.query(ProviderPhoto)
        .filter(ProviderPhoto.provider_id == provider.provider_id)
        .order_by(ProviderPhoto.display_order.asc(), ProviderPhoto.photo_id.asc())
        .all()
    )
    return [
        {
            "photo_id": photo.photo_id,
            "photo_url": provider_photo_url(photo.file_path),
            "display_order": photo.display_order,
            "is_primary": photo.is_primary,
            "created_at": photo.created_at,
        }
        for photo in photos
    ]


@router.post("/photos", response_model=list[ProviderPhotoResponse], status_code=status.HTTP_201_CREATED)
def upload_provider_photos(
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    provider = (
        db.query(Provider)
        .filter(Provider.owner_user_id == current_user.user_id)
        .with_for_update()
        .first()
    )
    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    if not files:
        raise HTTPException(status_code=400, detail="Please choose at least one image to upload.")

    existing_count = db.query(ProviderPhoto).filter(ProviderPhoto.provider_id == provider.provider_id).count()
    if existing_count + len(files) > 5:
        raise HTTPException(status_code=400, detail="You can upload at most 5 photos.")

    target_folder = provider_photo_folder(provider, current_user)
    base_order = next_display_order(db, provider.provider_id)
    created: list[ProviderPhoto] = []
    written_paths: list[Path] = []

    try:
        for index, file in enumerate(files):
            suffix = Path(file.filename or "").suffix.lower()
            allowed_mimes = ALLOWED_IMAGE_TYPES.get(suffix)
            content_type = (file.content_type or "").lower()
            if not allowed_mimes or (content_type and content_type not in allowed_mimes):
                raise HTTPException(
                    status_code=400,
                    detail="Only JPG, PNG, and WEBP images are allowed.",
                )

            max_bytes = settings.max_photo_upload_bytes
            content = file.file.read(max_bytes + 1)
            if len(content) > max_bytes:
                raise HTTPException(
                    status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                    detail="Each image must be 5 MB or smaller.",
                )
            if not _detect_image_format(content):
                raise HTTPException(
                    status_code=400,
                    detail="Invalid or corrupted image file.",
                )

            file_name = f"provider-{provider.provider_id}-{uuid4().hex[:12]}{suffix}"
            destination = target_folder / file_name
            destination.write_bytes(content)
            written_paths.append(destination)

            photo = ProviderPhoto(
                provider_id=provider.provider_id,
                file_path=provider_photo_storage_path(destination),
                display_order=base_order + index,
                is_primary=(existing_count == 0 and index == 0),
            )
            db.add(photo)
            created.append(photo)

        db.commit()
    except Exception:
        db.rollback()
        for path in written_paths:
            if path.exists():
                path.unlink()
        raise

    for photo in created:
        db.refresh(photo)

    return [
        {
            "photo_id": photo.photo_id,
            "photo_url": provider_photo_url(photo.file_path),
            "display_order": photo.display_order,
            "is_primary": photo.is_primary,
            "created_at": photo.created_at,
        }
        for photo in created
    ]


@router.delete("/photos/{photo_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_provider_photo(
    photo_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    provider = db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()
    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    photo = (
        db.query(ProviderPhoto)
        .filter(ProviderPhoto.photo_id == photo_id, ProviderPhoto.provider_id == provider.provider_id)
        .first()
    )
    if not photo:
        raise HTTPException(status_code=404, detail="Photo not found")

    was_primary = photo.is_primary
    file_path = provider_photo_local_path(photo.file_path)
    if file_path.exists():
        file_path.unlink()

    db.delete(photo)
    db.flush()

    if was_primary:
        next_photo = (
            db.query(ProviderPhoto)
            .filter(ProviderPhoto.provider_id == provider.provider_id)
            .order_by(ProviderPhoto.display_order.asc(), ProviderPhoto.photo_id.asc())
            .first()
        )
        if next_photo:
            next_photo.is_primary = True
            db.add(next_photo)

    db.commit()
    return None
