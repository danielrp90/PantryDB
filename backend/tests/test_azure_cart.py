import json
import logging
from decimal import Decimal
from threading import Event
from time import monotonic

import httpx
import pytest
from sqlalchemy import select

from app import azure_cart, azure_standard, grocery_providers, provider_health, setup
from app.app_settings import decrypt_value
from app.integrations import ProductMatch, azure_product_url
from app.items import cache_match
from app.models import AzureStandardConnection, GroceryItem, Product

from test_azure_standard import BASE, COOKIE_VALUE, PASSWORD, USERNAME, FakeAzure, db_session

PUSH = f"{BASE}/cart/push"
OATS_URL = "https://www.azurestandard.com/shop/product/oats-rolled-gf/17810?package=CE655"


class FakeCart(FakeAzure):
    def __init__(self):
        super().__init__()
        self.lines: list[dict] = []
        self.write_error: dict[str, httpx.Response | Exception] = {}
        self.create_response: httpx.Response | None = None
        self.catalog: list[dict] = []
        self.next_line_id = 900
        self.during_write = lambda: None

    def __call__(self, request):
        path, method = request.url.path, request.method
        cookie = request.headers.get("cookie", "")
        if path == "/products":
            self.requests.append(request)
            return httpx.Response(200, json=self.catalog)
        if path == "/orders" and method == "POST":
            self.requests.append(request)
            assert f"as_session={COOKIE_VALUE}" in cookie
            if self.create_response is not None:
                return self.create_response
            order = {"id": 777, **json.loads(request.content)}
            self.orders.append(order)
            return httpx.Response(200, json=order)
        if method in {"POST", "PUT"} and path.startswith("/order-line"):
            self.requests.append(request)
            self.during_write()
            body = json.loads(request.content)
            assert set(body) == {"order", "packaged-product", "quantity-ordered"}
            failure = self.write_error.get(body["packaged-product"])
            if isinstance(failure, Exception):
                raise failure
            if failure is not None:
                return failure
            if method == "POST":
                assert path == "/order-lines"
                self.next_line_id += 1
                self.lines.append({"id": self.next_line_id, **body})
            else:
                assert request.url.params["allowPriceIncrease"] == "false"
                line = next(line for line in self.lines if path == f"/order-line/{line['id']}")
                line.update(body)
            return httpx.Response(200, json=body)
        if path == "/order-lines" and method == "GET" and self.lines_status == 200:
            self.requests.append(request)
            start = int(request.url.params["start"])
            found = [line for line in self.lines if str(line["order"]) == request.url.params["order"]]
            return httpx.Response(200, json=found[start:start + self.line_page_cap])
        return super().__call__(request)

    def writes(self):
        return [
            (r.method, r.url.path, json.loads(r.content)) for r in self.requests
            if r.method in {"POST", "PUT"} and r.url.path.startswith("/order")
        ]


@pytest.fixture
def azure(monkeypatch):
    fake = FakeCart()
    client_type = httpx.Client

    def mock_client(**kwargs):
        assert 0 < kwargs["timeout"] <= 10
        return client_type(transport=httpx.MockTransport(fake), **kwargs)

    monkeypatch.setattr(azure_standard, "Client", mock_client)
    return fake


@pytest.fixture
def connected(signed_in, azure):
    signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).raise_for_status()
    azure.orders = [{"id": 555, "customer": 4242, "status": "open"}]
    azure.requests.clear()
    return signed_in


def add_item(client, name, sku=None, quantity=1, provider="azure_standard", url=None):
    product_id = None
    if sku:
        db, gen = db_session()
        product_id = cache_match(db, ProductMatch(
            provider=provider, provider_product_id=sku, description=name, stock_status="IN_STOCK", product_url=url,
        )).id
        db.commit()
        gen.close()
    created = client.post("/api/grocery", json={"name": name, "quantity": quantity})
    assert created.status_code == 201, created.text
    item_id = created.json()["id"]
    if product_id:
        client.patch(f"/api/grocery/{item_id}", json={"product_id": product_id}).raise_for_status()
    return item_id


