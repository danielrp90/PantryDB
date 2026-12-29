from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import hmac
from typing import Annotated, Literal
from urllib.parse import quote, urlencode

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Request as ApiRequest, Response
from fastapi.responses import RedirectResponse
from httpx import Client, HTTPError, InvalidURL
import jwt
from pydantic import BaseModel, Field, StringConstraints
from sqlalchemy import select

from .app_settings import MergedConfig, decrypt_value, encrypt_value, get_merged_config
from .auth import CurrentUser
from .db import DB, settings
from .integrations import IntegrationUnavailable, KeepListNotFound, KeepListTitles, Name
from .items import transfer
from .keep import KeepAdapter, exclusive_sync, get_local_items
from .models import GoogleTasksConnection, GroceryItem, PantryItem, SyncState, User
from .normalization import normalize

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
API_URL = "https://tasks.googleapis.com/tasks/v1"
SCOPE = "https://www.googleapis.com/auth/tasks"
TIMEOUT = 10.0
MAX_PAGES = 100
STATE_AGE = timedelta(minutes=10)

router = APIRouter(prefix="/sync/tasks", tags=["Google Tasks"], responses={401: {"description": "No valid session"}})
UNAVAILABLE = {502: {"description": "Google Tasks is not connected or could not be reached"}}


@contextmanager
def google_errors() -> Iterator[None]:
    try:
        yield
    except (HTTPError, InvalidURL, KeyError, TypeError, ValueError, AttributeError):
        raise IntegrationUnavailable("Google Tasks request failed.") from None


def request_token(client: Client, config: MergedConfig, **grant: str) -> dict:
    with google_errors():
        response = client.post(TOKEN_URL, data={
            "client_id": config.google_client_id, "client_secret": config.google_client_secret, **grant,
        })
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload.get("access_token"), str):
            raise ValueError("Missing access token.")
        return payload


class TasksApi:
    def __init__(self, client: Client, access_token: str):
        self.client = client
        self.headers = {"Authorization": f"Bearer {access_token}"}

    def _send(self, method: str, path: str, **kwargs) -> dict:
        with google_errors():
            response = self.client.request(method, API_URL + path, headers=self.headers, **kwargs)
            response.raise_for_status()
            return response.json() if response.content else {}

    def _pages(self, path: str, **params) -> list[dict]:
        found, params = [], {"maxResults": 100, **params}
        for _ in range(MAX_PAGES):
            page = self._send("GET", path, params=params)
            with google_errors():
                found.extend(
                    {**entry, "id": str(entry["id"]), "title": str(entry.get("title") or "")}
                    for entry in page.get("items", [])
                )
            if not page.get("nextPageToken"):
                return found
            params["pageToken"] = page["nextPageToken"]
        raise IntegrationUnavailable("Google Tasks returned too many pages.")

    def lists(self) -> list[dict]:
        return self._pages("/users/@me/lists")

    def tasks(self, tasklist_id: str) -> list[dict]:
        # Tasks completed in Google's own apps are only returned with showHidden.
        return self._pages(
            f"/lists/{quote(tasklist_id, safe='')}/tasks",
            showCompleted="true", showHidden="true", showDeleted="true",
        )

    def insert(self, tasklist_id: str, title: str) -> str:
        created = self._send("POST", f"/lists/{quote(tasklist_id, safe='')}/tasks", json={"title": title})
        with google_errors():
            return str(created["id"])

    def patch(self, tasklist_id: str, task_id: str, changes: dict) -> None:
        self._send("PATCH", self._task(tasklist_id, task_id), json=changes)

    def delete(self, tasklist_id: str, task_id: str) -> None:
        self._send("DELETE", self._task(tasklist_id, task_id))

    @staticmethod
    def _task(tasklist_id: str, task_id: str) -> str:
        return f"/lists/{quote(tasklist_id, safe='')}/tasks/{quote(task_id, safe='')}"


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def _completed_before(task: dict, created_at: datetime) -> bool:
    try:
        return _aware(datetime.fromisoformat(task["completed"])) < _aware(created_at)
    except (KeyError, TypeError, ValueError):
        return False


