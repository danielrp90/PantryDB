import subprocess
from io import StringIO
from unittest.mock import Mock

import gkeepapi
import pytest
import requests
from gkeepapi.node import List, Note

from app import google_tasks, keep_worker
from app.integrations import GKeepSyncClient, IntegrationUnavailable, KeepChecklistItem, KeepListNotFound
from test_google_tasks import BASE, callback, connected, google, start_state, user

IMPORT = f"{BASE}/import-keep"
EMAIL = "owner@example.test"
TOKEN = "synthetic-keep-token"


@pytest.fixture
def keep_adapter(monkeypatch):
    monkeypatch.setenv("KEEP_EMAIL", EMAIL)
    monkeypatch.setenv("KEEP_MASTER_TOKEN", TOKEN)
    monkeypatch.setenv("KEEP_ENABLED", "true")
    read = Mock(return_value=[])
    check = Mock(return_value=1)
    monkeypatch.setattr(keep_worker, "run_keep_list_items", read)
    monkeypatch.setattr(keep_worker, "run_keep_check_items", check)
    return read, check


def test_moves_unchecked_items_without_duplicating_open_tasks(
    connected, google, keep_adapter, observed_db_sessions,
):
    read, check = keep_adapter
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

    def check_items(*_):
        assert_no_transaction()
        assert google.titles() == ["Green   Beans", "Milk", "Rice"]
        return len(items)

    read.side_effect = read_items
    check.side_effect = check_items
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
    check.assert_called_once_with(EMAIL, TOKEN, "My Grocery List", [item.id for item in items])


def test_copies_without_checking_keep(connected, google, keep_adapter):
    read, check = keep_adapter
    connected.put("/api/sync/keep/config", json={
        "pantry": "Pantry List", "grocery": "Assistant groceries", "mains": "MealPlannerMains",
    }).raise_for_status()
    read.return_value = [KeepChecklistItem(id="rice", text="Rice")]
    data = connected.post(IMPORT, json={"keep_list_title": None, "remove_from_keep": False}).raise_for_status().json()
    assert data["keep_list_title"] == "Assistant groceries"
    assert data["transferred"] == google.titles() == ["Rice"]
    assert data["removed_from_keep"] is False
    read.assert_called_once_with(EMAIL, TOKEN, "Assistant groceries")
    check.assert_not_called()


def test_empty_default_checklist_does_not_contact_tasks(connected, google, keep_adapter):
    read, check = keep_adapter
    google.requests.clear()
    data = connected.post(IMPORT, json={}).raise_for_status().json()
    assert data["status"] == "transferred"
    assert data["keep_list_title"] == "Grocery List"
    assert "No unchecked items" in data["message"]
    assert data["transferred"] == data["skipped"] == []
    assert data["removed_from_keep"] is False
    assert google.requests == []
    read.assert_called_once_with(EMAIL, TOKEN, "Grocery List")
    check.assert_not_called()


def test_not_configured_when_tasks_are_not_connected(user, keep_adapter):
    read, check = keep_adapter
    data = user.post(IMPORT, json={}).raise_for_status().json()
    assert data["status"] == "not_configured"
    assert data["message"] == "Google Tasks is not connected for this account."
    read.assert_not_called()
    check.assert_not_called()


def test_not_configured_when_keep_belongs_to_another_account(connected, keep_adapter, monkeypatch):
    read, check = keep_adapter
    monkeypatch.setenv("KEEP_EMAIL", "other@example.test")
    data = connected.post(IMPORT, json={}).raise_for_status().json()
    assert data["status"] == "not_configured"
    assert data["message"] == "Google Keep is not configured for this account."
    read.assert_not_called()
    check.assert_not_called()


def test_requires_selected_tasks_list(user, keep_adapter):
    read, check = keep_adapter
    assert callback(user, state=start_state(user), code="auth-code").status_code == 303
    response = user.post(IMPORT, json={})
    assert response.status_code == 409
    assert response.json()["detail"] == "Choose a Google Tasks list in Settings before importing."
    read.assert_not_called()
    check.assert_not_called()


@pytest.mark.parametrize("title", ["", " \t ", "a" * 201])
def test_rejects_invalid_checklist_title(connected, keep_adapter, title):
    read, check = keep_adapter
    assert connected.post(IMPORT, json={"keep_list_title": title}).status_code == 422
    read.assert_not_called()
    check.assert_not_called()


