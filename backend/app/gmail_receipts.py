import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
import json
import re
from secrets import token_urlsafe
from threading import Lock
from time import monotonic
from typing import Literal
from urllib.parse import urlencode

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from httpx import AsyncClient, Client, HTTPError
import jwt
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from .app_settings import MergedConfig, decrypt_value, encrypt_value, get_merged_config
from .auth import CurrentUser
from .db import DB, settings
from .gmail_receipt_parsing import MAX_QUANTITY, Receipt, ReceiptItem, parse_message
from .models import GmailImportedReceipt, GmailReceiptConnection, GoogleTasksConnection, PantryItem, Product, User
from .normalization import normalize

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
MESSAGES_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages"
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
RECEIPT_SENDERS = (
    '{from:receipts@walmart.com (from:auto-confirm@amazon.com {"Whole Foods" "Whole Foods Market"}) from:publix.com}'
)
MAX_MESSAGES_PER_SYNC = 100
MAX_PAGES = 20
MAX_MESSAGE_BYTES = 5 * 1024 * 1024
TIMEOUT = 10.0
SYNC_DEADLINE_SECONDS = 90.0
STATE_AGE = timedelta(minutes=10)
MAX_OAUTH_STATES_PER_USER = 8
FAILED = "Gmail could not be reached or authorization has expired. Try again or reconnect Gmail."
NOT_CONFIGURED = "Configure the Google OAuth client ID and secret to connect Gmail."
SYNCING: set[int] = set()
SYNCING_LOCK = Lock()
OAUTH_STATES: dict[int, dict[str, float]] = {}
OAUTH_STATES_LOCK = Lock()

router = APIRouter(
    prefix="/integrations/gmail", tags=["Gmail Receipts"], responses={401: {"description": "No valid session"}},
)


class GmailUnavailable(Exception):
    pass


class GmailStatus(BaseModel):
    configured: bool
    connected: bool
    scope_granted: bool
    last_synced_at: datetime | None
    redirect_uri: str


class AuthStartOut(BaseModel):
    auth_url: str
    redirect_uri: str


class SyncIn(BaseModel):
    max_messages: int = Field(default=25, ge=1, le=MAX_MESSAGES_PER_SYNC)
    lookback_days: int = Field(default=30, ge=1, le=365)


class SyncOut(BaseModel):
    status: Literal["ok", "not_configured"]
    scanned_messages: int = 0
    imported_receipts: int = 0
    skipped_receipts: int = 0
    items_added: int = 0
    items_updated: int = 0
    walmart_item_ids_captured: int = 0
    last_synced_at: datetime | None = None
    message: str | None = None


@contextmanager
def exclusive_sync(user_id: int) -> Iterator[None]:
    with SYNCING_LOCK:
        if user_id in SYNCING:
            raise HTTPException(409, "A Gmail receipt sync is already running. Try again shortly.")
        SYNCING.add(user_id)
    try:
        yield
    finally:
        with SYNCING_LOCK:
            SYNCING.discard(user_id)


def configured(config: MergedConfig) -> bool:
    return bool(config.google_client_id and config.google_client_secret)


def redirect_uri(request: Request) -> str:
    url = request.url_for("gmail_oauth_callback")
    return str(url.replace(scheme="https") if settings.secure_cookies else url)


def state_key() -> bytes:
    return hmac.new(settings.jwt_secret.encode(), b"PantryDB Gmail OAuth state", sha256).digest()


def issue_nonce(user_id: int) -> str:
    nonce = token_urlsafe(16)
    with OAUTH_STATES_LOCK:
        now = monotonic()
        for account_id, states in list(OAUTH_STATES.items()):
            if next(reversed(states.values())) <= now:
                del OAUTH_STATES[account_id]
        states = OAUTH_STATES.setdefault(user_id, {})
        while states:
            oldest = next(iter(states))
            if states[oldest] > now and len(states) < MAX_OAUTH_STATES_PER_USER:
                break
            del states[oldest]
        states[nonce] = now + STATE_AGE.total_seconds()
    return nonce


def consume_nonce(user_id: int, nonce: str) -> bool:
    with OAUTH_STATES_LOCK:
        states = OAUTH_STATES.get(user_id)
        if states is None:
            return False
        expires = states.pop(nonce, 0.0)
        if not states:
            del OAUTH_STATES[user_id]
        return expires > monotonic()


def stored_token(connection: GmailReceiptConnection | None) -> str:
    if connection is None:
        return ""
    try:
        return decrypt_value(connection.refresh_token)
    except (InvalidToken, UnicodeError):
        return ""


def scope_granted(scopes: str | None) -> bool:
    return GMAIL_READONLY_SCOPE in (scopes or "").split()