def plan_sync(tasks: list[dict], prior: dict, grocery: dict, pantry: dict):
    """Merge remote tasks with local lists without touching either.

    `grocery` maps item ID to (name, created_at), `pantry` maps item ID to name,
    and `prior` is the last synced state by task ID. Returns the new state, the
    local changes, and the Google Tasks writes still to be made.
    """
    names = {ref: name for ref, (name, _) in grocery.items()}
    pantry_refs = {normalize(name): ref for ref, name in pantry.items()}
    entries: dict[str, dict] = {}
    local: list[tuple] = []
    remote: list[tuple] = []
    linked: dict[str, object] = {}

    def matching(key):
        return [ref for ref, name in names.items() if normalize(name) == key]

    def add(title):
        ref = f"new:{len(local)}"
        names[ref] = title
        local.append(("add_grocery", ref, title))
        return ref

    def stocked_as(key, old):
        """The pantry name a reopened task's stock is under, allowing for a rename since it was completed."""
        for name in (key, normalize(old["name"])):
            if pantry_refs.get(name) is not None and (name == key or name not in active):
                return name
        return None

    present, readable = set(), []
    for task in tasks:
        if task.get("deleted"):
            continue
        present.add(task["id"])
        title = task["title"].strip()
        if 0 < len(title) <= 200:
            readable.append({**task, "title": title})
        elif task["id"] in prior:
            entries[task["id"]] = prior[task["id"]]
    active = {normalize(task["title"]) for task in readable if task.get("status") != "completed"}

    for task_id, old in prior.items():
        if task_id not in present and old["status"] == "needsAction" and normalize(old["title"]) not in active:
            for ref in old["item_ids"]:
                if ref in names and normalize(names[ref]) == normalize(old["name"]):
                    del names[ref]
                    local.append(("drop", ref))

    # Rows still claimed by an open task under its own title: another task's rename must not take them.
    held = set()
    for task in readable:
        old = prior.get(task["id"])
        if task.get("status") != "completed" and old and old["status"] == "needsAction" and old["title"] == task["title"]:
            held.update([ref for ref in old["item_ids"] if ref in names][:1])

    def retitle(old, title):
        """Carry a Google rename over to the task's rows, returning the main one unless another task holds it."""
        refs = [ref for ref in old["item_ids"] if ref in names]
        if not refs or refs[0] in held:
            return None
        held.add(refs[0])
        for ref in [refs[0], *(ref for ref in refs[1:] if normalize(names[ref]) == normalize(old["name"]))]:
            if names[ref] != title:
                names[ref] = title
                local.append(("rename", ref, title))
        return refs[0]

    for task in (task for task in readable if task.get("status") == "completed"):
        task_id, title = task["id"], task["title"]
        key, old = normalize(title), prior.get(task_id)
        entries[task_id] = {"title": title, "name": title, "status": "completed", "item_ids": []}
        if key in active or (old and old["status"] == "completed"):
            continue
        renamed = bool(old) and old["title"] != title
        main = retitle(old, title) if renamed else None
        targets = matching(key)
        if old is None:
            # A completion older than the local entry must not check off a new need.
            needed = bool(targets)
            targets = [ref for ref in targets if not _completed_before(task, grocery[ref][1])]
            if needed and not targets:
                continue
        else:
            refs = [main] if renamed else old["item_ids"][:1]
            targets += [ref for ref in refs if ref in names and ref not in targets]
        for ref in targets:
            bought = normalize(names.pop(ref))
            local.append(("drop" if bought in pantry_refs else "to_pantry", ref))
            pantry_refs.setdefault(bought, None)
        if not targets and key not in pantry_refs:
            pantry_refs[key] = None
            local.append(("add_pantry", title))

    for task in (task for task in readable if task.get("status") != "completed"):
        task_id, title = task["id"], task["title"]
        key, old = normalize(title), prior.get(task_id)
        item = next((ref for ref in old["item_ids"] if ref in names), None) if old else None
        matches = matching(key)
        if old and old["status"] == "needsAction" and old["title"] == title:
            if item is not None:
                ref = item
                if names[item] != old["name"]:
                    remote.append(("rename", task_id, names[item], [ref for ref in matching(normalize(names[item])) if isinstance(ref, int)]))
            elif matches:
                ref = matches[0]
            elif not old["item_ids"]:
                ref = add(title)
            elif key in pantry_refs:
                remote.append(("complete", task_id, title, []))
                entries[task_id] = old
                continue
            else:
                remote.append(("delete", task_id, title, []))
                entries[task_id] = old
                continue
        elif old and old["status"] == "needsAction" and (renamed := retitle(old, title)) is not None:
            ref = renamed
        elif matches:
            ref = matches[0]
        elif old and old["status"] == "completed" and (stocked := stocked_as(key, old)) is not None:
            ref = f"new:{len(local)}"
            names[ref] = pantry[pantry_refs[stocked]]
            local.append(("to_grocery", ref, pantry_refs.pop(stocked)))
            if stocked != key:
                names[ref] = title
                local.append(("rename", ref, title))
        else:
            ref = add(title)
        linked[task_id] = ref
        entries[task_id] = {"title": title, "status": "needsAction"}

    def rows(primary):
        return [primary, *(ref for ref in matching(normalize(names[primary])) if ref != primary)]

    for task_id, primary in linked.items():
        entries[task_id] |= {"name": names[primary], "item_ids": rows(primary)}
    covered = {normalize(names[ref]) for ref in linked.values()} | active
    for ref, name in names.items():
        if normalize(name) not in covered:
            covered.add(normalize(name))
            remote.append(("insert", None, name, rows(ref)))
    return entries, local, remote


