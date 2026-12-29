import subprocess
from io import StringIO
from unittest.mock import Mock

import gkeepapi
import pytest
import requests
from gkeepapi.node import List, Note
from sqlalchemy import select

from app import keep, keep_worker
from app.integrations import GKeepSyncClient, IntegrationUnavailable, KeepChecklistItem, KeepListNotFound
from app.models import SyncState, User
from test_google_tasks import BASE, callback, connected, google, session, start_state, user

IMPORT = f"{BASE}/import-keep"
KEEP_SYNC = "/api/sync/keep/run"
EMAIL = "owner@example.test"
TOKEN = "synthetic-keep-token"


@pytest.fixture
def keep_adapter(monkeypatch):
    monkeypatch.setenv("KEEP_EMAIL", EMAIL)
    monkeypatch.setenv("KEEP_MASTER_TOKEN", TOKEN)
    monkeypatch.setenv("KEEP_ENABLED", "true")
    read = Mock(return_value=[])
    remove = Mock(side_effect=lambda email, title, items: [item.id for item in items])
    monkeypatch.setattr(keep_worker, "run_keep_list_items", read)
    monkeypatch.setattr(keep_worker, "run_keep_remove_items", remove)
    return read, remove


def test_moves_unchecked_items_without_duplicating_open_tasks(
    connected, google, keep_adapter, observed_db_sessions,
):
    read, remove = keep_adapter
    google.add("open", "Green   Beans")
    google.add("done", "Rice", status="completed")
    google.add("deleted", "Milk", deleted=True)
    items = [
        KeepChecklistItem(id="beans", text="green beans"),
        KeepChecklistItem(id="rice-1", text="Rice"),
        KeepChecklistItem(id="rice-2", text="RICE"),
        KeepChecklistItem(id="milk", text="Milk"),
    ]

    def assert_no_transaction():
        assert not observed_db_sessions[-1].in_transaction()

    def read_items(*_):
        assert_no_transaction()
        return items

    def remove_items(*_):
        assert_no_transaction()
        assert google.titles() == ["Green   Beans", "Milk", "Rice"]
        return [item.id for item in items]

    read.side_effect = read_items
    remove.side_effect = remove_items
    google.during_fetch = assert_no_transaction
    response = connected.post(IMPORT, json={"keep_list_title": "  My Grocery List  "})
    assert response.status_code == 200, response.text
    assert response.json() == {
        "status": "transferred",
        "message": "Google Keep import completed.",
        "keep_list_title": "My Grocery List",
        "tasklist_id": "list-1",
        "tasklist_title": "Groceries",
        "transferred": ["Rice", "Milk"],
        "skipped": ["green beans", "RICE"],
        "removed_from_keep": True,
    }
    read.assert_called_once_with(EMAIL, TOKEN, "My Grocery List")
    remove.assert_called_once_with(EMAIL, TOKEN, "My Grocery List", items)


def test_copies_without_removing_keep(connected, google, keep_adapter):
    read, remove = keep_adapter
    connected.put("/api/sync/keep/config", json={
        "pantry": "Pantry List", "grocery": "Assistant groceries", "mains": "MealPlannerMains",
    }).raise_for_status()
    read.return_value = [KeepChecklistItem(id="rice", text="Rice")]
    data = connected.post(IMPORT, json={"keep_list_title": None, "remove_from_keep": False}).raise_for_status().json()
    assert data["keep_list_title"] == "Assistant groceries"
    assert data["transferred"] == google.titles() == ["Rice"]
    assert data["removed_from_keep"] is False
    read.assert_called_once_with(EMAIL, TOKEN, "Assistant groceries")
    remove.assert_not_called()


def test_empty_default_checklist_does_not_contact_tasks(connected, google, keep_adapter):
    read, remove = keep_adapter
    google.requests.clear()
    data = connected.post(IMPORT, json={}).raise_for_status().json()
    assert data["status"] == "transferred"
    assert data["keep_list_title"] == "Grocery List"
    assert "No unchecked items" in data["message"]
    assert data["transferred"] == data["skipped"] == []
    assert data["removed_from_keep"] is False
    assert google.requests == []
    read.assert_called_once_with(EMAIL, TOKEN, "Grocery List")
    remove.assert_not_called()


