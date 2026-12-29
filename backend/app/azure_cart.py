"""Push Azure Standard matches from the Shopping list to the account's open Azure Standard order."""
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import Decimal
import time
from typing import Literal

from fastapi import APIRouter, HTTPException
from httpx import Client, HTTPError, InvalidURL, Response as HttpxResponse, TransportError
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import update
from sqlalchemy.orm import selectinload

from .auth import CurrentUser
from .azure_standard import (
    MAX_PAGES, ORDER_LINE_PAGE_SIZE, AzureSessionExpired, _check_auth_response, _decimal, _extract_cookies,
    _extract_line_list, _extract_order_list, _line_sku, _mapping, _reconcile_set_cookies, _records, _remaining_timeout,
    _text, exclusive_sync, expire_session, open_client, read_session, read_status, request_with_deadline,
    save_session_cookies,
)
from .db import DB
from .integrations import azure_product_url
from .items import owned_items
from .models import GroceryItem, Product

CART_URL = "https://www.azurestandard.com/cart"
PUSH_DEADLINE_SECONDS = 90.0
MAX_CONSECUTIVE_FAILURES = 2
URL_LOOKUP_BATCH = 50

router = APIRouter(
    prefix="/sync/azure-standard",
    tags=["Azure Standard"],
    responses={401: {"description": "No valid session"}},
)

SIGN_IN_REQUIRED = "Sign in to Azure Standard in Settings -> Azure Standard before pushing to your cart."
SESSION_EXPIRED = "Your Azure Standard session expired. Sign in again in Settings -> Azure Standard."
UNREACHABLE = "Could not load your Azure Standard cart. Try again later."

SkipReason = Literal[
    "not_found", "unmatched", "not_azure_standard", "invalid_quantity", "already_in_cart",
    "multiple_cart_lines", "price_increased", "rejected", "unconfirmed", "not_attempted",
]
SKIP_MESSAGES: dict[str, str] = {
    "not_found": "This item is not on your Shopping list.",
    "unmatched": "No product is matched to this item. Choose an Azure Standard match first.",
    "not_azure_standard": "This item is matched to another store.",
    "invalid_quantity": "Azure Standard needs a whole quantity of at least 1.",
    "already_in_cart": "Already in your Azure Standard cart with this quantity.",
    "multiple_cart_lines": "Your Azure Standard cart lists this product more than once. Adjust it there.",
    "price_increased": "The price went up since it was added. Review the quantity in your Azure Standard cart.",
    "rejected": "Azure Standard would not accept this item. It may be out of stock or unavailable.",
    "unconfirmed": "Azure Standard did not confirm this change. Push again; it will not add duplicates.",
    "not_attempted": "Not attempted because Azure Standard stopped responding in time. Push again.",
}


