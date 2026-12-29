from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from threading import Lock
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import select

from .app_settings import get_merged_config
from .auth import CurrentUser
from .db import DB
from .integrations import (
    GKeepSyncClient, IntegrationUnavailable, KeepChecklist, KeepItem, KeepItemRef, KeepLists, KeepListTitles,
    KeepSyncClient, KeepSyncSnapshot, Name, get_keep_client,
)
from .items import normalize, owned_items, transfer
from .models import GroceryItem, PantryItem, SyncState, User

router = APIRouter(prefix="/sync/keep", tags=["Google Keep"], responses={401: {"description": "No valid session"}})
KeepAdapter = Annotated[KeepSyncClient, Depends(get_keep_client)]
LIST_TYPES = {"pantry": PantryItem, "grocery": GroceryItem}
# Per process: the backend runs a single Uvicorn worker.
SYNCING: set[int] = set()
SYNCING_LOCK = Lock()


@contextmanager
def exclusive_sync(user_id: int) -> Iterator[None]:
    with SYNCING_LOCK:
        if user_id in SYNCING:
            raise HTTPException(409, "A list sync or import is already running. Try again shortly.")
        SYNCING.add(user_id)
    try:
        yield
    finally:
        with SYNCING_LOCK:
            SYNCING.discard(user_id)


def configured_keep_client(db: DB) -> KeepSyncClient:
    return GKeepSyncClient(get_merged_config(db, allow_unavailable=True))


class MainsIn(BaseModel):
    names: list[Name] = Field(max_length=100)


class KeepConfig(BaseModel):
    configured: bool
    lists: KeepListTitles
    mains: list[str]
    last_synced_at: datetime | None


class KeepRunOut(BaseModel):
    status: Literal["synced", "not_configured"]
    message: str
    last_synced_at: datetime | None = None


class KeepChecklistsOut(BaseModel):
    lists: list[KeepChecklist]


def configuration(user: User, state: SyncState | None, adapter: KeepAdapter):
    return KeepConfig(
        configured=adapter.is_configured(user.email),
        lists=KeepListTitles.model_validate(state.lists) if state else KeepListTitles(),
        mains=state.mains if state else [],
        last_synced_at=state.last_synced_at if state else None,
    )


def get_state(db: DB, user_id: int):
    db.execute(select(User.id).where(User.id == user_id).with_for_update()).scalar_one()
    state = db.get(SyncState, user_id)
    if state is None:
        state = SyncState(user_id=user_id, lists=KeepLists().model_dump(), snapshot={}, mains=[])
        db.add(state)
    return state


def get_local_items(db: DB, user_id: int, *, lock: bool = False):
    queries = {role: owned_items(model, user_id).order_by(model.id) for role, model in LIST_TYPES.items()}
    return {
        (list_name, item.id): item
        for list_name, query in queries.items()
        for item in db.scalars(query.with_for_update() if lock else query)
    }


def local_snapshot(state: SyncState | None, items: dict) -> KeepSyncSnapshot:
    snapshot = KeepSyncSnapshot(
        mains=state.mains, cursor=state.snapshot, last_synced_at=state.last_synced_at,
    ) if state else KeepSyncSnapshot()
    for (list_name, item_id), item in items.items():
        getattr(snapshot, list_name).append(KeepItem(
            ref=KeepItemRef(list_name=list_name, id=item_id), name=item.name, category=item.category,
            updated_at=item.updated_at,
        ))
    return snapshot


def apply_snapshot(db: DB, user_id: int, items: dict, snapshot: KeepSyncSnapshot):
    seen = set()
    for destination, model in LIST_TYPES.items():
        for entry in getattr(snapshot, destination):
            if entry.ref:
                key = (entry.ref.list_name, entry.ref.id)
                if key not in items or key in seen:
                    raise IntegrationUnavailable("Keep returned an invalid inventory reference.")
                seen.add(key)
                item = items[key]
                if destination != entry.ref.list_name:
                    item = transfer(db, item, model)
                if item.simple_id != normalize(entry.name):
                    item.product_id = item.price = item.size = item.unit_price = None
            else:
                item = model(user_id=user_id)
                db.add(item)
            item.name, item.category, item.simple_id = entry.name, entry.category, normalize(entry.name)
    for key, item in items.items():
        if key not in seen:
            db.delete(item)