def push_changes(api: TasksApi, tasklist_id: str, changes: list[tuple], entries: dict, pushed: dict) -> None:
    """Write to Google Tasks, recording each completed write in `pushed`."""
    for action, task_id, title, refs in changes:
        entry = {"title": title, "name": title, "status": "needsAction", "item_ids": refs}
        if action == "insert":
            task_id = api.insert(tasklist_id, title)
        elif action == "rename":
            api.patch(tasklist_id, task_id, {"title": title})
        elif action == "complete":
            api.patch(tasklist_id, task_id, {"status": "completed"})
            entry["status"] = "completed"
        else:
            api.delete(tasklist_id, task_id)
            entry = None
            entries.pop(task_id, None)
        pushed[task_id] = entry
        if entry:
            entries[task_id] = entry


def apply_changes(db: DB, user_id: int, items: dict, changes: list[tuple], entries: dict) -> None:
    created = {}
    for action, *args in changes:
        if action == "add_grocery":
            ref, name = args
            created[ref] = GroceryItem(user_id=user_id, name=name, simple_id=normalize(name))
            db.add(created[ref])
        elif action == "add_pantry":
            db.add(PantryItem(user_id=user_id, name=args[0], simple_id=normalize(args[0])))
        elif action == "to_grocery":
            ref, item_id = args
            created[ref] = transfer(db, items["pantry", item_id], GroceryItem)
        elif action == "to_pantry":
            transfer(db, items["grocery", args[0]], PantryItem)
        elif action == "drop":
            db.delete(items["grocery", args[0]])
        else:
            ref, name = args
            item = created[ref] if ref in created else items["grocery", ref]
            if item.simple_id != normalize(name):
                item.product_id = item.price = item.size = item.unit_price = None
            item.name, item.simple_id = name, normalize(name)
    db.flush()
    for entry in entries.values():
        entry["item_ids"] = [created[ref].id if ref in created else ref for ref in entry["item_ids"]]


