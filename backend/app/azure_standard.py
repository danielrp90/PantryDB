from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from email.utils import parsedate_to_datetime
import hashlib
from http.cookies import SimpleCookie
import json
from threading import Lock
import time
from typing import Annotated, Iterator, Literal

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Response
from httpx import Client, Cookies, HTTPError, InvalidURL, Response as HttpxResponse, TimeoutException, URL
from pydantic import BaseModel, Field, SecretStr, StringConstraints, ValidationError
from sqlalchemy import func, select

from .app_settings import decrypt_value, encrypt_value, mask_secret
from .auth import CurrentUser
from .db import DB
from .grocery_providers import _size_amount, price_per_size
from .integrations import IntegrationUnavailable, ProductMatch
from .items import cache_match, owned_items
from .models import AzureStandardConnection, AzureStandardImportedLine, PantryItem, Product, User
from .normalization import normalize
from .provider_health import run_with_deadline
from .setup import AccountStatus, Checker, PrivateInputRoute

API_URL = "https://api.azurestandard.com"
TIMEOUT = 10.0
SYNC_DEADLINE_SECONDS = 90.0
PAGE_SIZE = 100
ORDER_LINE_PAGE_SIZE = 250
MAX_PAGES = 20
MAX_ORDER_LINE_FETCHES = 200
MAX_QUANTITY = Decimal("999999999.999")
MAX_PRICE = Decimal("9999999999.99")
FULFILLED_ORDER_STATUSES = frozenset({
    "shipped", "delivered", "delivered-to-drop", "delivered-to-home", "completed", "complete", "fulfilled",
    "invoiced", "closed", "picked_up", "picked up", "received",
})
FULFILLED_LINE_STATUSES = FULFILLED_ORDER_STATUSES
TERMINAL_UNFULFILLED_LINE_STATUSES = frozenset({
    "cancelled", "canceled", "void", "deleted",
    "out_of_stock", "out-of-stock", "oos", "shorted", "unavailable",
})
ORDER_COMPLETE_LINE_ID = "__order_complete__"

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
def exclusive_sync(
    user_id: int, busy: str = "An Azure Standard order sync is already running. Try again shortly.",
) -> Iterator[None]:
    with SYNCING_LOCK:
        if user_id in SYNCING:
            raise HTTPException(409, busy)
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


class AzureStandardCheckedStatus(AzureStandardStatus):
    account_status: Literal["signed_in", "session_expired", "not_signed_in"]
    catalog_status: Literal["reachable", "unreachable", "disabled"]


class AzureOrderSyncOut(BaseModel):
    status: Literal["synced"]
    message: str
    orders_fetched: int
    items_imported: int
    items_skipped: int
    pantry_items_created: int
    pantry_items_updated: int
    truncated: bool = False
    last_synced_at: datetime


@dataclass(frozen=True)
class FetchResult:
    orders_fetched: int
    parsed_lines: list[ParsedOrderLine]
    completed_order_ids: set[str]
    updated_cookies: list[dict[str, str]]
    truncated: bool
    next_history_offset: int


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


def _default_cookie_domain() -> str:
    return URL(API_URL).host or ""


def _normalize_cookie_entries(raw) -> list[dict[str, str]]:
    default_domain = _default_cookie_domain()
    entries: list[dict[str, str]] = []
    if isinstance(raw, dict):
        for name, value in raw.items():
            if isinstance(name, str) and isinstance(value, str) and name and value:
                entries.append({"name": name, "value": value, "domain": default_domain, "path": "/"})
    elif isinstance(raw, list):
        for entry in raw:
            if not isinstance(entry, dict):
                continue
            name = entry.get("name")
            value = entry.get("value")
            if isinstance(name, str) and isinstance(value, str) and name and value:
                domain = entry.get("domain") if isinstance(entry.get("domain"), str) and entry.get("domain") else default_domain
                path = entry.get("path") if isinstance(entry.get("path"), str) and entry.get("path") else "/"
                entries.append({"name": name, "value": value, "domain": domain, "path": path})
    return entries


def _cookie_jar(cookies: list[dict[str, str]] | dict[str, str]) -> Cookies:
    jar = Cookies()
    for entry in _normalize_cookie_entries(cookies):
        jar.set(entry["name"], entry["value"], domain=entry["domain"], path=entry["path"])
    return jar


