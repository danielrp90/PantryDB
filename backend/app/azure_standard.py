from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import json
from threading import Lock
from typing import Annotated, Literal

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Response
from httpx import Client, Cookies, HTTPError, InvalidURL, URL
from pydantic import BaseModel, Field, SecretStr, StringConstraints, ValidationError
from sqlalchemy import func, select

from .app_settings import decrypt_value, encrypt_value, mask_secret
from .auth import CurrentUser
from .db import DB
from .grocery_providers import _size_amount, price_per_size
from .integrations import IntegrationUnavailable, ProductMatch
from .items import cache_match, owned_items
from .models import AzureStandardConnection, AzureStandardImportedLine, PantryItem, User
from .normalization import normalize
from .setup import PrivateInputRoute

API_URL = "https://api.azurestandard.com"
TIMEOUT = 10.0
PAGE_SIZE = 100
MAX_PAGES = 20
MAX_ORDER_LINE_FETCHES = 200
MAX_QUANTITY = Decimal("999999999.999")
MAX_PRICE = Decimal("9999999999.99")
SKIPPED_ORDER_STATUSES = frozenset({
    "open", "cart", "draft", "placed", "pending", "processing", "submitted",
    "cancelled", "canceled", "void", "deleted",
})

router = APIRouter(
    prefix="/sync/azure-standard",
    tags=["Azure Standard"],
    responses={401: {"description": "No valid session"}},
)
private_router = APIRouter(
    tags=["Azure Standard"],
    route_class=PrivateInputRoute,
    responses={401: {"description": "No valid session"}},
)

# Per process: the backend runs a single Uvicorn worker.
SYNCING: set[int] = set()
SYNCING_LOCK = Lock()


class AzureAuthError(Exception):
    """Azure Standard rejected credentials on sign-in."""


class AzureSessionExpired(Exception):
    """Stored Azure Standard session cookies are expired or invalid."""


@contextmanager
def exclusive_sync(user_id: int) -> Iterator[None]:
    with SYNCING_LOCK:
        if user_id in SYNCING:
            raise HTTPException(409, "An Azure Standard order sync is already running. Try again shortly.")
        SYNCING.add(user_id)
    try:
        yield
    finally:
        with SYNCING_LOCK:
            SYNCING.discard(user_id)


@dataclass(frozen=True)
class ParsedOrderLine:
    dedupe_key: str
    order_id: str
    line_id: str | None
    provider_product_id: str | None
    name: str
    quantity: Decimal
    price: Decimal | None
    size: str | None
    category: str
    unit_price: Decimal | None


class AzureLoginIn(BaseModel):
    username: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=320)]
    password: SecretStr = Field(min_length=1, max_length=512)


class AzureStandardStatus(BaseModel):
    connected: bool
    session_expired: bool
    account_hint: str | None = None
    last_synced_at: datetime | None = None
    imported_orders_count: int = 0
    imported_lines_count: int = 0


class AzureOrderSyncOut(BaseModel):
    status: Literal["synced"]
    message: str
    orders_fetched: int
    items_imported: int
    items_skipped: int
    pantry_items_created: int
    pantry_items_updated: int
    last_synced_at: datetime


def _mapping(value) -> dict:
    return value if isinstance(value, dict) else {}


def _records(value) -> list[dict]:
    if isinstance(value, list):
        return [entry for entry in value if isinstance(entry, dict)]
    return []


def _text(value, *, max_length: int) -> str | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str):
        return None
    cleaned = " ".join(value.split())
    if not cleaned:
        return None
    return cleaned[:max_length]


def _decimal(value, *, places: Decimal, allow_zero: bool = True, maximum: Decimal | None = None) -> Decimal | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not parsed.is_finite():
        return None
    if parsed < 0 or (not allow_zero and parsed == 0):
        return None
    quantized = parsed.quantize(places, rounding=ROUND_HALF_UP)
    if not allow_zero and quantized <= 0:
        return None
    if maximum is not None and quantized > maximum:
        return maximum
    return quantized


