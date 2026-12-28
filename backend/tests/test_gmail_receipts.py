import asyncio
from base64 import urlsafe_b64encode
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from email.utils import parseaddr
import logging
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

from alembic import command
from alembic.config import Config
import httpx
import jwt
import pytest
from sqlalchemy import create_engine, inspect, select, text
from sqlalchemy.dialects import postgresql

from app import auth, db as database, gmail_receipts as gmail
from app import google_tasks
from app.app_settings import decrypt_value, encrypt_value
from app.gmail_receipt_parsing import ReceiptItem, parse_message
from app.main import app
from app.models import GmailImportedReceipt, GmailReceiptConnection, GoogleTasksConnection, GroceryItem, PantryItem, Product

GMAIL = "/api/integrations/gmail"
CART = "/api/integrations/walmart/cart-link"
CLIENT_ID = "mock-google-client"
CLIENT_SECRET = "mock-google-secret"
REFRESH_TOKEN = "mock-private-refresh-token"
ACCESS_TOKEN = "mock-private-access-token"
UPSTREAM_DETAIL = "private-upstream-error-detail"
WALMART = "Walmart Receipts <receipts@walmart.com>"
AMAZON = "Whole Foods via Amazon <auto-confirm@amazon.com>"
PUBLIX = "Club Publix <clubpublix@publix.com>"


@contextmanager
def session():
    with contextmanager(app.dependency_overrides[database.get_db])() as db:
        yield db


def mime(kind, value):
    return {"mimeType": kind, "body": {"data": urlsafe_b64encode(value.encode()).decode().rstrip("=")}}


def message(sender, subject, content, *, authenticated=True):
    payload = mime("text/plain", content) if isinstance(content, str) else content
    headers = [{"name": "From", "value": sender}, {"name": "Subject", "value": subject}]
    if authenticated:
        domain = parseaddr(sender)[1].rsplit("@", 1)[-1]
        headers.append({"name": "Authentication-Results", "value": f"mx.google.com; dkim=pass header.d={domain}"})
    return {"payload": {
        **payload,
        "headers": headers,
    }}


class FakeGmail:
    def __init__(self):
        self.pages = {None: {"messages": []}}
        self.messages = {}
        self.requests = []
        self.token = {"access_token": ACCESS_TOKEN, "refresh_token": REFRESH_TOKEN, "scope": gmail.GMAIL_READONLY_SCOPE}
        self.fail_at = None
        self.before_request = lambda: None
        self.delay = 0

    async def async_request(self, request):
        if self.delay:
            await asyncio.sleep(self.delay)
        return self(request)

    def __call__(self, request):
        self.before_request()
        self.requests.append(request)
        assert request.url.scheme == "https"
        assert 0 < request.extensions["timeout"]["read"] <= gmail.TIMEOUT
        if request.url.host == "oauth2.googleapis.com":
            if request.url.path == "/revoke":
                assert request.method == "POST" and parse_qs(request.content.decode()) == {"token": [REFRESH_TOKEN]}
                if self.fail_at == "revoke":
                    raise httpx.ReadTimeout(f"{UPSTREAM_DETAIL} {REFRESH_TOKEN}", request=request)
                return httpx.Response(200)
            assert request.method == "POST" and request.url.path == "/token"
            form = parse_qs(request.content.decode())
            assert form["client_id"] == [CLIENT_ID] and form["client_secret"] == [CLIENT_SECRET]
            if self.fail_at == "token":
                return httpx.Response(401, json={"error_description": f"{UPSTREAM_DETAIL} {REFRESH_TOKEN}"})
            if form["grant_type"] == ["authorization_code"]:
                assert form["code"] == ["mock-auth-code"]
                assert urlsplit(form["redirect_uri"][0]).path == f"{GMAIL}/oauth/callback"
            else:
                assert form["grant_type"] == ["refresh_token"]
                assert form["refresh_token"] == [REFRESH_TOKEN]
            return httpx.Response(200, json=self.token)
        assert request.url.host == "gmail.googleapis.com" and request.method == "GET"
        assert request.headers["Authorization"] == f"Bearer {ACCESS_TOKEN}"
        assert request.headers["Accept-Encoding"] == "identity"
        path = request.url.path
        assert path.startswith("/gmail/v1/users/me/messages")
        if path.endswith("/messages"):
            if self.fail_at == "list":
                return httpx.Response(503, json={"error": f"{UPSTREAM_DETAIL} {ACCESS_TOKEN}"})
            return httpx.Response(200, json=self.pages[request.url.params.get("pageToken")])
        assert request.url.params["format"] == "full"
        if self.fail_at == "message":
            raise httpx.ReadTimeout(f"{UPSTREAM_DETAIL} {ACCESS_TOKEN}", request=request)
        message = self.messages.get(path.rsplit("/", 1)[-1])
        if isinstance(message, httpx.Response):
            return message
        return httpx.Response(200, json=message) if message is not None else httpx.Response(404)

    def list_messages(self, *message_ids):
        self.pages[None] = {"messages": [{"id": message_id} for message_id in message_ids]}


