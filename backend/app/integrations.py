"""Contracts between PantryDB's API and replaceable external adapters.

The defaults do not contact external services. A real adapter can raise
IntegrationUnavailable for upstream failures; the API translates it to a
user-facing error. FastAPI's dependency hooks are also usable in tests.
"""

from datetime import datetime
from decimal import Decimal
import os
from typing import Annotated, Literal, Protocol

from pydantic import BaseModel, Field, HttpUrl, JsonValue, StringConstraints, model_validator

ProviderName = Literal["azure_standard", "kroger"]
ListName = Literal["pantry", "grocery"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Category = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class IntegrationUnavailable(Exception):
    """The adapter could not complete the request; do not expose upstream details."""


class ProductMatch(BaseModel):
    provider: ProviderName
    provider_product_id: str = Field(min_length=1, max_length=80)
    description: str = Field(min_length=1, max_length=400)
    category: Category = "Uncategorized"
    size: str | None = Field(default=None, max_length=80)
    price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    size_unit: str | None = None
    unit_price: Decimal | None = Field(default=None, ge=0, max_digits=14, decimal_places=6)
    stock_status: str = Field(max_length=32)


class KeepLists(BaseModel):
    pantry: Name = "Pantry List"
    grocery: Name = "Grocery List"
    mains: Name = "MealPlannerMains"

    @model_validator(mode="after")
    def distinct_titles(self):
        if len({self.pantry, self.grocery, self.mains}) != 3:
            raise ValueError("Use a different title for each Google Keep list.")
        return self


class KeepItemRef(BaseModel):
    list_name: ListName
    id: int


class KeepItem(BaseModel):
    name: Name
    category: Category = "Uncategorized"
    updated_at: datetime | None = None
    ref: KeepItemRef | None = None


class KeepSyncSnapshot(BaseModel):
    """Current lists and last adapter state; a successful sync returns the merged lists.

    Retain existing refs for edits and check-off transfers; omit a ref for new
    items and omit an entry entirely for deletions. Do not reuse a ref. The
    cursor is persisted by PantryDB and must not contain credentials.
    """

    pantry: list[KeepItem] = Field(default_factory=list)
    grocery: list[KeepItem] = Field(default_factory=list)
    mains: list[Name] = Field(default_factory=list)
    cursor: dict[str, JsonValue] = Field(default_factory=dict)
    last_synced_at: datetime | None = None


class KeepSyncResult(BaseModel):
    status: Literal["not_configured", "synced"]
    message: str
    snapshot: KeepSyncSnapshot | None = None

    @model_validator(mode="after")
    def require_merged_snapshot(self):
        if (self.status == "synced") != (self.snapshot is not None):
            raise ValueError("Only a successful Keep sync must return a merged snapshot.")
        return self


class ExternalRecipe(BaseModel):
    name: Name
    source: str = Field(min_length=1, max_length=120)
    url: HttpUrl | None = None
    ingredients: list[Name] = Field(default_factory=list, max_length=100)


class MealSuggestion(BaseModel):
    name: Name
    ingredients: list[Name] = Field(default_factory=list, max_length=100)
    reason: str | None = Field(default=None, max_length=1000)


class ItemRecommendation(BaseModel):
    item: Name
    source: str | None = Field(default=None, max_length=120)
    reason: str = Field(default="", max_length=1000)


class GroceryProvider(Protocol):
    """Return catalog matches; the backend filters, ranks, and caches them."""

    name: str

    def search(self, term: str, *, limit: int = 20) -> list[ProductMatch]: ...


class KeepSyncClient(Protocol):
    """Synchronize Google Keep for one account without receiving database access."""

    def is_configured(self, user_email: str) -> bool: ...

    def sync(
        self, user_email: str, lists: KeepLists, snapshot: KeepSyncSnapshot,
    ) -> KeepSyncResult: ...


class RecipeProvider(Protocol):
    """Return external recipes; the backend scores them against the user's pantry."""

    def search(self, query: str) -> list[ExternalRecipe]: ...


class LLMProvider(Protocol):
    """Return suggestions from ingredient names, never user identifiers or credentials."""

    def suggest_meals(
        self, pantry_items: list[str], *, preferences: str | None = None,
    ) -> list[MealSuggestion]: ...

    def suggest_searches(
        self, pantry_items: list[str], *, source: str | None = None, preferences: str | None = None,
    ) -> list[str]: ...

    def recommend_items(
        self, pantry_items: list[str], candidates: list[str], *, source: str | None = None,
        preferences: str | None = None,
    ) -> list[ItemRecommendation]: ...


class StubGroceryProvider:
    def __init__(self, name: ProviderName):
        self.name = name

    def search(self, term: str, *, limit: int = 20) -> list[ProductMatch]:
        return []


class StubKeepSyncClient:
    def is_configured(self, user_email: str) -> bool:
        return False

    def sync(
        self, user_email: str, lists: KeepLists, snapshot: KeepSyncSnapshot,
    ) -> KeepSyncResult:
        return KeepSyncResult(status="not_configured", message="Google Keep sync is not configured.")


class StubRecipeProvider:
    def search(self, query: str) -> list[ExternalRecipe]:
        return []


class StubLLMProvider:
    def suggest_meals(
        self, pantry_items: list[str], *, preferences: str | None = None,
    ) -> list[MealSuggestion]:
        return []

    def suggest_searches(
        self, pantry_items: list[str], *, source: str | None = None, preferences: str | None = None,
    ) -> list[str]:
        return []

    def recommend_items(
        self, pantry_items: list[str], candidates: list[str], *, source: str | None = None,
        preferences: str | None = None,
    ) -> list[ItemRecommendation]:
        return []


def get_grocery_providers() -> dict[ProviderName, GroceryProvider]:
    return {
        "azure_standard": StubGroceryProvider("azure_standard"),
        "kroger": StubGroceryProvider("kroger"),
    }


def get_keep_client() -> KeepSyncClient:
    return StubKeepSyncClient()


def get_recipe_provider() -> RecipeProvider:
    return StubRecipeProvider()


def get_llm_provider() -> LLMProvider:
    if os.getenv("LLM_PROVIDER", "").strip():
        from .llm_provider import LlmRecommender

        return LlmRecommender()
    return StubLLMProvider()