@router.get("/config", response_model=KeepConfig, summary="Get Keep configuration and sync status")
def read_config(db: DB, user: CurrentUser, adapter: KeepAdapter):
    return configuration(user, db.get(SyncState, user.id), adapter)


@router.get("/lists", response_model=KeepChecklistsOut, summary="List Google Keep checklist titles",
            responses={502: {"description": "Google Keep is not configured or could not be reached"}})
def read_checklists(db: DB, user: CurrentUser, adapter: KeepAdapter):
    email = user.email
    db.rollback()
    if not adapter.is_configured(email):
        raise HTTPException(502, "Google Keep is not configured for this account.")
    try:
        return KeepChecklistsOut(lists=adapter.checklists(email))
    except IntegrationUnavailable as exc:
        raise HTTPException(502, "Could not load Google Keep lists. Try again or check the adapter configuration.") from exc


@router.put("/config", response_model=KeepConfig, summary="Set the three Google Keep list titles")
def write_config(payload: KeepLists, db: DB, user: CurrentUser, adapter: KeepAdapter):
    state = get_state(db, user.id)
    if state.lists != payload.model_dump():
        state.snapshot = {}
        state.last_synced_at = None
    state.lists = payload.model_dump()
    db.commit()
    return configuration(user, state, adapter)


@router.put("/mains", response_model=KeepConfig, summary="Replace the local MealPlannerMains list")
def set_mains(payload: MainsIn, db: DB, user: CurrentUser, adapter: KeepAdapter):
    state = get_state(db, user.id)
    state.mains = list({normalize(name): name for name in payload.names}.values())
    db.commit()
    return configuration(user, state, adapter)


@router.post("/run", response_model=KeepRunOut, summary="Run bidirectional Google Keep sync",
             responses={409: {"description": "Sync or import already running, local data changed, or conflicting titles"},
                        502: {"description": "Google Keep sync failed"}})
def run_sync(db: DB, user: CurrentUser, adapter: KeepAdapter):
    with exclusive_sync(user.id):
        return sync_keep(db, user.id, user.email, adapter)


def sync_keep(db: DB, user_id: int, email: str, adapter: KeepAdapter) -> KeepRunOut:
    if not adapter.is_configured(email):
        return KeepRunOut(status="not_configured", message="Google Keep sync is not configured for this account.")

    state = db.get(SyncState, user_id)
    try:
        lists = KeepLists.model_validate(state.lists) if state else KeepLists()
    except ValidationError:
        raise HTTPException(409, "Set distinct Google Keep list titles in Settings before syncing.") from None
    snapshot = local_snapshot(state, get_local_items(db, user_id))
    db.rollback()

    try:
        result = adapter.sync(email, lists, snapshot.model_copy(deep=True))
        if result.snapshot is None:
            return KeepRunOut(status=result.status, message=result.message)
        state = get_state(db, user_id)
        items = get_local_items(db, user_id, lock=True)
        same_cursor = (
            state.lists == lists.model_dump()
            and state.snapshot == snapshot.cursor
            and state.last_synced_at == snapshot.last_synced_at
        )
        if not same_cursor or local_snapshot(state, items) != snapshot:
            if same_cursor and result.snapshot.retry_cursor is not None:
                state.snapshot = result.snapshot.retry_cursor
                db.commit()
            raise HTTPException(409, "Local lists changed during Google Keep sync. Try syncing again.")
        apply_snapshot(db, user_id, items, result.snapshot)
    except IntegrationUnavailable as exc:
        raise HTTPException(502, "Google Keep sync failed. Try again or check the adapter configuration.") from exc

    state.mains = result.snapshot.mains
    state.snapshot = result.snapshot.cursor
    state.last_synced_at = datetime.now(timezone.utc)
    db.commit()
    return KeepRunOut(status=result.status, message=result.message, last_synced_at=state.last_synced_at)