@pytest.fixture
def google(monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", CLIENT_SECRET)
    monkeypatch.setenv("GOOGLE_TASKS_ENABLED", "false")
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", lambda credential, *_: {
        "email": credential, "sub": credential, "email_verified": True,
    })
    fake = FakeGmail()
    monkeypatch.setattr(gmail, "OAUTH_STATES", {})
    monkeypatch.setattr(gmail, "Client", lambda **kwargs: httpx.Client(transport=httpx.MockTransport(fake), **kwargs))
    monkeypatch.setattr(gmail, "AsyncClient", lambda **kwargs: httpx.AsyncClient(
        transport=httpx.MockTransport(fake.async_request), **kwargs,
    ))
    return fake


def login(client, email="owner@example.test"):
    return client.post("/api/auth/google", json={"credential": email}).raise_for_status().json()["id"]


@pytest.fixture
def user(client, google):
    login(client)
    return client


def start(user):
    body = user.get(f"{GMAIL}/oauth/start").raise_for_status().json()
    return body, parse_qs(urlsplit(body["auth_url"]).query)


def callback(user, state, **params):
    return user.get(f"{GMAIL}/oauth/callback", params={"state": state, **params}, follow_redirects=False)


def connect(user):
    response = callback(user, start(user)[1]["state"][0], code="mock-auth-code")
    assert response.status_code == 303 and response.headers["location"] == "/?gmail=connected"
    return user


@pytest.fixture
def connected(user):
    return connect(user)


@pytest.fixture
def outbound_without_transaction(client, google, monkeypatch):
    active = []
    original = app.dependency_overrides[database.get_db]

    def tracked_session():
        with contextmanager(original)() as db:
            active.append(db)
            yield db

    monkeypatch.setitem(app.dependency_overrides, database.get_db, tracked_session)

    def no_database_transaction():
        assert active and not active[-1].in_transaction()

    google.before_request = no_database_transaction


def test_oauth_scope_state_status_and_disconnect(user, outbound_without_transaction, monkeypatch):
    user_id = user.get("/api/auth/me").json()["id"]
    initial = user.get(f"{GMAIL}/status").json()
    assert initial == {
        "configured": True, "connected": False, "scope_granted": False, "last_synced_at": None,
        "redirect_uri": f"http://testserver{GMAIL}/oauth/callback",
    }
    monkeypatch.setattr(database.settings, "secure_cookies", True)
    body, query = start(user)
    assert body["auth_url"].startswith(f"{gmail.AUTH_URL}?")
    assert body["redirect_uri"] == f"https://testserver{GMAIL}/oauth/callback"
    assert query["redirect_uri"] == [body["redirect_uri"]]
    assert query["scope"] == [gmail.GMAIL_READONLY_SCOPE]
    assert query["access_type"] == ["offline"]
    assert query["prompt"] == ["consent"]
    assert query["response_type"] == ["code"]
    claims = jwt.decode(query["state"][0], gmail.state_key(), algorithms=["HS256"])
    assert claims["uid"] == user_id and claims["exp"] - claims["iat"] == 600 and claims["jti"]
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(query["state"][0], database.settings.jwt_secret, algorithms=["HS256"])
    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(query["state"][0], google_tasks.state_key(), algorithms=["HS256"])
    response = callback(user, query["state"][0], code="mock-auth-code")
    assert response.headers["location"] == "/?gmail=connected"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert callback(user, query["state"][0], code="mock-auth-code").status_code == 400
    status = user.get(f"{GMAIL}/status").json()
    assert status["connected"] and status["scope_granted"]
    assert ACCESS_TOKEN not in str(status) and REFRESH_TOKEN not in str(status)
    with session() as db:
        stored = db.get(GmailReceiptConnection, user_id)
        assert stored.refresh_token != REFRESH_TOKEN
        assert decrypt_value(stored.refresh_token) == REFRESH_TOKEN
        assert stored.granted_scopes == gmail.GMAIL_READONLY_SCOPE
    for _ in range(2):
        assert user.delete(f"{GMAIL}/connection").status_code == 204
    assert not user.get(f"{GMAIL}/status").json()["connected"]


def test_oauth_invalid_expired_other_account_and_denied_state(user, google):
    for params in ({}, {"error": "access_denied", "code": "mock-auth-code"}):
        state = start(user)[1]["state"][0]
        response = callback(user, state, **params)
        assert response.status_code == 303 and response.headers["location"] == "/?gmail=denied"
        assert callback(user, state, code="mock-auth-code").status_code == 400
    now = datetime.now(timezone.utc)
    expired = jwt.encode({
        "uid": 1, "iat": now - timedelta(minutes=20), "exp": now - timedelta(minutes=10), "jti": gmail.issue_nonce(1),
    }, gmail.state_key(), algorithm="HS256")
    for invalid in ("not-a-valid-state", expired):
        assert callback(user, invalid, code="mock-auth-code").status_code == 400
    state = start(user)[1]["state"][0]
    login(user, "other@example.test")
    assert callback(user, state, code="mock-auth-code").status_code == 400
    assert not google.requests