@pytest.mark.parametrize(("error", "status", "detail"), [
    (KeepListNotFound, 404, "Google Keep checklist not found."),
    (IntegrationUnavailable, 502, "Could not load Google Keep checklist items. Try again or check Settings."),
])
def test_reports_keep_read_error(connected, google, keep_adapter, error, status, detail):
    read, check = keep_adapter
    read.side_effect = error("private upstream detail")
    google.requests.clear()
    response = connected.post(IMPORT, json={})
    assert response.status_code == status
    assert response.json() == {"detail": detail}
    assert google.requests == []
    check.assert_not_called()


def test_tasks_failure_leaves_keep_untouched(connected, google, keep_adapter):
    read, check = keep_adapter
    read.return_value = [KeepChecklistItem(id="rice", text="Rice")]
    google.fail = lambda request: request.method == "POST" and request.url.host == "tasks.googleapis.com"
    response = connected.post(IMPORT, json={})
    assert response.status_code == 502
    assert response.json()["detail"].startswith("Google Tasks import failed.")
    check.assert_not_called()


def test_keep_check_failure_can_be_retried_without_duplicate_tasks(connected, google, keep_adapter):
    read, check = keep_adapter
    read.return_value = [KeepChecklistItem(id="rice", text="Rice")]
    check.side_effect = RuntimeError("private upstream detail")
    data = connected.post(IMPORT, json={}).raise_for_status().json()
    assert data["status"] == "transferred"
    assert data["transferred"] == ["Rice"]
    assert data["removed_from_keep"] is False
    assert "could not be checked off in Google Keep" in data["message"]
    assert "private upstream detail" not in data["message"]

    check.side_effect = None
    retry = connected.post(IMPORT, json={}).raise_for_status().json()
    assert retry["transferred"] == []
    assert retry["skipped"] == ["Rice"]
    assert retry["removed_from_keep"] is True
    assert google.titles() == ["Rice"]


def test_import_and_tasks_sync_share_exclusivity(connected, google, keep_adapter):
    read, _ = keep_adapter
    read.return_value = [KeepChecklistItem(id="rice", text="Rice")]

    def check_exclusive():
        assert connected.post(f"{BASE}/run").status_code == 409

    google.during_fetch = check_exclusive
    connected.post(IMPORT, json={}).raise_for_status()
    assert not google_tasks.SYNCING


@pytest.fixture
def keep_note(monkeypatch):
    keep = Mock(spec=gkeepapi.Keep)
    monkeypatch.setattr(gkeepapi, "Keep", Mock(return_value=keep))
    note = List()
    note.title = "  Grocery List "
    keep.all.return_value = [note]
    return keep, note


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


def test_checklist_updates_only_requested_unchecked_items(keep_note):
    keep, note = keep_note
    rice = note.add("Rice")
    milk = note.add("Milk")
    done = note.add("Done", checked=True)
    trashed = note.add("Trash")
    trashed.trash()
    ids = [rice.id, rice.id, done.id, trashed.id, "missing"]

    assert GKeepSyncClient._check_list_items(EMAIL, TOKEN, "Grocery List", ids) == 1
    assert rice.checked and done.checked
    assert not milk.checked and not trashed.checked
    assert GKeepSyncClient._check_list_items(EMAIL, TOKEN, "Grocery List", ids) == 0
    assert GKeepSyncClient._check_list_items(EMAIL, TOKEN, "Grocery List", []) == 0
    keep.sync.assert_called_once_with()


def test_ambiguous_keep_title_is_unavailable(keep_note):
    keep, note = keep_note
    duplicate = List()
    duplicate.title = note.title.strip().upper()
    keep.all.return_value.append(duplicate)
    with pytest.raises(IntegrationUnavailable, match="More than one"):
        GKeepSyncClient._read_list_items(EMAIL, TOKEN, "Grocery List")


def test_worker_round_trips_read_check_and_missing_list(keep_note, monkeypatch, capsys):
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
    assert keep_worker.run_keep_list_items(EMAIL, TOKEN, "Grocery List") == [
        KeepChecklistItem(id=rice.id, text="Rice"),
    ]
    assert keep_worker.run_keep_check_items(EMAIL, TOKEN, "Grocery List", [rice.id]) == 1
    assert keep_worker.run_keep_list_items(EMAIL, TOKEN, "Grocery List") == []
    with pytest.raises(KeepListNotFound):
        keep_worker.run_keep_list_items(EMAIL, TOKEN, "Missing")
    with pytest.raises(KeepListNotFound):
        keep_worker.run_keep_check_items(EMAIL, TOKEN, "Missing", [rice.id])
    keep.sync.assert_called_once_with()
