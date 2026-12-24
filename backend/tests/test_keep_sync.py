import json
import subprocess
from contextlib import contextmanager
from datetime import timedelta
from io import StringIO
from unittest.mock import Mock

import gkeepapi
import gpsoauth
import pytest
import requests
from gkeepapi.node import List, Note
from sqlalchemy import select

from app import auth, keep_worker
from app.db import get_db
from app.integrations import (
    GKeepSyncClient, IntegrationUnavailable, KeepLists, KeepSyncResult, KeepSyncSnapshot, get_keep_client,
)
from app.items import transfer
from app.main import app
from app.models import GroceryItem, PantryItem, SyncState, User

EMAIL = "keeper@example.test"
TOKEN = "synthetic-db-token"
ENV_TOKEN = "synthetic-env-token"
keep_worker_run_checklists = keep_worker.run_keep_checklists
CONFIG = "/api/sync/keep/config"
RUN = "/api/sync/keep/run"
LISTS = "/api/sync/keep/lists"


def checklist(title):
    note = List()
    note.title = title
    return note


@pytest.fixture
def keep_api(monkeypatch):
    keep = Mock(spec=gkeepapi.Keep)
    keep.all.return_value = []
    factory = Mock(return_value=keep)
    monkeypatch.setattr(gkeepapi, "Keep", factory)
    monkeypatch.setattr(keep_worker, "run_keep_sync", GKeepSyncClient._sync)
    monkeypatch.setattr(keep_worker, "run_keep_checklists", GKeepSyncClient._checklists)
    return keep, factory


@pytest.fixture
def keep_user(client, monkeypatch):
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test.apps.googleusercontent.com")
    monkeypatch.setenv("KEEP_EMAIL", EMAIL)
    monkeypatch.setenv("KEEP_MASTER_TOKEN", ENV_TOKEN)
    monkeypatch.delenv("KEEP_ENABLED", raising=False)

    def verify_credential(credential, _request, _client_id):
        email = EMAIL.upper() if credential == "keeper" else "other@example.test"
        return {"email_verified": True, "sub": credential, "email": email}

    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verify_credential)
    client.post("/api/auth/google", json={"credential": "keeper"}).raise_for_status()
    return client


def names(client, role):
    return {item["name"] for item in client.get(f"/api/{role}").raise_for_status().json()}


def test_default_keep_list_imports_and_transfers_without_losing_pantry(keep_user, keep_api):
    keep, _ = keep_api
    grocery = checklist("  grocery list  ")
    grocery.add("Green   Beans")
    grocery.add("green beans")
    grocery.add("Rice", checked=True)
    grocery.add(" \t ")
    grocery.add("a" * 201)
    grocery.add("Trashed item").trash()
    trashed_list = checklist("Grocery List")
    trashed_list.add("Ignored")
    trashed_list.trash()
    archived_list = checklist("Grocery List")
    archived_list.add("Archived groceries")
    archived_list.archived = True
    plain_note = Note()
    plain_note.title = "Grocery List"
    keep.all.return_value = [plain_note, trashed_list, archived_list, grocery]

    keep_user.post("/api/grocery", json={
        "name": "rice", "category": "Dry goods", "price": "3.29", "quantity": "2",
    }).raise_for_status()
    keep_user.post("/api/pantry", json={"name": "Paprika"}).raise_for_status()
    keep_user.put("/api/sync/keep/mains", json={"names": ["Pasta"]}).raise_for_status()

    assert keep_user.get(CONFIG).json()["configured"] is True
    assert keep_user.post(RUN).raise_for_status().json()["status"] == "synced"
    assert [item["simple_id"] for item in keep_user.get("/api/grocery").json()] == ["green beans"]
    pantry = {item["name"]: item for item in keep_user.get("/api/pantry").json()}
    assert set(pantry) == {"Paprika", "Rice"}
    assert pantry["Rice"]["category"] == "Dry goods"
    assert pantry["Rice"]["price"] == "3.29"
    assert pantry["Rice"]["quantity"] == "2.000"
    assert keep_user.get(CONFIG).json()["mains"] == ["Pasta"]
    keep.authenticate.assert_called_once_with(EMAIL, ENV_TOKEN)
    keep.sync.assert_not_called()

    assert keep_user.post(RUN).raise_for_status().json()["status"] == "synced"
    assert {item["name"]: item for item in keep_user.get("/api/pantry").json()} == pantry
    assert [item["simple_id"] for item in keep_user.get("/api/grocery").json()] == ["green beans"]
    keep.sync.assert_not_called()


