import json
import logging
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, select, text

from app import auth, azure_standard, db as database
from app.app_settings import decrypt_value
from app.db import get_db, settings
from app.main import app
from app.models import (
    AzureStandardConnection, AzureStandardImportedLine, PantryItem, Product,
)

BASE = "/api/sync/azure-standard"
USERNAME = "shopper@example.test"
PASSWORD = "super-secret-azure-password-123"
COOKIE_VALUE = "azure-session-cookie-secret-xyz"
SECRETS = (PASSWORD, COOKIE_VALUE)


class FakeAzure:
    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.login_status = 200
        self.login_body: dict = {"person": {"id": 4242}}
        self.login_cookies: dict[str, str] = {"as_session": COOKIE_VALUE}
        self.orders: list[dict] = []
        self.order_lines: dict[str, list[dict]] = {}
        self.order_page_cap = 250
        self.line_page_cap = 250
        self.orders_status = 200
        self.lines_status = 200
        self.fail_on = lambda request: False
        self.during_orders = lambda: None
        self.rotated_cookie: str | None = None
        self.extra_set_cookies: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail_on(request):
            return httpx.Response(500, text=f"upstream boom {PASSWORD} {COOKIE_VALUE}")
        assert request.url.host == "api.azurestandard.com"
        path = request.url.path

        if path == "/login":
            assert request.method == "POST"
            body = json.loads(request.content)
            assert body["username"] == USERNAME
            if self.login_status != 200:
                return httpx.Response(self.login_status, json=self.login_body)
            headers = [
                ("set-cookie", f"{name}={value}; Path=/; HttpOnly")
                for name, value in self.login_cookies.items()
            ]
            return httpx.Response(200, json=self.login_body, headers=headers)

        cookie_header = request.headers.get("cookie", "")
        if self.orders_status in {401, 403} and path == "/orders":
            return httpx.Response(self.orders_status, json={"code": self.orders_status, "message": "unauthorized"})
        if self.lines_status in {401, 403} and path == "/order-lines":
            return httpx.Response(self.lines_status, json={"code": self.lines_status, "message": "unauthorized"})
        assert f"as_session={COOKIE_VALUE}" in cookie_header or (
            self.rotated_cookie and f"as_session={self.rotated_cookie}" in cookie_header
        ) or any(
            cookie_str.split(";", 1)[0] in cookie_header for cookie_str in self.extra_set_cookies
        )

        if path == "/orders":
            self.during_orders()
            if self.orders_status != 200:
                return httpx.Response(self.orders_status, text=f"error {COOKIE_VALUE}")
            assert request.method == "GET"
            assert "offset" not in request.url.params
            limit = min(int(request.url.params["limit"]), self.order_page_cap)
            start = int(request.url.params["start"])
            headers = []
            if self.rotated_cookie:
                headers.append(("set-cookie", f"as_session={self.rotated_cookie}; Path=/; HttpOnly"))
            for cookie_str in self.extra_set_cookies:
                headers.append(("set-cookie", cookie_str))
            return httpx.Response(200, json=self.orders[start:start + limit], headers=headers)

        if path == "/order-lines":
            if self.lines_status != 200:
                return httpx.Response(self.lines_status, text=f"error {COOKIE_VALUE}")
            assert request.method == "GET"
            assert set(request.url.params) == {"order", "limit", "start"}
            order_id = request.url.params["order"]
            assert request.url.params["limit"] == "250"
            start = int(request.url.params["start"])
            limit = min(int(request.url.params["limit"]), self.line_page_cap)
            if order_id not in self.order_lines:
                return httpx.Response(404, json={"code": 404})
            return httpx.Response(200, json=self.order_lines[order_id][start:start + limit])

        raise AssertionError(f"Unexpected request: {request.method} {request.url}")


@pytest.fixture
def azure(monkeypatch):
    fake = FakeAzure()
    client_type = httpx.Client

    def mock_client(**kwargs):
        assert 0 < kwargs["timeout"] <= 10
        return client_type(transport=httpx.MockTransport(fake), **kwargs)

    monkeypatch.setattr(azure_standard, "Client", mock_client)
    return fake


def db_session():
    gen = app.dependency_overrides[get_db]()
    db = next(gen)
    return db, gen


def sign_in_google(client, email: str):
    assert client.post("/api/auth/google", json={"credential": email}).status_code == 200


def test_requires_pantrydb_session(client):
    assert client.get(f"{BASE}/status").status_code == 401
    assert client.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 401
    assert client.delete(f"{BASE}/connection").status_code == 401
    assert client.post(f"{BASE}/orders/sync").status_code == 401


def test_status_unconnected_defaults(signed_in):
    response = signed_in.get(f"{BASE}/status")
    assert response.status_code == 200
    assert response.json() == {
        "connected": False,
        "session_expired": False,
        "account_hint": None,
        "last_synced_at": None,
        "imported_orders_count": 0,
        "imported_lines_count": 0,
    }


def test_login_stores_only_encrypted_cookies_never_password(signed_in, azure, caplog):
    with caplog.at_level(logging.DEBUG):
        response = signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD})

    assert response.status_code == 200
    body = response.json()
    assert body["connected"] is True
    assert body["session_expired"] is False
    assert body["account_hint"] == "••••test"
    assert body["last_synced_at"] is None
    assert body["imported_orders_count"] == 0
    assert body["imported_lines_count"] == 0

    for secret in SECRETS:
        assert secret not in response.text
        assert secret not in caplog.text

    db, gen = db_session()
    try:
        conn = db.scalar(select(AzureStandardConnection))
        assert conn is not None
        assert conn.person_id == "4242"
        assert conn.session_expired is False
        assert PASSWORD not in conn.session_cookies
        assert COOKIE_VALUE not in conn.session_cookies
        decrypted = json.loads(decrypt_value(conn.session_cookies))
        assert decrypted == [{
            "name": "as_session",
            "value": COOKIE_VALUE,
            "domain": "api.azurestandard.com",
            "path": "/",
        }]
    finally:
        gen.close()


def test_login_rejected_credentials_not_retried_and_no_secret_leak(signed_in, azure, caplog):
    azure.login_status = 401
    azure.login_body = {"code": 401, "message": "login failed"}

    with caplog.at_level(logging.DEBUG):
        response = signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD})

    assert response.status_code == 400
    assert "rejected" in response.json()["detail"].lower()
    assert len(azure.requests) == 1  # Never retry failed logins
    for secret in SECRETS:
        assert secret not in response.text
        assert secret not in caplog.text

    assert signed_in.get(f"{BASE}/status").json()["connected"] is False


