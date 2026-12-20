from decimal import Decimal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.db import get_db
from app.deps import get_current_user, require_roles
from app.models import DishFoodType, MenuItem, Provider, ProviderFoodCategory, User, UserRole
from app.schemas import MenuItemResponse, MenuUploadRequest


router = APIRouter(prefix="/menu", tags=["Menu"])


def _normalize_dish_items(payload: MenuUploadRequest) -> list[dict[str, str]]:
    if payload.dish_items:
        normalized = [
            {
                "name": item.name.strip(),
                "food_type": item.food_type.value,
            }
            for item in payload.dish_items
            if item.name.strip()
        ]
        if normalized:
            return normalized

    if payload.dishes:
        normalized = [
            {
                "name": dish.strip(),
                "food_type": DishFoodType.veg.value,
            }
            for dish in payload.dishes
            if dish.strip()
        ]
        if normalized:
            return normalized

    raise HTTPException(status_code=400, detail="At least one dish is required")


def _serialize_menu_item(item: MenuItem) -> dict:
    dish_items = list(item.dish_items or [])
    if not dish_items and item.dishes:
        dish_items = [
            {
                "name": str(dish).strip(),
                "food_type": DishFoodType.veg.value,
            }
            for dish in item.dishes
            if str(dish).strip()
        ]
    return {
        "menu_id": item.menu_id,
        "provider_id": item.provider_id,
        "day": item.day,
        "meal_type": item.meal_type,
        "dishes": list(item.dishes or []),
        "dish_items": dish_items,
    }


@router.post("/upload", response_model=MenuItemResponse, status_code=status.HTTP_201_CREATED)
def upload_menu(
    payload: MenuUploadRequest,
    provider_id: int | None = Query(default=None),
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value, UserRole.admin.value)),
):
    if provider_id is not None:
        provider = db.get(Provider, provider_id)
        if not provider:
            raise HTTPException(status_code=404, detail="Provider not found")
        if current_user.role == UserRole.provider and provider.owner_user_id != current_user.user_id:
            raise HTTPException(status_code=403, detail="Not authorized to modify this provider's menu")
    else:
        provider = (
            db.query(Provider)
            .filter(Provider.owner_user_id == current_user.user_id)
            .first()
        )
        if not provider:
            raise HTTPException(status_code=404, detail="Provider profile not found")

    dish_items = _normalize_dish_items(payload)
    if (
        provider.provider_food_category == ProviderFoodCategory.pure_veg
        and any(item["food_type"] == DishFoodType.nonveg.value for item in dish_items)
    ):
        raise HTTPException(
            status_code=400,
            detail="Pure veg providers cannot add non-veg dishes.",
        )

    dishes = [item["name"] for item in dish_items]

    existing = (
        db.query(MenuItem)
        .filter(
            MenuItem.provider_id == provider.provider_id,
            MenuItem.day == payload.day,
            MenuItem.meal_type == payload.meal_type,
        )
        .first()
    )

    if existing:
        existing.dishes = dishes
        existing.dish_items = dish_items
        existing.price = Decimal("0")
        db.commit()
        db.refresh(existing)
        return _serialize_menu_item(existing)

    item = MenuItem(
        provider_id=provider.provider_id,
        day=payload.day,
        meal_type=payload.meal_type,
        dishes=dishes,
        dish_items=dish_items,
        price=Decimal("0"),
        image_url=None,
    )
    db.add(item)
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Menu item for this day and meal already exists; please retry.",
        ) from exc

    db.refresh(item)
    return _serialize_menu_item(item)


@router.get("/me", response_model=list[MenuItemResponse])
def get_my_menu(
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    """Get current provider's menu items"""
    provider = (
        db.query(Provider)
        .filter(Provider.owner_user_id == current_user.user_id)
        .first()
    )

    if not provider:
        raise HTTPException(status_code=404, detail="Provider profile not found")

    items = (
        db.query(MenuItem)
        .filter(MenuItem.provider_id == provider.provider_id)
        .order_by(MenuItem.day, MenuItem.meal_type)
        .all()
    )
    return [_serialize_menu_item(item) for item in items]


@router.get("/provider/{provider_id}", response_model=list[MenuItemResponse])
def get_provider_menu(
    provider_id: int,
    db: Session = Depends(get_db),
    _: User = Depends(get_current_user),
):
    """Get menu items for a specific provider"""
    provider = db.get(Provider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")

    items = (
        db.query(MenuItem)
        .filter(MenuItem.provider_id == provider_id)
        .order_by(MenuItem.day, MenuItem.meal_type)
        .all()
    )
    return [_serialize_menu_item(item) for item in items]


@router.get("/public/provider/{provider_id}", response_model=list[MenuItemResponse])
def get_public_provider_menu(
    provider_id: int,
    db: Session = Depends(get_db),
):
    """Get menu items for a specific provider without authentication."""
    provider = db.get(Provider, provider_id)
    if not provider:
        raise HTTPException(status_code=404, detail="Provider not found")

    items = (
        db.query(MenuItem)
        .filter(MenuItem.provider_id == provider_id)
        .order_by(MenuItem.day, MenuItem.meal_type)
        .all()
    )
    return [_serialize_menu_item(item) for item in items]


@router.delete("/{menu_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_menu_item(
    menu_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(require_roles(UserRole.provider.value)),
):
    """Delete a menu item - only provider who owns it can delete"""
    menu_item = db.get(MenuItem, menu_id)
    if not menu_item:
        raise HTTPException(status_code=404, detail="Menu item not found")

    if menu_item.provider.owner_user_id != current_user.user_id:
        raise HTTPException(status_code=403, detail="Cannot delete another provider's menu item")

    db.delete(menu_item)
    db.commit()
    return None