def test_clearing_checked_groceries_keeps_transferred_pantry_stock(keep_user, keep_api):
    keep, _ = keep_api
    grocery = checklist("Grocery List")
    rice = grocery.add("Rice", checked=True)
    keep.all.return_value = [grocery]
    keep_user.post(RUN).raise_for_status()
    pantry = keep_user.get("/api/pantry").raise_for_status().json()
    assert [item["name"] for item in pantry] == ["Rice"]

    rice.delete()
    keep_user.post(RUN).raise_for_status()
    assert keep_user.get("/api/pantry").raise_for_status().json() == pantry
    assert names(keep_user, "grocery") == set()
    keep.sync.assert_not_called()


def test_checking_off_groceries_keeps_existing_pantry_stock(keep_user, keep_api):
    keep, _ = keep_api
    note = checklist("Grocery List")
    rice = note.add("Rice")
    keep.all.return_value = [note]
    stock = keep_user.post("/api/pantry", json={
        "name": "Rice", "quantity": "5", "price": "7.25", "size": "5 lb", "category": "Dry goods",
    }).raise_for_status().json()
    keep_user.post("/api/grocery", json={
        "name": "Rice", "quantity": "1", "price": "2.35", "size": "1 lb",
    }).raise_for_status()
    keep_user.post(RUN).raise_for_status()

    rice.checked = True
    keep_user.post(RUN).raise_for_status()
    assert keep_user.get("/api/pantry").raise_for_status().json() == [stock]
    assert names(keep_user, "grocery") == set()


@pytest.mark.parametrize("role", ["grocery", "pantry"])
def test_same_name_items_keep_distinct_inventory_refs_until_deleted_in_keep(keep_user, keep_api, role):
    keep, _ = keep_api
    note = checklist(f"{role} list")
    keep.all.return_value = [note]
    path = f"/api/{role}"
    original = {}
    for quantity, size, price in [("1", "1 lb", "3.29"), ("2", "5 lb", "9.25")]:
        item = keep_user.post(path, json={
            "name": "Rice", "quantity": quantity, "size": size, "price": price,
        }).raise_for_status().json()
        original[item["id"]] = item

    for _ in range(2):
        keep_user.post(RUN).raise_for_status()
        assert {item["id"]: item for item in keep_user.get(path).json()} == original
        assert [item.text for item in note.items] == ["Rice"]
    keep.sync.assert_called_once()

    note.items[0].delete()
    keep_user.post(RUN).raise_for_status()
    assert keep_user.get(path).json() == []


def test_deleting_local_item_deletes_all_case_variant_keep_rows(keep_user, keep_api):
    keep, _ = keep_api
    note = checklist("Grocery List")
    rows = [note.add("Rice"), note.add("RICE")]
    keep.all.return_value = [note]
    keep_user.post(RUN).raise_for_status()
    [item] = keep_user.get("/api/grocery").raise_for_status().json()
    with contextmanager(app.dependency_overrides[get_db])() as db:
        cursor = db.scalar(select(SyncState)).snapshot
        assert set(cursor["keep_lists"]["grocery"]["rows"]) == {row.id for row in rows}

    keep_user.delete(f"/api/grocery/{item['id']}").raise_for_status()
    for _ in range(2):
        keep_user.post(RUN).raise_for_status()
        assert note.items == []
        assert names(keep_user, "grocery") == set()
    keep.sync.assert_called_once()