def test_not_configured_when_tasks_are_not_connected(user, keep_adapter):
    read, remove = keep_adapter
    data = user.post(IMPORT, json={}).raise_for_status().json()
    assert data["status"] == "not_configured"
    assert data["message"] == "Google Tasks is not connected for this account."
    read.assert_not_called()
    remove.assert_not_called()


def test_not_configured_when_keep_belongs_to_another_account(connected, keep_adapter, monkeypatch):
    read, remove = keep_adapter
    monkeypatch.setenv("KEEP_EMAIL", "other@example.test")
    data = connected.post(IMPORT, json={}).raise_for_status().json()
    assert data["status"] == "not_configured"
    assert data["message"] == "Google Keep is not configured for this account."
    read.assert_not_called()
    remove.assert_not_called()


def test_requires_selected_tasks_list(user, keep_adapter):
    read, remove = keep_adapter
    assert callback(user, state=start_state(user), code="auth-code").status_code == 303
    response = user.post(IMPORT, json={})
    assert response.status_code == 409
    assert response.json()["detail"] == "Choose a Google Tasks list in Settings before importing."
    read.assert_not_called()
    remove.assert_not_called()


@pytest.mark.parametrize("title", ["", " \t ", "a" * 201])
def test_rejects_invalid_checklist_title(connected, keep_adapter, title):
    read, remove = keep_adapter
    assert connected.post(IMPORT, json={"keep_list_title": title}).status_code == 422
    read.assert_not_called()
    remove.assert_not_called()


@pytest.mark.parametrize(("error", "status", "detail"), [
    (KeepListNotFound, 404, "Google Keep checklist not found."),
    (IntegrationUnavailable, 502, "Could not load Google Keep checklist items. Try again or check Settings."),
])
def test_reports_keep_read_error(connected, google, keep_adapter, error, status, detail):
    read, remove = keep_adapter
    read.side_effect = error("private upstream detail")
    google.requests.clear()
    response = connected.post(IMPORT, json={})
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    assert google.requests == []
    remove.assert_not_called()


def test_tasks_failure_leaves_keep_untouched(connected, google, keep_adapter):
    read, remove = keep_adapter
    read.return_value = [KeepChecklistItem(id="rice", text="Rice")]
    google.fail = lambda request: request.method == "POST" and request.url.host == "tasks.googleapis.com"
    response = connected.post(IMPORT, json={})
    assert response.status_code == 502
    assert response.json()["detail"].startswith("Google Tasks import failed.")
    remove.assert_not_called()


def test_keep_removal_failure_can_be_retried_without_duplicate_tasks(connected, google, keep_adapter):
    read, remove = keep_adapter
    read.return_value = [KeepChecklistItem(id="rice", text="Rice")]
    remove.side_effect = RuntimeError("private upstream detail")
    data = connected.post(IMPORT, json={}).raise_for_status().json()
    assert data["status"] == "transferred"
    assert data["transferred"] == ["Rice"]
    assert data["removed_from_keep"] is False
    assert "could not be removed from Google Keep" in data["message"]
    assert "private upstream detail" not in data["message"]

    remove.side_effect = None
    remove.return_value = ["rice"]
    retry = connected.post(IMPORT, json={}).raise_for_status().json()
    assert retry["transferred"] == []
    assert retry["skipped"] == ["Rice"]
    assert retry["removed_from_keep"] is True
    assert google.titles() == ["Rice"]


def test_reports_when_not_all_imported_items_were_removed(connected, google, keep_adapter):
    read, remove = keep_adapter
    read.return_value = [KeepChecklistItem(id="rice", text="Rice"), KeepChecklistItem(id="milk", text="Milk")]
    remove.side_effect = None
    remove.return_value = ["rice"]

    data = connected.post(IMPORT, json={}).raise_for_status().json()

    assert data["status"] == "transferred"
    assert data["transferred"] == ["Rice", "Milk"]
    assert google.titles() == ["Milk", "Rice"]
    assert data["removed_from_keep"] is False
    assert "the checklist changed during import" in data["message"]