def test_oauth_nonce_cache_is_bounded_and_expires(user, google, monkeypatch):
    user_id = user.get("/api/auth/me").json()["id"]
    now = 200.0
    monkeypatch.setattr(gmail, "monotonic", lambda: now)
    monkeypatch.setattr(gmail, "MAX_OAUTH_STATES_PER_USER", 1)
    first = start(user)[1]["state"][0]
    second = start(user)[1]["state"][0]
    assert len(gmail.OAUTH_STATES[user_id]) == 1
    assert callback(user, first, code="mock-auth-code").status_code == 400
    now += gmail.STATE_AGE.total_seconds()
    assert callback(user, second, code="mock-auth-code").status_code == 400
    assert not google.requests


def test_oauth_nonce_eviction_cannot_evict_another_account(user, google):
    other_id = login(user, "other@example.test")
    other_state = start(user)[1]["state"][0]
    owner_id = login(user)
    oldest = start(user)[1]["state"][0]
    for _ in range(gmail.MAX_OAUTH_STATES_PER_USER):
        start(user)
    assert len(gmail.OAUTH_STATES[owner_id]) == gmail.MAX_OAUTH_STATES_PER_USER
    assert len(gmail.OAUTH_STATES[other_id]) == 1
    assert callback(user, oldest, code="mock-auth-code").status_code == 400
    login(user, "other@example.test")
    assert callback(user, other_state, code="mock-auth-code").headers["location"] == "/?gmail=connected"
    assert [req.url.path for req in google.requests] == ["/token"]


def test_disconnect_commits_before_best_effort_revocation(connected, google, caplog):
    owner_id = connected.get("/api/auth/me").json()["id"]

    def verify_committed():
        with session() as db:
            assert db.get(GmailReceiptConnection, owner_id) is None

    google.before_request = verify_committed
    google.fail_at = "revoke"
    for _ in range(2):
        response = connected.delete(f"{GMAIL}/connection")
        assert response.status_code == 204
        assert REFRESH_TOKEN not in response.text + caplog.text
    assert [req.url.path for req in google.requests] == ["/token", "/revoke"]


@pytest.mark.parametrize("tasks_token", ["", "mock-tasks-refresh-token"])
def test_disconnect_only_revokes_without_google_tasks_token(connected, google, tasks_token):
    owner_id = connected.get("/api/auth/me").json()["id"]
    with session() as db:
        db.add(GoogleTasksConnection(
            user_id=owner_id, refresh_token=encrypt_value(tasks_token) if tasks_token else "", snapshot={},
        ))
        db.commit()
    assert connected.delete(f"{GMAIL}/connection").status_code == 204
    assert [req.url.path for req in google.requests] == (["/token"] if tasks_token else ["/token", "/revoke"])
    with session() as db:
        assert db.get(GmailReceiptConnection, owner_id) is None
        assert db.get(GoogleTasksConnection, owner_id) is not None


def test_callback_access_log_redacts_query_only_for_gmail(caplog):
    logger = logging.getLogger("uvicorn.access")
    caplog.set_level(logging.INFO, logger.name)
    fmt = '%s - "%s %s HTTP/%s" %s'
    logger.info(fmt, "client", "GET", f"{GMAIL}/oauth/callback?code=private-grant&state=private-state", "1.1", 303)
    logger.info(fmt, "client", "GET", "/api/pantry?visible=1", "1.1", 200)
    assert "private-grant" not in caplog.text and "private-state" not in caplog.text
    assert f"{GMAIL}/oauth/callback HTTP/" in caplog.text and "/api/pantry?visible=1" in caplog.text


def test_postgres_connection_lock_is_compatible_with_foreign_key_checks():
    db = Mock()
    gmail.lock_connection(db, 1)
    user_lock = str(db.execute.call_args.args[0].compile(dialect=postgresql.dialect()))
    connection_lock = str(db.scalar.call_args.args[0].compile(dialect=postgresql.dialect()))
    assert user_lock.endswith("FOR NO KEY UPDATE")
    assert connection_lock.endswith("FOR UPDATE")


@pytest.mark.parametrize("failure", ["upstream", "wrong_scope", "missing_scope", "missing_refresh_token"])
def test_oauth_exchange_denies_incomplete_grants_without_leaking(user, google, failure, caplog):
    if failure == "upstream":
        google.fail_at = "token"
    if failure == "wrong_scope":
        google.token["scope"] = "https://www.googleapis.com/auth/tasks"
    if failure == "missing_scope":
        del google.token["scope"]
    if failure == "missing_refresh_token":
        del google.token["refresh_token"]
    response = callback(user, start(user)[1]["state"][0], code="mock-auth-code")
    assert response.status_code == 303 and response.headers["location"] == "/?gmail=denied"
    assert not user.get(f"{GMAIL}/status").json()["connected"]
    for value in (CLIENT_SECRET, ACCESS_TOKEN, REFRESH_TOKEN, UPSTREAM_DETAIL):
        assert value not in response.text + str(response.headers) + caplog.text