def _morsel_is_deleted(morsel) -> bool:
    if not morsel.value:
        return True
    max_age = morsel["max-age"]
    if max_age:
        try:
            if int(max_age) <= 0:
                return True
        except ValueError:
            pass
    expires = morsel["expires"]
    if expires:
        try:
            dt = parsedate_to_datetime(expires)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt <= datetime.now(timezone.utc):
                return True
        except (TypeError, ValueError):
            pass
    return False


def _reconcile_set_cookies(client: Client, response) -> None:
    """Ensure rotated parent-domain cookies replace older host-scoped cookies and deletions clear all scopes."""
    headers = response.headers.get_list("set-cookie")
    if not headers:
        return
    default_domain = _default_cookie_domain()
    for header in headers:
        parsed = SimpleCookie()
        try:
            parsed.load(header)
        except Exception:
            continue
        for cname, morsel in parsed.items():
            if _morsel_is_deleted(morsel):
                for cookie in list(client.cookies.jar):
                    if cookie.name == cname:
                        client.cookies.jar.clear(cookie.domain, cookie.path, cookie.name)
                continue
            target_domain = (morsel["domain"] or "").strip().lower() or default_domain.lower()
            target_path = (morsel["path"] or "").strip() or "/"
            for cookie in list(client.cookies.jar):
                if cookie.name != cname:
                    continue
                cookie_domain = (cookie.domain or "").lower()
                if cookie_domain != target_domain or (cookie.path or "/") != target_path or cookie.value != morsel.value:
                    client.cookies.jar.clear(cookie.domain, cookie.path, cookie.name)
            client.cookies.set(cname, morsel.value, domain=target_domain, path=target_path)


def _extract_cookies(client: Client) -> list[dict[str, str]]:
    default_domain = _default_cookie_domain()
    cookies: list[dict[str, str]] = []
    for cookie in client.cookies.jar:
        if cookie.name and cookie.value:
            cookies.append({
                "name": cookie.name,
                "value": cookie.value,
                "domain": cookie.domain or default_domain,
                "path": cookie.path or "/",
            })
    return cookies


def _encode_cookies(cookies: list[dict[str, str]] | dict[str, str]) -> str:
    return encrypt_value(json.dumps(_normalize_cookie_entries(cookies), separators=(",", ":"), sort_keys=True))


def stored_cookies(connection: AzureStandardConnection | None) -> list[dict[str, str]]:
    if connection is None or not connection.session_cookies:
        return []
    try:
        raw = decrypt_value(connection.session_cookies)
        parsed = json.loads(raw)
    except (InvalidToken, UnicodeError, ValueError, TypeError):
        return []
    return _normalize_cookie_entries(parsed)


def lock_connection(db: DB, user_id: int) -> AzureStandardConnection | None:
    db.execute(select(User.id).where(User.id == user_id).with_for_update()).scalar_one()
    return db.get(AzureStandardConnection, user_id, populate_existing=True)