def _extract_person_id(payload) -> str | None:
    data = _mapping(payload)
    person = _mapping(data.get("person"))
    for candidate in (
        person.get("id"),
        data.get("person_id"),
        data.get("personId"),
        data.get("person-id"),
        data.get("id"),
    ):
        value = _text(candidate, max_length=64)
        if value:
            return value
    return None


def _cookie_jar(cookies: dict[str, str]) -> Cookies:
    jar = Cookies()
    domain = URL(API_URL).host or ""
    for name, value in cookies.items():
        jar.set(name, value, domain=domain, path="/")
    return jar


def _extract_cookies(client: Client) -> dict[str, str]:
    cookies: dict[str, str] = {}
    for cookie in client.cookies.jar:
        if cookie.name and cookie.value:
            cookies[cookie.name] = cookie.value
    return cookies


def _encode_cookies(cookies: dict[str, str]) -> str:
    return encrypt_value(json.dumps(cookies, separators=(",", ":"), sort_keys=True))


def stored_cookies(connection: AzureStandardConnection | None) -> dict[str, str]:
    if connection is None or not connection.session_cookies:
        return {}
    try:
        raw = decrypt_value(connection.session_cookies)
        parsed = json.loads(raw)
    except (InvalidToken, UnicodeError, ValueError, TypeError):
        return {}
    if not isinstance(parsed, dict):
        return {}
    return {
        str(name): str(value)
        for name, value in parsed.items()
        if isinstance(name, str) and isinstance(value, str) and name and value
    }


def lock_connection(db: DB, user_id: int) -> AzureStandardConnection | None:
    db.execute(select(User.id).where(User.id == user_id).with_for_update()).scalar_one()
    return db.get(AzureStandardConnection, user_id, populate_existing=True)


def read_status(db: DB, user_id: int) -> AzureStandardStatus:
    connection = db.get(AzureStandardConnection, user_id)
    cookies = stored_cookies(connection)
    connected = bool(cookies) and not (connection.session_expired if connection else False)
    orders_count = db.scalar(
        select(func.count(func.distinct(AzureStandardImportedLine.order_id)))
        .where(AzureStandardImportedLine.user_id == user_id)
    ) or 0
    lines_count = db.scalar(
        select(func.count(AzureStandardImportedLine.id))
        .where(AzureStandardImportedLine.user_id == user_id)
    ) or 0
    return AzureStandardStatus(
        connected=connected,
        session_expired=bool(connection.session_expired) if connection else False,
        account_hint=connection.account_hint if connection else None,
        last_synced_at=connection.last_synced_at if connection else None,
        imported_orders_count=int(orders_count),
        imported_lines_count=int(lines_count),
    )


def _login_error_message(response) -> str:
    try:
        body = _mapping(response.json())
    except ValueError:
        body = {}
    message = str(body.get("message") or "").lower()
    if "locked" in message:
        return "Your Azure Standard account is temporarily locked. Try again later."
    if "inactive" in message:
        return "Your Azure Standard account is inactive."
    return "Azure Standard rejected those credentials. Check your username and password and try again."


def azure_login(username: str, password: str) -> tuple[dict[str, str], str | None]:
    """Authenticate against Azure Standard and return (cookies, person_id).

    Never retries failed logins because Azure Standard locks accounts after repeated failures.
    """
    try:
        with Client(base_url=API_URL, timeout=TIMEOUT, follow_redirects=False) as client:
            response = client.post("/login", json={"username": username, "password": password})
            if response.status_code in {401, 403}:
                raise AzureAuthError(_login_error_message(response))
            response.raise_for_status()
            cookies = _extract_cookies(client)
            if not cookies:
                raise IntegrationUnavailable("Azure Standard did not return a session cookie.")
            person_id = None
            if response.content:
                try:
                    person_id = _extract_person_id(response.json())
                except ValueError:
                    person_id = None
            return cookies, person_id
    except AzureAuthError:
        raise
    except (HTTPError, InvalidURL, ValueError, TypeError) as exc:
        raise IntegrationUnavailable("Could not reach Azure Standard to sign in.") from exc