@pytest.mark.parametrize(("title", "source_role", "mode"), [
    ("ASSISTANT GROCERIES", "grocery", "partial"),
    ("Assistant groceries", "grocery", "timeout"),
    ("HOME PANTRY", "pantry", "move"),
    ("Other list", "pantry", "move"),
    ("Home pantry", "pantry", "copy"),
    ("Assistant groceries", "grocery", "tasks_error"),
])
def test_import_reconciles_source_cursor_around_removal(
    connected, google, keep_adapter, observed_db_sessions, title, source_role, mode,
):
    read, remove = keep_adapter
    read.return_value = [KeepChecklistItem(id="rice", text="Rice"), KeepChecklistItem(id="milk", text="Milk")]
    rice = {"name": "Rice", "checked": False, "local_ids": [1]}
    milk = {"name": "Milk", "checked": False, "local_ids": [2]}
    beans = {"name": "Beans", "checked": False, "local_ids": [3]}
    titles = {"grocery": "Assistant groceries", "pantry": "Home pantry"}
    other_role = "pantry" if source_role == "grocery" else "grocery"
    other = {"note_id": other_role, "rows": {"other-row": {"name": "Pasta", "checked": False}}}
    source = {"note_id": source_role, "rows": {"rice": rice, "milk": milk, "beans": beans}}
    snapshot = {
        "keep_lists": {source_role: source, other_role: other},
        "unrelated": {"saved": True},
    }
    with session() as db:
        user_id = db.scalar(select(User.id).where(User.email == EMAIL))
        db.add(SyncState(user_id=user_id, lists=titles, snapshot=snapshot, mains=[]))
        db.commit()

    def read_cursor():
        with session() as db:
            return db.get(SyncState, user_id).snapshot

    expected = snapshot
    pending = snapshot
    if mode not in {"copy", "tasks_error"} and title.casefold() == titles[source_role].casefold():
        pending = {
            **snapshot,
            "keep_lists": {
                source_role: {**source, "rows": {
                    "beans": beans,
                    "rice": {**rice, "pending_import_removal": True},
                    "milk": {**milk, "pending_import_removal": True},
                }},
                other_role: other,
            },
        }
        expected_rows = {"beans": beans, "milk": milk} if mode == "partial" else {"beans": beans}
        expected = {
            **snapshot,
            "keep_lists": {source_role: {**source, "rows": expected_rows}, other_role: other},
        } if mode != "timeout" else pending

    before_removal = []

    def remove_items(*_):
        before_removal.append((observed_db_sessions[-1].in_transaction(), read_cursor()))
        if mode == "timeout":
            raise subprocess.TimeoutExpired("keep worker", keep_worker.SYNC_TIMEOUT)
        return ["rice"] if mode == "partial" else ["rice", "milk"]

    remove.side_effect = remove_items
    if mode == "tasks_error":
        google.fail = lambda request: request.method == "POST" and request.url.host == "tasks.googleapis.com"
    response = connected.post(IMPORT, json={
        "keep_list_title": title, "remove_from_keep": mode != "copy",
    })

    if mode == "tasks_error":
        assert response.status_code == 502
    else:
        result = response.raise_for_status().json()
        assert result["transferred"] == ["Rice", "Milk"]
        assert result["removed_from_keep"] is (mode == "move")
    assert read_cursor() == expected
    if mode in {"copy", "tasks_error"}:
        remove.assert_not_called()
    else:
        remove.assert_called_once_with(EMAIL, TOKEN, title, read.return_value)
        assert before_removal == [(False, pending)]


def test_import_and_both_syncs_share_exclusivity(connected, google, keep_adapter):
    read, _ = keep_adapter
    read.return_value = [KeepChecklistItem(id="rice", text="Rice")]

    def check_exclusive():
        assert connected.post(f"{BASE}/run").status_code == 409
        assert connected.post(KEEP_SYNC).status_code == 409

    google.during_fetch = check_exclusive
    connected.post(IMPORT, json={}).raise_for_status()
    assert not keep.SYNCING