class CartPushIn(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_ids: list[int] | None = Field(default=None, max_length=1000)


class CartPushItem(BaseModel):
    item_id: int
    name: str | None = None
    status: Literal["pushed", "updated", "skipped"]
    reason: SkipReason | None = None
    message: str | None = None
    sku: str | None = None
    cart_quantity: int | None = None
    previous_quantity: int | None = None
    product_url: str | None = None


class CartPushOut(BaseModel):
    order_id: str | None
    order_created: bool
    cart_url: str
    pushed: int
    updated: int
    skipped: int
    message: str
    items: list[CartPushItem]


@dataclass
class CartLine:
    line_id: str | None
    quantity: Decimal | None


def _skip(item: CartPushItem, reason: SkipReason) -> None:
    item.status, item.reason, item.message = "skipped", reason, SKIP_MESSAGES[reason]


def _plan_items(db: DB, user_id: int, item_ids: list[int] | None):
    """Return every result row plus the pushable ones grouped by SKU as (item, quantity)."""
    statement = owned_items(GroceryItem, user_id).options(selectinload(GroceryItem.product)).order_by(GroceryItem.id)
    if item_ids is not None:
        statement = statement.where(GroceryItem.id.in_(item_ids))
    rows = {row.id: row for row in db.scalars(statement)}
    results: list[CartPushItem] = []
    groups: dict[str, list[tuple[CartPushItem, int]]] = {}
    for item_id in rows if item_ids is None else dict.fromkeys(item_ids):
        row = rows.get(item_id)
        item = CartPushItem(item_id=item_id, name=row.name if row else None, status="skipped")
        results.append(item)
        if row is None:
            _skip(item, "not_found")
        elif row.product is None or not row.product.provider_product_id.strip():
            _skip(item, "unmatched")
        elif row.product.provider != "azure_standard":
            _skip(item, "not_azure_standard")
        else:
            item.sku = row.product.provider_product_id.strip()
            item.product_url = row.product_url
            if row.quantity < 1 or row.quantity != int(row.quantity):
                _skip(item, "invalid_quantity")
            else:
                groups.setdefault(item.sku.casefold(), []).append((item, int(row.quantity)))
    return results, groups


def _send(client: Client, method: str, path: str, *, deadline: float, **kwargs) -> HttpxResponse:
    response = request_with_deadline(client, method, path, deadline=deadline, **kwargs)
    _reconcile_set_cookies(client, response)
    return response


def _read(client: Client, path: str, params: dict[str, str | int], deadline: float) -> object:
    """GET with one retry for transport errors, rate limits, and server errors."""
    try:
        response = _send(client, "GET", path, params=params, deadline=deadline)
    except TransportError:
        response = None
    if response is None or response.status_code == 429 or response.status_code >= 500:
        response = _send(client, "GET", path, params=params, deadline=deadline)
    return _check_auth_response(response)


def _open_order_id(client: Client, person_id: int, deadline: float) -> int | None:
    seen: set[str] = set()
    start = 0
    for _ in range(MAX_PAGES):
        orders = _extract_order_list(_read(
            client, "/orders",
            {"filter-person": person_id, "status": "open,placed", "limit": 250, "start": start}, deadline,
        ))
        found = [
            int(order_id) for order in orders
            if (_text(order.get("status"), max_length=64) or "").lower() == "open"
            and _text(order.get("customer"), max_length=64) in {None, str(person_id)}
            and (order_id := _text(order.get("id"), max_length=18) or "").isdecimal()
        ]
        if found:
            return max(found)
        page = {_text(order.get("id"), max_length=18) or repr(order) for order in orders}
        if page <= seen:
            return None
        seen |= page
        start += len(orders)
    # Creating an order without seeing every page could leave the account with a second open one.
    raise ValueError("Azure Standard has too many orders to search.")


def _create_order(client: Client, person_id: int, deadline: float) -> int:
    response = _send(client, "POST", "/orders", json={"customer": person_id, "status": "open"}, deadline=deadline)
    if 400 <= response.status_code < 500 and response.status_code not in {401, 403}:
        raise HTTPException(502, "Azure Standard would not open a new order. Start one on azurestandard.com, "
                                 "then push again.")
    order = _mapping(_check_auth_response(response))
    order_id = _text(order.get("id"), max_length=18) or ""
    if not order_id.isdecimal():
        raise ValueError("Expected an Azure Standard order.")
    return int(order_id)


def _cart_lines(client: Client, order_id: int, deadline: float) -> dict[str, list[CartLine]]:
    lines: dict[str, list[CartLine]] = {}
    seen: set[str] = set()
    start = 0
    for _ in range(MAX_PAGES):
        page = _extract_line_list(_read(
            client, "/order-lines", {"order": order_id, "limit": ORDER_LINE_PAGE_SIZE, "start": start}, deadline,
        ))
        new = [line for line in page if (_text(line.get("id"), max_length=18) or repr(line)) not in seen]
        if not new:
            return lines
        for line in new:
            line_id = _text(line.get("id"), max_length=18)
            seen.add(line_id or repr(line))
            sku = _line_sku(line)
            if sku:
                quantity = _decimal(line.get("quantity-ordered"), places=Decimal("0.001"))
                lines.setdefault(sku.casefold(), []).append(CartLine(line_id, quantity))
        start += len(page)
    # Writing against a partial cart could duplicate lines.
    raise ValueError("Azure Standard cart is too large to read.")


def _write_line(client: Client, order_id: int, sku: str, quantity: int, line_id: str | None,
                deadline: float) -> SkipReason | None:
    """Add a line, or set the quantity of an existing one. Writes are never retried blindly."""
    body = {"order": order_id, "packaged-product": sku, "quantity-ordered": quantity}
    method, path, params = "POST", "/order-lines", None
    if line_id is not None:
        method, path, params = "PUT", f"/order-line/{int(line_id)}", {"allowPriceIncrease": "false"}
    try:
        response = _send(client, method, path, params=params, json=body, deadline=deadline)
    except TransportError:
        return "unconfirmed"
    status = response.status_code
    if status == 401:
        raise AzureSessionExpired("Azure Standard session expired.")
    try:
        payload = _mapping(response.json()) if response.content else {}
    except ValueError:
        payload = {}
    if payload.get("code") == 401:
        raise AzureSessionExpired("Azure Standard session expired.")
    if 200 <= status < 300:
        return "rejected" if payload.get("code") == 403 else None
    if payload.get("errorReasonSlug") == "requiresPriceIncreaseConfirmation":
        return "price_increased"
    if 400 <= status < 500 and status not in {408, 429}:
        return "rejected"
    return "unconfirmed"


def _push_groups(client: Client, order_id: int, lines: dict[str, list[CartLine]],
                 groups: Iterable[tuple[str, list[tuple[CartPushItem, int]]]], deadline: float) -> None:
    failures = 0
    for key, members in groups:
        total = sum(quantity for _, quantity in members)
        existing = lines.get(key, [])
        current = sum((line.quantity or Decimal(0) for line in existing), Decimal(0))
        line_id = existing[0].line_id if existing else None
        reason: SkipReason | None
        if existing and current == total:
            reason = "already_in_cart"
        elif len(existing) > 1:
            reason = "multiple_cart_lines"
        elif existing and not (line_id or "").isdecimal():
            reason = "rejected"
        elif failures >= MAX_CONSECUTIVE_FAILURES or _remaining_timeout(deadline) is None:
            reason = "not_attempted"
        else:
            reason = _write_line(client, order_id, members[0][0].sku, total, line_id, deadline)
            failures = failures + 1 if reason == "unconfirmed" else 0
        for item, _ in members:
            item.previous_quantity = int(current) if existing else None
            if reason is None:
                item.status, item.cart_quantity = "updated" if existing else "pushed", total
            else:
                _skip(item, reason)
                if reason == "already_in_cart":
                    item.cart_quantity = total


def _lookup_product_urls(client: Client, skus: list[str], deadline: float) -> dict[str, str]:
    """Best-effort page links for matches cached without one."""
    urls: dict[str, str] = {}
    for start in range(0, len(skus), URL_LOOKUP_BATCH):
        batch = skus[start:start + URL_LOOKUP_BATCH]
        wanted = {sku.casefold(): sku for sku in batch}
        try:
            response = _send(client, "GET", "/products", deadline=deadline, params={
                "packaged-product": ",".join(batch), "inline": "packaging", "limit": len(batch),
            })
            response.raise_for_status()
            products = _records(response.json())
        except (HTTPError, ValueError):
            break
        for product in products:
            for pack in _records(product.get("packaging")):
                sku = wanted.get(str(pack.get("code")).casefold())
                url = azure_product_url(product.get("id"), product.get("slug"), pack.get("code"))
                if sku and url and len(url) <= 500:
                    urls[sku] = url
    return urls


def _summary(order_id: int | None, order_created: bool, items: list[CartPushItem]) -> CartPushOut:
    counts = {status: sum(item.status == status for item in items) for status in ("pushed", "updated", "skipped")}
    return CartPushOut(
        order_id=None if order_id is None else str(order_id),
        order_created=order_created,
        cart_url=CART_URL,
        message=(f"Added {counts['pushed']}, updated {counts['updated']}, skipped {counts['skipped']} "
                 "in your Azure Standard cart."),
        items=items,
        **counts,
    )


@router.post(
    "/cart/push",
    response_model=CartPushOut,
    summary="Add Shopping items to the Azure Standard account cart",
    description=(
        "Sets each matched SKU on the account's open order to the Shopping quantity, creating the order if "
        "needed. Repeating a push does not duplicate lines. Omit `item_ids` to push every Shopping item."
    ),
    responses={
        409: {"description": "Azure Standard sign-in is required, or another Azure Standard request is running"},
        502: {"description": "The Azure Standard cart could not be loaded"},
    },
)
def push_cart(db: DB, user: CurrentUser, payload: CartPushIn | None = None):
    user_id = user.id
    with exclusive_sync(user_id, "Another Azure Standard request is already running. Try again shortly."):
        return _run_push(db, user_id, payload.item_ids if payload else None)


def _run_push(db: DB, user_id: int, item_ids: list[int] | None) -> CartPushOut:
    session = read_session(db, user_id)
    if session is None:
        expired = read_status(db, user_id).session_expired
        raise HTTPException(409, SESSION_EXPIRED if expired else SIGN_IN_REQUIRED)
    items, groups = _plan_items(db, user_id, item_ids)
    db.rollback()
    if not groups:
        return _summary(None, False, items)
    if not (session.person_id or "").isdecimal():
        raise HTTPException(409, "Sign in to Azure Standard again in Settings -> Azure Standard.")
    person_id = int(session.person_id)

    deadline = time.monotonic() + PUSH_DEADLINE_SECONDS
    failure: HTTPException | None = None
    urls: dict[str, str] = {}
    try:
        with open_client(session.cookies) as client:
            try:
                order_id = _open_order_id(client, person_id, deadline)
                order_created = order_id is None
                if order_created:
                    order_id = _create_order(client, person_id, deadline)
                lines = {} if order_created else _cart_lines(client, order_id, deadline)
                _push_groups(client, order_id, lines, groups.items(), deadline)
                missing = [members[0][0].sku for members in groups.values() if not members[0][0].product_url]
                urls = _lookup_product_urls(client, missing, deadline)
            except HTTPException as exc:
                failure = exc
            except (HTTPError, InvalidURL, ValueError, TypeError):
                failure = HTTPException(502, UNREACHABLE)
            cookies = _extract_cookies(client)
    except AzureSessionExpired:
        expire_session(db, user_id, session.ciphertext)
        raise HTTPException(409, SESSION_EXPIRED) from None

    if urls:
        for sku, url in sorted(urls.items()):
            db.execute(update(Product).where(
                Product.provider == "azure_standard", Product.provider_product_id == sku,
                Product.product_url.is_(None),
            ).values(product_url=url))
        db.commit()
        for members in groups.values():
            for item, _ in members:
                item.product_url = item.product_url or urls.get(item.sku)
    save_session_cookies(db, user_id, session.ciphertext, cookies)
    if failure is not None:
        raise failure
    return _summary(order_id, order_created, items)