def test_walmart_nested_html_and_plain_alternatives():
    plain = mime("text/plain", "Order #1234567-8901234\n2 x Honeycrisp Apples $3.99\nWhole Milk $4.50")
    html = mime("text/html", """
      <table><tr><td>Order number: 1234567-8901234</td></tr>
      <tr><td><a href="https://www.walmart.com/ip/Honeycrisp-Apples/12345">Honeycrisp Apples</a></td>
      <td><span>Qty:</span><strong>2</strong></td><td>$3.99</td></tr>
      <tr><td><a href="https://www.walmart.com/product?foo=unused&amp;usItemId=67890">Whole Milk</a></td>
      <td>$4.50</td></tr><tr><td>Subtotal</td><td>$12.48</td></tr></table>
      <script>Unexpected Item $100.00</script>
    """)
    attachment = {**mime("text/plain", "Wrong Item $1.00"), "filename": "attached.txt"}
    broken = {"mimeType": "text/plain", "body": {"data": "%%%"}}
    content = {"mimeType": "multipart/mixed", "parts": [
        attachment, broken, {"mimeType": "multipart/alternative", "parts": [plain, html]},
    ]}
    receipt = parse_message("walmart-msg", message(WALMART, "Your Walmart receipt", content))
    assert receipt.dedupe_key == "walmart:order:1234567-8901234"
    assert receipt.items == (
        ReceiptItem("Honeycrisp Apples", Decimal(2), Decimal("3.99"), "12345"),
        ReceiptItem("Whole Milk", Decimal(1), Decimal("4.50"), "67890"),
    )


@pytest.mark.parametrize(("link", "item_id"), [
    ("https://walmart.com/ip/0123", "0123"),
    ("https://walmart.com/item?itemId=987", "987"),
    ("usItemId=555", "555"),
    ("https://other.example/item?usItemId=555", None),
    ("https://evilwalmart.com/ip/0123", None),
    ("https://www.walmart.com.evil.example/ip/0123", None),
    ("https://www.walmart.com@evil.example/ip/0123", None),
    ("https://evil.example/https://walmart.com/ip/0123", None),
])
def test_walmart_plain_item_identifiers(link, item_id):
    receipt = parse_message("walmart-msg", message(WALMART, "Order number: 827-15", f"Tea Qty: 3 $1.20 {link}"))
    assert receipt.order_id == "827-15"
    assert receipt.items == (ReceiptItem("Tea", Decimal(3), Decimal("1.20"), item_id),)


def test_whole_foods_and_publix_item_formats():
    whole_foods = parse_message("wf-msg", message(AMAZON, "Your Whole Foods Market order", """
        Order #111-1234567-1234567
        Baby Spinach
        Qty: 2
        $3.00
        Items:
        Organic Eggs
        Total: $10.00
    """))
    assert whole_foods.dedupe_key == "whole_foods:order:111-1234567-1234567"
    assert whole_foods.items == (
        ReceiptItem("Baby Spinach", Decimal(2), Decimal("3.00"), None),
        ReceiptItem("Organic Eggs", Decimal(1), None, None),
    )
    publix = parse_message("publix-msg", message(PUBLIX, "Club Publix eReceipt", """
        Transaction #AB-924
        Bananas 0.75 T
        Blueberries | 2 | $3.99
        Total $8.73
    """))
    assert publix.dedupe_key == "publix:order:AB-924"
    assert publix.items == (
        ReceiptItem("Bananas", Decimal(1), Decimal("0.75"), None),
        ReceiptItem("Blueberries", Decimal(2), Decimal("3.99"), None),
    )
    no_order = parse_message("other-message", message(PUBLIX, "Your receipt", "Peaches $2.40"))
    assert no_order.order_id is None and no_order.dedupe_key == "publix:msg:other-message"


@pytest.mark.parametrize(("sender", "subject", "body"), [
    (AMAZON, "Your Amazon.com order", "Order #111-1234567-1234567\nUSB Cable $1.69"),
    ("offers@publix.com", "Weekly offers", "Eggs $3.69"),
    ("receipts@walmart.com.other.example", "Order #123", "Spaghetti $1.40"),
    (WALMART, "Order cancelled", "Item $3.49"),
    (WALMART, "Order #123", "Total $1.99"),
    (WALMART, "Order #123", "Returned item Qty: -1 -$1.99"),
])
def test_non_receipts_not_imported(sender, subject, body):
    assert parse_message("no-receipt", message(sender, subject, body)) is None


@pytest.mark.parametrize(("sender", "result", "accepted"), [
    (WALMART, "dkim=fail header.i=@walmart.com; spf=pass smtp.mailfrom=other.example", False),
    (WALMART, "dkim=temperror; dkim=pass header.i=@walmart.com.other.example", False),
    (WALMART, "dkim=permerror; dmarc=pass header.from=walmart.com", True),
    (WALMART, "spf=fail; dkim=pass header.i=@orders.walmart.com", True),
    (PUBLIX, "dmarc=fail header.from=publix.com", False),
    (PUBLIX, "spf=fail; dkim=pass header.d=publix.com", True),
    (AMAZON, "spf=fail; dmarc=pass header.from=wholefoodsmarket.com", False),
    (AMAZON, "spf=fail; dmarc=pass header.from=amazon.com", True),
    (WALMART, "dkim=pass header.d=evil.example header.i=@walmart.com", False),
    (WALMART, "dkim=pass (header.d=walmart.com) header.d=evil.example", False),
    (WALMART, "dkim=pass (nested (comment); dkim=pass header.d=walmart.com) header.d=evil.example", False),
    (WALMART, 'dkim=pass reason="outer; dkim=pass header.d=walmart.com" header.d=evil.example', False),
    (WALMART, "spf=pass (google.com: authorized sender) smtp.mailfrom=orders@walmart.com", True),
    (WALMART, "spf=pass smtp.helo=walmart.com", False),
])
def test_receipt_authentication(sender, result, accepted):
    email = message(sender, "Whole Foods Market receipt #123", "Bananas $0.75", authenticated=False)
    email["payload"]["headers"] += [
        {"name": "Authentication-Results", "value": f"mx.google.com; {result}"},
        {"name": "Authentication-Results", "value": "other.example; dmarc=pass header.from=walmart.com"},
    ]
    assert (parse_message("auth-message", email) is not None) == accepted