def local_state(items: dict) -> dict:
    return {key: (item.name, item.updated_at) for key, item in items.items()}


def lock_connection(db: DB, user_id: int) -> GoogleTasksConnection | None:
    db.execute(select(User.id).where(User.id == user_id).with_for_update()).scalar_one()
    return db.get(GoogleTasksConnection, user_id, populate_existing=True)


def stored_token(connection: GoogleTasksConnection | None) -> str:
    if connection is None:
        return ""
    try:
        return decrypt_value(connection.refresh_token)
    except (InvalidToken, UnicodeError):
        return ""


@contextmanager
def tasks_api(config: MergedConfig, refresh_token: str) -> Iterator[TasksApi]:
    with Client(timeout=TIMEOUT) as client:
        token = request_token(client, config, grant_type="refresh_token", refresh_token=refresh_token)
        yield TasksApi(client, token["access_token"])


class TasksConfig(BaseModel):
    configured: bool
    connected: bool
    tasklist_id: str | None
    tasklist_title: str | None
    last_synced_at: datetime | None
    redirect_uri: str


class TasklistIn(BaseModel):
    tasklist_id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    tasklist_title: str = Field(max_length=1024)


class Tasklist(BaseModel):
    id: str
    title: str


class TasklistsOut(BaseModel):
    lists: list[Tasklist]


class AuthStartOut(BaseModel):
    auth_url: str
    redirect_uri: str


class TasksRunOut(BaseModel):
    status: Literal["synced", "not_configured"]
    message: str
    last_synced_at: datetime | None = None


class KeepToTasksIn(BaseModel):
    keep_list_title: Name | None = None
    remove_from_keep: bool = True


class KeepToTasksOut(BaseModel):
    status: Literal["transferred", "not_configured"]
    message: str
    keep_list_title: str
    tasklist_id: str | None = None
    tasklist_title: str | None = None
    transferred: list[str] = Field(default_factory=list)
    skipped: list[str] = Field(default_factory=list)
    removed_from_keep: bool = False


def redirect_uri(request: ApiRequest) -> str:
    url = request.url_for("tasks_oauth_callback")
    return str(url.replace(scheme="https") if settings.secure_cookies else url)


def state_key() -> bytes:
    # Distinct from the session key so that a state can never act as a session cookie.
    return hmac.new(settings.jwt_secret.encode(), b"PantryDB Google Tasks OAuth state", sha256).digest()


def read_configuration(db: DB, user_id: int, request: ApiRequest) -> TasksConfig:
    connection = db.get(GoogleTasksConnection, user_id)
    return TasksConfig(
        configured=get_merged_config(db).is_provider_configured("google_tasks"),
        connected=bool(stored_token(connection)),
        tasklist_id=connection.tasklist_id if connection else None,
        tasklist_title=connection.tasklist_title if connection else None,
        last_synced_at=connection.last_synced_at if connection else None,
        redirect_uri=redirect_uri(request),
    )


def require_configured(db: DB) -> MergedConfig:
    config = get_merged_config(db)
    if not config.is_provider_configured("google_tasks"):
        raise HTTPException(503, "Google Tasks is not configured.")
    return config


@router.get("/oauth/start", response_model=AuthStartOut, summary="Start Google Tasks authorization",
            responses={503: {"description": "Google Tasks is not configured"}})
def oauth_start(request: ApiRequest, db: DB, user: CurrentUser):
    config = require_configured(db)
    now = datetime.now(timezone.utc)
    state = jwt.encode({"uid": user.id, "iat": now, "exp": now + STATE_AGE}, state_key(), algorithm="HS256")
    uri = redirect_uri(request)
    query = urlencode({
        "client_id": config.google_client_id, "redirect_uri": uri, "response_type": "code", "scope": SCOPE,
        "access_type": "offline", "prompt": "consent", "state": state,
    })
    return AuthStartOut(auth_url=f"{AUTH_URL}?{query}", redirect_uri=uri)


