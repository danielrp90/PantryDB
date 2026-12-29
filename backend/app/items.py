from decimal import Decimal
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import AliasChoices, BaseModel, ConfigDict, Field, StringConstraints, model_validator
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, selectinload

from .auth import CurrentUser
from .db import DB, settings
from .integrations import (
    Category, GroceryProvider, IntegrationUnavailable, Name, ProductMatch, ProviderName,
    get_grocery_providers,
)
from .models import GroceryItem, PantryItem, Product, User
from .normalization import normalize

router = APIRouter()
Size = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Quantity = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=3)]
Price = Annotated[Decimal, Field(ge=0, max_digits=12, decimal_places=2)]
UnitPrice = Annotated[Decimal, Field(ge=0, max_digits=14, decimal_places=6)]
ITEM_FIELDS = ("name", "category", "quantity", "price", "size", "unit_price")
GroceryProviders = Annotated[dict[ProviderName, GroceryProvider], Depends(get_grocery_providers)]


class ItemIn(BaseModel):
    name: Name
    category: Category = "Uncategorized"
    quantity: Quantity = Decimal(1)
    price: Price | None = None
    size: Size | None = None
    unit_price: UnitPrice | None = None


class ItemPatch(BaseModel):
    name: Name | None = None
    category: Category | None = None
    quantity: Quantity | None = None
    price: Price | None = None
    size: Size | None = None
    unit_price: UnitPrice | None = None
    product_id: int | None = None

    @model_validator(mode="after")
    def required_fields_cannot_be_cleared(self):
        if any(field in self.model_fields_set and getattr(self, field) is None
               for field in ("name", "category", "quantity")):
            raise ValueError("Name, category, and quantity cannot be cleared.")
        return self


class ProductSearchOut(ProductMatch):
    product_id: int


class ItemOut(ItemIn):
    model_config = ConfigDict(from_attributes=True)
    id: int
    simple_id: str
    product_id: int | None
    product_url: str | None = None


class BulkPantryItemIn(ItemIn):
    size: Size | None = Field(default=None, validation_alias=AliasChoices("size", "unit"))


class BulkPantryIn(BaseModel):
    items: list[BulkPantryItemIn] = Field(min_length=1, max_length=100)


class SearchIn(BaseModel):
    term: Name
    provider: ProviderName | None = None


class ProviderSettings(BaseModel):
    provider: ProviderName


class GrocerySummary(BaseModel):
    estimated_total: Decimal
    categories: dict[str, Decimal]
    unpriced_items: int


def rank_matches(matches: list[ProductMatch]) -> list[ProductMatch]:
    unavailable = {"LOW", "LOW_STOCK", "OUT_OF_STOCK", "OUT", "UNAVAILABLE", "NONE", "TEMPORARILY_OUT_OF_STOCK"}
    return sorted(
        (match for match in matches
         if match.stock_status.upper().replace("-", "_").replace(" ", "_") not in unavailable),
        key=lambda match: (not bool(match.unit_price), match.unit_price or Decimal(0)),
    )


def lookup(term: str, provider: ProviderName, adapters: GroceryProviders) -> list[ProductMatch]:
    try:
        return rank_matches(adapters[provider].search(term))
    except IntegrationUnavailable as exc:
        raise HTTPException(503, "Catalog lookup is unavailable. You can still edit items manually.") from exc


def provider_for(user: User) -> ProviderName:
    return user.grocery_provider or settings.default_grocery_provider


def cache_match(db: Session, match: ProductMatch) -> Product:
    values = match.model_dump(include=set(Product.__table__.columns.keys()))
    if db.get_bind().dialect.name == "postgresql":
        statement = insert(Product).values(**values)
        statement = statement.on_conflict_do_update(
            index_elements=[Product.provider, Product.provider_product_id],
            set_={key: value for key, value in values.items() if key not in {"provider", "provider_product_id"}}
            | {"product_url": func.coalesce(statement.excluded.product_url, Product.product_url)},
        ).returning(Product)
        return db.scalars(statement).one()
    product = db.scalar(select(Product).where(
        Product.provider == match.provider, Product.provider_product_id == match.provider_product_id,
    ))
    if product is None:
        product = Product(**values)
        db.add(product)
    else:
        for key, value in values.items():
            if key != "product_url" or value is not None:
                setattr(product, key, value)
    db.flush()
    return product


def owned_items(model, user_id: int):
    return select(model).where(model.user_id == user_id)


def save_items(db: Session, user: User, model, payloads: list[ItemIn]):
    added = [
        model(**payload.model_dump(), user_id=user.id, simple_id=normalize(payload.name))
        for payload in payloads
    ]
    db.add_all(added)
    db.commit()
    return added


def transfer(db: Session, item, destination):
    moved = destination(
        **{field: getattr(item, field) for field in ITEM_FIELDS},
        simple_id=item.simple_id, user_id=item.user_id, product_id=item.product_id,
    )
    db.delete(item)
    db.add(moved)
    return moved


@router.get("/grocery/summary", tags=["Grocery"], response_model=GrocerySummary, summary="Estimate grocery costs by category")
def grocery_summary(db: DB, user: CurrentUser):
    totals = {}
    unpriced = 0
    for item in db.scalars(owned_items(GroceryItem, user.id)):
        totals.setdefault(item.category, Decimal(0))
        if item.price is None:
            unpriced += 1
        else:
            totals[item.category] += item.quantity * item.price
    return {"estimated_total": sum(totals.values(), Decimal(0)), "categories": totals, "unpriced_items": unpriced}


