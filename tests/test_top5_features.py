import os
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")
os.environ.setdefault("ENVIRONMENT", "development")

from fastapi.testclient import TestClient

from tests.test_security_and_flows import (
    _register_customer,
    _register_provider,
    _setup_test_app,
)


def run_feature_tests(tmp_path: Path) -> None:
    client, _ = _setup_test_app(tmp_path)

    prov_auth = _register_provider(client, email="kitchen@example.com", phone="9876500001")
    cust_auth = _register_customer(client, email="foodie@example.com", phone="9876500002")
    other_cust_auth = _register_customer(client, email="other@example.com", phone="9876500003")

    prov_headers = {"Authorization": f"Bearer {prov_auth['access_token']}"}
    cust_headers = {"Authorization": f"Bearer {cust_auth['access_token']}"}
    other_headers = {"Authorization": f"Bearer {other_cust_auth['access_token']}"}

    prov_profile = client.get("/api/v1/providers/profile", headers=prov_headers).json()
    provider_id = prov_profile["provider_id"]

    # Feature 4: Favorites + Discovery Filters & Sorting
    fav_add = client.post(f"/api/v1/providers/{provider_id}/favorite", headers=cust_headers)
    assert fav_add.status_code == 200 and fav_add.json()["is_favorite"] is True

    fav_list = client.get(
        "/api/v1/providers?favorites_only=true&sort_by=price_asc&max_weekly_price=1000",
        headers=cust_headers,
    )
    assert fav_list.status_code == 200
    assert len(fav_list.json()) == 1
    assert fav_list.json()[0]["is_favorite"] is True

    other_fav_list = client.get("/api/v1/providers?favorites_only=true", headers=other_headers)
    assert other_fav_list.status_code == 200 and len(other_fav_list.json()) == 0

    fav_del = client.delete(f"/api/v1/providers/{provider_id}/favorite", headers=cust_headers)
    assert fav_del.status_code == 200 and fav_del.json()["is_favorite"] is False

    # Activate a weekly subscription starting tomorrow + 2 days so all meals are safely pre-cutoff
    start_date = date.today() + timedelta(days=2)
    checkout = client.post(
        "/api/v1/subscriptions/checkout",
        json={"provider_id": provider_id, "plan_type": "weekly", "start_date": start_date.isoformat()},
        headers=cust_headers,
    ).json()
    intent = client.post(
        "/api/v1/payments/create",
        json={"order_id": checkout["order_id"], "payment_gateway": "tfd_direct"},
        headers=cust_headers,
    ).json()
    verify = client.post(
        "/api/v1/payments/verify",
        json={
            "order_id": checkout["order_id"],
            "amount": intent["amount"],
            "status": "paid",
            "transaction_id": intent["transaction_id"],
            "payment_gateway": "tfd_direct",
        },
        headers=cust_headers,
    )
    assert verify.status_code == 201, verify.text

    meals = client.get("/api/v1/subscriptions/meals/me", headers=cust_headers).json()
    assert len(meals) == 21
    assert all(m["is_cancellable"] is True for m in meals)
    sub_id = meals[0]["subscription_id"]

    # Feature 3: Atomic Bulk Meal Skip (skip 2 meals on day 1)
    day1_meals = [m for m in meals if m["service_date"] == start_date.isoformat()]
    skip_ids = [day1_meals[0]["subscription_meal_id"], day1_meals[1]["subscription_meal_id"]]
    bulk_skip = client.post(
        "/api/v1/subscriptions/meals/cancel",
        json={"subscription_meal_ids": skip_ids},
        headers=cust_headers,
    )
    assert bulk_skip.status_code == 200, bulk_skip.text
    assert len(bulk_skip.json()["cancelled_meals"]) == 2
    expected_credit = sum(Decimal(str(m["unit_price"])) for m in day1_meals[:2])
    assert Decimal(str(bulk_skip.json()["credited_amount"])) == expected_credit

    # Repeating or including an already-cancelled meal fails atomically with 409
    bad_batch = client.post(
        "/api/v1/subscriptions/meals/cancel",
        json={"subscription_meal_ids": [skip_ids[0], day1_meals[2]["subscription_meal_id"]]},
        headers=cust_headers,
    )
    assert bad_batch.status_code == 409

    # Feature 1: Subscription Pause & Resume (pause 2 days: start+1 .. start+2)
    pause_start = start_date + timedelta(days=1)
    pause_end = start_date + timedelta(days=2)
    pause_res = client.post(
        f"/api/v1/subscriptions/{sub_id}/pause",
        json={"pause_start": pause_start.isoformat(), "pause_end": pause_end.isoformat(), "reason": "Travel"},
        headers=cust_headers,
    )
    assert pause_res.status_code == 200, pause_res.text
    assert pause_res.json()["paused_meals_count"] == 6
    assert pause_res.json()["status"] == "paused"

    # Paused meals excluded from provider dispatch
    paused_dispatch = client.get(
        f"/api/v1/providers/dispatch?service_date={pause_start.isoformat()}",
        headers=prov_headers,
    )
    assert paused_dispatch.status_code == 200 and len(paused_dispatch.json()) == 0

    resume_res = client.post(
        f"/api/v1/subscriptions/{sub_id}/resume",
        json={},
        headers=cust_headers,
    )
    assert resume_res.status_code == 200, resume_res.text
    assert resume_res.json()["resumed_meals_count"] == 6
    assert resume_res.json()["status"] == "active"
    assert resume_res.json()["new_end_date"] == (start_date + timedelta(days=8)).isoformat()

    # Feature 2: Kitchen Dispatch & Live Meal Delivery Tracker
    dispatch = client.get(
        f"/api/v1/providers/dispatch?service_date={start_date.isoformat()}",
        headers=prov_headers,
    )
    assert dispatch.status_code == 200
    scheduled_day1 = [d for d in dispatch.json() if d["status"] == "scheduled"]
    assert len(scheduled_day1) == 1
    target_meal_id = scheduled_day1[0]["subscription_meal_id"]

    # Mark preparing -> customer skip must now be blocked (409)
    prep = client.patch(
        f"/api/v1/providers/dispatch/{target_meal_id}",
        json={"delivery_status": "preparing"},
        headers=prov_headers,
    )
    assert prep.status_code == 200 and prep.json()["delivery_status"] == "preparing"

    locked_skip = client.post(
        "/api/v1/subscriptions/meals/cancel",
        json={"subscription_meal_ids": [target_meal_id]},
        headers=cust_headers,
    )
    assert locked_skip.status_code == 409

    # Bulk advance to out_for_delivery and then delivered (sets status == consumed)
    bulk_ofd = client.patch(
        "/api/v1/providers/dispatch/bulk",
        json={"service_date": start_date.isoformat(), "delivery_status": "out_for_delivery"},
        headers=prov_headers,
    )
    assert bulk_ofd.status_code == 200 and bulk_ofd.json()["updated_count"] == 1

    bulk_del = client.patch(
        "/api/v1/providers/dispatch/bulk",
        json={"service_date": start_date.isoformat(), "delivery_status": "delivered"},
        headers=prov_headers,
    )
    assert bulk_del.status_code == 200 and bulk_del.json()["updated_count"] == 1

    refreshed_meals = client.get("/api/v1/subscriptions/meals/me", headers=cust_headers).json()
    delivered_meal = [m for m in refreshed_meals if m["subscription_meal_id"] == target_meal_id][0]
    assert delivered_meal["delivery_status"] == "delivered"
    assert delivered_meal["status"] == "consumed"

    # Feature 5: In-App Notification Center (aggregated, no 'preparing' spam, IDOR protected)
    notifs = client.get("/api/v1/notifications", headers=cust_headers).json()
    # Expected: Activated, Meal Skip Credited (1 aggregated), Paused, Resumed, Out for Delivery, Delivered = 6
    assert notifs["unread_count"] == 6, notifs
    titles = [n["title"] for n in notifs["items"]]
    assert "Meal Out for Delivery" in titles
    assert "Meal Delivered" in titles
    assert not any("Preparing" in t for t in titles)

    first_notif_id = notifs["items"][0]["notification_id"]
    idor_read = client.post(f"/api/v1/notifications/{first_notif_id}/read", headers=other_headers)
    assert idor_read.status_code == 404

    read_one = client.post(f"/api/v1/notifications/{first_notif_id}/read", headers=cust_headers)
    assert read_one.status_code == 200 and read_one.json()["is_read"] is True

    read_all = client.post("/api/v1/notifications/read-all", headers=cust_headers)
    assert read_all.status_code == 200
    assert client.get("/api/v1/notifications", headers=cust_headers).json()["unread_count"] == 0


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        run_feature_tests(Path(tmp))
        print("ALL TOP 5 FEATURE TESTS PASSED")