@router.get("/oauth/callback", name="tasks_oauth_callback", status_code=303, response_class=RedirectResponse,
            summary="Finish Google Tasks authorization",
            responses={400: {"description": "Invalid or expired state"},
                       502: {"description": "Google rejected the authorization"},
                       503: {"description": "Google Tasks is not configured"}})
def oauth_callback(
    request: ApiRequest, db: DB, user: CurrentUser,
    state: str = "", code: str = "", error: str = "",
):
    try:
        claims = jwt.decode(state, state_key(), algorithms=["HS256"], options={"require": ["uid", "iat", "exp"]})
    except jwt.InvalidTokenError:
        claims = {}
    user_id = user.id
    if claims.get("uid") != user_id:
        raise HTTPException(400, "Google Tasks authorization expired or is invalid. Try connecting again.")
    if error or not code:
        return RedirectResponse("/?tasks=denied", status_code=303)
    config = require_configured(db)
    uri = redirect_uri(request)
    db.rollback()

    try:
        with Client(timeout=TIMEOUT) as client:
            token = request_token(client, config, grant_type="authorization_code", code=code, redirect_uri=uri)
        refresh_token = token.get("refresh_token")
        if not isinstance(refresh_token, str) or not refresh_token:
            raise IntegrationUnavailable("Google did not return a refresh token.")
        if SCOPE not in str(token.get("scope", SCOPE)).split():
            raise IntegrationUnavailable("Google Tasks access was not granted.")
    except IntegrationUnavailable:
        raise HTTPException(502, "Could not connect Google Tasks. Try connecting again.") from None

    connection = lock_connection(db, user_id)
    if connection is None:
        connection = GoogleTasksConnection(user_id=user_id, snapshot={})
        db.add(connection)
    connection.refresh_token = encrypt_value(refresh_token)
    db.commit()
    return RedirectResponse("/?tasks=connected", status_code=303)


@router.delete("/connection", status_code=204, summary="Disconnect Google Tasks")
def disconnect(db: DB, user: CurrentUser):
    connection = lock_connection(db, user.id)
    if connection is not None:
        db.delete(connection)
    db.commit()
    return Response(status_code=204)


@router.get("/config", response_model=TasksConfig, summary="Get Google Tasks connection and sync status")
def read_config(request: ApiRequest, db: DB, user: CurrentUser):
    return read_configuration(db, user.id, request)


@router.put("/config", response_model=TasksConfig, summary="Choose the Google Tasks list to sync",
            responses={409: {"description": "Google Tasks is not connected"}})
def write_config(payload: TasklistIn, request: ApiRequest, db: DB, user: CurrentUser):
    user_id = user.id
    connection = lock_connection(db, user_id)
    if not stored_token(connection):
        raise HTTPException(409, "Connect Google Tasks before choosing a list.")
    if connection.tasklist_id != payload.tasklist_id:
        connection.snapshot = {}
        connection.last_synced_at = None
    connection.tasklist_id, connection.tasklist_title = payload.tasklist_id, payload.tasklist_title
    db.commit()
    return read_configuration(db, user_id, request)


@router.get("/lists", response_model=TasklistsOut, summary="List Google Tasks lists", responses=UNAVAILABLE)
def read_lists(db: DB, user: CurrentUser):
    config = get_merged_config(db)
    refresh_token = stored_token(db.get(GoogleTasksConnection, user.id))
    db.rollback()
    if not config.is_provider_configured("google_tasks") or not refresh_token:
        raise HTTPException(502, "Google Tasks is not connected.")
    try:
        with tasks_api(config, refresh_token) as api:
            return TasklistsOut(lists=[Tasklist(id=entry["id"], title=entry["title"]) for entry in api.lists()])
    except IntegrationUnavailable:
        raise HTTPException(502, "Could not load Google Tasks lists. Try again or reconnect Google Tasks.") from None