@router.post("/products/search", tags=["Products"], response_model=list[ProductSearchOut],
             summary="Find and cache ranked catalog matches",
             description="Returns an empty list when no catalog adapter or in-stock match is available.",
             responses={503: {"description": "Catalog unavailable or provider not configured"}})
def product_search(payload: SearchIn, db: DB, user: CurrentUser, adapters: GroceryProviders):
    matches = lookup(payload.term, payload.provider or provider_for(user), adapters)
    product_ids = {}
    for match in sorted(matches, key=lambda match: match.provider_product_id):
        product = cache_match(db, match)
        product_ids[(match.provider, match.provider_product_id)] = product.id
    db.commit()
    return [
        ProductSearchOut(**match.model_dump(), product_id=product_ids[(match.provider, match.provider_product_id)])
        for match in matches
    ]


@router.get("/settings/grocery-provider", tags=["Settings"], response_model=ProviderSettings,
            summary="Get the account's default grocery provider")
def get_provider(user: CurrentUser):
    return {"provider": provider_for(user)}


@router.put("/settings/grocery-provider", tags=["Settings"], response_model=ProviderSettings,
            summary="Choose the account's default grocery provider")
def set_provider(payload: ProviderSettings, db: DB, user: CurrentUser):
    user.grocery_provider = payload.provider
    db.commit()
    return payload


@router.post(
    "/pantry/bulk", tags=["Pantry"], response_model=list[ItemOut], status_code=201,
    summary="Save a batch of confirmed pantry items", responses={401: {"description": "No valid session"}},
)
def add_pantry_items(payload: BulkPantryIn, db: DB, user: CurrentUser):
    return save_items(db, user, PantryItem, payload.items)


def list_router(prefix: str, model, destination):
    label = prefix[1:].capitalize()
    endpoints = APIRouter(prefix=prefix, tags=[label], responses={401: {"description": "No valid session"}})
    missing = {404: {"description": "Item not found"}}

    def find(db, user, item_id):
        item = db.scalar(owned_items(model, user.id).where(model.id == item_id).with_for_update())
        if item is None:
            raise HTTPException(404, "Item not found.")
        return item

    @endpoints.get("", response_model=list[ItemOut], summary=f"List {label.lower()} items")
    def list_items(db: DB, user: CurrentUser):
        query = owned_items(model, user.id).options(selectinload(model.product))
        return db.scalars(query.order_by(model.category, model.simple_id, model.id)).all()

    @endpoints.post("", response_model=ItemOut, status_code=201, summary=f"Add a {label.lower()} item")
    def add_item(payload: ItemIn, db: DB, user: CurrentUser):
        return save_items(db, user, model, [payload])[0]

    @endpoints.patch("/{item_id}", response_model=ItemOut, summary=f"Update a {label.lower()} item", responses=missing)
    def update_item(item_id: int, payload: ItemPatch, db: DB, user: CurrentUser):
        item = find(db, user, item_id)
        updates = payload.model_dump(exclude_unset=True)
        if updates.get("product_id") is not None and db.get(Product, updates["product_id"]) is None:
            raise HTTPException(404, "Product not found.")
        if "name" in updates and normalize(updates["name"]) != item.simple_id:
            item.simple_id = normalize(updates["name"])
            item.product_id = None
        for field, value in updates.items():
            setattr(item, field, value)
        db.commit()
        return item

    @endpoints.delete("/{item_id}", status_code=204, summary=f"Remove a {label.lower()} item", responses=missing)
    def delete_item(item_id: int, db: DB, user: CurrentUser):
        db.delete(find(db, user, item_id))
        db.commit()
        return Response(status_code=204)

    @endpoints.post("/{item_id}/check", response_model=ItemOut,
                    summary=f"Check off a {label.lower()} item and move it to the other list", responses=missing)
    def check_item(item_id: int, db: DB, user: CurrentUser):
        moved = transfer(db, find(db, user, item_id), destination)
        db.commit()
        return moved

    @endpoints.post("/{item_id}/enrich", response_model=ItemOut,
                    summary=f"Enrich a {label.lower()} item from the default catalog",
                    responses={404: {"description": "Item not found or no in-stock match"},
                               503: {"description": "Catalog unavailable or provider not configured"}})
    def enrich_item(item_id: int, db: DB, user: CurrentUser, adapters: GroceryProviders):
        name = db.scalar(select(model.name).where(model.id == item_id, model.user_id == user.id))
        if name is None:
            raise HTTPException(404, "Item not found.")
        matches = lookup(name, provider_for(user), adapters)
        if not matches:
            raise HTTPException(404, "No in-stock product matched. Your item was not changed.")
        item = find(db, user, item_id)
        if item.name != name:
            raise HTTPException(409, "The item changed during lookup. Try again.")
        product = cache_match(db, matches[0])
        item.product_id = product.id
        if product.category != "Uncategorized":
            item.category = product.category
        item.price, item.size, item.unit_price = product.price, product.size, product.unit_price
        db.commit()
        return item

    return endpoints


router.include_router(list_router("/pantry", PantryItem, GroceryItem))
router.include_router(list_router("/grocery", GroceryItem, PantryItem))