def read_status(db: DB, user_id: int) -> AzureStandardStatus:
    connection = db.get(AzureStandardConnection, user_id)
    cookies = stored_cookies(connection)
    connected = bool(cookies) and not (connection.session_expired if connection else False)
    orders_count = db.scalar(
        select(func.count(func.distinct(AzureStandardImportedLine.order_id)))
        .where(
            AzureStandardImportedLine.user_id == user_id,
            AzureStandardImportedLine.quantity > 0,
        )
    ) or 0
    lines_count = db.scalar(
        select(func.count(AzureStandardImportedLine.id))
        .where(
            AzureStandardImportedLine.user_id == user_id,
            AzureStandardImportedLine.quantity > 0,
        )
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


def azure_login(username: str, password: str) -> tuple[list[dict[str, str]], str | None]:
    """Authenticate against Azure Standard and return (cookies, person_id).

    Never retries failed logins because Azure Standard locks accounts after repeated failures.
    """
    try:
        with Client(base_url=API_URL, timeout=TIMEOUT, follow_redirects=False) as client:
            response = client.post("/login", json={"username": username, "password": password})
            _reconcile_set_cookies(client, response)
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


@dataclass(frozen=True)
class SessionSnapshot:
    cookies: list[dict[str, str]]
    ciphertext: str
    person_id: str | None


def read_session(db: DB, user_id: int) -> SessionSnapshot | None:
    connection = db.get(AzureStandardConnection, user_id)
    cookies = stored_cookies(connection)
    if connection is None or connection.session_expired or not cookies:
        return None
    return SessionSnapshot(cookies, connection.session_cookies, connection.person_id)


def _mark_expired(connection: AzureStandardConnection) -> None:
    connection.session_cookies = ""
    connection.session_expired = True


def expire_session(db: DB, user_id: int, ciphertext: str) -> None:
    current = lock_connection(db, user_id)
    if current is not None and current.session_cookies == ciphertext:
        _mark_expired(current)
        db.commit()
    else:
        db.rollback()


def save_session_cookies(db: DB, user_id: int, ciphertext: str, cookies: list[dict[str, str]]) -> None:
    """Persist rotated cookies unless the connection changed while Azure Standard was being called."""
    current = lock_connection(db, user_id)
    if current is None or current.session_cookies != ciphertext:
        db.rollback()
        return
    if cookies:
        current.session_cookies = _encode_cookies(cookies)
    else:
        _mark_expired(current)
    db.commit()


def open_client(cookies: list[dict[str, str]]) -> Client:
    return Client(base_url=API_URL, timeout=TIMEOUT, cookies=_cookie_jar(cookies), follow_redirects=False)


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


def _is_fulfilled_order(order: dict) -> bool:
    status = _text(order.get("status"), max_length=64)
    if not status:
        return False
    return status.lower() in FULFILLED_ORDER_STATUSES


def _line_status(line: dict) -> str | None:
    status = _text(line.get("status"), max_length=64)
    return status.lower() if status else None


def _line_has_unfulfilled_flag(line: dict) -> bool:
    for flag in ("out_of_stock", "out-of-stock", "backordered", "backorder", "cancelled", "canceled", "unshipped", "void"):
        if line.get(flag) is True:
            return True
    return False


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


def _extract_quantity(line: dict) -> tuple[Decimal | None, bool]:
    """Return (shipped_or_ordered_quantity, has_remaining_unfulfilled).

    Never invents a default quantity when no quantity field is present, and never falls back
    to ordered quantity when a shipped-quantity field is explicitly present as 0 or null.
    Marks has_remaining_unfulfilled=True when shipped quantity is null or less than ordered.
    """
    ordered_qty: Decimal | None = None
    for key in ("quantity-ordered", "quantity_ordered", "quantity", "qty"):
        if key in line and line[key] is not None:
            ordered_qty = _decimal(line[key], places=Decimal("0.001"), allow_zero=False, maximum=MAX_QUANTITY)
            break

    for shipped_key in ("quantity-shipped", "quantity_shipped", "shipped-quantity", "shipped_quantity"):
        if shipped_key in line:
            raw = line[shipped_key]
            if raw is None:
                return None, True
            shipped_qty = _decimal(raw, places=Decimal("0.001"), allow_zero=True, maximum=MAX_QUANTITY)
            if shipped_qty is None:
                return None, False
            if shipped_qty == 0:
                return None, ordered_qty is not None and ordered_qty > 0
            partial = ordered_qty is not None and shipped_qty < ordered_qty
            return shipped_qty, partial

    return ordered_qty, False


def _line_product(line: dict) -> tuple[dict, dict]:
    product = _mapping(line.get("packaged-product")) or _mapping(line.get("packaged_product") or line.get("product"))
    return product, _mapping(line.get("packaging") or product.get("packaging"))


def _line_sku(line: dict) -> str | None:
    """Return the pack code of an order line, which Azure Standard may send flat or nested."""
    packaged_product = line.get("packaged-product")
    product, packaging = _line_product(line)
    for candidate in (
        line.get("code"),
        line.get("product-code"),
        line.get("product_code"),
        line.get("packaged-product-code"),
        line.get("sku"),
        packaged_product if isinstance(packaged_product, str) else None,
        product.get("code"),
        packaging.get("code"),
    ):
        sku = _text(candidate, max_length=80)
        if sku:
            return sku
    return None


def parse_order_lines(order_id: str, lines: list[dict]) -> tuple[list[ParsedOrderLine], bool]:
    parsed: list[ParsedOrderLine] = []
    has_unfulfilled = False
    fallback_counts: dict[str, int] = {}
    for line in lines:
        status = _line_status(line)
        if _line_has_unfulfilled_flag(line):
            if line.get("backordered") is True or line.get("backorder") is True or line.get("unshipped") is True:
                has_unfulfilled = True
            continue
        if status is not None and status not in FULFILLED_LINE_STATUSES:
            if status not in TERMINAL_UNFULFILLED_LINE_STATUSES:
                has_unfulfilled = True
            continue
        quantity, has_remaining = _extract_quantity(line)
        if has_remaining:
            has_unfulfilled = True
        if quantity is None or quantity <= 0:
            continue

        product, packaging = _line_product(line)
        provider_product_id = _line_sku(line)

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
            fp_input = "\x1f".join((
                provider_product_id or "",
                normalize(name),
                str(_size_key(size) or ""),
            ))
            digest = hashlib.sha256(fp_input.encode("utf-8")).hexdigest()[:24]
            occurrence = fallback_counts.get(digest, 0)
            fallback_counts[digest] = occurrence + 1
            dedupe_key = f"order:{order_id}:fp:{digest}:{occurrence}"[:255]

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
    return parsed, has_unfulfilled


def _remaining_timeout(deadline: float) -> float | None:
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        return None
    return min(TIMEOUT, remaining)


def _get_with_deadline(
    client: Client,
    path: str,
    *,
    params: dict[str, str | int],
    deadline: float,
) -> HttpxResponse:
    return request_with_deadline(client, "GET", path, params=params, deadline=deadline)


def request_with_deadline(
    client: Client,
    method: str,
    path: str,
    *,
    deadline: float,
    params: dict[str, str | int] | None = None,
    json: dict | None = None,
) -> HttpxResponse:
    """Stream a response and abort as soon as the wall-clock deadline is reached."""
    req_timeout = _remaining_timeout(deadline)
    if req_timeout is None:
        raise TimeoutException("Azure Standard sync deadline exceeded.")
    with client.stream(method, path, params=params, json=json, timeout=req_timeout) as response:
        if time.monotonic() >= deadline:
            raise TimeoutException("Azure Standard sync deadline exceeded.")
        chunks: list[bytes] = []
        for chunk in response.iter_bytes():
            if time.monotonic() >= deadline:
                raise TimeoutException("Azure Standard sync deadline exceeded.")
            chunks.append(chunk)
        headers = [(k, v) for k, v in response.headers.multi_items() if k.lower() != "content-encoding"]
        return HttpxResponse(
            status_code=response.status_code,
            headers=headers,
            content=b"".join(chunks),
            request=response.request,
        )


def fetch_order_history(
    cookies: list[dict[str, str]] | dict[str, str],
    person_id: str | None = None,
    known_order_ids: set[str] | None = None,
    start_offset: int = 0,
) -> FetchResult:
    """Fetch fulfilled Azure Standard orders and line items using stored session cookies."""
    known = known_order_ids or set()
    deadline = time.monotonic() + SYNC_DEADLINE_SECONDS
    truncated = False
    start_offset = max(0, start_offset)
    next_history_offset = start_offset
    try:
        with Client(
            base_url=API_URL, timeout=TIMEOUT, cookies=_cookie_jar(cookies), follow_redirects=False,
        ) as client:
            seen_order_ids: set[str] = set()
            reached_end = False
            pages_fetched = 0
            current_offset = start_offset

            purchased_orders = 0
            parsed_lines: list[ParsedOrderLine] = []
            completed_order_ids: set[str] = set()
            line_fetches = 0
            first_unprocessed_resumed_offset: int | None = None

            def _process_order_batch(batch_items: list[tuple[int, dict]]) -> None:
                nonlocal purchased_orders, line_fetches, truncated, first_unprocessed_resumed_offset
                for order_offset, order in batch_items:
                    if not _is_fulfilled_order(order):
                        continue
                    oid = _order_id(order)
                    if not oid:
                        continue
                    purchased_orders += 1
                    raw_lines = _inline_lines(order)
                    line_fetch_missing = False
                    if raw_lines is None:
                        if oid in known:
                            continue
                        raw_lines = []
                        previous_page: list[dict] | None = None
                        line_start = 0
                        while True:
                            req_timeout = _remaining_timeout(deadline)
                            if req_timeout is None or line_fetches >= MAX_ORDER_LINE_FETCHES:
                                line_fetch_missing = True
                                truncated = True
                                if order_offset >= start_offset and first_unprocessed_resumed_offset is None:
                                    first_unprocessed_resumed_offset = order_offset
                                break
                            line_fetches += 1
                            try:
                                line_response = _get_with_deadline(
                                    client, "/order-lines",
                                    params={"order": oid, "limit": ORDER_LINE_PAGE_SIZE, "start": line_start},
                                    deadline=deadline,
                                )
                            except TimeoutException:
                                if req_timeout >= TIMEOUT and time.monotonic() < deadline:
                                    raise
                                line_fetch_missing = True
                                truncated = True
                                if order_offset >= start_offset and first_unprocessed_resumed_offset is None:
                                    first_unprocessed_resumed_offset = order_offset
                                break
                            _reconcile_set_cookies(client, line_response)
                            if line_response.status_code == 404:
                                line_fetch_missing = True
                                break
                            page = _extract_line_list(_check_auth_response(line_response))
                            if not page:
                                break
                            if page == previous_page:
                                line_fetch_missing = True
                                break
                            raw_lines.extend(page)
                            previous_page = page
                            line_start += len(page)
                    order_lines, has_unfulfilled = parse_order_lines(oid, raw_lines)
                    parsed_lines.extend(order_lines)
                    if not has_unfulfilled and not line_fetch_missing:
                        completed_order_ids.add(oid)

            while pages_fetched < MAX_PAGES:
                req_timeout = _remaining_timeout(deadline)
                if req_timeout is None:
                    truncated = True
                    next_history_offset = current_offset if current_offset > 0 else next_history_offset
                    break
                params: dict[str, str | int] = {"limit": PAGE_SIZE, "start": current_offset}
                if person_id:
                    params["filter-person"] = person_id
                try:
                    response = _get_with_deadline(client, "/orders", params=params, deadline=deadline)
                except TimeoutException:
                    if pages_fetched > 0 and (req_timeout < TIMEOUT or time.monotonic() >= deadline):
                        truncated = True
                        next_history_offset = current_offset if current_offset > 0 else next_history_offset
                        break
                    raise
                _reconcile_set_cookies(client, response)
                batch = _extract_order_list(_check_auth_response(response))
                pages_fetched += 1
                if not batch:
                    reached_end = True
                    break
                page_orders: list[tuple[int, dict]] = []
                new_in_page = 0
                for idx, order in enumerate(batch):
                    oid = _order_id(order)
                    if oid and oid not in seen_order_ids:
                        seen_order_ids.add(oid)
                        page_orders.append((current_offset + idx, order))
                        new_in_page += 1

                # Process each page's orders immediately so pagination cannot exhaust
                # the deadline before /order-lines fetches make forward progress.
                if page_orders:
                    _process_order_batch(page_orders)

                if new_in_page == 0:
                    reached_end = True
                    break
                if first_unprocessed_resumed_offset is not None:
                    truncated = True
                    break
                current_offset += len(batch)
            else:
                truncated = True
                next_history_offset = current_offset

            # After finishing resumed history, revisit offset 0 if budget and deadline remain
            # so newly placed orders at the head of history are still picked up promptly.
            if start_offset > 0 and reached_end and first_unprocessed_resumed_offset is None:
                req_timeout = _remaining_timeout(deadline) if pages_fetched < MAX_PAGES else None
                if req_timeout is None:
                    truncated = True
                else:
                    head_params: dict[str, str | int] = {"limit": PAGE_SIZE, "start": 0}
                    if person_id:
                        head_params["filter-person"] = person_id
                    try:
                        head_response = _get_with_deadline(
                            client, "/orders", params=head_params, deadline=deadline,
                        )
                    except TimeoutException:
                        if req_timeout < TIMEOUT or time.monotonic() >= deadline:
                            truncated = True
                        else:
                            raise
                    else:
                        _reconcile_set_cookies(client, head_response)
                        head_batch = _extract_order_list(_check_auth_response(head_response))
                        head_orders: list[tuple[int, dict]] = []
                        for idx, order in enumerate(head_batch):
                            oid = _order_id(order)
                            if oid and oid not in seen_order_ids:
                                seen_order_ids.add(oid)
                                head_orders.append((idx, order))
                        if head_orders:
                            _process_order_batch(head_orders)

            if first_unprocessed_resumed_offset is not None:
                next_history_offset = first_unprocessed_resumed_offset
            elif reached_end:
                next_history_offset = 0

            return FetchResult(
                orders_fetched=purchased_orders,
                parsed_lines=parsed_lines,
                completed_order_ids=completed_order_ids,
                updated_cookies=_extract_cookies(client),
                truncated=truncated,
                next_history_offset=next_history_offset,
            )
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
    db: DB,
    user_id: int,
    lines: list[ParsedOrderLine],
    completed_order_ids: set[str] | None = None,
) -> tuple[int, int, int, int]:
    """Idempotently ingest parsed Azure Standard order lines into pantry_items.

    Returns (items_imported, items_skipped, pantry_items_created, pantry_items_updated).
    """
    completed = completed_order_ids or set()
    if not lines and not completed:
        return 0, 0, 0, 0

    completion_keys = {oid: f"order:{oid}:complete"[:255] for oid in completed}
    keys = {line.dedupe_key for line in lines} | set(completion_keys.values())
    existing_by_key: dict[str, AzureStandardImportedLine] = {
        row.dedupe_key: row
        for row in db.scalars(
            select(AzureStandardImportedLine).where(
                AzureStandardImportedLine.user_id == user_id,
                AzureStandardImportedLine.dedupe_key.in_(keys),
            )
        )
    }

    items_imported = 0
    items_skipped = 0
    pending_entries: list[tuple[ParsedOrderLine, Decimal, AzureStandardImportedLine | None]] = []
    seen_in_batch: set[str] = set()
    for line in lines:
        if line.dedupe_key in seen_in_batch:
            items_skipped += 1
            continue
        seen_in_batch.add(line.dedupe_key)
        existing = existing_by_key.get(line.dedupe_key)
        if existing is None:
            pending_entries.append((line, line.quantity, None))
        elif line.quantity > existing.quantity:
            pending_entries.append((line, line.quantity - existing.quantity, existing))
        else:
            items_skipped += 1

    # Lock pantry_items before upserting products to match POST /api/pantry/{id}/enrich lock order
    # and prevent PostgreSQL deadlocks (40P01), then upsert products in deterministic key order.
    pantry_rows = db.scalars(
        owned_items(PantryItem, user_id).order_by(PantryItem.id).with_for_update()
    ).all() if pending_entries else []

    matches_by_code: dict[str, ProductMatch] = {}
    for line, _, _ in pending_entries:
        if not line.provider_product_id:
            continue
        try:
            matches_by_code[line.provider_product_id] = ProductMatch(
                provider="azure_standard",
                provider_product_id=line.provider_product_id,
                description=line.name,
                category=line.category,
                size=line.size,
                price=line.price,
                unit_price=line.unit_price,
                stock_status="IN_STOCK",
            )
        except ValidationError:
            continue
    products_by_code: dict[str, Product] = {
        code: cache_match(db, matches_by_code[code]) for code in sorted(matches_by_code)
    }

    by_product_id: dict[int, PantryItem] = {}
    by_simple_id: dict[str, list[PantryItem]] = {}
    for row in pantry_rows:
        if row.product_id is not None and row.product_id not in by_product_id:
            by_product_id[row.product_id] = row
        by_simple_id.setdefault(row.simple_id, []).append(row)

    created_ids: set[int] = set()
    updated_ids: set[int] = set()

    for line, delta_qty, existing in pending_entries:
        product = products_by_code.get(line.provider_product_id) if line.provider_product_id else None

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
                quantity=delta_qty,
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
            item.quantity = min(item.quantity + delta_qty, MAX_QUANTITY)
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

        if existing is None:
            db.add(AzureStandardImportedLine(
                user_id=user_id,
                dedupe_key=line.dedupe_key,
                order_id=line.order_id,
                line_id=line.line_id,
                provider_product_id=line.provider_product_id,
                pantry_item_id=item.id,
                quantity=line.quantity,
            ))
        else:
            existing.quantity = line.quantity
            existing.pantry_item_id = item.id
        items_imported += 1

    for oid, ckey in sorted(completion_keys.items()):
        if ckey not in existing_by_key:
            db.add(AzureStandardImportedLine(
                user_id=user_id,
                dedupe_key=ckey,
                order_id=oid,
                line_id=ORDER_COMPLETE_LINE_ID,
                provider_product_id=None,
                pantry_item_id=None,
                quantity=Decimal("0"),
            ))

    return items_imported, items_skipped, len(created_ids), len(updated_ids)