def test_deleting_one_keep_duplicate_preserves_local_item(keep_user, keep_api):
    keep, _ = keep_api
    note = checklist("Grocery List")
    note.add("Rice")
    note.add("RICE")
    keep.all.return_value = [note]
    keep_user.post(RUN).raise_for_status()
    [item] = keep_user.get("/api/grocery").raise_for_status().json()
    note.items[0].delete()

    keep_user.post(RUN).raise_for_status()
    [remaining] = keep_user.get("/api/grocery").raise_for_status().json()
    assert remaining["id"] == item["id"]
    assert remaining["simple_id"] == "rice"
    keep.sync.assert_not_called()


def test_case_colliding_titles_are_rejected_and_legacy_titles_can_be_fixed(keep_user, keep_api):
    _, factory = keep_api
    titles = {"grocery": "  SAME ", "pantry": "same", "mains": "Dinner"}
    assert keep_user.put(CONFIG, json=titles).status_code == 422

    with contextmanager(app.dependency_overrides[get_db])() as db:
        user_id = db.scalar(select(User.id))
        db.add(SyncState(user_id=user_id, lists={**titles, "grocery": "SAME"}, snapshot={}, mains=[]))
        db.commit()
    assert keep_user.get(CONFIG).raise_for_status().json()["lists"]["grocery"] == "SAME"
    assert keep_user.post(RUN).status_code == 409
    keep_user.put(CONFIG, json={**titles, "grocery": "Shopping"}).raise_for_status()
    factory.assert_not_called()


def test_network_sync_runs_without_db_transaction_and_detects_concurrent_edits(keep_user):
    keep_user.post("/api/grocery", json={"name": "Rice"}).raise_for_status()
    base_dependency = app.dependency_overrides[get_db]
    request_session = None

    def session():
        nonlocal request_session
        with contextmanager(base_dependency)() as db:
            request_session = db
            yield db

    def sync(_email, _lists, snapshot):
        assert not request_session.in_transaction()
        assert [item.name for item in snapshot.grocery] == ["Rice"]
        with contextmanager(base_dependency)() as db:
            db.add(GroceryItem(user_id=db.scalar(select(User.id)), name="Beans", simple_id="beans"))
            db.commit()
        return KeepSyncResult(status="synced", message="Test", snapshot=KeepSyncSnapshot())

    adapter = Mock(is_configured=Mock(return_value=True), sync=Mock(side_effect=sync))
    app.dependency_overrides[get_db] = session
    app.dependency_overrides[get_keep_client] = lambda: adapter
    response = keep_user.post(RUN)
    assert response.status_code == 409
    assert names(keep_user, "grocery") == {"Rice", "Beans"}


def test_retry_after_remote_deletion_preserves_concurrent_local_readd(keep_user, keep_api):
    keep, _ = keep_api
    note = checklist("Grocery List")
    keep.all.return_value = [note]
    original = keep_user.post("/api/grocery", json={"name": "Milk"}).raise_for_status().json()
    keep_user.post(RUN).raise_for_status()
    assert [item.text for item in note.items] == ["Milk"]
    keep_user.delete(f"/api/grocery/{original['id']}").raise_for_status()

    def readd_after_keep_deletes_milk():
        assert note.items == []
        with contextmanager(app.dependency_overrides[get_db])() as db:
            state = db.scalar(select(SyncState))
            db.add(GroceryItem(
                id=original["id"], user_id=state.user_id, name="Milk", simple_id="milk",
                quantity=5, updated_at=state.last_synced_at,
            ))
            db.commit()

    keep.sync.side_effect = readd_after_keep_deletes_milk
    assert keep_user.post(RUN).status_code == 409
    assert note.items == []

    keep.sync.side_effect = None
    assert keep_user.post(RUN).raise_for_status().json()["status"] == "synced"
    [milk] = keep_user.get("/api/grocery").raise_for_status().json()
    assert (milk["id"], milk["name"], milk["quantity"]) == (original["id"], "Milk", "5.000")
    assert [item.text for item in note.items] == ["Milk"]
    assert keep.sync.call_count == 3