def test_receipt_authentication_fails_closed_for_missing_or_non_gmail_results():
    email = message(WALMART, "Order #12345", "Bananas $0.75", authenticated=False)
    assert parse_message("auth-message", email) is None
    email["payload"]["headers"].append({
        "name": "Authentication-Results", "value": "attacker.example; dkim=pass header.d=walmart.com",
    })
    assert parse_message("auth-message", email) is None


@pytest.mark.parametrize(("sender", "subject", "body"), [
    (WALMART, "Order number is 12345", "Tea $2.00"),
    (WALMART, "Your order: 2 items", "Order #12345\nTea $2.00"),
    (PUBLIX, "Your order: 0002 item", "Receipt #12345\nTea $2.00"),
    (WALMART, "Order number is coming soon", mime("text/html", """
        <table><tr><td>Order #</td><td>12345</td></tr><tr><td>Tea</td><td>$2.00</td></tr></table>
    """)),
    (PUBLIX, "Club Publix receipt", "Transaction number is:\n#12345\nTea $2.00"),
    (PUBLIX, "Club Publix receipt", mime("text/html", """
        <table><tr><td>Receipt #</td><td>12345</td></tr><tr><td>Tea</td><td>$2.00</td></tr></table>
    """)),
])
def test_order_id_ignores_prose_and_supports_cell_boundaries(sender, subject, body):
    receipt = parse_message("order-message", message(sender, subject, body))
    assert receipt.order_id == "12345"


def test_card_payment_and_delivery_metadata_are_not_items():
    receipt = parse_message("metadata-message", message(WALMART, "Order #12345", """
        Items:
        Tea $2.00
        • Visa ending in 1234 $42.50
        Mastercard $25.00
        Amex $5.00
        Discover $5.00
        Debit $5.00
        Payment $5.00
        Card $5.00
        Leave at door $2.00
        Delivery instructions: Use door 2
        Driver tip $4.00
        Drop off by 5
    """))
    assert receipt.items == (ReceiptItem("Tea", Decimal(1), Decimal("2.00"), None),)


def test_payment_words_in_product_names_are_not_filtered():
    receipt = parse_message("payment-product", message(WALMART, "Order #12345", """
        Card Stock $2.00
        Visa Gift Card $25.00
        Mastercard **** 1234 $27.00
        Payment method: Visa
        Paid with debit card $27.00
    """))
    assert receipt.items == (
        ReceiptItem("Card Stock", Decimal(1), Decimal("2.00"), None),
        ReceiptItem("Visa Gift Card", Decimal(1), Decimal("25.00"), None),
    )


def test_walmart_explicit_plain_text_quantity_survives_html_link_selection():
    content = {"mimeType": "multipart/alternative", "parts": [
        mime("text/plain", "2 x Whole MILK $4.50\nTea $2.00"),
        mime("text/html", """
            <table>
              <tr><td><a href="https://walmart.com/ip/whole-milk/12345">Whole milk</a></td><td>$4.50</td></tr>
              <tr><td><a href="https://walmart.com/ip/tea/67890">Tea</a></td><td>Qty: 3</td><td>$2.00</td></tr>
            </table>
        """),
    ]}
    receipt = parse_message("quantity-message", message(WALMART, "Order #12345", content))
    assert receipt.items == (
        ReceiptItem("Whole milk", Decimal(2), Decimal("4.50"), "12345"),
        ReceiptItem("Tea", Decimal(3), Decimal("2.00"), "67890"),
    )


