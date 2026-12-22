import os
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("ENVIRONMENT", "development")

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.security import create_access_token, verify_password
from app.db import Base, get_db
from app.main import app
from app.models import (
    DayOfWeek,
    MealType,
    MenuItem,
    Order,
    PaymentStatus,
    Provider,
    SubscriptionPlan,
    User,
    UserRole,
    Wallet,
    WalletTransaction,
    WalletTransactionType,
)
from app.services import record_wallet_transaction


def _setup_test_app(tmp_path: Path):
    from app.core.config import settings

    settings.uploads_dir = str(tmp_path / "uploads")
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _register_sqlite_functions(dbapi_connection, _):
        dbapi_connection.create_function("mod", 2, lambda a, b: a % b)

    Base.metadata.create_all(bind=engine)
    TestingSessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    def override_get_db():
        db = TestingSessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    return TestClient(app), TestingSessionLocal


def _register_provider(client: TestClient, email="prov@example.com", phone="9876543210"):
    res = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Chef Anita",
            "email": email,
            "phone": phone,
            "password": "Password1",
            "role": "provider",
            "mess_name": "Annapurna Mess",
            "provider_food_category": "pure_veg",
            "city": "Pune",
            "service_address_text": "Kothrud, Pune",
            "service_place_id": "place_123",
            "service_latitude": "18.507400",
            "service_longitude": "73.807700",
            "service_radius_km": "5",
        },
    )
    assert res.status_code == 201, res.text
    login = client.post("/api/v1/auth/login", json={"email": email.upper(), "password": "Password1"})
    assert login.status_code == 200, login.text
    return login.json()


def _register_customer(client: TestClient, email="cust@example.com", phone="9123456789"):
    res = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Rahul Customer",
            "email": email,
            "phone": phone,
            "password": "Password1",
            "role": "customer",
        },
    )
    assert res.status_code == 201, res.text
    login = client.post("/api/v1/auth/login", json={"email": email, "password": "Password1"})
    assert login.status_code == 200, login.text
    return login.json()


