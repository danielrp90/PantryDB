"""Contracts between PantryDB's API and replaceable external adapters.

Unconfigured adapters do not contact external services. A real adapter can raise
IntegrationUnavailable for upstream failures; the API translates it to a
user-facing error. FastAPI's dependency hooks are also usable in tests.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Annotated, Literal, Protocol
from urllib.parse import quote

from pydantic import (
    BaseModel, Field, HttpUrl, JsonValue, StringConstraints, model_validator,
)

from .normalization import normalize

if TYPE_CHECKING:
    from gkeepapi import Keep
    from gkeepapi.node import List, ListItem, TopLevelNode

    from .app_settings import MergedConfig

ProviderName = Literal["azure_standard", "kroger", "whole_foods"]
# almBrandId is base64 for "UFG Whole Foods".
_ALM_URL = "https://www.amazon.com/gp/product/{asin}?fpw=alm&almBrandId=VUZHIFdob2xlIEZvb2Rz"
_ASIN = re.compile(r"B0[0-9A-Z]{8}")


def is_asin(value: str) -> bool:
    return _ASIN.fullmatch(value) is not None


def product_url(provider: str, provider_product_id: str) -> str | None:
    """Return the store's link for one product, when the provider has one."""
    if provider == "whole_foods" and is_asin(provider_product_id):
        return _ALM_URL.format(asin=provider_product_id)
    return None


def azure_product_url(product_id: object, slug: object, pack_code: object) -> str | None:
    if not isinstance(product_id, int) or not isinstance(slug, str) or not slug or not isinstance(pack_code, str) \
            or not pack_code:
        return None
    return (f"https://www.azurestandard.com/shop/product/{quote(slug, safe='/')}/{product_id}"
            f"?package={quote(pack_code, safe='')}")


ListName = Literal["pantry", "grocery"]
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Category = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=120)]


class IntegrationUnavailable(Exception):
    """The adapter could not complete the request; do not expose upstream details."""


class KeepListNotFound(IntegrationUnavailable):
    """The requested Google Keep checklist does not exist."""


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
    non_food: bool = Field(default=False, exclude=True)
    brand: str | None = Field(default=None, max_length=200)
    regular_price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    # Sale and Prime prices are totals for the matching quantity, e.g. 2 for 7.00.
    sale_price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    sale_quantity: int | None = Field(default=None, ge=1)
    prime_price: Decimal | None = Field(default=None, ge=0, max_digits=12, decimal_places=2)
    prime_quantity: int | None = Field(default=None, ge=1)
    product_url: str | None = Field(default=None, max_length=500)

    @model_validator(mode="after")
    def default_product_url(self):
        if self.product_url is None:
            self.product_url = product_url(self.provider, self.provider_product_id)
        return self


class KeepListTitles(BaseModel):
    pantry: Name = "Pantry List"
    grocery: Name = "Grocery List"
    mains: Name = "MealPlannerMains"


