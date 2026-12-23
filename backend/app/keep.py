from datetime import datetime, timezone
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select

from .auth import CurrentUser
from .db import DB
from .integrations import (
    IntegrationUnavailable, KeepItem, KeepItemRef, KeepLists, KeepSyncClient,
    KeepSyncSnapshot, Name, get_keep_client,
)
from .items import normalize, owned_items, transfer
from .models import GroceryItem, PantryItem, SyncState, User

router = APIRouter(prefix="/sync/keep", tags=["Google Keep"], responses={401: {"description": "No valid session"}})
KeepAdapter = Annotated[KeepSyncClient, Depends(get_keep_client)]
LIST_TYPES = {"pantry": PantryItem, "grocery": GroceryItem}


class MainsIn(BaseModel):
    names: list[Name] = Field(max_length=100)


class KeepConfig(BaseModel):
    configured: bool
    lists: KeepLists
    mains: list[str]
    last_synced_at: datetime | None


class KeepRunOut(BaseModel):
    status: Literal["synced", "not_configured"]
    message: str
    last_synced_at: datetime | None = None


def configuration(user: User, state: SyncState | None, adapter: KeepAdapter):
    return KeepConfig(
        configured=adapter.is_configured(user.email),
        lists=KeepLists.model_validate(state.lists) if state else KeepLists(),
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


def get_local_items(db: DB, user_id: int):
    return {
        (list_name, item.id): item
        for list_name, model in LIST_TYPES.items()
        for item in db.scalars(owned_items(model, user_id).order_by(model.id).with_for_update())
    }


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
             responses={502: {"description": "Google Keep sync failed"}})
def run_sync(db: DB, user: CurrentUser, adapter: KeepAdapter):
    if not adapter.is_configured(user.email):
        return KeepRunOut(status="not_configured", message="Google Keep sync is not configured for this account.")

    state = get_state(db, user.id)
    items = get_local_items(db, user.id)
    snapshot = KeepSyncSnapshot(mains=state.mains, cursor=state.snapshot, last_synced_at=state.last_synced_at)
    for (list_name, item_id), item in items.items():
        getattr(snapshot, list_name).append(KeepItem(
            ref=KeepItemRef(list_name=list_name, id=item_id), name=item.name, category=item.category,
            updated_at=item.updated_at,
        ))
    try:
        result = adapter.sync(user.email, KeepLists.model_validate(state.lists), snapshot)
        if result.snapshot is None:
            return KeepRunOut(status=result.status, message=result.message)
        apply_snapshot(db, user.id, items, result.snapshot)
    except IntegrationUnavailable as exc:
        raise HTTPException(502, "Google Keep sync failed. Try again or check the adapter configuration.") from exc

    state.mains = result.snapshot.mains
    state.snapshot = result.snapshot.cursor
    state.last_synced_at = datetime.now(timezone.utc)
    db.commit()
    return KeepRunOut(status=result.status, message=result.message, last_synced_at=state.last_synced_at)