def test_login_locked_and_inactive_messages(signed_in, azure):
    azure.login_status = 403
    azure.login_body = {"code": 403, "message": "Account is temporarily locked"}
    locked = signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD})
    assert locked.status_code == 400
    assert "locked" in locked.json()["detail"].lower()

    azure.login_body = {"code": 403, "message": "this account is inactive"}
    inactive = signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD})
    assert inactive.status_code == 400
    assert "inactive" in inactive.json()["detail"].lower()


def test_login_validation_error_does_not_echo_password(signed_in):
    response = signed_in.post(f"{BASE}/login", json={"username": "", "password": PASSWORD})
    assert response.status_code == 422
    assert PASSWORD not in response.text
    for error in response.json()["detail"]:
        assert "input" not in error


def test_login_missing_cookie_or_upstream_error_returns_502(signed_in, azure):
    azure.login_cookies = {}
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 502

    azure.login_cookies = {"as_session": COOKIE_VALUE}
    azure.fail_on = lambda _req: True
    failed = signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD})
    assert failed.status_code == 502
    for secret in SECRETS:
        assert secret not in failed.text


def test_order_sync_ingests_items_preserves_pack_codes_and_deduplicates(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200

    # Pre-existing pantry item that should be incremented by order sync
    existing = signed_in.post("/api/pantry", json={"name": "Organic Rolled Oats", "quantity": 1})
    assert existing.status_code == 201

    azure.orders = [
        {
            "id": "ORD-OPEN",
            "status": "open",
            "lines": [{"id": "L-OPEN", "code": "FG999", "name": "Unpurchased Cart Item", "quantity": 3}],
        },
        {
            "id": "ORD-CANCELLED",
            "status": "cancelled",
            "lines": [{"id": "L-CAN", "code": "FG998", "name": "Cancelled Item", "quantity": 2}],
        },
        {
            "id": "ORD-100",
            "status": "delivered",
            "lines": [
                {
                    "id": "LINE-1",
                    "code": "FG055",
                    "name": "Organic Rolled Oats",
                    "quantity-shipped": 2,
                    "unit-price": {"retail": {"dollars": "14.50"}},
                    "size": "5 lb",
                    "category": "Grains",
                },
                {
                    "id": "LINE-2",
                    "code": "FG120",
                    "name": "Raw Wildflower Honey",
                    "quantity": 1,
                    "price": "22.00",
                    "size": "3 lb",
                    "category": "Sweeteners",
                },
                {
                    "id": "LINE-OOS",
                    "code": "FG121",
                    "name": "Out Of Stock Flour",
                    "quantity": 2,
                    "quantity-shipped": 0,
                },
            ],
        },
        {
            "id": "ORD-101",
            "status": "shipped",
        },
    ]
    azure.order_lines["ORD-101"] = [
        {
            "id": "LINE-3",
            "packaged-product": {"code": "FG120", "name": "Raw Wildflower Honey", "size": "3 lb"},
            "quantity": 2,
            "unit-price": "22.00",
        },
        {
            "id": "LINE-4",
            "name": "Sea Salt Fine",
            "quantity": 1,
            "price": "6.25",
            "size": "2 lb",
        },
    ]

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    payload = first.json()
    assert payload["status"] == "synced"
    assert payload["orders_fetched"] == 2  # ORD-100 and ORD-101 (skipped open & cancelled)
    assert payload["items_imported"] == 4
    assert payload["items_skipped"] == 0
    assert payload["pantry_items_created"] == 2  # Honey + Sea Salt
    assert payload["pantry_items_updated"] == 1  # Rolled Oats
    assert payload["last_synced_at"] is not None

    pantry = {item["name"]: item for item in signed_in.get("/api/pantry").json()}
    assert set(pantry.keys()) == {"Organic Rolled Oats", "Raw Wildflower Honey", "Sea Salt Fine"}
    assert Decimal(pantry["Organic Rolled Oats"]["quantity"]) == Decimal("3.000")
    assert pantry["Organic Rolled Oats"]["category"] == "Grains"
    assert pantry["Organic Rolled Oats"]["size"] == "5 lb"
    assert Decimal(pantry["Organic Rolled Oats"]["price"]) == Decimal("14.50")
    assert pantry["Organic Rolled Oats"]["product_id"] is not None
    # Honey was bought across ORD-100 (qty 1) and ORD-101 (qty 2) -> merged to qty 3
    assert Decimal(pantry["Raw Wildflower Honey"]["quantity"]) == Decimal("3.000")
    assert pantry["Raw Wildflower Honey"]["product_id"] is not None
    # Sea Salt had no pack code -> still ingested into pantry without product_id
    assert Decimal(pantry["Sea Salt Fine"]["quantity"]) == Decimal("1.000")
    assert pantry["Sea Salt Fine"]["product_id"] is None

    db, gen = db_session()
    try:
        products = {
            p.provider_product_id: p
            for p in db.scalars(select(Product).where(Product.provider == "azure_standard"))
        }
        assert set(products.keys()) == {"FG055", "FG120"}
        assert products["FG055"].id == pantry["Organic Rolled Oats"]["product_id"]
        assert products["FG120"].id == pantry["Raw Wildflower Honey"]["product_id"]
    finally:
        gen.close()

    # Re-syncing is strictly idempotent: no double counting, and ORD-101 lines are not re-fetched!
    line_requests_before = sum(1 for req in azure.requests if req.url.path == "/order-lines")
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    second_body = second.json()
    assert second_body["items_imported"] == 0
    assert second_body["items_skipped"] == 2  # ORD-100 inline lines skipped; ORD-101 skipped before /order-lines
    assert second_body["pantry_items_created"] == 0
    assert second_body["pantry_items_updated"] == 0
    assert sum(1 for req in azure.requests if req.url.path == "/order-lines") == line_requests_before

    pantry_after = {item["name"]: item for item in signed_in.get("/api/pantry").json()}
    assert Decimal(pantry_after["Organic Rolled Oats"]["quantity"]) == Decimal("3.000")
    assert Decimal(pantry_after["Raw Wildflower Honey"]["quantity"]) == Decimal("3.000")

    status = signed_in.get(f"{BASE}/status").json()
    assert status["imported_orders_count"] == 2
    assert status["imported_lines_count"] == 4
    assert status["last_synced_at"] is not None


def test_disconnect_and_reconnect_keeps_idempotency_and_survives_pantry_delete(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [{
        "id": "ORD-200",
        "status": "shipped",
        "lines": [{"id": "L-200", "code": "FG200", "name": "Organic Lentils", "quantity": 2}],
    }]
    assert signed_in.post(f"{BASE}/orders/sync").json()["items_imported"] == 1

    # Delete the pantry item locally (e.g., user used it up)
    lentils_id = signed_in.get("/api/pantry").json()[0]["id"]
    assert signed_in.delete(f"/api/pantry/{lentils_id}").status_code == 204

    # Disconnect Azure Standard
    assert signed_in.delete(f"{BASE}/connection").status_code == 204
    status = signed_in.get(f"{BASE}/status").json()
    assert status["connected"] is False
    assert status["imported_orders_count"] == 1
    assert signed_in.post(f"{BASE}/orders/sync").status_code == 409

    # Reconnect and re-sync -> old order must NOT be re-imported
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    resync = signed_in.post(f"{BASE}/orders/sync")
    assert resync.status_code == 200
    assert resync.json()["items_imported"] == 0
    assert resync.json()["items_skipped"] == 1
    assert signed_in.get("/api/pantry").json() == []


def test_expired_cookie_clears_session_and_returns_409_not_401(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders_status = 401

    response = signed_in.post(f"{BASE}/orders/sync")
    # Must be 409 (not 401) so the frontend doesn't log the user out of PantryDB
    assert response.status_code == 409
    assert "expired" in response.json()["detail"].lower()

    status = signed_in.get(f"{BASE}/status").json()
    assert status["connected"] is False
    assert status["session_expired"] is True

    db, gen = db_session()
    try:
        conn = db.scalar(select(AzureStandardConnection))
        assert conn is not None
        assert conn.session_cookies == ""
        assert conn.session_expired is True
    finally:
        gen.close()

    # Re-authenticating restores the session and clears session_expired
    azure.orders_status = 200
    relogin = signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD})
    assert relogin.status_code == 200
    assert relogin.json()["connected"] is True
    assert relogin.json()["session_expired"] is False


def test_expired_cookie_on_order_lines_endpoint(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [{"id": "ORD-300", "status": "shipped"}]
    azure.lines_status = 403

    response = signed_in.post(f"{BASE}/orders/sync")
    assert response.status_code == 409
    assert signed_in.get(f"{BASE}/status").json()["session_expired"] is True


def test_order_sync_pagination_and_cookie_rotation(signed_in, azure):
    azure.order_page_cap = 2
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.rotated_cookie = "rotated-session-cookie-999"
    azure.orders = [
        {"id": f"ORD-{i}", "status": "delivered", "lines": [{"id": f"L-{i}", "name": f"Item {i}", "quantity": 1}]}
        for i in range(3)
    ]

    response = signed_in.post(f"{BASE}/orders/sync")
    assert response.status_code == 200
    assert response.json()["orders_fetched"] == 3
    assert response.json()["items_imported"] == 3

    order_requests = [req for req in azure.requests if req.url.path == "/orders"]
    assert [req.url.params["start"] for req in order_requests] == ["0", "2", "3"]
    assert f"as_session={COOKIE_VALUE}" in order_requests[0].headers["cookie"]
    assert "as_session=rotated-session-cookie-999" in order_requests[1].headers["cookie"]
    assert COOKIE_VALUE not in order_requests[1].headers["cookie"]

    db, gen = db_session()
    try:
        conn = db.scalar(select(AzureStandardConnection))
        decrypted = {c["name"]: c for c in json.loads(decrypt_value(conn.session_cookies))}
        assert decrypted["as_session"]["value"] == "rotated-session-cookie-999"
    finally:
        gen.close()


def test_sync_delivered_orders_with_capped_line_pages_and_live_line_shape(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.line_page_cap = 50
    azure.orders = [
        {"id": 100, "status": "delivered-to-drop"},
        {"id": 101, "status": "open"},
        {"id": 102, "status": "delivered-to-home"},
    ]
    azure.order_lines = {
        "100": [
            {
                "id": i, "order": 100, "name": f"Drop item {i}", "packaged-product": f"SKU{i:03}",
                "product": 471 + i, "price": 8.75, "quantity-ordered": 2.0, "quantity-shipped": 1.0,
            }
            for i in range(52)
        ],
        "102": [
            {
                "id": 1000, "order": 102, "name": "Home item", "packaged-product": "HOME01",
                "product": 999, "price": 3.5, "quantity-ordered": 1.0, "quantity-shipped": 1.0,
            },
        ],
    }

    response = signed_in.post(f"{BASE}/orders/sync")
    assert response.status_code == 200
    assert response.json()["orders_fetched"] == 2
    assert response.json()["items_imported"] == 53
    assert response.json()["truncated"] is False
    assert [
        (req.url.params["order"], req.url.params["start"])
        for req in azure.requests if req.url.path == "/order-lines"
    ] == [("100", "0"), ("100", "50"), ("100", "52"), ("102", "0"), ("102", "1")]

    db, gen = db_session()
    try:
        cached = db.scalar(select(Product).where(Product.provider_product_id == "SKU051"))
        assert cached is not None
        assert cached.price == Decimal("8.75")
        line = db.scalar(select(AzureStandardImportedLine).where(
            AzureStandardImportedLine.provider_product_id == "SKU051",
        ))
        assert line is not None
        assert line.quantity == Decimal("1")
    finally:
        gen.close()


def test_sync_retries_an_order_truncated_between_line_pages(signed_in, azure, monkeypatch):
    monkeypatch.setattr(azure_standard, "MAX_ORDER_LINE_FETCHES", 1)
    azure.line_page_cap = 1
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [
        {"id": "OPEN", "status": "open"},
        {"id": "DELIVERED", "status": "delivered-to-drop"},
    ]
    azure.order_lines["DELIVERED"] = [
        {"id": 1, "name": "Beans", "quantity-shipped": 1.0},
        {"id": 2, "name": "Rice", "quantity-shipped": 1.0},
    ]

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["truncated"] is True
    assert first.json()["items_imported"] == 1
    db, gen = db_session()
    try:
        assert db.scalar(select(AzureStandardConnection)).history_offset == 1
        assert db.scalars(select(AzureStandardImportedLine.line_id)).all() == ["1"]
    finally:
        gen.close()

    monkeypatch.setattr(azure_standard, "MAX_ORDER_LINE_FETCHES", 3)
    azure.requests.clear()
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["truncated"] is False
    assert second.json()["items_imported"] == 1
    assert second.json()["items_skipped"] == 1
    assert [req.url.params["start"] for req in azure.requests if req.url.path == "/order-lines"] == ["0", "1", "2"]
    assert {row["name"] for row in signed_in.get("/api/pantry").json()} == {"Beans", "Rice"}


def test_order_sync_upstream_failure_returns_502_without_leaking_cookie(signed_in, azure, caplog):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders_status = 500

    with caplog.at_level(logging.DEBUG):
        response = signed_in.post(f"{BASE}/orders/sync")

    assert response.status_code == 502
    assert COOKIE_VALUE not in response.text
    assert COOKIE_VALUE not in caplog.text
    # Connection remains intact on transient upstream 500
    assert signed_in.get(f"{BASE}/status").json()["connected"] is True


def test_concurrent_sync_rejected_with_409(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [{"id": "ORD-1", "status": "delivered", "lines": [{"id": "L-1", "name": "Flour", "quantity": 1}]}]

    nested_status = []

    def overlap():
        nested_status.append(signed_in.post(f"{BASE}/orders/sync").status_code)

    azure.during_orders = overlap
    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert nested_status == [409, 409]


def test_multi_user_isolation(client, azure, monkeypatch):
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    monkeypatch.setattr(settings, "google_client_id", "test-client.apps.googleusercontent.com")
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", lambda credential, *_: {
        "email": credential, "sub": credential, "email_verified": True,
    })

    sign_in_google(client, "alice@example.test")
    assert client.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [{
        "id": "ORD-ALICE",
        "status": "delivered",
        "lines": [{"id": "L-A", "code": "FG500", "name": "Alice Oats", "quantity": 1}],
    }]
    assert client.post(f"{BASE}/orders/sync").json()["items_imported"] == 1

    sign_in_google(client, "bob@example.test")
    bob_status = client.get(f"{BASE}/status").json()
    assert bob_status["connected"] is False
    assert bob_status["imported_orders_count"] == 0
    assert client.get("/api/pantry").json() == []


def test_different_pack_codes_with_same_name_stay_separate_pantry_rows(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [{
        "id": "ORD-PACKS",
        "status": "delivered",
        "lines": [
            {"id": "L-5LB", "code": "FG055", "name": "Organic Rolled Oats", "quantity": 1, "size": "5 lb", "price": "14.50"},
            {"id": "L-25LB", "code": "FG056", "name": "Organic Rolled Oats", "quantity": 2, "size": "25 lb", "price": "55.00"},
        ],
    }]

    result = signed_in.post(f"{BASE}/orders/sync")
    assert result.status_code == 200
    assert result.json()["pantry_items_created"] == 2
    assert result.json()["pantry_items_updated"] == 0

    rows = sorted(signed_in.get("/api/pantry").json(), key=lambda r: r["size"])
    assert [(r["size"], Decimal(r["quantity"])) for r in rows] == [
        ("25 lb", Decimal("2.000")),
        ("5 lb", Decimal("1.000")),
    ]
    assert rows[0]["product_id"] != rows[1]["product_id"]


def test_placed_order_skipped_until_shipped_with_actual_quantity(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [{
        "id": "ORD-PLACED",
        "status": "placed",
        "lines": [{"id": "L-P1", "code": "FG700", "name": "Organic Millet", "quantity": 3}],
    }]
    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["orders_fetched"] == 0
    assert first.json()["items_imported"] == 0
    assert signed_in.get("/api/pantry").json() == []

    # Once the order ships with only 1 unit fulfilled, sync imports the actual shipped quantity
    azure.orders[0]["status"] = "shipped"
    azure.orders[0]["lines"][0]["quantity-shipped"] = 1
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["items_imported"] == 1
    pantry = signed_in.get("/api/pantry").json()
    assert len(pantry) == 1
    assert Decimal(pantry[0]["quantity"]) == Decimal("1.000")


def test_line_fetch_budget_skips_already_imported_orders_to_reach_older_history(signed_in, azure, monkeypatch):
    monkeypatch.setattr(azure_standard, "MAX_ORDER_LINE_FETCHES", 2)
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [
        {"id": "ORD-NEW", "status": "delivered"},
        {"id": "ORD-OLD", "status": "delivered"},
    ]
    azure.order_lines["ORD-NEW"] = [{"id": "L-NEW", "name": "Newer Beans", "quantity": 1}]
    azure.order_lines["ORD-OLD"] = [{"id": "L-OLD", "name": "Older Rice", "quantity": 2}]

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["items_imported"] == 1
    assert {item["name"] for item in signed_in.get("/api/pantry").json()} == {"Newer Beans"}

    # Second sync skips ORD-NEW's /order-lines fetch and spends its budget on ORD-OLD
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["items_imported"] == 1
    assert {item["name"] for item in signed_in.get("/api/pantry").json()} == {"Newer Beans", "Older Rice"}


def test_price_change_without_size_recalculates_unit_price(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    assert signed_in.post("/api/pantry", json={
        "name": "Organic Brown Rice", "quantity": 1, "size": "5 lb", "price": "10.00", "unit_price": "0.125000",
    }).status_code == 201

    azure.orders = [{
        "id": "ORD-PRICE",
        "status": "delivered",
        "lines": [{"id": "L-PRICE", "name": "Organic Brown Rice", "quantity": 1, "price": "20.00"}],
    }]
    assert signed_in.post(f"{BASE}/orders/sync").status_code == 200
    row = signed_in.get("/api/pantry").json()[0]
    assert Decimal(row["price"]) == Decimal("20.00")
    assert row["size"] == "5 lb"
    assert Decimal(row["unit_price"]) == Decimal("0.250000")


def test_code_free_purchase_matches_same_size_pack_without_overwriting_other_pack(
    signed_in, azure
):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    assert signed_in.post("/api/pantry", json={
        "name": "Organic Rolled Oats", "quantity": 1, "size": "5lb",
    }).status_code == 201

    azure.orders = [
        {
            "id": "ORD-LINKED",
            "status": "delivered",
            "lines": [
                {
                    "id": "L-1", "product_code": "GP019", "name": "Organic Rolled Oats",
                    "quantity": 1, "size": "25 lb", "price": "45.00",
                },
            ],
        },
        {
            "id": "ORD-CODE-FREE",
            "status": "delivered",
            "lines": [
                {"id": "L-2", "name": "Organic Rolled Oats", "quantity": 2, "size": "25 lb"},
                {"id": "L-3", "name": "Organic Rolled Oats", "quantity": 1, "size": "5 lb"},
            ],
        },
    ]
    assert signed_in.post(f"{BASE}/orders/sync").status_code == 200
    pantry = signed_in.get("/api/pantry").json()
    by_size = {row["size"]: row for row in pantry}
    assert set(by_size) == {"5 lb", "25 lb"}
    assert Decimal(by_size["5 lb"]["quantity"]) == Decimal("2")
    assert by_size["5 lb"]["product_id"] is None
    assert Decimal(by_size["25 lb"]["quantity"]) == Decimal("3")
    assert by_size["25 lb"]["product_id"] is not None


def test_pagination_cursor_resumes_truncated_history_across_syncs(signed_in, azure, monkeypatch):
    monkeypatch.setattr(azure_standard, "PAGE_SIZE", 2)
    monkeypatch.setattr(azure_standard, "MAX_PAGES", 2)
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [
        {"id": f"ORD-{i}", "status": "delivered", "lines": [{"id": f"L-{i}", "name": f"Grain {i}", "quantity": 1}]}
        for i in range(5)
    ]

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["truncated"] is True
    assert first.json()["items_imported"] == 4

    monkeypatch.setattr(azure_standard, "MAX_PAGES", 3)
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["truncated"] is False
    assert second.json()["items_imported"] == 1
    assert {row["name"] for row in signed_in.get("/api/pantry").json()} == {f"Grain {i}" for i in range(5)}


def test_empty_fallback_order_completed_and_inline_orders_processed_after_budget(
    signed_in, azure, monkeypatch
):
    monkeypatch.setattr(azure_standard, "MAX_ORDER_LINE_FETCHES", 1)
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [
        {"id": "ORD-EMPTY", "status": "delivered"},
        {"id": "ORD-PARTIAL", "status": "delivered"},
        {
            "id": "ORD-INLINE",
            "status": "delivered",
            "lines": [{"id": "L-IN", "name": "Inline Salt", "quantity": 1}],
        },
    ]
    azure.order_lines = {
        "ORD-EMPTY": [],
        "ORD-PARTIAL": [
            {"id": "L-SHIP", "name": "Shipped Flour", "quantity_shipped": 1},
            {"id": "L-BACK", "name": "Backordered Honey", "status": "backordered", "quantity": 2},
        ],
    }

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["truncated"] is True
    assert first.json()["items_imported"] == 1
    assert {row["name"] for row in signed_in.get("/api/pantry").json()} == {"Inline Salt"}

    # Second sync skips already-completed ORD-EMPTY and fetches ORD-PARTIAL.
    monkeypatch.setattr(azure_standard, "MAX_ORDER_LINE_FETCHES", 2)
    azure.requests.clear()
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["truncated"] is False
    assert second.json()["items_imported"] == 1
    fetched_oids = [req.url.params["order"] for req in azure.requests if req.url.path == "/order-lines"]
    assert fetched_oids == ["ORD-PARTIAL", "ORD-PARTIAL"]

    # ORD-PARTIAL had a backordered line so it is NOT marked complete; when it ships, sync 3 imports it.
    azure.order_lines["ORD-PARTIAL"][1] = {
        "id": "L-BACK", "name": "Backordered Honey", "status": "shipped", "quantity_shipped": 2,
    }
    third = signed_in.post(f"{BASE}/orders/sync")
    assert third.status_code == 200
    assert third.json()["items_imported"] == 1
    assert {row["name"] for row in signed_in.get("/api/pantry").json()} == {
        "Inline Salt", "Shipped Flour", "Backordered Honey",
    }
    status = signed_in.get(f"{BASE}/status").json()
    assert status["imported_orders_count"] == 2
    assert status["imported_lines_count"] == 3


def test_unfulfilled_and_unknown_statuses_and_missing_quantity_skipped(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [
        {"id": "ORD-UNSHIP", "status": "unshipped", "lines": [{"id": "U1", "name": "Unshipped Oats", "quantity": 1}]},
        {"id": "ORD-UNKNOWN", "status": "awaiting_drop", "lines": [{"id": "U2", "name": "Drop Beans", "quantity": 1}]},
        {
            "id": "ORD-DELIVERED",
            "status": "delivered",
            "lines": [
                {"id": "L-OOS", "name": "OOS Butter", "status": "out_of_stock", "quantity": 2},
                {"id": "L-FLAG", "name": "Flagged Milk", "out_of_stock": True, "quantity": 2},
                {"id": "L-NULL-SHIP", "name": "Null Ship Cheese", "quantity_shipped": None, "quantity": 3},
                {"id": "L-NO-QTY", "name": "No Quantity Bread"},
                {"id": "L-GOOD", "name": "Shipped Honey", "quantity_shipped": 2},
            ],
        },
    ]
    response = signed_in.post(f"{BASE}/orders/sync")
    assert response.status_code == 200
    assert response.json()["orders_fetched"] == 1
    assert response.json()["items_imported"] == 1
    pantry = signed_in.get("/api/pantry").json()
    assert [row["name"] for row in pantry] == ["Shipped Honey"]


def test_idless_lines_reordered_do_not_double_count(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    line_a = {"product_code": "GP001", "name": "Spelt Berries", "quantity": 1, "size": "5 lb", "price": "12.00"}
    line_b = {"product_code": "GP002", "name": "Kamut Berries", "quantity": 2, "size": "5 lb", "price": "14.00"}
    azure.orders = [{"id": "ORD-IDLESS", "status": "delivered", "lines": [line_a, line_b]}]

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["items_imported"] == 2

    # Reordering and changing price does not create a new dedupe key or double-count.
    repriced_b = {**line_b, "price": "15.50"}
    azure.orders = [{"id": "ORD-IDLESS", "status": "delivered", "lines": [repriced_b, line_a]}]
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["items_imported"] == 0
    assert second.json()["items_skipped"] == 2

    # Increasing quantity on the same ID-less line adds only the delta (+1 -> total 3, never 5).
    revised_b = {**repriced_b, "quantity": 3}
    azure.orders = [{"id": "ORD-IDLESS", "status": "delivered", "lines": [revised_b, line_a]}]
    third = signed_in.post(f"{BASE}/orders/sync")
    assert third.status_code == 200
    assert third.json()["items_imported"] == 1
    assert third.json()["items_skipped"] == 1
    pantry = {row["name"]: Decimal(str(row["quantity"])) for row in signed_in.get("/api/pantry").json()}
    assert pantry == {"Spelt Berries": Decimal("1"), "Kamut Berries": Decimal("3")}


def test_cookie_deletion_and_parent_domain_rotation(signed_in, azure, monkeypatch):
    monkeypatch.setattr(azure_standard, "PAGE_SIZE", 2)
    azure.login_cookies = {"as_session": COOKIE_VALUE, "as_temp": "temp-token-123"}
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200

    azure.extra_set_cookies = [
        "as_session=parent-rotated-777; Domain=.azurestandard.com; Path=/; HttpOnly",
        "as_temp=; Max-Age=0; Path=/",
    ]
    azure.orders = [
        {"id": f"ORD-{i}", "status": "delivered", "lines": [{"id": f"L-{i}", "name": f"Item {i}", "quantity": 1}]}
        for i in range(3)
    ]

    response = signed_in.post(f"{BASE}/orders/sync")
    assert response.status_code == 200

    order_requests = [req for req in azure.requests if req.url.path == "/orders"]
    assert len(order_requests) == 3
    assert "as_temp=temp-token-123" in order_requests[0].headers["cookie"]
    assert "as_session=parent-rotated-777" in order_requests[1].headers["cookie"]
    assert COOKIE_VALUE not in order_requests[1].headers["cookie"]
    assert "as_temp=" not in order_requests[1].headers["cookie"]

    db, gen = db_session()
    try:
        conn = db.scalar(select(AzureStandardConnection))
        saved = json.loads(decrypt_value(conn.session_cookies))
        assert [c["name"] for c in saved] == ["as_session"]
        assert saved[0]["value"] == "parent-rotated-777"
        assert saved[0]["domain"] == ".azurestandard.com"
    finally:
        next(gen, None)


def test_product_upserts_are_sorted_by_provider_product_id(signed_in, azure, monkeypatch):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    seen_codes: list[str] = []
    real_cache_match = azure_standard.cache_match

    def recording_cache_match(db, match):
        seen_codes.append(match.provider_product_id)
        return real_cache_match(db, match)

    monkeypatch.setattr(azure_standard, "cache_match", recording_cache_match)
    azure.orders = [{
        "id": "ORD-SORT",
        "status": "delivered",
        "lines": [
            {"id": "1", "product_code": "ZZ999", "name": "Z Item", "quantity": 1, "price": "5.00"},
            {"id": "2", "product_code": "AA001", "name": "A Item", "quantity": 1, "price": "5.00"},
            {"id": "3", "product_code": "MM500", "name": "M Item", "quantity": 1, "price": "5.00"},
        ],
    }]
    assert signed_in.post(f"{BASE}/orders/sync").status_code == 200
    assert seen_codes == ["AA001", "MM500", "ZZ999"]


def test_sync_deadline_truncates_cleanly_before_proxy_timeout(signed_in, azure, monkeypatch):
    monkeypatch.setattr(azure_standard, "PAGE_SIZE", 2)
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [
        {"id": f"ORD-{i}", "status": "delivered", "lines": [{"id": f"L-{i}", "name": f"Item {i}", "quantity": 1}]}
        for i in range(4)
    ]
    # Advance monotonic clock past the deadline right after page 1 finishes streaming.
    clock = [0.0]
    page1_seen = [False]

    def fake_monotonic():
        return clock[0]

    def mark_page1():
        if not page1_seen[0]:
            page1_seen[0] = True
        else:
            raise AssertionError("Page 2 should not have been requested after deadline")

    real_get = azure_standard._get_with_deadline

    def get_then_expire(*args, **kwargs):
        resp = real_get(*args, **kwargs)
        clock[0] += azure_standard.SYNC_DEADLINE_SECONDS + 1.0
        return resp

    monkeypatch.setattr(azure_standard.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(azure_standard, "_get_with_deadline", get_then_expire)
    azure.during_orders = mark_page1

    response = signed_in.post(f"{BASE}/orders/sync")
    assert response.status_code == 200
    assert response.json()["truncated"] is True
    assert response.json()["items_imported"] == 2
    assert len([req for req in azure.requests if req.url.path == "/orders"]) == 1


def test_sync_deadline_timeout_exception_preserves_partial_progress(signed_in, azure, monkeypatch):
    monkeypatch.setattr(azure_standard, "PAGE_SIZE", 2)
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [
        {"id": f"ORD-{i}", "status": "delivered", "lines": [{"id": f"L-{i}", "name": f"Item {i}", "quantity": 1}]}
        for i in range(4)
    ]
    clock = [0.0]

    def fake_monotonic():
        return clock[0]

    def near_deadline():
        if clock[0] == 0.0:
            # Leave 0.5s (< TIMEOUT) for page 2, then simulate httpx.ReadTimeout on that call.
            clock[0] = azure_standard.SYNC_DEADLINE_SECONDS - 0.5
        else:
            clock[0] = azure_standard.SYNC_DEADLINE_SECONDS + 0.1
            raise httpx.ReadTimeout("deadline exceeded")

    monkeypatch.setattr(azure_standard.time, "monotonic", fake_monotonic)
    azure.during_orders = near_deadline

    response = signed_in.post(f"{BASE}/orders/sync")
    assert response.status_code == 200
    assert response.json()["truncated"] is True
    assert response.json()["items_imported"] == 2
    db, gen = db_session()
    try:
        conn = db.scalar(select(AzureStandardConnection))
        assert conn.history_offset == 2
    finally:
        next(gen, None)


def test_order_lines_404_is_not_marked_complete_and_retries_later(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [{"id": "ORD-404", "status": "delivered"}]
    azure.order_lines = {}

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["items_imported"] == 0

    azure.order_lines = {"ORD-404": [{"id": "L-404", "name": "Delayed Maple Syrup", "quantity": 1}]}
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["items_imported"] == 1
    assert [row["name"] for row in signed_in.get("/api/pantry").json()] == ["Delayed Maple Syrup"]


def test_persistent_404_orders_do_not_starve_later_valid_orders(signed_in, azure, monkeypatch):
    monkeypatch.setattr(azure_standard, "PAGE_SIZE", 5)
    monkeypatch.setattr(azure_standard, "MAX_ORDER_LINE_FETCHES", 4)
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200

    # Orders 0..5 persistently return 404 on /order-lines; orders 6..9 have valid lines.
    azure.orders = [{"id": f"ORD-{i}", "status": "delivered"} for i in range(10)]
    azure.order_lines = {
        f"ORD-{i}": [{"id": f"L-{i}", "name": f"Valid Item {i}", "quantity": 1}]
        for i in range(6, 10)
    }

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["truncated"] is True
    assert first.json()["items_imported"] == 0
    db, gen = db_session()
    try:
        assert db.scalar(select(AzureStandardConnection)).history_offset == 4
    finally:
        next(gen, None)

    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["truncated"] is True
    assert second.json()["items_imported"] == 1
    db, gen = db_session()
    try:
        assert db.scalar(select(AzureStandardConnection)).history_offset == 7
    finally:
        next(gen, None)

    third = signed_in.post(f"{BASE}/orders/sync")
    assert third.status_code == 200
    assert third.json()["items_imported"] == 2
    assert third.json()["truncated"] is True
    db, gen = db_session()
    try:
        assert db.scalar(select(AzureStandardConnection)).history_offset == 9
    finally:
        next(gen, None)

    fourth = signed_in.post(f"{BASE}/orders/sync")
    assert fourth.status_code == 200
    assert fourth.json()["items_imported"] == 1
    pantry_names = sorted(row["name"] for row in signed_in.get("/api/pantry").json())
    assert pantry_names == ["Valid Item 6", "Valid Item 7", "Valid Item 8", "Valid Item 9"]
    db, gen = db_session()
    try:
        assert db.scalar(select(AzureStandardConnection)).history_offset == 0
    finally:
        next(gen, None)


def test_packed_confirmed_skipped_and_partial_shipment_tops_up_on_later_sync(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [{"id": "ORD-PARTIAL", "status": "shipped"}]
    azure.order_lines = {
        "ORD-PARTIAL": [
            {"id": "L-PACK", "name": "Packed Flour", "status": "packed", "quantity_ordered": 2},
            {"id": "L-CONF", "name": "Confirmed Rice", "status": "confirmed", "quantity": 2},
            {
                "id": "L-PART",
                "name": "Partial Oats",
                "status": "shipped",
                "quantity_ordered": 3,
                "quantity_shipped": 1,
            },
        ],
    }

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["items_imported"] == 1
    pantry = {row["name"]: Decimal(str(row["quantity"])) for row in signed_in.get("/api/pantry").json()}
    assert pantry == {"Partial Oats": Decimal("1")}

    # Re-syncing while still partial does not double-count.
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["items_imported"] == 0

    # Later fulfillment ships the remaining 2 oats and ships the packed/confirmed lines.
    azure.order_lines = {
        "ORD-PARTIAL": [
            {"id": "L-PACK", "name": "Packed Flour", "status": "shipped", "quantity_ordered": 2, "quantity_shipped": 2},
            {"id": "L-CONF", "name": "Confirmed Rice", "status": "delivered", "quantity": 2},
            {
                "id": "L-PART",
                "name": "Partial Oats",
                "status": "shipped",
                "quantity_ordered": 3,
                "quantity_shipped": 3,
            },
        ],
    }
    third = signed_in.post(f"{BASE}/orders/sync")
    assert third.status_code == 200
    assert third.json()["items_imported"] == 3
    pantry = {row["name"]: Decimal(str(row["quantity"])) for row in signed_in.get("/api/pantry").json()}
    assert pantry == {
        "Packed Flour": Decimal("2"),
        "Confirmed Rice": Decimal("2"),
        "Partial Oats": Decimal("3"),
    }

    # Order is now complete: subsequent sync skips /order-lines and changes nothing.
    before_line_calls = len([req for req in azure.requests if req.url.path == "/order-lines"])
    fourth = signed_in.post(f"{BASE}/orders/sync")
    assert fourth.status_code == 200
    assert fourth.json()["items_imported"] == 0
    assert len([req for req in azure.requests if req.url.path == "/order-lines"]) == before_line_calls


def test_pantry_lock_acquired_before_product_upserts(signed_in, azure, monkeypatch):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    events: list[str] = []
    real_owned_items = azure_standard.owned_items
    real_cache_match = azure_standard.cache_match

    def recording_owned_items(model, user_id):
        if model is PantryItem:
            events.append("lock_pantry")
        return real_owned_items(model, user_id)

    def recording_cache_match(db, match):
        events.append(f"upsert_product:{match.provider_product_id}")
        return real_cache_match(db, match)

    monkeypatch.setattr(azure_standard, "owned_items", recording_owned_items)
    monkeypatch.setattr(azure_standard, "cache_match", recording_cache_match)

    azure.orders = [{
        "id": "ORD-LOCK",
        "status": "delivered",
        "lines": [
            {"id": "1", "product_code": "ZZ002", "name": "Z Item", "quantity": 1, "price": "5.00"},
            {"id": "2", "product_code": "AA001", "name": "A Item", "quantity": 1, "price": "5.00"},
        ],
    }]
    assert signed_in.post(f"{BASE}/orders/sync").status_code == 200
    assert events == ["lock_pantry", "upsert_product:AA001", "upsert_product:ZZ002"]


def test_sync_deadline_enforces_hard_wall_clock_on_slow_stream(signed_in, azure, monkeypatch):
    import time as real_time

    monkeypatch.setattr(azure_standard, "PAGE_SIZE", 2)
    monkeypatch.setattr(azure_standard, "SYNC_DEADLINE_SECONDS", 0.25)
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200

    class SlowStream(httpx.SyncByteStream):
        def __iter__(self):
            payload = json.dumps([
                {"id": "ORD-SLOW", "status": "delivered", "lines": [{"id": "LS", "name": "Slow Oats", "quantity": 1}]}
            ]).encode("utf-8")
            for idx in range(0, len(payload), 4):
                real_time.sleep(0.04)
                yield payload[idx:idx + 4]

    call_count = [0]
    real_call = azure.__call__

    def slow_on_second_page(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/orders":
            call_count[0] += 1
            if call_count[0] == 2:
                azure.requests.append(request)
                return httpx.Response(200, stream=SlowStream(), headers={"content-type": "application/json"})
        return real_call(request)

    client_type = httpx.Client

    def mock_client(**kwargs):
        return client_type(transport=httpx.MockTransport(slow_on_second_page), **kwargs)

    monkeypatch.setattr(azure_standard, "Client", mock_client)
    azure.orders = [
        {"id": f"ORD-{i}", "status": "delivered", "lines": [{"id": f"L-{i}", "name": f"Item {i}", "quantity": 1}]}
        for i in range(4)
    ]

    started = real_time.monotonic()
    response = signed_in.post(f"{BASE}/orders/sync")
    elapsed = real_time.monotonic() - started
    assert response.status_code == 200
    assert response.json()["truncated"] is True
    assert response.json()["items_imported"] == 2
    assert elapsed < 0.6


def test_per_page_line_fetches_make_progress_when_pagination_hits_deadline(signed_in, azure, monkeypatch):
    monkeypatch.setattr(azure_standard, "PAGE_SIZE", 2)
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [{"id": f"ORD-{i}", "status": "delivered"} for i in range(6)]
    azure.order_lines = {
        f"ORD-{i}": [{"id": f"L-{i}", "name": f"Page Item {i}", "quantity": 1}]
        for i in range(6)
    }

    # Each /orders page consumes 40s and each /order-lines consumes 2.5s -> page 0 + its 4 line fetches
    # take 50s (< 90s), then page 1 takes 40s (total 90s) and hits deadline before page 1's lines.
    clock = [0.0]
    real_get = azure_standard._get_with_deadline

    def timed_get(client, path, *, params, deadline):
        resp = real_get(client, path, params=params, deadline=deadline)
        clock[0] += 40.0 if path == "/orders" else 2.5
        return resp

    monkeypatch.setattr(azure_standard.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(azure_standard, "_get_with_deadline", timed_get)

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["truncated"] is True
    assert first.json()["items_imported"] == 2
    db, gen = db_session()
    try:
        assert db.scalar(select(AzureStandardConnection)).history_offset == 2
    finally:
        next(gen, None)


def test_zero_of_n_shipped_stays_pending_and_imports_when_fulfilled(signed_in, azure):
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [{"id": "ORD-ZERO", "status": "shipped"}]
    azure.order_lines = {
        "ORD-ZERO": [
            {
                "id": "L-ZERO",
                "name": "Pending Black Beans",
                "status": "shipped",
                "quantity_ordered": 3,
                "quantity_shipped": 0,
            },
        ],
    }

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["items_imported"] == 0
    assert signed_in.get("/api/pantry").json() == []

    # Later fulfillment ships all 3 units; order was not marked complete so it is refetched.
    azure.order_lines["ORD-ZERO"][0]["quantity_shipped"] = 3
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["items_imported"] == 1
    pantry = {row["name"]: Decimal(str(row["quantity"])) for row in signed_in.get("/api/pantry").json()}
    assert pantry == {"Pending Black Beans": Decimal("3")}


def test_resume_starts_directly_at_history_offset_before_revisiting_offset_zero(signed_in, azure, monkeypatch):
    monkeypatch.setattr(azure_standard, "PAGE_SIZE", 2)
    assert signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).status_code == 200
    azure.orders = [
        {"id": f"ORD-{i}", "status": "delivered", "lines": [{"id": f"L-{i}", "name": f"Slow Item {i}", "quantity": 1}]}
        for i in range(6)
    ]

    # Each /orders page exhausts the 90s budget right after returning, so only 1 page fits per sync.
    clock = [0.0]
    real_get = azure_standard._get_with_deadline

    def slow_page_get(client, path, *, params, deadline):
        resp = real_get(client, path, params=params, deadline=deadline)
        clock[0] += azure_standard.SYNC_DEADLINE_SECONDS + 1.0
        return resp

    monkeypatch.setattr(azure_standard.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(azure_standard, "_get_with_deadline", slow_page_get)

    first = signed_in.post(f"{BASE}/orders/sync")
    assert first.status_code == 200
    assert first.json()["truncated"] is True
    assert first.json()["items_imported"] == 2

    # Sync 2 must resume directly at offset=2 rather than spending its budget on offset=0 again.
    azure.requests.clear()
    clock[0] = 0.0
    second = signed_in.post(f"{BASE}/orders/sync")
    assert second.status_code == 200
    assert second.json()["truncated"] is True
    assert second.json()["items_imported"] == 2
    offsets = [int(req.url.params["start"]) for req in azure.requests if req.url.path == "/orders"]
    assert offsets == [2]

    # Sync 3 resumes at offset=4, imports the final 2 items, and marks truncated=True because
    # deadline prevented revisiting offset=0 for newly placed orders.
    azure.requests.clear()
    clock[0] = 0.0
    third = signed_in.post(f"{BASE}/orders/sync")
    assert third.status_code == 200
    assert third.json()["truncated"] is True
    assert third.json()["items_imported"] == 2
    offsets = [int(req.url.params["start"]) for req in azure.requests if req.url.path == "/orders"]
    assert offsets == [4]
    assert len(signed_in.get("/api/pantry").json()) == 6


def test_alembic_migration_0006_upgrade_and_downgrade(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(database, "engine", engine)
    backend_dir = Path(__file__).resolve().parents[1]
    cfg = Config(str(backend_dir / "alembic.ini"))
    cfg.set_main_option("script_location", str(backend_dir / "alembic"))

    try:
        command.upgrade(cfg, "0006")
        tables = set(inspect(engine).get_table_names())
        assert "azure_standard_connections" in tables
        assert "azure_standard_imported_lines" in tables
        conn_columns = {col["name"] for col in inspect(engine).get_columns("azure_standard_connections")}
        assert conn_columns == set(AzureStandardConnection.__table__.columns.keys())
        line_columns = {col["name"] for col in inspect(engine).get_columns("azure_standard_imported_lines")}
        assert line_columns == set(AzureStandardImportedLine.__table__.columns.keys())

        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO azure_standard_connections (user_id, session_cookies) VALUES (1, 'enc')"
            ))
        command.stamp(cfg, "0005")
        command.upgrade(cfg, "0006")
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT count(*) FROM azure_standard_connections")) == 0
            assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0006"

        command.downgrade(cfg, "0005")
        tables = set(inspect(engine).get_table_names())
        assert "azure_standard_connections" not in tables
        assert "azure_standard_imported_lines" not in tables
    finally:
        engine.dispose()