def test_retry_after_remote_addition_preserves_concurrent_local_deletion(keep_user, keep_api):
    keep, _ = keep_api
    note = checklist("Grocery List")
    keep.all.return_value = [note]
    original = keep_user.post("/api/grocery", json={"name": "Milk", "quantity": "5"}).raise_for_status().json()

    def delete_after_keep_adds_milk():
        assert [item.text for item in note.items] == ["Milk"]
        with contextmanager(app.dependency_overrides[get_db])() as db:
            db.delete(db.get(GroceryItem, original["id"]))
            db.commit()

    keep.sync.side_effect = delete_after_keep_adds_milk
    assert keep_user.post(RUN).status_code == 409
    assert names(keep_user, "grocery") == set()
    assert [item.text for item in note.items] == ["Milk"]

    keep.sync.side_effect = None
    assert keep_user.post(RUN).raise_for_status().json()["status"] == "synced"
    assert names(keep_user, "grocery") == set()
    assert note.items == []
    assert keep.sync.call_count == 2


def test_retry_after_remote_checkoff_preserves_concurrent_local_transfer(keep_user, keep_api):
    keep, _ = keep_api
    note = checklist("Grocery List")
    milk = note.add("Milk")
    tea = note.add("Tea")
    keep.all.return_value = [note]
    keep_user.post(RUN).raise_for_status()
    original = next(item for item in keep_user.get("/api/grocery").json() if item["name"] == "Milk")
    stock = keep_user.post(f"/api/grocery/{original['id']}/check").raise_for_status().json()
    tea.delete()

    def move_milk_back_after_keep_checkoff():
        assert milk.checked
        with contextmanager(app.dependency_overrides[get_db])() as db:
            transfer(db, db.get(PantryItem, stock["id"]), GroceryItem)
            db.commit()

    keep.sync.side_effect = move_milk_back_after_keep_checkoff
    assert keep_user.post(RUN).status_code == 409
    assert names(keep_user, "grocery") == {"Milk", "Tea"}
    assert names(keep_user, "pantry") == set()
    assert milk.checked

    keep.sync.side_effect = None
    assert keep_user.post(RUN).raise_for_status().json()["status"] == "synced"
    assert names(keep_user, "grocery") == {"Milk"}
    assert names(keep_user, "pantry") == set()
    assert [(item.text, item.checked) for item in note.items] == [("Milk", False)]
    assert keep.sync.call_count == 2


@pytest.mark.parametrize("change", ["replacement_id", "newer_timestamp"])
def test_remote_deletion_keeps_local_rows_that_changed_since_sync(keep_user, keep_api, change):
    keep, _ = keep_api
    note = checklist("Grocery List")
    keep.all.return_value = [note]
    original = keep_user.post("/api/grocery", json={"name": "Milk"}).raise_for_status().json()
    keep_user.post(RUN).raise_for_status()
    note.items[0].delete()

    with contextmanager(app.dependency_overrides[get_db])() as db:
        item = db.get(GroceryItem, original["id"])
        item.quantity = 5
        item.updated_at = db.scalar(select(SyncState)).last_synced_at
        if change == "replacement_id":
            item.id += 1
        else:
            item.updated_at += timedelta(seconds=1)
        db.commit()

    keep_user.post(RUN).raise_for_status()
    [milk] = keep_user.get("/api/grocery").raise_for_status().json()
    assert milk["quantity"] == "5.000"
    assert [item.text for item in note.items] == ["Milk"]


def test_keep_worker_network_deadline_maps_to_502(keep_user, monkeypatch):
    def timeout(command, **kwargs):
        assert kwargs["timeout"] == keep_worker.SYNC_TIMEOUT
        assert ENV_TOKEN not in command and ENV_TOKEN not in kwargs["env"].values()
        assert json.loads(kwargs["input"])["master_token"] == ENV_TOKEN
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(keep_worker.subprocess, "run", timeout)
    assert keep_user.post(RUN).status_code == 502
    assert keep_user.get(CONFIG).json()["last_synced_at"] is None