def _check_auth_response(response) -> object:
    if response.status_code in {401, 403}:
        raise AzureSessionExpired("Azure Standard session expired.")
    response.raise_for_status()
    payload = response.json() if response.content else []
    if isinstance(payload, dict) and payload.get("code") in {401, 403}:
        raise AzureSessionExpired("Azure Standard session expired.")
    return payload


def _extract_order_list(payload) -> list[dict]:
    if isinstance(payload, list):
        return _records(payload)
    if isinstance(payload, dict):
        for key in ("orders", "data", "items"):
            if isinstance(payload.get(key), list):
                return _records(payload[key])
    raise ValueError("Expected an Azure Standard order list.")


def _extract_line_list(payload) -> list[dict]:
    if isinstance(payload, list):
        return _records(payload)
    if isinstance(payload, dict):
        for key in ("order-lines", "order_lines", "lines", "items", "data"):
            if isinstance(payload.get(key), list):
                return _records(payload[key])
    raise ValueError("Expected an Azure Standard order-line list.")


def _inline_lines(order: dict) -> list[dict] | None:
    for key in ("lines", "order-lines", "order_lines", "items"):
        if isinstance(order.get(key), list):
            return _records(order[key])
    return None


def _order_id(order: dict) -> str | None:
    for key in ("id", "order-id", "order_id", "number"):
        value = _text(order.get(key), max_length=120)
        if value:
            return value
    return None


def _is_skipped_status(record: dict) -> bool:
    status = _text(record.get("status"), max_length=64)
    return bool(status and status.lower() in SKIPPED_ORDER_STATUSES)


def _extract_price(line: dict) -> Decimal | None:
    for key in ("unit-price", "unit_price", "price"):
        raw = line.get(key)
        if isinstance(raw, dict):
            retail = _mapping(raw.get("retail"))
            raw = retail.get("dollars") if "dollars" in retail else raw.get("dollars")
        price = _decimal(raw, places=Decimal("0.01"), allow_zero=True, maximum=MAX_PRICE)
        if price is not None:
            return price
    return None


def _extract_quantity(line: dict) -> Decimal | None:
    for shipped_key in ("quantity-shipped", "quantity_shipped", "shipped-quantity", "shipped_quantity"):
        if shipped_key in line and line[shipped_key] is not None:
            return _decimal(line[shipped_key], places=Decimal("0.001"), allow_zero=False, maximum=MAX_QUANTITY)
    for key in ("quantity", "qty", "quantity-ordered", "quantity_ordered"):
        if key in line and line[key] is not None:
            return _decimal(line[key], places=Decimal("0.001"), allow_zero=False, maximum=MAX_QUANTITY)
    return Decimal("1.000")


def parse_order_lines(order_id: str, lines: list[dict]) -> list[ParsedOrderLine]:
    parsed: list[ParsedOrderLine] = []
    for index, line in enumerate(lines):
        if _is_skipped_status(line):
            continue
        quantity = _extract_quantity(line)
        if quantity is None or quantity <= 0:
            continue

        product = _mapping(
            line.get("packaged-product")
            or line.get("packaged_product")
            or line.get("product")
        )
        packaging = _mapping(line.get("packaging") or product.get("packaging"))

        provider_product_id = None
        for candidate in (
            line.get("code"),
            line.get("product-code"),
            line.get("product_code"),
            line.get("packaged-product-code"),
            line.get("sku"),
            product.get("code"),
            packaging.get("code"),
        ):
            provider_product_id = _text(candidate, max_length=80)
            if provider_product_id:
                break

        name = None
        for candidate in (
            line.get("name"),
            line.get("description"),
            line.get("title"),
            line.get("product-name"),
            line.get("product_name"),
            product.get("name"),
            product.get("description"),
        ):
            name = _text(candidate, max_length=200)
            if name:
                break
        if not name:
            continue

        size = None
        for candidate in (line.get("size"), packaging.get("size"), product.get("size")):
            size = _text(candidate, max_length=80)
            if size:
                break

        category = "Uncategorized"
        for candidate in (line.get("category"), product.get("category")):
            value = _text(candidate, max_length=120)
            if value:
                category = value
                break

        price = _extract_price(line)
        unit_price = price_per_size(price, size) if price is not None and size else None

        line_id = None
        for candidate in (
            line.get("id"),
            line.get("line-id"),
            line.get("line_id"),
            line.get("order-line-id"),
        ):
            line_id = _text(candidate, max_length=120)
            if line_id:
                break

        if line_id:
            dedupe_key = f"order:{order_id}:line:{line_id}"[:255]
        else:
            fallback = provider_product_id or normalize(name)
            dedupe_key = f"order:{order_id}:idx:{index}:{fallback}"[:255]

        parsed.append(ParsedOrderLine(
            dedupe_key=dedupe_key,
            order_id=order_id,
            line_id=line_id,
            provider_product_id=provider_product_id,
            name=name,
            quantity=quantity,
            price=price,
            size=size,
            category=category,
            unit_price=unit_price,
        ))
    return parsed