def test_sync_paginates_updates_pantry_and_deduplicates(connected, google, outbound_without_transaction):
    user_id = connected.get("/api/auth/me").json()["id"]
    connected.post("/api/pantry", json={"name": "Honeycrisp Apples", "quantity": "3"}).raise_for_status()
    google.pages = {
        None: {"messages": [{"id": "wm"}, {"id": "dup-wm"}], "nextPageToken": "next"},
        "next": {"messages": [{"id": "wm"}, {"id": "wf"}, {"id": "pub"}, {"id": "no-longer-exists"}]},
    }
    walmart = message(WALMART, "Order #01-23", "Honeycrisp Apples | Qty: 2 | $4.50 | https://www.walmart.com/ip/12345")
    google.messages = {
        "wm": walmart, "dup-wm": walmart,
        "wf": message(AMAZON, "Whole Foods Market order #111-1234567-1234567", "Frozen Corn $3.40"),
        "pub": message(PUBLIX, "Club Publix eReceipt", "Peaches $1.30"),
    }
    response = connected.post(f"{GMAIL}/sync", json={"max_messages": 5, "lookback_days": 8})
    summary = response.raise_for_status().json()
    assert summary == {
        "status": "ok", "scanned_messages": 5, "imported_receipts": 3, "skipped_receipts": 2,
        "items_added": 2, "items_updated": 1, "walmart_item_ids_captured": 1,
        "last_synced_at": summary["last_synced_at"], "message": None,
    }
    assert summary["last_synced_at"]
    assert connected.get(f"{GMAIL}/status").json()["last_synced_at"] == summary["last_synced_at"]
    listing = [req.url.params for req in google.requests if req.url.path.endswith("/messages")]
    assert [params["maxResults"] for params in listing] == ["100", "100"]
    assert listing[1]["pageToken"] == "next"
    assert all(value in listing[0]["q"] for value in (
        "newer_than:8d", "receipts@walmart.com", "auto-confirm@amazon.com", "Whole Foods", "from:publix.com",
    ))
    google.messages["wm"] = message(WALMART, "Order #99", "Honeycrisp Apples Qty: 2 $5.01")
    result = connected.post(f"{GMAIL}/sync", json={"max_messages": 5}).raise_for_status().json()
    assert (result["scanned_messages"], result["imported_receipts"], result["skipped_receipts"]) == (0, 0, 0)
    assert result["items_updated"] == 0
    with session() as db:
        rows = {row.simple_id: row for row in db.scalars(select(PantryItem).where(PantryItem.user_id == user_id))}
        assert set(rows) == {"honeycrisp apples", "frozen corn", "peaches"}
        apples = rows["honeycrisp apples"]
        assert apples.quantity == Decimal(5) and apples.price == Decimal("4.50")
        product = db.get(Product, apples.product_id)
        assert (product.provider, product.provider_product_id, product.description, product.price,
                product.category, product.stock_status) == (
                    "walmart", "12345", "Honeycrisp Apples", Decimal("4.50"), "Uncategorized", "in_stock",
                )
        assert len(db.scalars(select(GmailImportedReceipt).where(GmailImportedReceipt.user_id == user_id)).all()) == 5

    connected.delete(f"{GMAIL}/connection").raise_for_status()
    connect(connected)
    assert connected.post(f"{GMAIL}/sync").raise_for_status().json()["imported_receipts"] == 0
    login(connected, "other@example.test")
    connect(connected)
    assert connected.post(f"{GMAIL}/sync").raise_for_status().json()["imported_receipts"] == 4


def test_sync_advances_past_imported_messages(connected, google):
    google.pages = {
        None: {"messages": [{"id": "newest"}, {"id": "middle"}], "nextPageToken": "older"},
        "older": {"messages": [{"id": "oldest"}]},
    }
    google.messages = {
        "newest": message(WALMART, "Order #123", "Tea Qty: 1"),
        "middle": message(WALMART, "Order #124", "Tea Qty: 2"),
        "oldest": message(WALMART, "Order #125", "Tea Qty: 3"),
    }
    google.requests.clear()
    for count in (1, 1, 1, 0):
        summary = connected.post(f"{GMAIL}/sync", json={"max_messages": 1}).raise_for_status().json()
        assert summary["scanned_messages"] == summary["imported_receipts"] == count
    assert [req.url.path.rsplit("/", 1)[-1] for req in google.requests
            if req.url.host == "gmail.googleapis.com" and not req.url.path.endswith("/messages")] == [
        "newest", "middle", "oldest",
    ]
    with session() as db:
        assert db.scalar(select(PantryItem)).quantity == Decimal(6)


def test_sync_advances_past_unrecognized_and_order_duplicate_messages(connected, google):
    google.list_messages("new", "unrecognized", "duplicate", "old")
    google.messages = {
        "new": message(WALMART, "Order #12345", "Tea Qty: 2"),
        "unrecognized": message(WALMART, "Order #12346", "Tea Qty: 50", authenticated=False),
        "duplicate": message(WALMART, "Order #12345", "Tea Qty: 2"),
        "old": message(WALMART, "Order #12344", "Tea Qty: 3"),
    }
    for expected in ((1, 0), (0, 1), (0, 1), (1, 0), (0, 0)):
        summary = connected.post(f"{GMAIL}/sync", json={"max_messages": 1}).raise_for_status().json()
        assert (summary["imported_receipts"], summary["skipped_receipts"]) == expected
    with session() as db:
        receipts = {receipt.message_id: receipt for receipt in db.scalars(select(GmailImportedReceipt))}
        for disposition in ("unrecognized", "duplicate"):
            receipt = receipts[disposition]
            assert (receipt.provider, receipt.dedupe_key, receipt.item_count, receipt.order_id) == (
                disposition, f"msg:{disposition}", 0, None,
            )
        assert db.scalar(select(PantryItem)).quantity == Decimal(5)


def test_sync_stops_streaming_at_message_byte_cap(connected, google, monkeypatch):
    class OversizedBody(httpx.AsyncByteStream):
        chunks = 0
        closed = False

        async def __aiter__(self):
            for _ in range(3):
                self.chunks += 1
                yield b"x" * 350

        async def aclose(self):
            self.closed = True

    stream = OversizedBody()
    monkeypatch.setattr(gmail, "MAX_MESSAGE_BYTES", 512)
    google.list_messages("oversized", "valid")
    google.messages = {
        "oversized": httpx.Response(200, stream=stream),
        "valid": message(WALMART, "Order #12345", "Tea Qty: 1"),
    }
    summary = connected.post(f"{GMAIL}/sync").raise_for_status().json()
    assert (summary["imported_receipts"], summary["skipped_receipts"]) == (1, 1)
    assert stream.chunks == 2 and stream.closed


