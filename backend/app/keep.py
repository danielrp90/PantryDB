from datetime import datetime, timezone
from typing import Literal

import gkeepapi
from fastapi import APIRouter, HTTPException
from gkeepapi import exception, node
from pydantic import BaseModel, Field, TypeAdapter, ValidationError, model_validator
from requests import RequestException
from sqlalchemy import select

from .auth import CurrentUser
from .db import DB, settings
from .items import ItemIn, Name, normalize, owned_items, transfer
from .models import GroceryItem, PantryItem, SyncState, User

router = APIRouter(prefix="/sync/keep", tags=["Google Keep"], responses={401: {"description": "No valid session"}})
LIST_TYPES = {"pantry": PantryItem, "grocery": GroceryItem}


class KeepLists(BaseModel):
    pantry: Name = "Pantry List"
    grocery: Name = "Grocery List"
    mains: Name = "MealPlannerMains"

    @model_validator(mode="after")
    def distinct_titles(self):
        if len({self.pantry, self.grocery, self.mains}) != 3:
            raise ValueError("Use a different title for each Google Keep list.")
        return self


class MainsIn(BaseModel):
    names: list[Name] = Field(max_length=100)


class KeepConfig(BaseModel):
    configured: bool
    lists: KeepLists
    mains: list[str]
    last_synced_at: datetime | None


class KeepResult(BaseModel):
    status: Literal["synced", "not_configured"]
    message: str
    last_synced_at: datetime | None = None


class KeepSyncError(Exception):
    pass


def available(user: User) -> bool:
    return bool(
        settings.keep_email and settings.keep_master_token
        and settings.keep_email.lower() == user.email.lower()
    )


def configuration(user, state):
    return {
        "configured": available(user),
        "lists": state.lists if state else KeepLists().model_dump(),
        "mains": [item["name"] for item in state.mains] if state else [],
        "last_synced_at": state.last_synced_at if state else None,
    }


def get_state(db: DB, user_id: int):
    db.execute(select(User.id).where(User.id == user_id).with_for_update()).scalar_one()
    state = db.get(SyncState, user_id)
    if state is None:
        state = SyncState(user_id=user_id, lists=KeepLists().model_dump(), snapshot={}, mains=[])
        db.add(state)
    return state


def utc(value):
    return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


def find_note(keep, title):
    matches = [note for note in keep.all() if note.title == title and not note.trashed]
    if len(matches) > 1 or (matches and not isinstance(matches[0], node.List)):
        raise KeepSyncError(f'Keep needs exactly one checklist titled "{title}". Rename duplicate or non-checklist notes.')
    return matches[0] if matches else keep.createList(title)


def live_entries(note):
    return {entry.id: entry for entry in note.items if not entry.deleted and entry.text.strip()}


def item_text(item):
    return item.name if item.category == "Uncategorized" else f"{item.category} | {item.name}"


def parse_entry(entry):
    try:
        category, divider, name = entry.text.partition(" | ")
        return ItemIn(name=name, category=category) if divider else ItemIn(name=category)
    except ValidationError as exc:
        raise KeepSyncError("A Keep entry is invalid or too long to import. Shorten its name or category.") from exc


def parse_main(entry):
    try:
        return TypeAdapter(Name).validate_python(entry.text)
    except ValidationError as exc:
        raise KeepSyncError("A meal main in Keep is too long. Shorten it before syncing.") from exc


def merge_inventory(db, user_id, notes, snapshot):
    bindings = {}
    for key, model in LIST_TYPES.items():
        other = GroceryItem if model is PantryItem else PantryItem
        note = notes[key]
        previous = snapshot.get(key, {})
        pairs = previous.get("pairs", {}) if note.id == previous.get("note") else {}
        local = {
            item.id: item for item in db.scalars(owned_items(model, user_id).order_by(model.id).with_for_update())
        }
        remote = live_entries(note)
        paired = {}
        for remote_id, prior in pairs.items():
            entry = remote.pop(remote_id, None)
            item = local.pop(prior["local_id"], None)
            if entry is None:
                if item and utc(item.updated_at).isoformat() == prior["local_time"]:
                    db.delete(item)
                continue
            remote_time = utc(entry.timestamps.updated)
            if item is None:
                if entry.checked or remote_time.isoformat() == prior["remote_time"]:
                    entry.delete()
                else:
                    remote[remote_id] = entry
                continue
            if entry.checked:
                transfer(db, item, other)
                entry.delete()
                continue
            if remote_time.isoformat() != prior["remote_time"] and remote_time >= utc(item.updated_at):
                payload = parse_entry(entry)
                if normalize(payload.name) != item.simple_id:
                    item.product_id = item.price = item.size = item.unit_price = None
                item.name, item.simple_id, item.category = payload.name, normalize(payload.name), payload.category
            paired[remote_id] = (entry, item)
        for remote_id, entry in remote.items():
            payload = parse_entry(entry)
            simple_id = normalize(payload.name)
            item_id = next((item_id for item_id, item in local.items() if item.simple_id == simple_id), None)
            item = local.pop(item_id, None)
            if entry.checked:
                if item:
                    transfer(db, item, other)
                else:
                    db.add(other(user_id=user_id, name=payload.name, category=payload.category, simple_id=simple_id))
                entry.delete()
                continue
            if item is None:
                item = model(user_id=user_id, name=payload.name, category=payload.category, simple_id=simple_id)
                db.add(item)
            elif item.category == "Uncategorized" and payload.category != "Uncategorized":
                item.category = payload.category
            paired[remote_id] = (entry, item)
        bindings[key] = paired

    db.flush()
    for key, model in LIST_TYPES.items():
        paired = bindings[key]
        matched = {item.id for _, item in paired.values()}
        for entry, item in paired.values():
            desired = item_text(item)
            if entry.text != desired:
                entry.text = desired
        for item in db.scalars(owned_items(model, user_id).order_by(model.category, model.simple_id, model.id)):
            if item.id not in matched:
                entry = notes[key].add(item_text(item), False)
                paired[entry.id] = (entry, item)
        groups = {
            entry.id: (item.category.lower(), item.simple_id) for entry, item in paired.values()
        }

        def sort_key(entry):
            return groups.get(entry.id, ("", ""))

        entries = notes[key].items
        if entries != sorted(entries, key=sort_key):
            notes[key].sort_items(key=sort_key)
    return bindings