def synced_at(connection: GmailReceiptConnection | None) -> datetime | None:
    value = connection.last_synced_at if connection else None
    return value.replace(tzinfo=timezone.utc) if value and value.tzinfo is None else value


def lock_connection(db: DB, user_id: int) -> GmailReceiptConnection | None:
    # FOR NO KEY UPDATE remains compatible with the FK check when a pantry item moves to grocery.
    db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True)).scalar_one()
    return db.scalar(
        select(GmailReceiptConnection).where(GmailReceiptConnection.user_id == user_id)
        .with_for_update().execution_options(populate_existing=True)
    )


@contextmanager
def google_errors() -> Iterator[None]:
    try:
        yield
    except (HTTPError, ValueError, TypeError, RecursionError):
        raise GmailUnavailable from None


def json_object(response) -> dict:
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise GmailUnavailable
    return payload


def token_form(config: MergedConfig, **grant: str) -> dict[str, str]:
    return {"client_id": config.google_client_id, "client_secret": config.google_client_secret, **grant}


def check_token(token: dict) -> dict:
    access_token = token.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise GmailUnavailable
    return token


def request_token(client: Client, config: MergedConfig, **grant: str) -> dict:
    with google_errors():
        return check_token(json_object(client.post(TOKEN_URL, data=token_form(config, **grant))))


def request_timeout(deadline: float) -> float:
    timeout = min(TIMEOUT, deadline - monotonic())
    if timeout <= 0:
        raise GmailUnavailable
    return timeout


async def read_gmail_json(response, *, skip_unusable: bool = False) -> dict | None:
    if skip_unusable and response.status_code == 404:
        return None
    response.raise_for_status()
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        if skip_unusable:
            return None
        raise GmailUnavailable
    body = bytearray()
    async for chunk in response.aiter_bytes():
        if len(body) + len(chunk) > MAX_MESSAGE_BYTES:
            if skip_unusable:
                return None
            raise GmailUnavailable
        body.extend(chunk)
    value = json.loads(body)
    if not isinstance(value, dict):
        raise GmailUnavailable
    return value


class GmailApi:
    def __init__(self, client: AsyncClient, access_token: str, deadline: float):
        self.client = client
        self.headers = {"Authorization": f"Bearer {access_token}"}
        self.deadline = deadline

    async def get(self, url: str, *, skip_unusable: bool = False, **params) -> dict | None:
        async with self.client.stream(
            "GET", url, headers=self.headers, params=params, timeout=request_timeout(self.deadline),
        ) as response:
            return await read_gmail_json(response, skip_unusable=skip_unusable)

    async def message_ids(self, request: SyncIn, imported_ids: set[str]) -> list[str]:
        query = f"newer_than:{request.lookback_days}d {RECEIPT_SENDERS}"
        ids: dict[str, None] = {}
        cursor = None
        cursors = set()
        for _ in range(MAX_PAGES):
            params = {"q": query, "maxResults": MAX_MESSAGES_PER_SYNC}
            if cursor:
                params["pageToken"] = cursor
            payload = await self.get(MESSAGES_URL, **params)
            messages = payload.get("messages", [])
            if not isinstance(messages, list):
                raise GmailUnavailable
            for message in messages[:MAX_MESSAGES_PER_SYNC]:
                message_id = message.get("id") if isinstance(message, dict) else None
                if not isinstance(message_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,220}", message_id):
                    raise GmailUnavailable
                if message_id in imported_ids:
                    continue
                ids[message_id] = None
                if len(ids) >= request.max_messages:
                    return list(ids)
            cursor = payload.get("nextPageToken")
            if cursor is None:
                break
            if not isinstance(cursor, str) or len(cursor) > 4096 or cursor in cursors:
                raise GmailUnavailable
            cursors.add(cursor)
        return list(ids)


async def fetch_receipts(
    config: MergedConfig, refresh_token: str, request: SyncIn, imported_ids: set[str],
) -> dict[str, Receipt | None]:
    deadline = monotonic() + SYNC_DEADLINE_SECONDS
    try:
        with google_errors():
            async with asyncio.timeout(SYNC_DEADLINE_SECONDS), AsyncClient(
                headers={"Accept-Encoding": "identity"}, timeout=TIMEOUT,
            ) as client:
                async with client.stream(
                    "POST", TOKEN_URL,
                    data=token_form(config, grant_type="refresh_token", refresh_token=refresh_token),
                    timeout=request_timeout(deadline),
                ) as response:
                    token = check_token(await read_gmail_json(response))
                if "scope" in token and (
                    not isinstance(token["scope"], str) or not scope_granted(token["scope"])
                ):
                    raise GmailUnavailable
                api = GmailApi(client, token["access_token"], deadline)
                receipts = {}
                for message_id in await api.message_ids(request, imported_ids):
                    message = await api.get(f"{MESSAGES_URL}/{message_id}", format="full", skip_unusable=True)
                    receipts[message_id] = parse_message(message_id, message) if message is not None else None
                request_timeout(deadline)
                return receipts
    except TimeoutError:
        raise GmailUnavailable from None