def test_sync_wall_clock_deadline_cancels_upstream_io(connected, google, monkeypatch):
    monkeypatch.setattr(gmail, "SYNC_DEADLINE_SECONDS", 0.025)
    google.delay = 1
    response = connected.post(f"{GMAIL}/sync")
    assert response.status_code == 502 and response.json() == {"detail": gmail.FAILED}
    assert [req.url.path for req in google.requests] == ["/token"]
    assert connected.get(f"{GMAIL}/status").json()["last_synced_at"] is None


@pytest.mark.parametrize("max_messages", [1, 2])
def test_sync_older_receipts_preserve_pantry_price_and_product(connected, google, max_messages):
    google.list_messages("new", "old")
    google.messages = {
        "new": message(WALMART, "Order #12345", "Tea Qty: 2 $4.50 https://walmart.com/ip/12345"),
        "old": message(WALMART, "Order #12344", "Tea Qty: 3 $2.50 https://walmart.com/ip/67890"),
    }
    for count in (max_messages, 2 - max_messages):
        summary = connected.post(f"{GMAIL}/sync", json={"max_messages": max_messages}).raise_for_status().json()
        assert summary["imported_receipts"] == count
    with session() as db:
        tea = db.scalar(select(PantryItem))
        assert (tea.quantity, tea.price) == (Decimal(5), Decimal("4.50"))
        assert db.get(Product, tea.product_id).provider_product_id == "12345"