def fetch_order_history(
    cookies: dict[str, str],
    person_id: str | None = None,
    known_order_ids: set[str] | None = None,
) -> tuple[int, list[ParsedOrderLine], dict[str, str]]:
    """Fetch purchased Azure Standard orders and line items using stored session cookies."""
    known = known_order_ids or set()
    try:
        with Client(
            base_url=API_URL, timeout=TIMEOUT, cookies=_cookie_jar(cookies), follow_redirects=False,
        ) as client:
            orders: list[dict] = []
            seen_order_ids: set[str] = set()
            for page in range(MAX_PAGES):
                params: dict[str, str | int] = {"limit": PAGE_SIZE, "offset": page * PAGE_SIZE}
                if person_id:
                    params["filter-person"] = person_id
                response = client.get("/orders", params=params)
                batch = _extract_order_list(_check_auth_response(response))
                if not batch:
                    break
                new_in_page = 0
                for order in batch:
                    oid = _order_id(order)
                    if oid and oid not in seen_order_ids:
                        seen_order_ids.add(oid)
                        orders.append(order)
                        new_in_page += 1
                if len(batch) < PAGE_SIZE or new_in_page == 0:
                    break

            purchased_orders = 0
            parsed_lines: list[ParsedOrderLine] = []
            line_fetches = 0
            for order in orders:
                if _is_skipped_status(order):
                    continue
                oid = _order_id(order)
                if not oid:
                    continue
                purchased_orders += 1
                raw_lines = _inline_lines(order)
                if raw_lines is None:
                    if oid in known:
                        continue
                    if line_fetches >= MAX_ORDER_LINE_FETCHES:
                        break
                    line_fetches += 1
                    line_response = client.get("/order-lines", params={"filter-order": oid})
                    if line_response.status_code == 404:
                        raw_lines = []
                    else:
                        raw_lines = _extract_line_list(_check_auth_response(line_response))
                parsed_lines.extend(parse_order_lines(oid, raw_lines))

            updated_cookies = {**cookies, **_extract_cookies(client)}
            return purchased_orders, parsed_lines, updated_cookies
    except AzureSessionExpired:
        raise
    except (HTTPError, InvalidURL, ValueError, TypeError) as exc:
        raise IntegrationUnavailable("Could not load Azure Standard order history.") from exc


def _size_key(value: str | None) -> tuple[str, Decimal] | str | None:
    if not value:
        return None
    cleaned = " ".join(value.split()).casefold()
    if not cleaned:
        return None
    try:
        amount, unit = _size_amount(cleaned)
    except ArithmeticError:
        amount, unit = None, None
    if amount is not None and unit is not None and amount > 0:
        return (unit, amount.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))
    return cleaned


def _match_pantry_item(
    by_product_id: dict[int, PantryItem],
    by_simple_id: dict[str, list[PantryItem]],
    *,
    product_id: int | None,
    simple: str,
    size: str | None,
) -> PantryItem | None:
    if product_id is not None:
        linked = by_product_id.get(product_id)
        if linked is not None:
            return linked

    candidates = by_simple_id.get(simple, [])
    if product_id is not None:
        candidates = [row for row in candidates if row.product_id is None]
    if not candidates:
        return None

    target_size = _size_key(size)
    ordered = sorted(candidates, key=lambda row: row.product_id is not None)
    if target_size is None:
        return ordered[0]
    for row in ordered:
        if _size_key(row.size) == target_size:
            return row
    for row in ordered:
        if _size_key(row.size) is None:
            return row
    return None


