import re
from typing import Literal

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from .auth import CurrentUser
from .db import DB
from .gmail_receipt_parsing import WALMART_ITEM_ID
from .models import GroceryItem, PantryItem, Product

router = APIRouter(prefix="/integrations/walmart", tags=["Walmart"])
CART_URL = "https://affil.walmart.com/cart/addToCart?items="
MAX_QUANTITY = 99
MAX_ITEMS = 100


class CartItem(BaseModel):
    us_item_id: str = Field(pattern=f"^{WALMART_ITEM_ID}$")
    quantity: int = Field(default=1, ge=1, le=MAX_QUANTITY, strict=True)


class CartIn(BaseModel):
    items: list[CartItem] = Field(min_length=1, max_length=MAX_ITEMS)


class CartOut(BaseModel):
    cart_url: str
    item_count: int
    items: list[CartItem]


class IncludedItem(CartItem):
    grocery_item_id: int
    name: str


class SkippedItem(BaseModel):
    grocery_item_id: int
    name: str
    reason: Literal["no_walmart_item_id", "invalid_quantity", "cart_limit"]


class GroceryCartOut(BaseModel):
    cart_url: str | None
    included_items: list[IncludedItem]
    skipped_items: list[SkippedItem]


def cart_url(items: dict[str, int]) -> str:
    return CART_URL + ",".join(f"{item_id}|{quantity}" for item_id, quantity in items.items())


@router.post("/cart-link", response_model=CartOut)
def build_cart(payload: CartIn):
    totals: dict[str, int] = {}
    for item in payload.items:
        quantity = totals.get(item.us_item_id, 0) + item.quantity
        if quantity > MAX_QUANTITY:
            raise HTTPException(422, "A Walmart item's combined quantity cannot exceed 99.")
        totals[item.us_item_id] = quantity
    return CartOut(
        cart_url=cart_url(totals), item_count=len(totals),
        items=[CartItem(us_item_id=item_id, quantity=quantity) for item_id, quantity in totals.items()],
    )


def walmart_product_id(product: Product | None) -> str | None:
    if product and product.provider == "walmart" and re.fullmatch(WALMART_ITEM_ID, product.provider_product_id):
        return product.provider_product_id
    return None


@router.post("/cart-link/from-grocery", response_model=GroceryCartOut)
def build_grocery_cart(db: DB, user: CurrentUser):
    grocery = db.execute(
        select(GroceryItem, Product).outerjoin(Product, GroceryItem.product_id == Product.id)
        .where(GroceryItem.user_id == user.id).order_by(GroceryItem.id)
    ).all()
    missing_names = {item.simple_id for item, product in grocery if not walmart_product_id(product)}
    pantry_ids: dict[str, set[str]] = {}
    if missing_names:
        pantry = db.execute(
            select(PantryItem.simple_id, Product).join(Product, PantryItem.product_id == Product.id)
            .where(PantryItem.user_id == user.id, PantryItem.simple_id.in_(missing_names), Product.provider == "walmart")
        )
        for simple_id, product in pantry:
            item_id = walmart_product_id(product)
            if item_id is not None:
                pantry_ids.setdefault(simple_id, set()).add(item_id)
    totals: dict[str, int] = {}
    included, skipped = [], []
    for item, product in grocery:
        item_id = walmart_product_id(product)
        if item_id is None and len(matches := pantry_ids.get(item.simple_id, set())) == 1:
            item_id = next(iter(matches))
        fields = {"grocery_item_id": item.id, "name": item.name}
        quantity = item.quantity
        if item_id is None:
            skipped.append(SkippedItem(**fields, reason="no_walmart_item_id"))
        elif not 1 <= quantity <= MAX_QUANTITY or quantity != quantity.to_integral_value():
            skipped.append(SkippedItem(**fields, reason="invalid_quantity"))
        elif totals.get(item_id, 0) + quantity > MAX_QUANTITY or (item_id not in totals and len(totals) == MAX_ITEMS):
            skipped.append(SkippedItem(**fields, reason="cart_limit"))
        else:
            totals[item_id] = totals.get(item_id, 0) + int(quantity)
            included.append(IncludedItem(**fields, us_item_id=item_id, quantity=int(quantity)))
    return GroceryCartOut(cart_url=cart_url(totals) if totals else None, included_items=included, skipped_items=skipped)