@router.get("/status", response_model=AzureStandardCheckedStatus | AzureStandardStatus,
            summary="Get Azure Standard connection and sync status",
            description="Add `check_catalog=true` to probe the public catalog and label the stored sign-in state.")
def get_status(db: DB, user: CurrentUser, checker: Checker, check_catalog: bool = False):
    status = read_status(db, user.id)
    if not check_catalog:
        return status
    db.rollback()
    catalog = checker.test("azure_standard").status
    return AzureStandardCheckedStatus(
        **status.model_dump(),
        account_status=("session_expired" if status.session_expired
                        else "signed_in" if status.connected else "not_signed_in"),
        catalog_status={"ok": "reachable", "not_configured": "disabled"}.get(catalog, "unreachable"),
    )


def check_account(db: DB, user_id: int, deadline: float) -> tuple[AccountStatus, str]:
    """Verify the stored Azure Standard session with one read-only request."""
    try:
        with exclusive_sync(user_id):
            return _verify_account(db, user_id, deadline)
    except HTTPException:
        return "unverified", "Another Azure Standard request is running. Try again shortly."


def _verify_account(db: DB, user_id: int, deadline: float) -> tuple[AccountStatus, str]:
    expired = "session_expired", "Your Azure Standard session expired. Sign in again in Settings -> Azure Standard."
    session = read_session(db, user_id)
    if session is None:
        status = read_status(db, user_id)
        db.rollback()
        if status.session_expired:
            return expired
        return "not_signed_in", "Not signed in. Sign in in Settings -> Azure Standard."
    db.rollback()
    params: dict[str, str | int] = {"status": "open,placed", "limit": 1, "start": 0}
    if session.person_id:
        params["filter-person"] = session.person_id

    def probe(client: Client) -> list[dict[str, str]]:
        response = _get_with_deadline(client, "/orders", params=params, deadline=deadline)
        _reconcile_set_cookies(client, response)
        _extract_order_list(_check_auth_response(response))
        return _extract_cookies(client)

    try:
        cookies = run_with_deadline(lambda: open_client(session.cookies), probe, deadline)
    except AzureSessionExpired:
        expire_session(db, user_id, session.ciphertext)
        return expired
    except (HTTPError, InvalidURL, ValueError, TypeError):
        return "unverified", "Could not verify your Azure Standard sign-in. Try again later."
    save_session_cookies(db, user_id, session.ciphertext, cookies)
    return "signed_in", "Signed in to your Azure Standard account."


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
    start_offset = int(connection.history_offset or 0)
    known_order_ids = set(db.scalars(
        select(AzureStandardImportedLine.order_id)
        .where(
            AzureStandardImportedLine.user_id == user_id,
            AzureStandardImportedLine.line_id == ORDER_COMPLETE_LINE_ID,
        )
    ))
    db.rollback()

    try:
        result = fetch_order_history(
            cookies,
            person_id=person_id,
            known_order_ids=known_order_ids,
            start_offset=start_offset,
        )
    except AzureSessionExpired:
        expire_session(db, user_id, ciphertext)
        raise HTTPException(409, "Your Azure Standard session expired. Sign in again in Settings.") from None
    except IntegrationUnavailable:
        raise HTTPException(502, "Could not load Azure Standard order history. Try again later.") from None

    current = lock_connection(db, user_id)
    if current is None or current.session_cookies != ciphertext:
        db.rollback()
        raise HTTPException(409, "Azure Standard connection changed during sync. Try again.")

    imported, skipped, created, updated = ingest_order_lines(
        db, user_id, result.parsed_lines, completed_order_ids=result.completed_order_ids,
    )
    if result.updated_cookies:
        current.session_cookies = _encode_cookies(result.updated_cookies)
        current.session_expired = False
    else:
        current.session_cookies = ""
        current.session_expired = True
    current.history_offset = result.next_history_offset
    current.last_synced_at = datetime.now(timezone.utc)
    db.commit()

    orders_fetched = result.orders_fetched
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
    if result.truncated:
        message = f"{message} More order history remains; sync again to continue."
    return AzureOrderSyncOut(
        status="synced",
        message=message,
        orders_fetched=orders_fetched,
        items_imported=imported,
        items_skipped=skipped,
        pantry_items_created=created,
        pantry_items_updated=updated,
        truncated=result.truncated,
        last_synced_at=current.last_synced_at,
    )


router.include_router(private_router)