@pytest.mark.parametrize("rate_limited", ["oauth", "keep"])
def test_keep_worker_limits_oauth_and_keep_http_requests(monkeypatch, rate_limited):
    calls = []

    def request(_session, _method, url, **kwargs):
        endpoint = "oauth" if url == gpsoauth.AUTH_URL else "keep"
        assert 0 < kwargs["timeout"] <= keep_worker.REQUEST_TIMEOUT
        calls.append(endpoint)
        response = requests.Response()
        response.status_code = 200
        response._content_consumed = True
        response._content = b"Auth=synthetic-access-token"
        if endpoint == rate_limited:
            if endpoint == "oauth":
                response.status_code = 429
            else:
                response._content = b'{"error":{"code":429}}'
        return response

    monkeypatch.setattr(requests.Session, "request", request)
    monkeypatch.setattr(keep_worker, "sleep", lambda _seconds: None)
    monkeypatch.setattr(keep_worker.sys, "stdin", StringIO(json.dumps({
        "email": EMAIL, "master_token": TOKEN, "lists": {}, "snapshot": {},
    })))
    with pytest.raises(TimeoutError, match="retry budget exhausted"):
        keep_worker.main()
    retries = [rate_limited] * (keep_worker.RATE_LIMIT_RETRIES + 1)
    assert calls == (["oauth"] + retries if rate_limited == "keep" else retries)


def test_custom_lists_merge_edits_additions_and_checkoffs(keep_user, keep_api):
    keep, _ = keep_api
    grocery = checklist("  SHOPPING  ")
    peppers = grocery.add("Bell pepper")
    pantry = checklist("in stock")
    pantry.add("Flour")
    pantry.add("Yeast", checked=True)
    mains = checklist("dinner IDEAS")
    mains.add("Soup")
    mains.add("Sandwiches", checked=True)
    keep.all.return_value = [grocery, pantry, mains]
    keep_user.put(CONFIG, json={
        "grocery": "Shopping", "pantry": "In Stock", "mains": "Dinner Ideas",
    }).raise_for_status()
    local = keep_user.post("/api/grocery", json={"name": "Milk"}).raise_for_status().json()
    keep_user.post(RUN).raise_for_status()
    assert names(keep_user, "pantry") == {"Flour"}
    assert keep_user.get(CONFIG).json()["mains"] == ["Soup"]
    assert [item.text for item in grocery.items].count("Milk") == 1
    keep.sync.assert_called_once()
    first = {item["name"]: item["id"] for item in keep_user.get("/api/grocery").json()}
    assert set(first) == {"Bell pepper", "Milk", "Yeast"}
    assert first["Milk"] == local["id"]

    peppers.text = "Sweet pepper"
    peas = grocery.add("Peas")
    keep_user.post(f"/api/grocery/{local['id']}/check").raise_for_status()
    keep_user.post(RUN).raise_for_status()
    assert names(keep_user, "grocery") == {"Sweet pepper", "Peas", "Yeast"}
    assert names(keep_user, "pantry") == {"Flour", "Milk"}
    assert [item.text for item in grocery.checked] == ["Milk"]
    sweet_pepper = next(row for row in keep_user.get("/api/grocery").json() if row["name"] == "Sweet pepper")
    assert sweet_pepper["id"] == first["Bell pepper"]

    keep_user.post(RUN).raise_for_status()
    assert names(keep_user, "grocery") == {"Sweet pepper", "Peas", "Yeast"}
    assert names(keep_user, "pantry") == {"Flour", "Milk"}
    assert keep.sync.call_count == 2

    peppers.delete()
    peas.checked = True
    keep_user.post(RUN).raise_for_status()
    assert names(keep_user, "grocery") == {"Yeast"}
    assert names(keep_user, "pantry") == {"Flour", "Milk", "Peas"}
    assert keep.sync.call_count == 2


def test_runtime_settings_override_env_and_cursor_omits_credentials(keep_user, keep_api):
    keep, _ = keep_api
    grocery = checklist("Grocery List")
    grocery.add("Apples")
    keep.all.return_value = [grocery]
    keep_user.put("/api/setup/credentials", json={
        "keep_master_token": TOKEN, "keep_enabled": False,
    }).raise_for_status()
    assert keep_user.get(CONFIG).json()["configured"] is False
    assert keep_user.post(RUN).json()["status"] == "not_configured"
    keep.authenticate.assert_not_called()

    keep_user.put("/api/setup/credentials", json={"keep_enabled": True}).raise_for_status()
    keep_user.post(RUN).raise_for_status()
    keep.authenticate.assert_called_once_with(EMAIL, TOKEN)
    with contextmanager(app.dependency_overrides[get_db])() as db:
        state = db.scalar(select(SyncState))
        cursor = json.dumps(state.snapshot)
        assert state.last_synced_at is not None
        assert grocery.id in cursor
        assert all(value not in cursor for value in (EMAIL, TOKEN, ENV_TOKEN))

    keep_user.post("/api/auth/google", json={"credential": "other"}).raise_for_status()
    assert keep_user.get(CONFIG).json()["configured"] is False
    assert keep_user.post(RUN).json()["status"] == "not_configured"
    keep.authenticate.assert_called_once()