def merge_mains(note, state):
    local = {normalize(item["name"]): item for item in state.mains}
    remote = live_entries(note)
    prior = state.snapshot.get("mains", {})
    previous = prior.get("pairs", {}) if note.id == prior.get("note") else {}
    for remote_id, old in previous.items():
        entry = remote.pop(remote_id, None)
        current = local.get(old["key"])
        if entry is None or entry.checked:
            if current and current["local_time"] == old["local_time"]:
                del local[old["key"]]
            if entry:
                entry.delete()
        elif current is None and utc(entry.timestamps.updated).isoformat() == old["remote_time"]:
            entry.delete()
        else:
            if current:
                remote_time = utc(entry.timestamps.updated)
                if (remote_time.isoformat() != old["remote_time"]
                        and remote_time >= datetime.fromisoformat(current["local_time"])):
                    del local[old["key"]]
                else:
                    if entry.text != current["name"]:
                        entry.text = current["name"]
            remote[remote_id] = entry

    paired = {}
    now = datetime.now(timezone.utc).isoformat()
    for entry in remote.values():
        if entry.checked:
            entry.delete()
            continue
        name = parse_main(entry)
        key = normalize(name)
        local.setdefault(key, {"name": name, "local_time": now})
        if key in paired:
            entry.delete()
            continue
        paired[key] = entry
    for key, item in local.items():
        if key not in paired:
            paired[key] = note.add(item["name"], False)
        elif paired[key].text != item["name"]:
            paired[key].text = item["name"]
    state.mains = list(local.values())
    return {
        entry.id: {"key": key, "local_time": local[key]["local_time"], "remote_time": utc(entry.timestamps.updated).isoformat()}
        for key, entry in paired.items()
    }


def sync_lists(keep, db, user_id, state):
    notes = {key: find_note(keep, title) for key, title in state.lists.items()}
    bindings = merge_inventory(db, user_id, notes, state.snapshot)
    mains = merge_mains(notes["mains"], state)
    keep.sync()
    state.snapshot = {
        key: {"note": notes[key].id, "pairs": {
            entry.id: {
                "local_id": item.id, "local_time": utc(item.updated_at).isoformat(),
                "remote_time": utc(entry.timestamps.updated).isoformat(),
            } for entry, item in pairs.values()
        }} for key, pairs in bindings.items()
    } | {"mains": {"note": notes["mains"].id, "pairs": mains}}
    state.last_synced_at = datetime.now(timezone.utc)


@router.get("/config", response_model=KeepConfig, summary="Get Keep configuration and sync status")
def read_config(db: DB, user: CurrentUser):
    return configuration(user, db.get(SyncState, user.id))


@router.put("/config", response_model=KeepConfig, summary="Set the three Google Keep list titles")
def write_config(payload: KeepLists, db: DB, user: CurrentUser):
    state = get_state(db, user.id)
    state.snapshot = {
        key: value for key, value in state.snapshot.items() if state.lists.get(key) == getattr(payload, key)
    }
    state.lists = payload.model_dump()
    db.commit()
    return configuration(user, state)


@router.put("/mains", response_model=KeepConfig, summary="Replace the local MealPlannerMains list")
def set_mains(payload: MainsIn, db: DB, user: CurrentUser):
    state = get_state(db, user.id)
    existing = {normalize(item["name"]): item for item in state.mains}
    now = datetime.now(timezone.utc).isoformat()
    entries = {normalize(name): name for name in payload.names}
    state.mains = [
        existing[key] if key in existing and existing[key]["name"] == name else {"name": name, "local_time": now}
        for key, name in entries.items()
    ]
    db.commit()
    return configuration(user, state)


@router.post("/run", response_model=KeepResult, summary="Run bidirectional Google Keep sync",
             responses={409: {"description": "Keep checklist titles or entries need attention"},
                        502: {"description": "Google Keep authentication or sync failed"}})
def run_sync(db: DB, user: CurrentUser):
    if not available(user):
        return {
            "status": "not_configured",
            "message": "Google Keep sync requires a local Keep email and master token for this signed-in account.",
        }
    state = get_state(db, user.id)
    keep = gkeepapi.Keep()
    try:
        keep.authenticate(settings.keep_email, settings.keep_master_token)
        sync_lists(keep, db, user.id, state)
    except KeepSyncError as exc:
        raise HTTPException(409, str(exc)) from exc
    except (exception.KeepException, exception.APIException, RequestException) as exc:
        raise HTTPException(502, "Google Keep sync failed. Check local credentials or try again later.") from exc
    db.commit()
    return {"status": "synced", "message": "Google Keep lists synced.", "last_synced_at": state.last_synced_at}