@pytest.fixture
def keep_note(monkeypatch):
    keep = Mock(spec=gkeepapi.Keep)
    monkeypatch.setattr(gkeepapi, "Keep", Mock(return_value=keep))
    note = List()
    note.title = "  Grocery List "
    keep.all.return_value = [note]
    return keep, note


@pytest.mark.parametrize("lost_response", [False, True])
def test_keep_sync_after_import_preserves_local_rows_and_reconciles_survivors(
    connected, keep_adapter, keep_note, monkeypatch, lost_response,
):
    remote, note = keep_note
    note.title = "Pantry List"
    rice = note.add("Rice")
    milk = note.add("Milk")
    beans = note.add("Beans")
    monkeypatch.setattr(keep_worker, "run_keep_sync", GKeepSyncClient._sync)
    monkeypatch.setattr(keep_worker, "run_keep_list_items", GKeepSyncClient._read_list_items)
    connected.post(KEEP_SYNC).raise_for_status()
    before = {item["name"]: item["id"] for item in connected.get("/api/pantry").raise_for_status().json()}
    connected.delete(f"/api/pantry/{before['Beans']}").raise_for_status()
    assert set(before) == {"Rice", "Milk", "Beans"}

    def remove_items(email, token, title, items):
        milk.text = "Oat milk"
        if lost_response:
            rice.delete()
            remote.sync()
            raise subprocess.TimeoutExpired("keep worker", keep_worker.SYNC_TIMEOUT)
        beans.trash()
        removed = GKeepSyncClient._remove_list_items(email, token, title, items)
        assert removed == [rice.id]
        return removed

    monkeypatch.setattr(keep_worker, "run_keep_remove_items", remove_items)

    result = connected.post(IMPORT, json={"keep_list_title": "Pantry List"}).raise_for_status().json()
    assert result["removed_from_keep"] is False
    assert rice.deleted and not milk.deleted
    assert connected.post(KEEP_SYNC).raise_for_status().json()["status"] == "synced"
    after = {item["name"]: item["id"] for item in connected.get("/api/pantry").raise_for_status().json()}
    assert after == {"Rice": before["Rice"], "Oat milk": before["Milk"]}
    assert connected.get("/api/grocery").raise_for_status().json() == []
    if lost_response:
        assert beans.deleted


def test_read_checklist_only_returns_eligible_items(keep_note):
    keep, note = keep_note
    rice = note.add("  Rice  ")
    note.add("Already checked", checked=True)
    note.add(" ")
    note.add("a" * 201)
    note.add("Trash").trash()
    note.add("Deleted").delete()
    plain = Note()
    plain.title = "Grocery List"
    trashed, archived, deleted = List(), List(), List()
    for extra in (trashed, archived, deleted):
        extra.title = "Grocery List"
        extra.add("Ignore")
    trashed.trash()
    archived.archived = True
    deleted.delete()
    keep.all.return_value += [plain, trashed, archived, deleted]

    assert GKeepSyncClient._read_list_items(EMAIL, TOKEN, " GROCERY LIST ") == [
        KeepChecklistItem(id=rice.id, text="Rice"),
    ]
    keep.authenticate.assert_called_once_with(EMAIL, TOKEN)
    keep.sync.assert_not_called()