def test_standalone_keep_without_credentials_never_contacts_keep(monkeypatch, keep_api):
    _, factory = keep_api
    for key in ("KEEP_EMAIL", "KEEP_MASTER_TOKEN", "KEEP_ENABLED"):
        monkeypatch.delenv(key, raising=False)

    adapter = get_keep_client()
    assert isinstance(adapter, GKeepSyncClient)
    assert adapter.is_configured(EMAIL) is False
    result = adapter.sync(EMAIL, KeepLists(), KeepSyncSnapshot())
    assert result.status == "not_configured" and result.snapshot is None
    factory.assert_not_called()


def test_missing_keep_lists_preserve_local_lists(keep_user, keep_api):
    keep, _ = keep_api
    keep_user.post("/api/grocery", json={"name": "Apples"}).raise_for_status()
    keep_user.post("/api/pantry", json={"name": "Pasta"}).raise_for_status()
    keep_user.put("/api/sync/keep/mains", json={"names": ["Soup"]}).raise_for_status()
    assert keep_user.post(RUN).raise_for_status().json()["status"] == "synced"
    assert names(keep_user, "grocery") == {"Apples"}
    assert names(keep_user, "pantry") == {"Pasta"}
    assert keep_user.get(CONFIG).json()["mains"] == ["Soup"]
    keep.sync.assert_not_called()


@pytest.mark.parametrize("failure_stage", ["authenticate", "all", "sync"])
def test_keep_errors_are_sanitized_and_return_502(keep_user, keep_api, caplog, failure_stage):
    keep, _ = keep_api
    keep.all.side_effect = lambda: [checklist("Grocery List")]
    keep_user.post("/api/grocery", json={"name": "Apples"}).raise_for_status()
    getattr(keep, failure_stage).side_effect = RuntimeError(f"private: {EMAIL} {ENV_TOKEN}")

    adapter = get_keep_client()
    sample = KeepSyncSnapshot(grocery=[{"name": "Apples"}])
    with pytest.raises(IntegrationUnavailable, match=r"^Google Keep sync could not be completed\.$") as exc:
        adapter.sync(EMAIL, KeepLists(), sample)
    assert exc.value.__suppress_context__

    response = keep_user.post(RUN)
    assert response.status_code == 502
    assert response.json() == {"detail": "Google Keep sync failed. Try again or check the adapter configuration."}
    assert keep_user.get(CONFIG).json()["last_synced_at"] is None
    assert names(keep_user, "grocery") == {"Apples"}
    assert ENV_TOKEN not in caplog.text and EMAIL not in caplog.text


def test_checklists_are_filtered_trimmed_and_sorted(keep_user, keep_api):
    keep, _ = keep_api
    zebra, apples, bakery = map(checklist, ["zebra", "  apples  ", "Bakery"])
    archived, trashed, deleted = map(checklist, ["Archived", "Trashed", "Deleted"])
    archived.archived = True
    trashed.trash()
    deleted.delete()
    plain_note = Note()
    plain_note.title = "Plain note"
    keep.all.return_value = [
        zebra, archived, trashed, plain_note, apples, deleted, bakery, checklist("  "), checklist("a" * 201),
    ]

    response = keep_user.get(LISTS)
    assert response.status_code == 200
    assert response.json() == {"lists": [
        {"id": apples.id, "title": "apples"},
        {"id": bakery.id, "title": "Bakery"},
        {"id": zebra.id, "title": "zebra"},
    ]}
    keep.authenticate.assert_called_once_with(EMAIL, ENV_TOKEN)
    keep.sync.assert_not_called()