def upsert_product(db: DB, item: ReceiptItem) -> int:
    values = {
        "provider": "walmart", "provider_product_id": item.us_item_id, "category": "Uncategorized",
        "description": item.name, "stock_status": "in_stock",
    }
    if item.price is not None:
        values["price"] = item.price
    insert = postgres_insert if db.get_bind().dialect.name == "postgresql" else sqlite_insert
    statement = insert(Product).values(**values).on_conflict_do_update(
        index_elements=[Product.provider, Product.provider_product_id],
        set_={key: value for key, value in values.items() if key not in {"provider", "provider_product_id"}},
    ).returning(Product.id)
    return db.execute(statement).scalar_one()


def apply_receipts(db: DB, user_id: int, receipts: dict[str, Receipt | None], result: SyncOut) -> None:
    if not receipts:
        return
    previous = db.execute(select(GmailImportedReceipt.message_id, GmailImportedReceipt.dedupe_key).where(
        GmailImportedReceipt.user_id == user_id,
        or_(GmailImportedReceipt.message_id.in_(receipts),
            GmailImportedReceipt.dedupe_key.in_([r.dedupe_key for r in receipts.values() if r is not None])),
    )).all()
    messages = {message_id for message_id, _ in previous}
    keys = {key for _, key in previous}
    new_receipts = []
    for message_id, receipt in receipts.items():
        if message_id in messages:
            result.skipped_receipts += 1
            continue
        if receipt is None or receipt.dedupe_key in keys:
            db.add(GmailImportedReceipt(
                user_id=user_id, message_id=message_id, dedupe_key=f"msg:{message_id}",
                provider="unrecognized" if receipt is None else "duplicate", item_count=0,
            ))
            result.skipped_receipts += 1
            continue
        keys.add(receipt.dedupe_key)
        new_receipts.append(receipt)
    if not new_receipts:
        return

    walmart_items: dict[str, ReceiptItem] = {}
    names = set()
    for receipt in new_receipts:
        for item in receipt.items:
            names.add(normalize(item.name))
            if item.us_item_id:
                previous_item = walmart_items.get(item.us_item_id)
                if previous_item is None or (previous_item.price is None and item.price is not None):
                    walmart_items[item.us_item_id] = item
                result.walmart_item_ids_captured += 1
    # Consistent lock order for the products shared by all users.
    products = {item_id: upsert_product(db, walmart_items[item_id]) for item_id in sorted(walmart_items)}
    pantry = {}
    for item in db.scalars(select(PantryItem).where(
        PantryItem.user_id == user_id, PantryItem.simple_id.in_(names),
    ).order_by(PantryItem.id).with_for_update()):
        pantry.setdefault(item.simple_id, item)

    for receipt in new_receipts:
        for item in receipt.items:
            simple_id = normalize(item.name)
            existing = pantry.get(simple_id)
            product_id = products.get(item.us_item_id)
            if existing is None:
                existing = PantryItem(
                    user_id=user_id, simple_id=simple_id, name=item.name, quantity=item.quantity,
                    price=item.price, product_id=product_id,
                )
                pantry[simple_id] = existing
                db.add(existing)
                result.items_added += 1
            else:
                new_quantity = existing.quantity + item.quantity
                if new_quantity > MAX_QUANTITY:
                    raise HTTPException(409, "A pantry item's quantity is too large to import these receipts.")
                existing.quantity = new_quantity
                if existing.product_id is None and product_id is not None:
                    existing.product_id = product_id
                if existing.price is None and item.price is not None:
                    existing.price = item.price
                result.items_updated += 1
        db.add(GmailImportedReceipt(
            user_id=user_id, message_id=receipt.message_id, dedupe_key=receipt.dedupe_key,
            provider=receipt.provider, order_id=receipt.order_id, item_count=len(receipt.items),
        ))
        result.imported_receipts += 1


@router.get("/status", response_model=GmailStatus)
def get_status(request: Request, db: DB, user: CurrentUser):
    connection = db.get(GmailReceiptConnection, user.id)
    return GmailStatus(
        configured=configured(get_merged_config(db)), connected=bool(stored_token(connection)),
        scope_granted=bool(connection and scope_granted(connection.granted_scopes)),
        last_synced_at=synced_at(connection), redirect_uri=redirect_uri(request),
    )