def ingest_order_lines(
    db: DB, user_id: int, lines: list[ParsedOrderLine],
) -> tuple[int, int, int, int]:
    """Idempotently ingest parsed Azure Standard order lines into pantry_items.

    Returns (items_imported, items_skipped, pantry_items_created, pantry_items_updated).
    """
    if not lines:
        return 0, 0, 0, 0

    keys = {line.dedupe_key for line in lines}
    existing_keys = set(db.scalars(
        select(AzureStandardImportedLine.dedupe_key).where(
            AzureStandardImportedLine.user_id == user_id,
            AzureStandardImportedLine.dedupe_key.in_(keys),
        )
    ))

    pantry_rows = db.scalars(
        owned_items(PantryItem, user_id).order_by(PantryItem.id).with_for_update()
    ).all()
    by_product_id: dict[int, PantryItem] = {}
    by_simple_id: dict[str, list[PantryItem]] = {}
    for row in pantry_rows:
        if row.product_id is not None and row.product_id not in by_product_id:
            by_product_id[row.product_id] = row
        by_simple_id.setdefault(row.simple_id, []).append(row)

    items_imported = 0
    items_skipped = 0
    created_ids: set[int] = set()
    updated_ids: set[int] = set()
    seen_in_batch: set[str] = set()

    for line in lines:
        if line.dedupe_key in existing_keys or line.dedupe_key in seen_in_batch:
            items_skipped += 1
            continue
        seen_in_batch.add(line.dedupe_key)

        product = None
        if line.provider_product_id:
            try:
                match = ProductMatch(
                    provider="azure_standard",
                    provider_product_id=line.provider_product_id,
                    description=line.name,
                    category=line.category,
                    size=line.size,
                    price=line.price,
                    unit_price=line.unit_price,
                    stock_status="IN_STOCK",
                )
                product = cache_match(db, match)
            except ValidationError:
                product = None

        simple = normalize(line.name)
        item = _match_pantry_item(
            by_product_id,
            by_simple_id,
            product_id=product.id if product is not None else None,
            simple=simple,
            size=line.size,
        )
        if item is None:
            item = PantryItem(
                user_id=user_id,
                product_id=product.id if product is not None else None,
                name=line.name,
                simple_id=simple,
                category=line.category,
                quantity=line.quantity,
                price=line.price,
                size=line.size,
                unit_price=line.unit_price,
            )
            db.add(item)
            db.flush()
            if product is not None:
                by_product_id[product.id] = item
            by_simple_id.setdefault(simple, []).append(item)
            created_ids.add(item.id)
        else:
            item.quantity = min(item.quantity + line.quantity, MAX_QUANTITY)
            if product is not None and item.product_id is None:
                item.product_id = product.id
                by_product_id.setdefault(product.id, item)
            if line.category != "Uncategorized":
                item.category = line.category
            if line.price is not None:
                item.price = line.price
            if line.size is not None:
                item.size = line.size
            if line.unit_price is not None:
                item.unit_price = line.unit_price
            elif line.price is not None or line.size is not None:
                item.unit_price = price_per_size(item.price, item.size)
            if item.id not in created_ids:
                updated_ids.add(item.id)

        db.add(AzureStandardImportedLine(
            user_id=user_id,
            dedupe_key=line.dedupe_key,
            order_id=line.order_id,
            line_id=line.line_id,
            provider_product_id=line.provider_product_id,
            pantry_item_id=item.id,
            quantity=line.quantity,
        ))
        items_imported += 1

    return items_imported, items_skipped, len(created_ids), len(updated_ids)


@router.get("/status", response_model=AzureStandardStatus, summary="Get Azure Standard connection and sync status")
def get_status(db: DB, user: CurrentUser):
    return read_status(db, user.id)