def update_keep_import_cursor(
    db: DB, user_id: int, list_title: str, attempted_ids: set[str], removed_ids: set[str] | None = None,
) -> None:
    with db.begin():
        db.execute(select(User.id).where(User.id == user_id).with_for_update(key_share=True)).scalar_one()
        state = db.get(SyncState, user_id)
        if state is None:
            return
        title = list_title.strip().casefold()
        defaults = KeepListTitles()
        lists = state.snapshot.get("keep_lists", {})
        updated = {}
        for role in ("grocery", "pantry"):
            configured_title = state.lists.get(role) or getattr(defaults, role)
            if configured_title.strip().casefold() != title:
                continue
            source = lists.get(role, {})
            rows = source.get("rows", {})
            if not attempted_ids.intersection(rows):
                continue
            updated_rows = rows.copy()
            for item_id in attempted_ids.intersection(rows):
                if removed_ids is None:
                    updated_rows[item_id] = {**rows[item_id], "pending_import_removal": True}
                elif item_id in removed_ids:
                    del updated_rows[item_id]
                else:
                    updated_rows[item_id] = {key: value for key, value in rows[item_id].items()
                                             if key != "pending_import_removal"}
            updated[role] = {**source, "rows": updated_rows}
        if updated:
            state.snapshot = {**state.snapshot, "keep_lists": {**lists, **updated}}


@router.post("/import-keep", response_model=KeepToTasksOut, summary="Import unchecked Google Keep items",
             responses={404: {"description": "Google Keep checklist not found"},
                        409: {"description": "No list selected or sync already running"},
                        502: {"description": "Google Keep or Google Tasks request failed"}})
def import_keep(payload: KeepToTasksIn, db: DB, user: CurrentUser, adapter: KeepAdapter) -> KeepToTasksOut:
    user_id, email = user.id, user.email
    with exclusive_sync(user_id):
        config = get_merged_config(db)
        connection = db.get(GoogleTasksConnection, user_id)
        state = db.get(SyncState, user_id)
        list_title = payload.keep_list_title or (state.lists.get("grocery") if state else None)
        list_title = list_title or KeepListTitles().grocery
        refresh_token = stored_token(connection)
        tasklist_id = connection.tasklist_id if connection else None
        tasklist_title = connection.tasklist_title if connection else None
        db.rollback()

        details = {"keep_list_title": list_title, "tasklist_id": tasklist_id, "tasklist_title": tasklist_title}
        if not config.is_provider_configured("google_tasks") or not refresh_token:
            return KeepToTasksOut(status="not_configured", message="Google Tasks is not connected for this account.",
                                  **details)
        if not adapter.is_configured(email):
            return KeepToTasksOut(status="not_configured", message="Google Keep is not configured for this account.",
                                  **details)
        if not tasklist_id:
            raise HTTPException(409, "Choose a Google Tasks list in Settings before importing.")

        try:
            items = adapter.read_list_items(email, list_title)
        except KeepListNotFound:
            raise HTTPException(404, "Google Keep checklist not found.") from None
        except IntegrationUnavailable:
            raise HTTPException(502, "Could not load Google Keep checklist items. Try again or check Settings.") from None
        if not items:
            return KeepToTasksOut(status="transferred", message="No unchecked items to import from Google Keep.",
                                  **details)

        result = KeepToTasksOut(status="transferred", message="Google Keep import completed.", **details)
        try:
            with tasks_api(config, refresh_token) as api:
                active = {
                    normalize(task["title"]) for task in api.tasks(tasklist_id)
                    if not task.get("deleted") and task.get("status") != "completed"
                }
                for item in items:
                    key = normalize(item.text)
                    if key in active:
                        result.skipped.append(item.text)
                    else:
                        api.insert(tasklist_id, item.text)
                        active.add(key)
                        result.transferred.append(item.text)
        except IntegrationUnavailable:
            raise HTTPException(502, "Google Tasks import failed. Try again or reconnect Google Tasks.") from None

        if payload.remove_from_keep:
            attempted_ids = {item.id for item in items}
            update_keep_import_cursor(db, user_id, list_title, attempted_ids)
            try:
                removed = adapter.remove_list_items(email, list_title, items)
            except IntegrationUnavailable:
                result.message = (
                    "Items are in Google Tasks, but could not be removed from Google Keep. "
                    "Retry the import to remove them without adding duplicate open tasks."
                )
            else:
                removed_ids = set(removed)
                update_keep_import_cursor(db, user_id, list_title, attempted_ids, removed_ids)
                result.removed_from_keep = attempted_ids == removed_ids
                if not result.removed_from_keep:
                    result.message = (
                        "Items are in Google Tasks, but not all could be removed from Google Keep "
                        "because the checklist changed during import."
                    )
        return result