def connection():
    db, gen = db_session()
    row = db.scalar(select(AzureStandardConnection))
    values = row.session_cookies, row.session_expired
    gen.close()
    return values


def by_id(body):
    return {item["item_id"]: item for item in body["items"]}


def test_push_requires_sessions(client, azure):
    assert client.post(PUSH).status_code == 401


def test_push_requires_azure_sign_in(signed_in, azure):
    response = signed_in.post(PUSH)
    assert response.status_code == 409
    assert "Settings -> Azure Standard" in response.json()["detail"]
    assert not azure.requests


def test_push_adds_updates_skips_and_is_idempotent(connected, azure):
    oats = add_item(connected, "oats", "CE655", quantity=2, url=OATS_URL)
    flour = add_item(connected, "flour", "FL1", quantity=3)
    rice = add_item(connected, "rice", "RI1")
    unmatched = add_item(connected, "apples")
    other = add_item(connected, "milk", "B07D7BYQ61", provider="whole_foods")
    half = add_item(connected, "salt", "SA1", quantity=1.5)
    azure.lines = [
        {"id": 11, "order": 555, "packaged-product": "FL1", "quantity-ordered": 1},
        {"id": 12, "order": 555, "packaged-product": "RI1", "quantity-ordered": 1},
    ]
    azure.line_page_cap = 1

    body = connected.post(PUSH).json()

    assert (body["order_id"], body["order_created"], body["cart_url"]) == (
        "555", False, "https://www.azurestandard.com/cart")
    assert (body["pushed"], body["updated"], body["skipped"]) == (1, 1, 4)
    results = by_id(body)
    assert results[oats] == {
        "item_id": oats, "name": "oats", "status": "pushed", "reason": None, "message": None, "sku": "CE655",
        "cart_quantity": 2, "previous_quantity": None, "product_url": OATS_URL,
    }
    assert (results[flour]["status"], results[flour]["previous_quantity"], results[flour]["cart_quantity"]) == (
        "updated", 1, 3)
    assert results[rice]["reason"] == "already_in_cart" and results[rice]["cart_quantity"] == 1
    assert results[unmatched]["reason"] == "unmatched" and results[unmatched]["sku"] is None
    assert results[other]["reason"] == "not_azure_standard"
    assert results[half]["reason"] == "invalid_quantity"
    assert azure.writes() == [
        ("POST", "/order-lines", {"order": 555, "packaged-product": "CE655", "quantity-ordered": 2}),
        ("PUT", "/order-line/11", {"order": 555, "packaged-product": "FL1", "quantity-ordered": 3}),
    ]
    orders_request = next(r for r in azure.requests if r.url.path == "/orders")
    assert dict(orders_request.url.params) == {
        "filter-person": "4242", "status": "open,placed", "limit": "250", "start": "0"}

    azure.requests.clear()
    again = connected.post(PUSH).json()
    assert (again["pushed"], again["updated"]) == (0, 0)
    assert not azure.writes()
    assert len(azure.lines) == 3


def test_push_creates_order_only_when_none_is_open(connected, azure):
    azure.orders = [
        {"id": 500, "customer": 4242, "status": "placed"},
        {"id": 501, "customer": 1, "status": "open"},
    ]
    add_item(connected, "oats", "CE655")

    body = connected.post(PUSH).json()

    assert (body["order_id"], body["order_created"], body["pushed"]) == ("777", True, 1)
    assert azure.writes()[0] == ("POST", "/orders", {"customer": 4242, "status": "open"})
    assert not [r for r in azure.requests if r.method == "GET" and r.url.path == "/order-lines"]


def test_push_selected_items_and_shared_sku(connected, azure):
    first = add_item(connected, "oats", "CE655", quantity=2)
    second = add_item(connected, "more oats", "CE655", quantity=1)
    add_item(connected, "flour", "FL1")

    body = connected.post(PUSH, json={"item_ids": [first, second, 999999, first]}).json()

    results = by_id(body)
    assert [item["item_id"] for item in body["items"]] == [first, second, 999999]
    assert results[999999]["reason"] == "not_found"
    assert results[first]["cart_quantity"] == results[second]["cart_quantity"] == 3
    assert [write[2]["packaged-product"] for write in azure.writes()] == ["CE655"]