def test_checklist_removes_only_requested_unchecked_items(keep_note):
    keep, note = keep_note
    rice = note.add("Rice")
    milk = note.add("Milk")
    done = note.add("Done", checked=True)
    trashed = note.add("Trash")
    trashed.trash()
    requested = [
        KeepChecklistItem(id=rice.id, text="Rice"),
        KeepChecklistItem(id=rice.id, text="Rice"),
        KeepChecklistItem(id=done.id, text="Done"),
        KeepChecklistItem(id=trashed.id, text="Trash"),
        KeepChecklistItem(id="missing", text="Missing"),
    ]

    assert GKeepSyncClient._remove_list_items(EMAIL, TOKEN, "Grocery List", requested) == [rice.id]
    assert rice.deleted and not rice.checked
    assert done.checked and not done.deleted
    assert not milk.deleted and not trashed.deleted
    assert rice not in note.items
    assert not milk.checked and not trashed.checked
    assert GKeepSyncClient._remove_list_items(EMAIL, TOKEN, "Grocery List", requested) == []
    assert GKeepSyncClient._remove_list_items(EMAIL, TOKEN, "Grocery List", []) == []
    keep.sync.assert_called_once_with()


def test_removal_preserves_a_concurrently_edited_item(keep_note):
    keep, note = keep_note
    rice = note.add("Rice")
    items = GKeepSyncClient._read_list_items(EMAIL, TOKEN, "Grocery List")
    rice.text = "Rice noodles"

    assert GKeepSyncClient._remove_list_items(EMAIL, TOKEN, "Grocery List", items) == []
    assert rice in note.items and not rice.deleted and not rice.checked
    keep.sync.assert_not_called()


def test_removal_sync_sends_unchecked_tombstone(monkeypatch):
    keep = gkeepapi.Keep()
    note = keep.createList("Grocery List")
    rice = note.add("Rice")
    for node in keep._findDirtyNodes():
        node.save()
    changes = Mock(return_value={"toVersion": "test", "truncated": False})
    monkeypatch.setattr(keep._keep_api, "changes", changes)
    monkeypatch.setattr(keep, "authenticate", Mock())
    monkeypatch.setattr(gkeepapi, "Keep", Mock(return_value=keep))

    items = [KeepChecklistItem(id=rice.id, text="Rice")]
    assert GKeepSyncClient._remove_list_items(EMAIL, TOKEN, "Grocery List", items) == [rice.id]

    changes.assert_called_once()
    sent = next(node for node in changes.call_args.kwargs["nodes"] if node["id"] == rice.id)
    assert sent["timestamps"]["deleted"] != "1970-01-01T00:00:00.000Z"
    assert sent["checked"] is False


def test_ambiguous_keep_title_is_unavailable(keep_note):
    keep, note = keep_note
    duplicate = List()
    duplicate.title = note.title.strip().upper()
    keep.all.return_value.append(duplicate)
    with pytest.raises(IntegrationUnavailable, match="More than one"):
        GKeepSyncClient._read_list_items(EMAIL, TOKEN, "Grocery List")


def test_worker_round_trips_read_remove_and_missing_list(keep_note, monkeypatch, capsys):
    keep, note = keep_note
    rice = note.add("Rice")

    def run(command, *, input, timeout, check, env, **_kwargs):
        assert command[-2:] == ["-m", "app.keep_worker"]
        assert timeout == keep_worker.SYNC_TIMEOUT and check
        assert "KEEP_MASTER_TOKEN" not in env and TOKEN not in command
        with monkeypatch.context() as patch:
            patch.setattr(keep_worker.sys, "stdin", StringIO(input.decode()))
            patch.setattr(requests.Session, "request", requests.Session.request)
            keep_worker.main()
        return subprocess.CompletedProcess(command, 0, stdout=capsys.readouterr().out.encode())

    monkeypatch.setattr(subprocess, "run", run)
    items = keep_worker.run_keep_list_items(EMAIL, TOKEN, "Grocery List")
    assert items == [KeepChecklistItem(id=rice.id, text="Rice")]
    assert keep_worker.run_keep_remove_items(EMAIL, TOKEN, "Grocery List", items) == [rice.id]
    assert keep_worker.run_keep_list_items(EMAIL, TOKEN, "Grocery List") == []
    with pytest.raises(KeepListNotFound):
        keep_worker.run_keep_list_items(EMAIL, TOKEN, "Missing")
    with pytest.raises(KeepListNotFound):
        keep_worker.run_keep_remove_items(EMAIL, TOKEN, "Missing", items)
    keep.sync.assert_called_once_with()