def run_all_tests(tmp_path: Path) -> None:
    client, SessionLocal = _setup_test_app(tmp_path)

    # 1. Security: plaintext password fallback removed & invalid JWT sub returns 401
    assert verify_password("secret", "secret") is False
    bad_token = create_access_token(subject="not-an-int", role="customer")
    res = client.get("/api/v1/users/profile", headers={"Authorization": f"Bearer {bad_token}"})
    assert res.status_code == 401, res.text

    # 2. Auth: duplicate phone variants & email case-insensitivity
    prov_auth = _register_provider(client)
    cust_auth = _register_customer(client)
    dup_phone = client.post(
        "/api/v1/auth/register",
        json={
            "name": "Dup Phone",
            "email": "dup@example.com",
            "phone": "+919123456789",
            "password": "Password1",
            "role": "customer",
        },
    )
    assert dup_phone.status_code == 409, dup_phone.text

    prov_headers = {"Authorization": f"Bearer {prov_auth['access_token']}"}
    cust_headers = {"Authorization": f"Bearer {cust_auth['access_token']}"}

    # 3. Password change invalidates existing token
    pw_res = client.put(
        "/api/v1/users/password",
        json={"current_password": "Password1", "new_password": "Password2"},
        headers=cust_headers,
    )
    assert pw_res.status_code == 200, pw_res.text
    old_tok_res = client.get("/api/v1/users/profile", headers=cust_headers)
    assert old_tok_res.status_code == 401
    cust_login = client.post("/api/v1/auth/login", json={"email": "cust@example.com", "password": "Password2"})
    assert cust_login.status_code == 200
    cust_headers = {"Authorization": f"Bearer {cust_login.json()['access_token']}"}

    # 4. Photo upload: reject SVG (Stored XSS), accept real PNG, no PII in URL, promote primary on delete
    bad_svg = client.post(
        "/api/v1/providers/photos",
        files=[("files", ("xss.svg", b"<svg><script>alert(1)</script></svg>", "image/svg+xml"))],
        headers=prov_headers,
    )
    assert bad_svg.status_code == 400, bad_svg.text

    png_bytes = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    up1 = client.post(
        "/api/v1/providers/photos",
        files=[
            ("files", ("one.png", png_bytes, "image/png")),
            ("files", ("two.png", png_bytes, "image/png")),
        ],
        headers=prov_headers,
    )
    assert up1.status_code == 201, up1.text
    photos = up1.json()
    assert len(photos) == 2
    assert photos[0]["is_primary"] is True
    assert "prov@example.com" not in photos[0]["photo_url"]
    assert "9876543210" not in photos[0]["photo_url"]

    del_res = client.delete(f"/api/v1/providers/photos/{photos[0]['photo_id']}", headers=prov_headers)
    assert del_res.status_code == 204
    remaining = client.get("/api/v1/providers/photos", headers=prov_headers).json()
    assert len(remaining) == 1
    assert remaining[0]["is_primary"] is True

    # 5. Menu upload & provider profile
    prov_profile = client.get("/api/v1/providers/profile", headers=prov_headers).json()
    provider_id = prov_profile["provider_id"]
    tomorrow = date.today() + timedelta(days=1)
    tomorrow_day = DayOfWeek(["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"][tomorrow.weekday()])
    menu_res = client.post(
        "/api/v1/menu/upload",
        json={"day": tomorrow_day.value, "meal_type": "lunch", "dishes": ["Dal Fry", "Jeera Rice"]},
        headers=prov_headers,
    )
    assert menu_res.status_code == 201, menu_res.text

    # 6. Subscriptions/manage blocked for customer
    free_sub = client.post(
        "/api/v1/subscriptions/manage",
        json={
            "provider_id": provider_id,
            "plan_type": "weekly",
            "start_date": tomorrow.isoformat(),
            "end_date": (tomorrow + timedelta(days=6)).isoformat(),
            "status": "active",
        },
        headers=cust_headers,
    )
    assert free_sub.status_code == 403, free_sub.text

    # 7. Order tampering rejected
    tamper_order = client.post(
        "/api/v1/orders/create",
        json={
            "provider_id": provider_id,
            "order_type": "subscription",
            "start_date": tomorrow.isoformat(),
            "end_date": (tomorrow + timedelta(days=6)).isoformat(),
            "total_amount": "0.01",
        },
        headers=cust_headers,
    )
    assert tamper_order.status_code == 400, tamper_order.text

    # 8. Unpaid pending order cannot submit feedback
    valid_order = client.post(
        "/api/v1/orders/create",
        json={
            "provider_id": provider_id,
            "order_type": "subscription",
            "start_date": tomorrow.isoformat(),
            "end_date": (tomorrow + timedelta(days=6)).isoformat(),
            "total_amount": "899.00",
        },
        headers=cust_headers,
    )
    assert valid_order.status_code == 201, valid_order.text
    unpaid_fb = client.post(
        "/api/v1/feedback/submit",
        json={"provider_id": provider_id, "rating": 4.5, "comment": "Nice"},
        headers=cust_headers,
    )
    assert unpaid_fb.status_code == 400, unpaid_fb.text

    # 9. Checkout + Payment amount bypass rejected + valid verify activates subscription & meals with dishes
    checkout = client.post(
        "/api/v1/subscriptions/checkout",
        json={"provider_id": provider_id, "plan_type": "weekly", "start_date": tomorrow.isoformat()},
        headers=cust_headers,
    )
    assert checkout.status_code == 201, checkout.text
    order_id = checkout.json()["order_id"]

    intent = client.post(
        "/api/v1/payments/create",
        json={"order_id": order_id, "payment_gateway": "tfd_direct"},
        headers=cust_headers,
    )
    assert intent.status_code == 201, intent.text
    tx_id = intent.json()["transaction_id"]

    bad_amt = client.post(
        "/api/v1/payments/verify",
        json={
            "order_id": order_id,
            "amount": "0.01",
            "status": "paid",
            "transaction_id": tx_id,
            "payment_gateway": "tfd_direct",
        },
        headers=cust_headers,
    )
    assert bad_amt.status_code == 400, bad_amt.text

    good_pay = client.post(
        "/api/v1/payments/verify",
        json={
            "order_id": order_id,
            "amount": intent.json()["amount"],
            "status": "paid",
            "transaction_id": tx_id,
            "payment_gateway": "tfd_direct",
        },
        headers=cust_headers,
    )
    assert good_pay.status_code == 201, good_pay.text

    # 10. Meals enriched with dishes and sum(unit_price) == base_price (899.00)
    meals = client.get("/api/v1/subscriptions/meals/me", headers=cust_headers).json()
    assert len(meals) == 21
    assert sum(Decimal(str(m["unit_price"])) for m in meals) == Decimal("899.00")
    tomorrow_lunch = [m for m in meals if m["service_date"] == tomorrow.isoformat() and m["meal_type"] == "lunch"][0]
    assert tomorrow_lunch["dishes"] == ["Dal Fry", "Jeera Rice"]

    # 11. Paid feedback works & public feedback omits user_id
    paid_fb = client.post(
        "/api/v1/feedback/submit",
        json={"provider_id": provider_id, "rating": 4.5, "comment": "Great food"},
        headers=cust_headers,
    )
    assert paid_fb.status_code == 201, paid_fb.text
    pub_fb = client.get(f"/api/v1/feedback/public/provider?provider_id={provider_id}").json()
    assert len(pub_fb) == 1
    assert "user_id" not in pub_fb[0]

    # 12. 100% wallet-covered checkout (amount == 0) succeeds after subscription cancellation refund
    sub_id = meals[0]["subscription_id"]
    cancel_sub = client.delete(f"/api/v1/subscriptions/{sub_id}", headers=cust_headers)
    assert cancel_sub.status_code == 200, cancel_sub.text

    # Re-seed wallet >= 899.00 via SessionLocal and test 0.00 payable checkout
    with SessionLocal() as db:
        user = db.query(User).filter(User.email == "cust@example.com").one()
        wallet = db.query(Wallet).filter(Wallet.user_id == user.user_id).one()
        record_wallet_transaction(db, wallet, WalletTransactionType.credit, Decimal("1000.00"), note="Topup")
        db.commit()

    zero_checkout = client.post(
        "/api/v1/subscriptions/checkout",
        json={"provider_id": provider_id, "plan_type": "weekly", "start_date": tomorrow.isoformat()},
        headers=cust_headers,
    )
    assert zero_checkout.status_code == 201, zero_checkout.text
    assert Decimal(str(zero_checkout.json()["payable_amount"])) == Decimal("0.00")
    zero_intent = client.post(
        "/api/v1/payments/create",
        json={"order_id": zero_checkout.json()["order_id"], "payment_gateway": "tfd_direct"},
        headers=cust_headers,
    ).json()
    zero_verify = client.post(
        "/api/v1/payments/verify",
        json={
            "order_id": zero_checkout.json()["order_id"],
            "amount": zero_intent["amount"],
            "status": "paid",
            "transaction_id": zero_intent["transaction_id"],
            "payment_gateway": "tfd_direct",
        },
        headers=cust_headers,
    )
    assert zero_verify.status_code == 201, zero_verify.text


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        run_all_tests(Path(tmp))
        print("ALL BACKEND TESTS PASSED")
