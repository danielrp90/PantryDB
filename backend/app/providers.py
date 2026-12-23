from abc import ABC, abstractmethod
from decimal import Decimal
from typing import Literal

import httpx
from pydantic import BaseModel, Field

from .db import settings

ProviderName = Literal["azure_standard", "kroger"]
LIMIT = 20


class ProviderError(Exception):
    pass


class ProductMatch(BaseModel):
    provider: ProviderName
    provider_product_id: str = Field(max_length=80)
    description: str = Field(max_length=400)
    category: str = Field(default="Uncategorized", max_length=120)
    size: str | None = Field(default=None, max_length=80)
    price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    size_unit: str | None = None
    unit_price: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=6)
    stock_status: str = Field(max_length=32)


class GroceryProvider(ABC):
    @abstractmethod
    def search(self, term: str) -> list[ProductMatch]:
        ...


def price_per_size(price, size):
    if price is None or not size:
        return None
    try:
        amount = Decimal(size.split()[0])
        return (Decimal(str(price)) / amount).quantize(Decimal("0.000001")) if amount > 0 else None
    except (ArithmeticError, IndexError):
        return None


def rank_matches(matches: list[ProductMatch]) -> list[ProductMatch]:
    unavailable = {"LOW", "LOW_STOCK", "OUT_OF_STOCK", "OUT", "UNAVAILABLE", "NONE", "TEMPORARILY_OUT_OF_STOCK"}
    return sorted(
        (match for match in matches
         if match.stock_status.upper().replace("-", "_").replace(" ", "_") not in unavailable),
        key=lambda match: (not bool(match.unit_price), match.unit_price or Decimal(0)),
    )


def azure_categories(client: httpx.Client, needed: set) -> dict:
    categories = {}
    page_size = 250
    for start in range(0, 4 * page_size, page_size):
        if needed <= categories.keys():
            break
        try:
            response = client.get("/categories", params={"limit": page_size, "start": start})
            response.raise_for_status()
            page = response.json()
            categories.update({category["id"]: category["name"] for category in page})
        except (httpx.HTTPError, ValueError, KeyError, TypeError):
            break
        if len(page) < page_size:
            break
    return categories


class AzureStandardProvider(GroceryProvider):
    def search(self, term: str) -> list[ProductMatch]:
        with httpx.Client(base_url="https://api.azurestandard.com", timeout=6) as client:
            response = client.get("/products", params={"search": term, "limit": LIMIT})
            response.raise_for_status()
            products = response.json()
            if not products:
                return []
            categories = azure_categories(client, {
                pack["primary-category"] for product in products for pack in product.get("packaging", [])
                if pack.get("primary-category") is not None
            })
        matches = []
        for product in products:
            for pack in product.get("packaging", []):
                stock = pack.get("stock")
                status = "UNKNOWN" if stock is None else (
                    "OUT_OF_STOCK" if stock <= 0 else "LOW" if stock <= 2 else "IN_STOCK"
                )
                retail = (pack.get("price") or {}).get("retail") or {}
                unit_price = retail.get("dollars-per-unit")
                matches.append(ProductMatch(
                    provider="azure_standard", provider_product_id=str(pack["code"]),
                    description=product["name"],
                    category=categories.get(pack.get("primary-category"), "Uncategorized"),
                    size=pack.get("size"), price=retail.get("dollars"),
                    unit_price=Decimal(str(unit_price)).quantize(Decimal("0.000001"))
                    if unit_price is not None else price_per_size(retail.get("dollars"), pack.get("size")),
                    size_unit=retail.get("unit"), stock_status=status,
                ))
        return matches


class KrogerProvider(GroceryProvider):
    def search(self, term: str) -> list[ProductMatch]:
        if not (settings.kroger_client_id and settings.kroger_client_secret and settings.kroger_location_id):
            raise ProviderError("Set Kroger API credentials and a store location in .env to use Kroger.")
        with httpx.Client(base_url="https://api.kroger.com", timeout=6) as client:
            token = client.post(
                "/v1/connect/oauth2/token", auth=(settings.kroger_client_id, settings.kroger_client_secret),
                data={"grant_type": "client_credentials", "scope": "product.compact"},
            )
            token.raise_for_status()
            response = client.get(
                "/v1/products", headers={"Authorization": f"Bearer {token.json()['access_token']}"},
                params={"filter.term": term, "filter.limit": LIMIT, "filter.locationId": settings.kroger_location_id},
            )
            response.raise_for_status()
        matches = []
        for product in response.json()["data"]:
            items = product.get("items") or []
            if not items:
                continue
            item = items[0]
            size = item.get("size")
            price = (item.get("price") or {}).get("regular")
            matches.append(ProductMatch(
                provider="kroger", provider_product_id=product["productId"],
                description=product["description"], category=(product.get("categories") or ["Uncategorized"])[0],
                size=size, price=price, unit_price=price_per_size(price, size),
                size_unit=size.split()[-1].strip(".") if size and len(size.split()) > 1 else None,
                stock_status=(item.get("inventory") or {}).get("stockLevel") or "UNKNOWN",
            ))
        return matches


PROVIDERS: dict[ProviderName, GroceryProvider] = {
    "azure_standard": AzureStandardProvider(),
    "kroger": KrogerProvider(),
}


def search_products(term: str, provider: ProviderName) -> list[ProductMatch]:
    try:
        return rank_matches(PROVIDERS[provider].search(term))
    except (httpx.HTTPError, KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise ProviderError(f"{provider.replace('_', ' ').title()} lookup is unavailable. You can still edit items manually.") from exc