@private_router.post(
    "/login",
    response_model=AzureStandardStatus,
    summary="Sign in to Azure Standard and store encrypted session cookies",
    responses={
        400: {"description": "Azure Standard rejected the credentials"},
        502: {"description": "Azure Standard sign-in is unavailable"},
    },
)
def login(payload: AzureLoginIn, db: DB, user: CurrentUser):
    user_id = user.id
    username = payload.username
    password = payload.password.get_secret_value()
    db.rollback()

    try:
        cookies, person_id = azure_login(username, password)
    except AzureAuthError as exc:
        raise HTTPException(400, str(exc)) from None
    except IntegrationUnavailable:
        raise HTTPException(502, "Could not reach Azure Standard to sign in. Try again later.") from None

    connection = lock_connection(db, user_id)
    if connection is None:
        connection = AzureStandardConnection(user_id=user_id, session_cookies="")
        db.add(connection)
    connection.session_cookies = _encode_cookies(cookies)
    connection.session_expired = False
    connection.person_id = person_id
    connection.account_hint = mask_secret(username)
    db.commit()
    return read_status(db, user_id)


@router.delete("/connection", status_code=204, summary="Disconnect Azure Standard")
def disconnect(db: DB, user: CurrentUser):
    connection = lock_connection(db, user.id)
    if connection is not None:
        db.delete(connection)
    db.commit()
    return Response(status_code=204)


@router.post(
    "/orders/sync",
    response_model=AzureOrderSyncOut,
    summary="Ingest Azure Standard order history into pantry inventory",
    responses={
        409: {"description": "Azure Standard is not connected, session expired, or sync already running"},
        502: {"description": "Azure Standard order history could not be loaded"},
    },
)
def sync_orders(db: DB, user: CurrentUser):
    with exclusive_sync(user.id):
        return _run_order_sync(db, user.id)


def _run_order_sync(db: DB, user_id: int) -> AzureOrderSyncOut:
    connection = db.get(AzureStandardConnection, user_id)
    cookies = stored_cookies(connection)
    if connection is None or connection.session_expired or not cookies:
        raise HTTPException(409, "Connect Azure Standard in Settings before syncing orders.")
    ciphertext = connection.session_cookies
    person_id = connection.person_id
    known_order_ids = set(db.scalars(
        select(AzureStandardImportedLine.order_id)
        .where(AzureStandardImportedLine.user_id == user_id)
        .distinct()
    ))
    db.rollback()

    try:
        orders_fetched, parsed_lines, updated_cookies = fetch_order_history(
            cookies, person_id=person_id, known_order_ids=known_order_ids,
        )
    except AzureSessionExpired:
        current = lock_connection(db, user_id)
        if current is not None and current.session_cookies == ciphertext:
            current.session_cookies = ""
            current.session_expired = True
            db.commit()
        else:
            db.rollback()
        raise HTTPException(409, "Your Azure Standard session expired. Sign in again in Settings.") from None
    except IntegrationUnavailable:
        raise HTTPException(502, "Could not load Azure Standard order history. Try again later.") from None

    current = lock_connection(db, user_id)
    if current is None or current.session_cookies != ciphertext:
        db.rollback()
        raise HTTPException(409, "Azure Standard connection changed during sync. Try again.")

    imported, skipped, created, updated = ingest_order_lines(db, user_id, parsed_lines)
    current.session_cookies = _encode_cookies(updated_cookies)
    current.session_expired = False
    current.last_synced_at = datetime.now(timezone.utc)
    db.commit()

    if imported == 0:
        message = (
            f"Checked {orders_fetched} Azure Standard order{'s' if orders_fetched != 1 else ''}; "
            "no new items to import."
        )
    else:
        message = (
            f"Imported {imported} item{'s' if imported != 1 else ''} from "
            f"{orders_fetched} Azure Standard order{'s' if orders_fetched != 1 else ''}."
        )
    return AzureOrderSyncOut(
        status="synced",
        message=message,
        orders_fetched=orders_fetched,
        items_imported=imported,
        items_skipped=skipped,
        pantry_items_created=created,
        pantry_items_updated=updated,
        last_synced_at=current.last_synced_at,
    )


router.include_router(private_router)