def test_push_without_pushable_items_leaves_azure_alone(connected, azure):
    add_item(connected, "apples")
    body = connected.post(PUSH).json()
    assert (body["order_id"], body["skipped"]) == (None, 1)
    assert connected.post(PUSH, json={"item_ids": []}).json()["items"] == []
    assert not azure.requests
    assert connected.post(PUSH, json={"itemIds": [1]}).status_code == 422


def test_push_reports_per_item_write_failures(connected, azure, caplog):
    price = add_item(connected, "price", "P1", quantity=2)
    stock = add_item(connected, "stock", "S1")
    server = add_item(connected, "server", "E1")
    lost = add_item(connected, "lost", "T1")
    later = add_item(connected, "later", "L1")
    azure.lines = [{"id": 11, "order": 555, "packaged-product": "P1", "quantity-ordered": 1}]
    azure.write_error = {
        "P1": httpx.Response(400, json={"errorReasonSlug": "requiresPriceIncreaseConfirmation"}),
        "S1": httpx.Response(403, json={"message": f"no stock for {USERNAME}"}),
        "E1": httpx.Response(500, text=COOKIE_VALUE),
        "T1": httpx.ReadTimeout("slow"),
    }

    with caplog.at_level(logging.DEBUG):
        response = connected.post(PUSH)

    results = by_id(response.json())
    assert [results[item]["reason"] for item in (price, stock, server, lost, later)] == [
        "price_increased", "rejected", "unconfirmed", "unconfirmed", "not_attempted"]
    assert len(azure.writes()) == 4
    assert connection()[1] is False
    for secret in (PASSWORD, COOKIE_VALUE, USERNAME):
        assert secret not in response.text
    assert PASSWORD not in caplog.text and COOKIE_VALUE not in caplog.text


def test_push_reports_duplicate_cart_lines(connected, azure):
    add_item(connected, "oats", "CE655", quantity=5)
    azure.lines = [
        {"id": line_id, "order": 555, "packaged-product": "CE655", "quantity-ordered": 1} for line_id in (1, 2)
    ]
    assert connected.post(PUSH).json()["items"][0]["reason"] == "multiple_cart_lines"
    assert not azure.writes()


@pytest.mark.parametrize("failing", ["orders", "lines", "write"])
def test_push_expired_session(connected, azure, failing):
    add_item(connected, "oats", "CE655")
    if failing == "orders":
        azure.orders_status = 401
    elif failing == "lines":
        azure.lines_status = 403
    else:
        azure.write_error = {"CE655": httpx.Response(401, json={"code": 401})}

    response = connected.post(PUSH)

    assert response.status_code == 409
    assert response.json()["detail"] == (
        "Your Azure Standard session expired. Sign in again in Settings -> Azure Standard.")
    assert connection() == ("", True)
    again = connected.post(PUSH)
    assert again.status_code == 409 and "expired" in again.json()["detail"]


def test_push_retries_reads_once_then_fails_without_writing(connected, azure):
    add_item(connected, "oats", "CE655")
    azure.fail_on = lambda request: request.url.path == "/orders"

    response = connected.post(PUSH)

    assert response.status_code == 502
    assert COOKIE_VALUE not in response.text
    assert [r.url.path for r in azure.requests] == ["/orders", "/orders"]
    assert connection()[1] is False


def test_push_order_creation_refused(connected, azure):
    add_item(connected, "oats", "CE655")
    azure.orders = []
    azure.create_response = httpx.Response(400, json={"message": "nope"})
    response = connected.post(PUSH)
    assert response.status_code == 502
    assert "open a new order" in response.json()["detail"]
    assert len(azure.writes()) == 1