@router.get("/oauth/start", response_model=AuthStartOut)
def oauth_start(request: Request, db: DB, user: CurrentUser):
    config = get_merged_config(db)
    if not configured(config):
        raise HTTPException(503, NOT_CONFIGURED)
    now = datetime.now(timezone.utc)
    state = jwt.encode(
        {"uid": user.id, "iat": now, "exp": now + STATE_AGE, "jti": issue_nonce(user.id)},
        state_key(), algorithm="HS256",
    )
    uri = redirect_uri(request)
    query = urlencode({
        "client_id": config.google_client_id, "redirect_uri": uri, "response_type": "code",
        "scope": GMAIL_READONLY_SCOPE, "access_type": "offline", "prompt": "consent", "state": state,
    })
    return AuthStartOut(auth_url=f"{AUTH_URL}?{query}", redirect_uri=uri)


@router.get("/oauth/callback", name="gmail_oauth_callback", status_code=303, response_class=RedirectResponse)
def oauth_callback(request: Request, db: DB, user: CurrentUser, state: str = "", code: str = "", error: str = ""):
    try:
        claims = jwt.decode(state, state_key(), algorithms=["HS256"], options={"require": ["uid", "iat", "exp", "jti"]})
    except jwt.InvalidTokenError:
        claims = {}
    user_id = user.id
    if claims.get("uid") != user_id or not consume_nonce(user_id, claims["jti"]):
        raise HTTPException(400, "Gmail authorization expired or is invalid. Try connecting again.")
    if error or not code:
        return RedirectResponse("/?gmail=denied", status_code=303)
    config = get_merged_config(db)
    if not configured(config):
        return RedirectResponse("/?gmail=denied", status_code=303)
    uri = redirect_uri(request)
    db.rollback()
    try:
        with Client(timeout=TIMEOUT) as client:
            token = request_token(client, config, grant_type="authorization_code", code=code, redirect_uri=uri)
        refresh_token, scopes = token.get("refresh_token"), token.get("scope")
        if not isinstance(refresh_token, str) or not refresh_token or not isinstance(scopes, str) or (
            not scopes.isascii() or not scopes.isprintable() or len(scopes) > 4096 or not scope_granted(scopes)
        ):
            raise GmailUnavailable
        encrypted = encrypt_value(refresh_token)
    except (GmailUnavailable, UnicodeError):
        return RedirectResponse("/?gmail=denied", status_code=303)
    connection = lock_connection(db, user_id)
    if connection is None:
        connection = GmailReceiptConnection(user_id=user_id)
        db.add(connection)
    connection.refresh_token = encrypted
    connection.granted_scopes = scopes
    db.commit()
    return RedirectResponse("/?gmail=connected", status_code=303)


@router.delete("/connection", status_code=204)
def disconnect(db: DB, user: CurrentUser):
    connection = lock_connection(db, user.id)
    refresh_token = stored_token(connection)
    tasks_connection = db.get(GoogleTasksConnection, user.id) if refresh_token else None
    revoke = refresh_token and not (tasks_connection and tasks_connection.refresh_token)
    if connection is not None:
        db.delete(connection)
    db.commit()
    if revoke:
        try:
            with Client(timeout=TIMEOUT) as client:
                with client.stream("POST", REVOKE_URL, data={"token": refresh_token}):
                    pass
        except (HTTPError, ValueError):
            pass
    return Response(status_code=204)


@router.post("/sync", response_model=SyncOut)
def run_sync(db: DB, user: CurrentUser, request: SyncIn | None = None):
    user_id = user.id
    with exclusive_sync(user_id):
        config = get_merged_config(db)
        connection = db.get(GmailReceiptConnection, user_id)
        if not configured(config):
            return SyncOut(status="not_configured", message=NOT_CONFIGURED, last_synced_at=synced_at(connection))
        refresh_token = stored_token(connection)
        if not refresh_token or not scope_granted(connection.granted_scopes):
            return SyncOut(status="not_configured", message="Connect Gmail before syncing receipts.",
                           last_synced_at=synced_at(connection))
        snapshot = connection.refresh_token
        imported_ids = set(db.scalars(select(GmailImportedReceipt.message_id).where(
            GmailImportedReceipt.user_id == user_id,
        )))
        db.rollback()
        try:
            receipts = asyncio.run(fetch_receipts(config, refresh_token, request or SyncIn(), imported_ids))
        except GmailUnavailable:
            raise HTTPException(502, FAILED) from None

        connection = lock_connection(db, user_id)
        if connection is None or connection.refresh_token != snapshot:
            raise HTTPException(409, "Gmail connection changed during sync. Try again.")
        result = SyncOut(status="ok", scanned_messages=len(receipts))
        apply_receipts(db, user_id, receipts, result)
        now = datetime.now(timezone.utc)
        connection.last_synced_at = now
        db.commit()
        result.last_synced_at = now
        return result