def test_sync_not_configured_empty_and_exclusive(signed_in, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_ID", raising=False)
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET", raising=False)
    assert signed_in.get(f"{GMAIL}/oauth/start").status_code == 503
    assert not signed_in.get(f"{GMAIL}/status").json()["configured"]
    empty = signed_in.post(f"{GMAIL}/sync").raise_for_status().json()
    assert empty["status"] == "not_configured" and empty["scanned_messages"] == 0
    user_id = signed_in.get("/api/auth/me").json()["id"]
    with gmail.exclusive_sync(user_id):
        assert signed_in.post(f"{GMAIL}/sync").status_code == 409


def test_sync_empty_and_maximum_page_and_message_budget(connected, google, monkeypatch):
    empty = connected.post(f"{GMAIL}/sync").raise_for_status().json()
    assert empty["status"] == "ok" and empty["scanned_messages"] == 0 and empty["last_synced_at"]
    google.requests.clear()
    google.pages = {None: {"messages": [], "nextPageToken": "next"}, "next": {"nextPageToken": "not-read"}}
    monkeypatch.setattr(gmail, "MAX_PAGES", 2)
    response = connected.post(f"{GMAIL}/sync")
    assert response.raise_for_status().json()["scanned_messages"] == 0
    assert len(google.requests) == 3
    google.requests.clear()
    google.list_messages("one", "two", "three")
    result = connected.post(f"{GMAIL}/sync", json={"max_messages": 1}).raise_for_status().json()
    assert result["scanned_messages"] == 1 and result["skipped_receipts"] == 1
    assert [r.url.path for r in google.requests if r.url.host == "gmail.googleapis.com"] == [
        "/gmail/v1/users/me/messages", "/gmail/v1/users/me/messages/one",
    ]


def test_sync_does_not_import_if_user_disconnects_while_fetching(connected, google):
    user_id = connected.get("/api/auth/me").json()["id"]
    google.list_messages("new")
    google.messages["new"] = message(WALMART, "Order #42", "Bread $2.99")

    def disconnect():
        google.before_request = lambda: None
        with session() as db:
            db.delete(db.get(GmailReceiptConnection, user_id))
            db.commit()

    google.before_request = disconnect
    response = connected.post(f"{GMAIL}/sync")
    assert response.status_code == 409
    with session() as db:
        assert not db.scalars(select(PantryItem)).all()
        assert not db.scalars(select(GmailImportedReceipt)).all()


@pytest.mark.parametrize("stage", ["token", "list", "message"])
def test_sync_failures_sanitized_and_no_last_synced_at(connected, google, stage, caplog):
    google.fail_at = stage
    google.list_messages("msg")
    response = connected.post(f"{GMAIL}/sync")
    assert response.status_code == 502 and response.json() == {"detail": gmail.FAILED}
    for value in (CLIENT_SECRET, ACCESS_TOKEN, REFRESH_TOKEN, UPSTREAM_DETAIL):
        assert value not in response.text + caplog.text
    assert connected.get(f"{GMAIL}/status").json()["last_synced_at"] is None


@pytest.mark.parametrize("limits", [{"max_messages": 0}, {"max_messages": 101}, {"lookback_days": 0}, {"lookback_days": 366}])
def test_sync_limits_rejected(connected, limits):
    assert connected.post(f"{GMAIL}/sync", json=limits).status_code == 422


def test_public_cart_link_with_aggregated_items(client):
    response = client.post(CART, json={"items": [
        {"us_item_id": "012345", "quantity": 2}, {"us_item_id": "67890"}, {"us_item_id": "012345", "quantity": 3},
    ]})
    assert response.raise_for_status().json() == {
        "cart_url": "https://affil.walmart.com/cart/addToCart?items=012345|5,67890|1",
        "item_count": 2,
        "items": [{"us_item_id": "012345", "quantity": 5}, {"us_item_id": "67890", "quantity": 1}],
    }
    assert client.get(f"{GMAIL}/status").status_code == 401
    assert client.post(f"{CART}/from-grocery").status_code == 401


@pytest.mark.parametrize("items", [
    [], [{"us_item_id": "1&tracking=oops"}], [{"us_item_id": "１２３"}], [{"us_item_id": "1" * 21}],
    [{"us_item_id": "1", "quantity": 0}], [{"us_item_id": "1", "quantity": 100}],
    [{"us_item_id": "1", "quantity": 1.5}], [{"us_item_id": "1", "quantity": "2"}],
    [{"us_item_id": "1", "quantity": 99}, {"us_item_id": "1"}],
])
def test_cart_validation(client, items):
    assert client.post(CART, json={"items": items}).status_code == 422


def test_build_cart_from_grocery_resolves_pantry_imports_and_direct_links(connected, google):
    assert connected.post(f"{CART}/from-grocery").raise_for_status().json() == {
        "cart_url": None, "included_items": [], "skipped_items": [],
    }
    google.list_messages("msg")
    google.messages["msg"] = message(WALMART, "Order #42", "Bread $2.99 https://walmart.com/ip/Bread/12345")
    connected.post(f"{GMAIL}/sync").raise_for_status()
    owner = connected.get("/api/auth/me").json()["id"]
    other = login(connected, "other@example.test")
    with session() as db:
        bread = db.scalar(select(PantryItem).where(PantryItem.user_id == owner))
        db.add_all([
            GroceryItem(user_id=owner, name="Bread", simple_id="bread", quantity=2),
            GroceryItem(user_id=owner, name="A second loaf", simple_id="a second loaf", product_id=bread.product_id),
            GroceryItem(user_id=owner, name="Fractional loaf", simple_id="bread", quantity=Decimal("0.5")),
            GroceryItem(user_id=owner, name="Unknown", simple_id="unknown"),
            GroceryItem(user_id=other, name="Bread", simple_id="bread"),
        ])
        db.commit()
    other_cart = connected.post(f"{CART}/from-grocery").raise_for_status().json()
    assert other_cart["cart_url"] is None
    assert other_cart["skipped_items"][0]["reason"] == "no_walmart_item_id"
    login(connected)
    cart = connected.post(f"{CART}/from-grocery").raise_for_status().json()
    assert cart["cart_url"] == "https://affil.walmart.com/cart/addToCart?items=12345|3"
    assert [(row["name"], row["us_item_id"], row["quantity"]) for row in cart["included_items"]] == [
        ("Bread", "12345", 2), ("A second loaf", "12345", 1),
    ]
    assert [(row["name"], row["reason"]) for row in cart["skipped_items"]] == [
        ("Fractional loaf", "invalid_quantity"), ("Unknown", "no_walmart_item_id"),
    ]


def test_alembic_gmail_migration_applies_over_existing_tables(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(database, "engine", engine)
    backend = Path(__file__).resolve().parents[1]
    config = Config(backend / "alembic.ini")
    config.set_main_option("script_location", str(backend / "alembic"))
    try:
        command.upgrade(config, "0006")
        command.upgrade(config, "head")
        with engine.begin() as conn:
            assert conn.scalar(text("SELECT count(*) FROM gmail_receipt_connections")) == 0
            assert conn.scalar(text("SELECT count(*) FROM gmail_imported_receipts")) == 0
            conn.execute(text("INSERT INTO gmail_receipt_connections (user_id, refresh_token) VALUES (1, 'enc')"))
            conn.execute(text(
                "INSERT INTO gmail_imported_receipts (user_id, message_id, dedupe_key, provider, item_count) "
                "VALUES (1, 'test-message', 'walmart:order:12345', 'walmart', 2)"
            ))
        for _ in range(2):
            command.stamp(config, "0006")
            command.upgrade(config, "head")
            inspector = inspect(engine)
            for model in (GmailReceiptConnection, GmailImportedReceipt):
                table = model.__table__
                assert set(table.columns.keys()) == {col["name"] for col in inspector.get_columns(table.name)}
                assert not inspector.get_foreign_keys(table.name)
            assert inspector.get_unique_constraints("gmail_imported_receipts")[0]["column_names"] == [
                "user_id", "dedupe_key",
            ]
            with engine.connect() as conn:
                assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0007"
                assert conn.execute(text("SELECT user_id, refresh_token FROM gmail_receipt_connections")).all() == [
                    (1, "enc"),
                ]
                assert conn.execute(text(
                    "SELECT user_id, message_id, dedupe_key, provider, item_count FROM gmail_imported_receipts"
                )).all() == [(1, "test-message", "walmart:order:12345", "walmart", 2)]
        command.downgrade(config, "0006")
        assert not inspect(engine).has_table("gmail_receipt_connections")
        assert not inspect(engine).has_table("gmail_imported_receipts")
    finally:
        engine.dispose()