def test_push_stops_writing_at_deadline(connected, azure, monkeypatch):
    add_item(connected, "oats", "CE655")
    add_item(connected, "flour", "FL1")
    clock = [0.0]
    monkeypatch.setattr(azure_standard.time, "monotonic", lambda: clock[0])
    azure.during_write = lambda: clock.__setitem__(0, azure_cart.PUSH_DEADLINE_SECONDS + 1)

    reasons = [item["reason"] for item in connected.post(PUSH).json()["items"]]

    assert reasons == ["unconfirmed", "not_attempted"]


def test_push_saves_rotated_cookies_but_not_over_a_new_connection(connected, azure):
    add_item(connected, "oats", "CE655")
    azure.rotated_cookie = "rotated-value"
    connected.post(PUSH).raise_for_status()
    assert "rotated-value" in decrypt_value(connection()[0])

    add_item(connected, "flour", "FL1")

    def disconnect():
        db, gen = db_session()
        db.delete(db.scalar(select(AzureStandardConnection)))
        db.commit()
        gen.close()

    azure.during_write = disconnect
    assert connected.post(PUSH).json()["pushed"] == 1
    assert connected.get(f"{BASE}/status").json()["connected"] is False


def test_push_fills_missing_product_urls(connected, azure):
    item = add_item(connected, "oats", "CE655")
    azure.catalog = [{"id": 17810, "slug": "oats-rolled-gf", "packaging": [{"code": "CE654"}, {"code": "CE655"}]}]

    body = connected.post(PUSH).json()

    assert body["items"][0]["product_url"] == OATS_URL
    lookup = next(r for r in azure.requests if r.url.path == "/products")
    assert dict(lookup.url.params) == {"packaged-product": "CE655", "inline": "packaging", "limit": "1"}
    assert next(row for row in connected.get("/api/grocery").json() if row["id"] == item)["product_url"] == OATS_URL


def test_push_busy(connected, azure):
    with azure_standard.exclusive_sync(connected.get("/api/auth/me").json()["id"]):
        assert connected.post(PUSH).status_code == 409


def test_search_links_packs_and_keeps_links_on_later_imports(signed_in, monkeypatch):
    client_type = httpx.Client

    def catalog(request):
        return httpx.Response(200, json=[{
            "id": 17810, "name": "Oats", "slug": "oats-rolled-gf",
            "packaging": [{"code": "CE655", "size": "25 lb", "stock": 9, "price": {"retail": {"dollars": 30}}}],
        }])

    monkeypatch.setattr(grocery_providers.httpx, "Client", lambda **kwargs: client_type(
        transport=httpx.MockTransport(catalog), **kwargs))
    match = grocery_providers.AzureStandardProvider().search("oats")[0]
    assert match.product_url == OATS_URL

    db, gen = db_session()
    product_id = cache_match(db, match).id
    db.commit()
    cache_match(db, ProductMatch(
        provider="azure_standard", provider_product_id="CE655", description="Oats", stock_status="IN_STOCK",
        price=Decimal("31"),
    ))
    db.commit()
    assert db.get(Product, product_id, populate_existing=True).product_url == OATS_URL
    gen.close()

    created = signed_in.post("/api/grocery", json={"name": "oats"}).json()
    linked = signed_in.patch(f"/api/grocery/{created['id']}", json={"product_id": product_id}).json()
    assert linked["product_url"] == OATS_URL
    db, gen = db_session()
    assert db.scalar(select(GroceryItem)).product_url == OATS_URL
    gen.close()


@pytest.mark.parametrize("product_id,slug,code", [(None, "a", "B"), (1, "", "B"), (1, "a", None)])
def test_product_url_needs_every_part(product_id, slug, code):
    assert azure_product_url(product_id, slug, code) is None