def test_checklists_omit_titles_that_sync_rejects_as_ambiguous(keep_user, keep_api):
    keep, _ = keep_api
    grocery, pantry, archived = map(checklist, ["Grocery List", "Pantry List", "pantry list"])
    archived.archived = True
    keep.all.return_value = [grocery, checklist(" grocery list "), checklist("GROCERY LIST"), pantry, archived]

    assert keep_user.get(LISTS).raise_for_status().json() == {"lists": [{"id": pantry.id, "title": "Pantry List"}]}
    assert keep_user.post(RUN).status_code == 502


def test_checklists_use_runtime_settings_without_an_open_transaction(keep_user, keep_api, monkeypatch):
    keep, _ = keep_api
    keep_user.put("/api/setup/credentials", json={"keep_master_token": TOKEN}).raise_for_status()
    sessions = []
    override = app.dependency_overrides[get_db]

    def tracked_db():
        for db in override():
            sessions.append(db)
            yield db

    app.dependency_overrides[get_db] = tracked_db
    keep.all.side_effect = lambda: [] if not sessions[-1].in_transaction() else pytest.fail("DB transaction open")

    assert keep_user.get(LISTS).raise_for_status().json() == {"lists": []}
    keep.authenticate.assert_called_once_with(EMAIL, TOKEN)


def test_checklists_require_a_session(client, keep_api):
    _, factory = keep_api
    assert client.get(LISTS).status_code == 401
    factory.assert_not_called()


@pytest.mark.parametrize("reason", ["disabled", "other_account"])
def test_checklists_return_502_when_not_configured(keep_user, keep_api, reason):
    _, factory = keep_api
    if reason == "disabled":
        keep_user.put("/api/setup/credentials", json={"keep_enabled": False}).raise_for_status()
    else:
        keep_user.post("/api/auth/google", json={"credential": "other"}).raise_for_status()

    response = keep_user.get(LISTS)
    assert response.status_code == 502
    assert response.json() == {"detail": "Google Keep is not configured for this account."}
    factory.assert_not_called()
    with pytest.raises(IntegrationUnavailable, match="not configured"):
        get_keep_client().checklists("other@example.test")


@pytest.mark.parametrize("failure_stage", ["authenticate", "all"])
def test_checklist_errors_are_sanitized_and_return_502(keep_user, keep_api, caplog, failure_stage):
    keep, _ = keep_api
    getattr(keep, failure_stage).side_effect = RuntimeError(f"private: {EMAIL} {ENV_TOKEN}")

    with pytest.raises(IntegrationUnavailable, match=r"^Google Keep lists could not be loaded\.$") as exc:
        get_keep_client().checklists(EMAIL)
    assert exc.value.__suppress_context__

    response = keep_user.get(LISTS)
    assert response.status_code == 502
    assert response.json() == {
        "detail": "Could not load Google Keep lists. Try again or check the adapter configuration.",
    }
    assert ENV_TOKEN not in caplog.text and EMAIL not in caplog.text


def test_checklists_run_in_the_bounded_keep_worker(keep_api, monkeypatch, capsys):
    keep, _ = keep_api
    note = checklist("Groceries")
    keep.all.return_value = [note]
    monkeypatch.setattr(requests.Session, "request", requests.Session.request)

    def run(command, *, input, timeout, check, env, **_kwargs):
        assert command[-2:] == ["-m", "app.keep_worker"]
        assert timeout == keep_worker.SYNC_TIMEOUT and check
        assert "KEEP_MASTER_TOKEN" not in env and TOKEN not in command
        monkeypatch.setattr(keep_worker.sys, "stdin", StringIO(input.decode()))
        keep_worker.main()
        return subprocess.CompletedProcess(command, 0, stdout=capsys.readouterr().out.encode())

    monkeypatch.setattr(subprocess, "run", run)
    assert [entry.model_dump() for entry in keep_worker_run_checklists(EMAIL, TOKEN)] == [{"id": note.id, "title": "Groceries"}]
    keep.authenticate.assert_called_once_with(EMAIL, TOKEN)