@router.post("/run", response_model=TasksRunOut, summary="Sync the selected Google Tasks list",
             responses={409: {"description": "No list selected, sync already running, or local data changed during sync"},
                        **UNAVAILABLE})
def run_sync(db: DB, user: CurrentUser):
    with exclusive_sync(user.id):
        return sync_tasks(db, user.id)


def sync_tasks(db: DB, user_id: int) -> TasksRunOut:
    config = get_merged_config(db)
    connection = db.get(GoogleTasksConnection, user_id)
    refresh_token = stored_token(connection)
    if not config.is_provider_configured("google_tasks") or not refresh_token:
        return TasksRunOut(status="not_configured", message="Google Tasks is not connected for this account.")
    if not connection.tasklist_id:
        raise HTTPException(409, "Choose a Google Tasks list in Settings before syncing.")
    ciphertext, tasklist_id = connection.refresh_token, connection.tasklist_id
    snapshot, last_synced_at = connection.snapshot, connection.last_synced_at
    items = get_local_items(db, user_id)
    before = local_state(items)
    grocery = {
        item_id: (item.name, item.created_at or item.updated_at)
        for (role, item_id), item in items.items() if role == "grocery"
    }
    pantry = {item_id: item.name for (role, item_id), item in items.items() if role == "pantry"}
    db.rollback()

    def unchanged(current: GoogleTasksConnection | None) -> bool:
        return current is not None and (
            current.refresh_token, current.tasklist_id, current.snapshot, current.last_synced_at
        ) == (ciphertext, tasklist_id, snapshot, last_synced_at)

    def keep_pushed(pushed: dict) -> None:
        # Acknowledge remote writes so that a retry does not undo or repeat them.
        db.rollback()
        current = lock_connection(db, user_id)
        if pushed and unchanged(current):
            merged = {**snapshot.get("tasks", {}), **pushed}
            current.snapshot = {"tasks": {key: entry for key, entry in merged.items() if entry}}
        db.commit()

    pushed: dict = {}
    try:
        with tasks_api(config, refresh_token) as api:
            tasks = api.tasks(tasklist_id)
            entries, local, remote = plan_sync(tasks, snapshot.get("tasks", {}), grocery, pantry)
            push_changes(api, tasklist_id, remote, entries, pushed)
    except IntegrationUnavailable:
        keep_pushed(pushed)
        raise HTTPException(502, "Google Tasks sync failed. Try again or reconnect Google Tasks.") from None

    connection = lock_connection(db, user_id)
    items = get_local_items(db, user_id, lock=True)
    if not unchanged(connection) or local_state(items) != before:
        keep_pushed(pushed)
        raise HTTPException(409, "Local lists changed during Google Tasks sync. Try syncing again.")
    apply_changes(db, user_id, items, local, entries)
    connection.snapshot = {"tasks": entries}
    connection.last_synced_at = datetime.now(timezone.utc)
    db.commit()
    return TasksRunOut(status="synced", message="Google Tasks sync completed.",
                       last_synced_at=connection.last_synced_at)
