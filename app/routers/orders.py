from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import require_roles
from app.models import Order, PaymentStatus, Provider, SubscriptionPlan, User, UserRole
from app.schemas import OrderCreateRequest, OrderDetailResponse, OrderResponse
from app.services import get_plan_price, quantize_money, today_local


router = APIRouter(prefix="/orders", tags=["Orders"])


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
                detail="Not authorized to view orders for this provider",
            )
        return provider

    provider = (
        db.query(Provider).filter(Provider.owner_user_id == current_user.user_id).first()
    )
    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")
    return provider


@router.post("/create", response_model=OrderResponse, status_code=status.HTTP_201_CREATED)
def create_order(
    payload: OrderCreateRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.customer.value)),
):
    provider = db.get(Provider, payload.provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")

    if payload.order_type.value != "subscription":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="One-time orders are not supported. Please use /subscriptions/checkout to create a subscription.",
        )

    if payload.end_date is None:
        raise HTTPException(status_code=400, detail="end_date is required for subscription")

    if payload.start_date < today_local():
        raise HTTPException(status_code=400, detail="Order start_date cannot be in the past.")

    if payload.end_date < payload.start_date:
        raise HTTPException(status_code=400, detail="end_date must be on or after start_date.")

    total_days = (payload.end_date - payload.start_date).days + 1
    if total_days not in (7, 30):
        raise HTTPException(
            status_code=400,
            detail="Subscription duration must be 7 days (weekly) or 30 days (monthly).",
        )

    plan_type = SubscriptionPlan.weekly if total_days == 7 else SubscriptionPlan.monthly
    expected_amount = get_plan_price(provider, plan_type)
    if expected_amount <= 0:
        raise HTTPException(status_code=400, detail="Provider pricing is not configured.")

    if quantize_money(payload.total_amount) != expected_amount:
        raise HTTPException(
            status_code=400,
            detail="total_amount does not match provider plan pricing.",
        )

    order = Order(
        user_id=current_user.user_id,
        provider_id=payload.provider_id,
        order_type=payload.order_type,
        payment_status=PaymentStatus.pending,
        start_date=payload.start_date,
        end_date=payload.end_date,
        total_amount=expected_amount,
    )
    db.add(order)
    db.commit()
    db.refresh(order)
    return order


@router.get("/provider", response_model=list[OrderDetailResponse])
def list_provider_orders(
    provider_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value, UserRole.admin.value)),
):
    provider = _resolve_provider(db, current_user, provider_id)

    orders = (
        db.query(Order, User.name.label("customer_name"))
        .join(User, Order.user_id == User.user_id)
        .filter(Order.provider_id == provider.provider_id)
        .order_by(Order.created_at.desc())
        .all()
    )

    return [
        {
            "order_id": order.order_id,
            "user_id": order.user_id,
            "provider_id": order.provider_id,
            "order_type": order.order_type,
            "payment_status": order.payment_status,
            "start_date": order.start_date,
            "end_date": order.end_date,
            "total_amount": order.total_amount,
            "created_at": order.created_at,
            "customer_name": customer_name,
        }
        for order, customer_name in orders
    ]