class KeepLists(KeepListTitles):
    @model_validator(mode="after")
    def distinct_titles(self):
        if len({self.pantry.casefold(), self.grocery.casefold(), self.mains.casefold()}) != 3:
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
    A retry cursor acknowledges only completed remote writes if the local
    merge is rejected and the original cursor is still current.
    """

    pantry: list[KeepItem] = Field(default_factory=list)
    grocery: list[KeepItem] = Field(default_factory=list)
    mains: list[Name] = Field(default_factory=list)
    cursor: dict[str, JsonValue] = Field(default_factory=dict)
    retry_cursor: dict[str, JsonValue] | None = None
    last_synced_at: datetime | None = None


class KeepChecklist(BaseModel):
    id: str
    title: Name


class KeepChecklistItem(BaseModel):
    id: str
    text: str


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

    def checklists(self, user_email: str) -> list[KeepChecklist]: ...

    def read_list_items(self, user_email: str, list_title: str) -> list[KeepChecklistItem]: ...

    def remove_list_items(self, user_email: str, list_title: str, items: list[KeepChecklistItem]) -> list[str]: ...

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


class _KeepRow(BaseModel):
    name: Name
    checked: bool
    local_ids: list[int] | None = None
    pending_import_removal: Literal[True] | None = Field(default=None, exclude_if=lambda value: value is None)

    def same_remote_state(self, other: _KeepRow) -> bool:
        return self.name == other.name and self.checked == other.checked


class _KeepListCursor(BaseModel):
    note_id: str
    rows: dict[str, _KeepRow] = Field(default_factory=dict)


_OTHER_KEEP_LIST: dict[ListName, ListName] = {"grocery": "pantry", "pantry": "grocery"}


def _keep_destination(source: ListName, row: _KeepRow) -> ListName:
    return _OTHER_KEEP_LIST[source] if row.checked else source


def _unchanged_local_item(item: KeepItem, local_ids: set[int] | None, last_synced_at: datetime | None) -> bool:
    if item.updated_at is None or last_synced_at is None:
        return False
    updated_at = item.updated_at.replace(tzinfo=item.updated_at.tzinfo or timezone.utc)
    synced_at = last_synced_at.replace(tzinfo=last_synced_at.tzinfo or timezone.utc)
    return updated_at <= synced_at and (
        local_ids is None or (item.ref is not None and item.ref.id in local_ids)
    )


class GKeepSyncClient:
    def __init__(self, config: MergedConfig):
        self.config = config

    def is_configured(self, user_email: str) -> bool:
        return (
            self.config.is_provider_configured("keep")
            and not self.config.dev_auth_enabled
            and self.config.keep_email.casefold() == user_email.strip().casefold()
        )

    def checklists(self, user_email: str) -> list[KeepChecklist]:
        if not self.is_configured(user_email):
            raise IntegrationUnavailable("Google Keep is not configured.")
        try:
            from .keep_worker import run_keep_checklists

            return run_keep_checklists(self.config.keep_email, self.config.keep_master_token)
        except Exception:
            raise IntegrationUnavailable("Google Keep lists could not be loaded.") from None

    def read_list_items(self, user_email: str, list_title: str) -> list[KeepChecklistItem]:
        if not self.is_configured(user_email):
            raise IntegrationUnavailable("Google Keep is not configured.")
        try:
            from .keep_worker import run_keep_list_items

            return run_keep_list_items(self.config.keep_email, self.config.keep_master_token, list_title)
        except KeepListNotFound:
            raise
        except Exception:
            raise IntegrationUnavailable("Google Keep checklist items could not be loaded.") from None

    def remove_list_items(self, user_email: str, list_title: str, items: list[KeepChecklistItem]) -> list[str]:
        if not self.is_configured(user_email):
            raise IntegrationUnavailable("Google Keep is not configured.")
        try:
            from .keep_worker import run_keep_remove_items

            return run_keep_remove_items(self.config.keep_email, self.config.keep_master_token, list_title, items)
        except KeepListNotFound:
            raise
        except Exception:
            raise IntegrationUnavailable("Google Keep checklist items could not be removed.") from None

    def sync(
        self, user_email: str, lists: KeepLists, snapshot: KeepSyncSnapshot,
    ) -> KeepSyncResult:
        if not self.is_configured(user_email):
            return KeepSyncResult(status="not_configured", message="Google Keep sync is not configured.")
        try:
            from .keep_worker import run_keep_sync

            merged = run_keep_sync(self.config.keep_email, self.config.keep_master_token, lists, snapshot)
        except Exception:
            raise IntegrationUnavailable("Google Keep sync could not be completed.") from None

        return KeepSyncResult(status="synced", message="Google Keep sync completed.", snapshot=merged)

    @staticmethod
    def _checklists(email: str, master_token: str) -> list[KeepChecklist]:
        import gkeepapi

        keep = gkeepapi.Keep()
        keep.authenticate(email, master_token)
        found = [
            KeepChecklist(id=note.id, title=title)
            for note in keep.all()
            if isinstance(note, gkeepapi.node.List)
            and not (note.trashed or note.deleted or note.archived)
            and 0 < len(title := note.title.strip()) <= 200
        ]
        counts = Counter(entry.title.casefold() for entry in found)
        return sorted(
            (entry for entry in found if counts[entry.title.casefold()] == 1),
            key=lambda entry: entry.title.casefold(),
        )

    @staticmethod
    def _open_list(email: str, master_token: str, list_title: str) -> tuple[Keep, List]:
        import gkeepapi

        keep = gkeepapi.Keep()
        keep.authenticate(email, master_token)
        title = list_title.strip().casefold()
        matches = [
            note for note in keep.all()
            if isinstance(note, gkeepapi.node.List)
            and not (note.trashed or note.deleted or note.archived)
            and note.title.strip().casefold() == title
        ]
        if not matches:
            raise KeepListNotFound("Google Keep checklist not found.")
        if len(matches) > 1:
            raise IntegrationUnavailable("More than one Google Keep list has a configured title.")
        return keep, matches[0]

    @classmethod
    def _read_list_items(cls, email: str, master_token: str, list_title: str) -> list[KeepChecklistItem]:
        _, note = cls._open_list(email, master_token, list_title)
        return [
            KeepChecklistItem(id=item.id, text=text)
            for item in note.items
            if not (item.checked or item.trashed or item.deleted)
            and 0 < len(text := item.text.strip()) <= 200
        ]

    @classmethod
    def _remove_list_items(
        cls, email: str, master_token: str, list_title: str, items: list[KeepChecklistItem],
    ) -> list[str]:
        if not items:
            return []
        keep, note = cls._open_list(email, master_token, list_title)
        expected_text = {item.id: item.text for item in items}
        removed = []
        for item in note.items:
            if expected_text.get(item.id) == item.text.strip() and not (item.checked or item.trashed or item.deleted):
                item.delete()
                removed.append(item.id)
        if removed:
            keep.sync()
        return removed

    @classmethod
    def _sync(cls, email: str, master_token: str, lists: KeepLists, snapshot: KeepSyncSnapshot) -> KeepSyncSnapshot:
        import gkeepapi

        keep = gkeepapi.Keep()
        keep.authenticate(email, master_token)
        notes = cls._match_notes(lists, keep.all(), gkeepapi.node.List)
        merged, changed = cls._merge(notes, snapshot)
        if changed:
            keep.sync()
        return merged

    @staticmethod
    def _match_notes(
        lists: KeepLists, notes: list[TopLevelNode], list_type: type[List],
    ) -> dict[str, List]:
        titles = {title.strip().casefold(): role for role, title in lists.model_dump().items()}
        if len(titles) != 3:
            raise IntegrationUnavailable("Google Keep list titles must be distinct.")
        matched = {}
        for note in notes:
            if not isinstance(note, list_type) or note.trashed or note.deleted or note.archived:
                continue
            role = titles.get(note.title.strip().casefold())
            if role is None:
                continue
            if role in matched:
                raise IntegrationUnavailable("More than one Google Keep list has a configured title.")
            matched[role] = note
        return matched

    @staticmethod
    def _merge(notes: dict[str, List], snapshot: KeepSyncSnapshot) -> tuple[KeepSyncSnapshot, bool]:
        local: dict[ListName, dict[str, KeepItem]] = {role: {} for role in _OTHER_KEEP_LIST}
        merged: dict[ListName, dict[str, KeepItem]] = {role: {} for role in _OTHER_KEEP_LIST}
        duplicates: dict[ListName, dict[str, list[KeepItem]]] = {role: {} for role in _OTHER_KEEP_LIST}
        for role, items in local.items():
            for item in getattr(snapshot, role):
                key = normalize(item.name)
                if key in items:
                    duplicates[role].setdefault(key, []).append(item)
                else:
                    items[key] = item
        cursor: dict[ListName, _KeepListCursor] = {}
        previous = snapshot.cursor.get("keep_lists")
        previous = previous if isinstance(previous, dict) else {}
        prior_cursors: dict[ListName, _KeepListCursor] = {}
        pushed_deletions: dict[ListName, set[str]] = {}
        pushed_rows: dict[ListName, set[str]] = {}
        changed = False
        remote: list[tuple[ListName, ListItem, _KeepRow, _KeepRow | None]] = []
        removed: dict[tuple[ListName, str], list[_KeepRow]] = {}
        for role in _OTHER_KEEP_LIST:
            if role not in notes:
                continue
            note = notes[role]
            old = _KeepListCursor.model_validate(previous[role]) if role in previous else None
            cursor[role] = _KeepListCursor(note_id=note.id)
            prior = old.rows if old and old.note_id == note.id else {}
            if old and old.note_id == note.id:
                prior_cursors[role] = old
            present = set()
            for item in note.items:
                if item.trashed:
                    continue
                name = item.text.strip()
                if not name or len(name) > 200:
                    continue
                present.add(item.id)
                row = _KeepRow(name=name, checked=item.checked)
                remote.append((role, item, row, prior.get(item.id)))
            for item_id, row in prior.items():
                if not row.checked and not row.pending_import_removal and item_id not in present:
                    removed.setdefault((role, normalize(row.name)), []).append(row)

        observed = {(_keep_destination(role, row), normalize(row.name)) for role, _, row, _ in remote}
        for destination, key in removed.keys() - observed:
            prior_rows = removed[destination, key]
            local_ids = (
                {item_id for row in prior_rows for item_id in (row.local_ids or [])}
                if all(row.local_ids is not None for row in prior_rows) else None
            )
            entries = [local[destination].pop(key)] if key in local[destination] else []
            entries.extend(duplicates[destination].pop(key, []))
            survivors = [
                item for item in entries if not _unchanged_local_item(item, local_ids, snapshot.last_synced_at)
            ]
            if survivors:
                local[destination][key], *extras = survivors
                if extras:
                    duplicates[destination][key] = extras

        for role, item, row, prior in sorted(
            remote, key=lambda entry: entry[3] is None or entry[2].same_remote_state(entry[3]),
        ):
            destination = _keep_destination(role, row)
            other = _OTHER_KEEP_LIST[destination]
            key = normalize(row.name)
            if key in merged[destination]:
                cursor[role].rows[item.id] = row
                continue

            if prior is not None and row.same_remote_state(prior) and key not in local[destination]:
                if key in local[other] and (other, key) not in observed and key not in merged[other]:
                    item.checked = not row.checked
                    row.checked = item.checked
                    destination = other
                    pushed_rows.setdefault(role, set()).add(item.id)
                    changed = True
                else:
                    item.delete()
                    if not row.checked:
                        pushed_deletions.setdefault(role, set()).add(key)
                    changed = True
                    continue

            entry = None
            if prior and not row.same_remote_state(prior):
                entry = local[_keep_destination(role, prior)].pop(normalize(prior.name), None)
            if entry is None and row.checked and prior is None and (role, key) not in observed:
                entry = local[role].pop(key, None)
            existing = local[destination].pop(key, None)
            entry = existing or entry or KeepItem(name=row.name)
            merged[destination][key] = entry.model_copy(update={"name": row.name})
            cursor[role].rows[item.id] = row

        for role, items in local.items():
            for key, item in items.items():
                if key in merged[role]:
                    continue
                merged[role][key] = item
                if role in notes:
                    remote_item = notes[role].add(item.name)
                    cursor[role].rows[remote_item.id] = _KeepRow(name=item.name, checked=False)
                    pushed_rows.setdefault(role, set()).add(remote_item.id)
                    changed = True

        for role, state in cursor.items():
            for row in state.rows.values():
                destination = _keep_destination(role, row)
                key = normalize(row.name)
                entries = [merged[destination][key], *duplicates[destination].get(key, [])]
                if all(item.ref and item.ref.list_name == destination for item in entries):
                    row.local_ids = [item.ref.id for item in entries]

        retry_cursor = None
        if pushed_deletions or pushed_rows:
            retry_lists = dict(previous)
            for role in pushed_deletions.keys() | pushed_rows.keys():
                state = cursor[role]
                prior = prior_cursors.get(role) or _KeepListCursor(note_id=state.note_id)
                deleted_keys = pushed_deletions.get(role, set())
                rows = {
                    item_id: row for item_id, row in prior.rows.items()
                    if row.checked or normalize(row.name) not in deleted_keys
                }
                rows.update({item_id: state.rows[item_id] for item_id in pushed_rows.get(role, set())})
                retry_lists[role] = _KeepListCursor(note_id=state.note_id, rows=rows).model_dump()
            retry_cursor = {**snapshot.cursor, "keep_lists": retry_lists}

        mains = snapshot.mains
        if "mains" in notes:
            mains = list({
                normalize(name): name
                for item in notes["mains"].items
                if not item.trashed and not item.checked and (name := item.text.strip()) and len(name) <= 200
            }.values())
        return KeepSyncSnapshot(
            pantry=[*merged["pantry"].values(), *(item for group in duplicates["pantry"].values() for item in group)],
            grocery=[*merged["grocery"].values(), *(item for group in duplicates["grocery"].values() for item in group)],
            mains=mains,
            cursor={"keep_lists": {role: state.model_dump() for role, state in cursor.items()}},
            retry_cursor=retry_cursor,
        ), changed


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
        "whole_foods": StubGroceryProvider("whole_foods"),
    }


def get_keep_client() -> KeepSyncClient:
    from .app_settings import get_merged_config

    return GKeepSyncClient(get_merged_config())


def get_recipe_provider() -> RecipeProvider:
    return StubRecipeProvider()


def get_llm_provider() -> LLMProvider:
    return StubLLMProvider()