def test_status_check_reports_catalog_and_sign_in(signed_in, azure, monkeypatch):
    for name in ("AZURE_STANDARD_ENABLED",):
        monkeypatch.delenv(name, raising=False)
    body = signed_in.get(f"{BASE}/status", params={"check_catalog": True}).json()
    assert (body["catalog_status"], body["account_status"]) == ("disabled", "not_signed_in")

    monkeypatch.setenv("AZURE_STANDARD_ENABLED", "true")
    client_type = httpx.Client
    code = [200]
    monkeypatch.setattr(provider_health, "Client", lambda **kwargs: client_type(
        transport=httpx.MockTransport(lambda request: httpx.Response(code[0], json=[])), **kwargs))
    signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).raise_for_status()
    body = signed_in.get(f"{BASE}/status", params={"check_catalog": True}).json()
    assert (body["catalog_status"], body["account_status"]) == ("reachable", "signed_in")
    code[0] = 500
    body = signed_in.get(f"{BASE}/status", params={"check_catalog": True}).json()
    assert body["catalog_status"] == "unreachable"
    assert "catalog_status" not in signed_in.get(f"{BASE}/status").json()


def test_setup_check_verifies_the_account(signed_in, azure, monkeypatch):
    monkeypatch.delenv("AZURE_STANDARD_ENABLED", raising=False)

    def check():
        body = signed_in.post("/api/setup/test/azure_standard").json()
        assert body["status"] == "not_configured" and body["account_message"]
        return body["account_status"]

    assert check() == "not_signed_in"
    assert not azure.requests
    signed_in.post(f"{BASE}/login", json={"username": USERNAME, "password": PASSWORD}).raise_for_status()
    assert check() == "signed_in"
    azure.fail_on = lambda request: request.url.path == "/orders"
    assert check() == "unverified"
    azure.fail_on = lambda request: False
    azure.orders_status = 401
    assert check() == "session_expired"
    assert connection() == ("", True)
    assert check() == "session_expired"
    assert "account_status" not in signed_in.post("/api/setup/test/themealdb").json()


@pytest.mark.parametrize("nested", [
    {"packaged-product": {"code": "CE655"}},
    {"product": {"code": "CE655"}},
    {"packaging": {"code": "CE655"}},
])
def test_push_recognizes_nested_line_codes(connected, azure, nested):
    add_item(connected, "oats", "CE655", quantity=2)
    azure.lines = [{"id": 11, "order": 555, "quantity-ordered": 1, **nested}]

    body = connected.post(PUSH).json()

    assert (body["pushed"], body["updated"]) == (0, 1)
    assert [write[:2] for write in azure.writes()] == [("PUT", "/order-line/11")]


def test_push_finds_an_open_order_on_a_later_page(connected, azure):
    azure.orders = [{"id": n, "customer": 4242, "status": "placed"} for n in range(1, 4)]
    azure.orders.append({"id": 555, "customer": 4242, "status": "open"})
    azure.order_page_cap = 2
    add_item(connected, "oats", "CE655")

    body = connected.post(PUSH).json()

    assert (body["order_id"], body["order_created"]) == ("555", False)
    assert [r.url.params["start"] for r in azure.requests if r.url.path == "/orders"] == ["0", "2"]
    assert [write[1] for write in azure.writes()] == ["/order-lines"]


def test_push_does_not_create_an_order_before_reading_every_page(connected, azure, monkeypatch):
    monkeypatch.setattr(azure_cart, "MAX_PAGES", 2)
    azure.orders = [{"id": n, "customer": 4242, "status": "placed"} for n in range(1, 6)]
    azure.order_page_cap = 2
    add_item(connected, "oats", "CE655")

    assert connected.post(PUSH).status_code == 502
    assert not azure.writes()


def test_setup_check_stays_within_one_budget(connected, azure, monkeypatch):
    release = Event()

    def hang(request):
        release.wait(5)
        return False

    azure.fail_on = hang
    monkeypatch.setattr(setup, "CHECK_TIMEOUT", 0.2)
    started = monotonic()
    body = connected.post("/api/setup/test/azure_standard").json()
    elapsed = monotonic() - started
    release.set()

    assert body["account_status"] == "unverified"
    assert elapsed < 2
    assert connection()[1] is False


def test_setup_check_skips_the_account_probe_when_the_budget_is_spent(connected, azure, monkeypatch):
    monkeypatch.setattr(setup, "CHECK_TIMEOUT", 0)

    assert connected.post("/api/setup/test/azure_standard").json()["account_status"] == "unverified"
    assert not azure.requests
