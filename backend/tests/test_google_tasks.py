import json
import logging
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, inspect, text

from app import auth, db as database, google_tasks, provider_health
from app.app_settings import decrypt_value
from app.db import get_db, settings
from app.main import app
from app.models import AppSetting, GoogleTasksConnection

BASE = "/api/sync/tasks"
CLIENT_ID = "tasks-client.apps.googleusercontent.com"
CLIENT_SECRET = "private-client-secret"
REFRESH = "private-refresh-token"
ACCESS = "private-access-token"
SECRETS = (CLIENT_SECRET, REFRESH, ACCESS)


class FakeGoogle:
    def __init__(self):
        self.tasks: dict[str, dict] = {}
        self.requests: list[httpx.Request] = []
        self.writes: list[tuple] = []
        self.token_response = None
        self.fail = lambda request: False
        self.during_fetch = lambda: None
        self.created = 0

    def add(self, task_id, title, status="needsAction", **fields):
        self.tasks[task_id] = {"id": task_id, "title": title, "status": status, **fields}

    def complete(self, task_id):
        completed = (datetime.now(timezone.utc) + timedelta(seconds=2)).isoformat()
        self.tasks[task_id].update(status="completed", completed=completed, hidden=True)

    def titles(self, status="needsAction"):
        return sorted(task["title"] for task in self.tasks.values()
                      if task["status"] == status and not task.get("deleted"))

    def __call__(self, request):
        self.requests.append(request)
        if self.fail(request):
            return httpx.Response(500, text=f"upstream {REFRESH} {ACCESS} {CLIENT_SECRET}")
        if request.url.host == "oauth2.googleapis.com":
            if self.token_response:
                return self.token_response
            form = {key: value[0] for key, value in parse_qs(request.content.decode()).items()}
            assert (form["client_id"], form["client_secret"]) == (CLIENT_ID, CLIENT_SECRET)
            body = {"access_token": ACCESS}
            if form["grant_type"] == "authorization_code":
                assert form["code"] == "auth-code"
                assert form["redirect_uri"] == "http://testserver/api/sync/tasks/oauth/callback"
                body |= {"refresh_token": REFRESH, "scope": google_tasks.SCOPE}
            else:
                assert form["refresh_token"] == REFRESH
            return httpx.Response(200, json=body)
        assert request.url.host == "tasks.googleapis.com"
        assert request.headers["Authorization"] == f"Bearer {ACCESS}"
        path = request.url.path.removeprefix("/tasks/v1")
        if path == "/users/@me/lists":
            if request.url.params.get("pageToken") == "2":
                return httpx.Response(200, json={"items": [{"id": "work", "title": "Work", "etag": "x"}]})
            return httpx.Response(200, json={"items": [{"id": "list-1", "title": "Groceries"}], "nextPageToken": "2"})
        if request.method == "GET":
            assert path == "/lists/list-1/tasks"
            for flag in ("showCompleted", "showHidden", "showDeleted"):
                assert request.url.params[flag] == "true"
            items = [dict(task) for task in self.tasks.values()]
            self.during_fetch()
            return httpx.Response(200, json={"items": items})
        task_id = path.removeprefix("/lists/list-1/tasks").lstrip("/")
        body = json.loads(request.content) if request.content else {}
        self.writes.append((request.method, task_id, body))
        if request.method == "POST":
            self.created += 1
            task_id = f"new-{self.created}"
            self.add(task_id, body["title"])
            return httpx.Response(200, json=self.tasks[task_id])
        if request.method == "DELETE":
            self.tasks[task_id]["deleted"] = True
            return httpx.Response(204)
        assert request.method == "PATCH"
        self.tasks[task_id].update(body)
        return httpx.Response(200, json=self.tasks[task_id])


@pytest.fixture
def google(monkeypatch):
    for name in ("GOOGLE_CLIENT_ID", "GOOGLE_TASKS_ENABLED", "CONFIG_ENCRYPTION_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", CLIENT_SECRET)
    fake = FakeGoogle()
    client_type = httpx.Client

    def mock_client(**kwargs):
        assert 0 < kwargs["timeout"] <= 10
        return client_type(transport=httpx.MockTransport(fake), **kwargs)

    monkeypatch.setattr(google_tasks, "Client", mock_client)
    return fake


@pytest.fixture
def user(client, google, monkeypatch):
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    monkeypatch.setattr(settings, "google_client_id", CLIENT_ID)
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", lambda credential, *_: {
        "email": credential, "sub": credential, "email_verified": True,
    })
    sign_in(client, "owner@example.test")
    return client


def sign_in(client, email):
    client.cookies.clear()
    client.post("/api/auth/google", json={"credential": email}).raise_for_status()


@contextmanager
def session():
    with contextmanager(app.dependency_overrides[get_db])() as db:
        yield db


def start_state(client):
    url = client.get(f"{BASE}/oauth/start").json()["auth_url"]
    return parse_qs(urlsplit(url).query)["state"][0]


def callback(client, **params):
    return client.get(f"{BASE}/oauth/callback", params=params, follow_redirects=False)


@pytest.fixture
def connected(user):
    response = callback(user, state=start_state(user), code="auth-code")
    assert response.status_code == 303
    user.put(f"{BASE}/config", json={"tasklist_id": "list-1", "tasklist_title": "Groceries"}).raise_for_status()
    return user


def sync(client):
    response = client.post(f"{BASE}/run")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "synced"


def names(client, kind):
    return sorted(item["name"] for item in client.get(f"/api/{kind}").json())


def add(client, kind, name, **fields):
    response = client.post(f"/api/{kind}", json={"name": name, **fields})
    response.raise_for_status()
    return response.json()["id"]


def assert_private(text_value):
    for secret in SECRETS:
        assert secret not in text_value


@pytest.mark.parametrize(("method", "path"), [
    ("get", "/oauth/start"), ("get", "/oauth/callback"), ("delete", "/connection"), ("get", "/config"),
    ("put", "/config"), ("get", "/lists"), ("post", "/run"),
])
def test_endpoints_require_a_session(client, method, path):
    assert client.request(method, BASE + path, json={}).status_code == 401


def test_start_builds_offline_consent_url(user, monkeypatch):
    result = user.get(f"{BASE}/oauth/start").json()
    assert set(result) == {"auth_url", "redirect_uri"}
    assert result["redirect_uri"] == "http://testserver/api/sync/tasks/oauth/callback"
    url = urlsplit(result["auth_url"])
    assert (url.netloc, url.path) == ("accounts.google.com", "/o/oauth2/v2/auth")
    query = {key: value[0] for key, value in parse_qs(url.query).items()}
    state = query.pop("state")
    assert query == {
        "client_id": CLIENT_ID, "redirect_uri": result["redirect_uri"], "response_type": "code",
        "scope": "https://www.googleapis.com/auth/tasks", "access_type": "offline", "prompt": "consent",
    }
    with pytest.raises(jwt.InvalidTokenError):
        jwt.decode(state, settings.jwt_secret, algorithms=["HS256"])
    monkeypatch.setattr(settings, "secure_cookies", True)
    assert user.get(f"{BASE}/config").json()["redirect_uri"].startswith("https://testserver/")


def test_unconfigured_install(user, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")
    assert user.get(f"{BASE}/oauth/start").status_code == 503
    config = user.get(f"{BASE}/config").json()
    assert (config["configured"], config["connected"]) == (False, False)
    assert user.get(f"{BASE}/lists").status_code == 502
    assert user.post(f"{BASE}/run").json()["status"] == "not_configured"
    assert user.put(f"{BASE}/config", json={"tasklist_id": "a", "tasklist_title": "A"}).status_code == 409


def test_callback_stores_only_an_encrypted_refresh_token(user, google):
    response = callback(user, state=start_state(user), code="auth-code")
    assert (response.status_code, response.headers["location"]) == (303, "/?tasks=connected")
    with session() as db:
        row = db.get(GoogleTasksConnection, 1)
        assert row.refresh_token != REFRESH and decrypt_value(row.refresh_token) == REFRESH
        assert_private(json.dumps(row.snapshot))
    config = user.get(f"{BASE}/config")
    assert config.json() == {
        "configured": True, "connected": True, "tasklist_id": None, "tasklist_title": None,
        "last_synced_at": None, "redirect_uri": "http://testserver/api/sync/tasks/oauth/callback",
    }
    assert_private(config.text)
    assert user.post(f"{BASE}/run").status_code == 409
    assert user.delete(f"{BASE}/connection").status_code == 204
    assert user.delete(f"{BASE}/connection").status_code == 204
    with session() as db:
        assert db.get(GoogleTasksConnection, 1) is None
    assert user.get(f"{BASE}/config").json()["connected"] is False


def test_callback_rejects_forged_expired_and_foreign_state(user, google):
    state = start_state(user)
    past = datetime.now(timezone.utc) - timedelta(hours=1)
    expired = jwt.encode({"uid": 1, "iat": past, "exp": past}, google_tasks.state_key(), algorithm="HS256")
    forged = jwt.encode({"uid": 1, "iat": past, "exp": past + timedelta(days=1)},
                        "x" * 40, algorithm="HS256")
    for bad in ("", "garbage", expired, forged):
        assert callback(user, state=bad, code="auth-code").status_code == 400
    sign_in(user, "other@example.test")
    assert callback(user, state=state, code="auth-code").status_code == 400
    assert not google.requests
    assert user.get(f"{BASE}/config").json()["connected"] is False


def test_callback_denied_consent(user, google):
    response = callback(user, state=start_state(user), error="access_denied")
    assert response.headers["location"] == "/?tasks=denied"
    assert not google.requests


@pytest.mark.parametrize("response", [
    httpx.Response(400, json={"error": "invalid_grant", "error_description": " ".join(SECRETS)}),
    httpx.Response(200, json={"access_token": ACCESS}),
    httpx.Response(200, json={"access_token": ACCESS, "refresh_token": REFRESH, "scope": "openid"}),
    httpx.Response(200, text=REFRESH),
    httpx.Response(200, json=[REFRESH]),
])
def test_callback_sanitizes_token_failures(user, google, caplog, response):
    caplog.set_level(logging.DEBUG)
    google.token_response = response
    result = callback(user, state=start_state(user), code="auth-code")
    assert result.status_code == 502
    assert_private(result.text + caplog.text)
    assert user.get(f"{BASE}/config").json()["connected"] is False


def test_lists_refresh_the_access_token_and_paginate(connected, google):
    google.requests.clear()
    assert connected.get(f"{BASE}/lists").json() == {"lists": [
        {"id": "list-1", "title": "Groceries"}, {"id": "work", "title": "Work"},
    ]}
    assert google.requests[0].url.host == "oauth2.googleapis.com"
    assert b"grant_type=refresh_token" in google.requests[0].content


@pytest.mark.parametrize("failing_host", ["oauth2.googleapis.com", "tasks.googleapis.com"])
def test_upstream_errors_are_sanitized(connected, google, caplog, failing_host):
    caplog.set_level(logging.DEBUG)
    add(connected, "grocery", "Eggs")
    google.fail = lambda request: request.url.host == failing_host
    for response in (connected.get(f"{BASE}/lists"), connected.post(f"{BASE}/run")):
        assert response.status_code == 502
        assert_private(response.text)
    assert_private(caplog.text)
    assert names(connected, "grocery") == ["Eggs"]
    assert connected.get(f"{BASE}/config").json()["last_synced_at"] is None


def test_timeouts_become_502(connected, google):
    def timeout(request):
        raise httpx.ReadTimeout(REFRESH, request=request)

    google.fail = timeout
    response = connected.post(f"{BASE}/run")
    assert response.status_code == 502
    assert_private(response.text)


def test_first_sync_merges_without_duplicating_stock(connected, google):
    add(connected, "grocery", "Eggs")
    add(connected, "grocery", "Coffee")
    add(connected, "grocery", "Bread")
    add(connected, "pantry", "Rice", quantity="3")
    google.add("a", "Milk")
    google.add("b", "eggs")
    google.add("c", "Rice", "completed", completed="2020-01-01T00:00:00.000Z", hidden=True)
    google.add("d", "Flour", "completed", completed="2020-01-01T00:00:00.000Z")
    google.add("e", "flour", "completed", completed="2020-01-02T00:00:00.000Z")
    google.add("f", "Coffee", "completed", completed="2020-01-01T00:00:00.000Z")
    google.complete("f")
    google.add("g", "Bread", "completed", completed="2020-01-01T00:00:00.000Z")
    google.add("h", "  ")
    sync(connected)
    assert names(connected, "grocery") == ["Bread", "Eggs", "Milk"]
    assert names(connected, "pantry") == ["Coffee", "Flour", "Rice"]
    assert connected.get("/api/pantry").json()[-1]["quantity"] == "3.000"
    assert google.writes == [("POST", "", {"title": "Bread"})]
    before = (connected.get("/api/grocery").json(), connected.get("/api/pantry").json())
    google.writes.clear()
    sync(connected)
    assert google.writes == []
    assert (connected.get("/api/grocery").json(), connected.get("/api/pantry").json()) == before
    assert connected.get(f"{BASE}/config").json()["last_synced_at"]


def test_remote_changes_after_first_sync(connected, google):
    for task_id, title in (("a", "Milk"), ("b", "Jam"), ("c", "Soda"), ("d", "Oats")):
        google.add(task_id, title)
    add(connected, "pantry", "Jam", quantity="2")
    sync(connected)
    oats = next(item for item in connected.get("/api/grocery").json() if item["name"] == "Oats")
    connected.patch(f"/api/grocery/{oats['id']}", json={"price": "4.50"}).raise_for_status()
    google.complete("a")
    google.complete("b")
    google.tasks["c"]["deleted"] = True
    google.tasks["d"]["title"] = "Rolled oats"
    sync(connected)
    assert names(connected, "grocery") == ["Rolled oats"]
    assert names(connected, "pantry") == ["Jam", "Milk"]
    google.tasks["a"].update(status="needsAction", completed=None)
    sync(connected)
    assert names(connected, "grocery") == ["Milk", "Rolled oats"]
    assert names(connected, "pantry") == ["Jam"]
    assert google.writes == []


def test_local_changes_are_pushed_once(connected, google):
    for task_id, title in (("a", "Milk"), ("b", "Jam"), ("c", "Oats")):
        google.add(task_id, title)
    sync(connected)
    items = {item["name"]: item["id"] for item in connected.get("/api/grocery").json()}
    connected.post(f"/api/grocery/{items['Milk']}/check").raise_for_status()
    connected.delete(f"/api/grocery/{items['Jam']}").raise_for_status()
    connected.patch(f"/api/grocery/{items['Oats']}", json={"name": "Steel oats"}).raise_for_status()
    add(connected, "grocery", "Apples")
    add(connected, "grocery", "apples")
    sync(connected)
    assert sorted(google.writes, key=str) == sorted([
        ("PATCH", "a", {"status": "completed"}), ("DELETE", "b", {}),
        ("PATCH", "c", {"title": "Steel oats"}), ("POST", "", {"title": "Apples"}),
    ], key=str)
    google.writes.clear()
    sync(connected)
    assert google.writes == []
    assert names(connected, "pantry") == ["Milk"]
    assert names(connected, "grocery") == ["Apples", "Steel oats", "apples"]

    pantry_milk = connected.get("/api/pantry").json()[0]["id"]
    connected.post(f"/api/pantry/{pantry_milk}/check").raise_for_status()
    sync(connected)
    assert google.writes == [("POST", "", {"title": "Milk"})]
    assert names(connected, "pantry") == []
    sync(connected)
    assert len(google.writes) == 1
    assert "Milk" in names(connected, "grocery")


def test_retry_after_partial_push_neither_repeats_nor_undoes(connected, google):
    google.add("a", "Milk")
    sync(connected)
    milk = connected.get("/api/grocery").json()[0]["id"]
    add(connected, "grocery", "Apples")
    add(connected, "grocery", "Pears")
    connected.post(f"/api/grocery/{milk}/check").raise_for_status()
    google.fail = lambda request: request.method == "POST" and b"Pears" in request.content
    assert connected.post(f"{BASE}/run").status_code == 502
    google.fail = lambda request: False
    connected.delete(f"/api/grocery/{connected.get('/api/grocery').json()[0]['id']}").raise_for_status()
    google.writes.clear()
    sync(connected)
    assert sorted(method for method, _, _ in google.writes) == ["DELETE", "POST"]
    assert google.titles() == ["Pears"]
    assert google.titles("completed") == ["Milk"]
    assert names(connected, "grocery") == ["Pears"]
    assert names(connected, "pantry") == ["Milk"]


def test_concurrent_local_change_is_rejected_then_converges(connected, google):
    add(connected, "grocery", "Apples")
    google.add("a", "Milk")

    def edit_during_fetch():
        google.during_fetch = lambda: None
        add(connected, "grocery", "Pears")

    google.during_fetch = edit_during_fetch
    assert connected.post(f"{BASE}/run").status_code == 409
    assert names(connected, "grocery") == ["Apples", "Pears"]
    sync(connected)
    assert names(connected, "grocery") == ["Apples", "Milk", "Pears"]
    assert google.titles() == ["Apples", "Milk", "Pears"]


def test_disconnect_during_sync_is_rejected(connected, google):
    google.add("a", "Milk")

    def disconnect():
        connected.delete(f"{BASE}/connection").raise_for_status()

    google.during_fetch = disconnect
    assert connected.post(f"{BASE}/run").status_code == 409
    assert names(connected, "grocery") == []
    assert connected.get(f"{BASE}/config").json()["connected"] is False


def test_price_edit_does_not_undo_a_google_check_off(connected, google):
    milk = add(connected, "grocery", "Milk")
    google.add("a", "Milk")
    google.complete("a")
    with session() as db:
        past = datetime.now(timezone.utc) - timedelta(days=1)
        db.execute(text("UPDATE grocery_items SET created_at = :past"), {"past": past})
        db.commit()
    google.tasks["a"]["completed"] = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    connected.patch(f"/api/grocery/{milk}", json={"price": "3.00"}).raise_for_status()
    sync(connected)
    assert (names(connected, "grocery"), names(connected, "pantry")) == ([], ["Milk"])
    assert google.writes == []


def test_overlapping_sync_is_rejected_without_duplicating_tasks(connected, google):
    add(connected, "grocery", "Apples")
    statuses = []

    def overlap():
        google.during_fetch = lambda: None
        statuses.append(connected.post(f"{BASE}/run").status_code)

    google.during_fetch = overlap
    sync(connected)
    assert statuses == [409]
    assert google.titles() == ["Apples"]
    sync(connected)


def test_deleting_a_task_drops_every_grocery_row_it_stood_for(connected, google):
    add(connected, "grocery", "Apples")
    add(connected, "grocery", "apples")
    google.add("a", "Milk")
    add(connected, "grocery", "Milk")
    add(connected, "grocery", "milk")
    sync(connected)
    apples = next(task_id for task_id, task in google.tasks.items() if task["title"] == "Apples")
    google.tasks[apples]["deleted"] = google.tasks["a"]["deleted"] = True
    google.writes.clear()
    sync(connected)
    assert names(connected, "grocery") == []
    assert google.writes == []


def test_row_added_after_the_last_sync_survives_a_task_deletion(connected, google):
    google.add("a", "Milk")
    sync(connected)
    add(connected, "grocery", "milk")
    google.tasks["a"]["deleted"] = True
    sync(connected)
    assert names(connected, "grocery") == ["milk"]
    assert google.titles() == ["milk"]


@pytest.mark.parametrize("renamed", ["a", "b"])
def test_renaming_one_of_two_tasks_sharing_a_row_leaves_the_other_alone(connected, google, renamed):
    google.add("a", "Milk")
    google.add("b", "Milk")
    sync(connected)
    google.tasks[renamed]["title"] = "Oat milk"
    for _ in range(2):
        sync(connected)
        assert names(connected, "grocery") == ["Milk", "Oat milk"]
        assert google.titles() == ["Milk", "Oat milk"]
    assert google.writes == []


def test_renaming_both_tasks_sharing_a_row_keeps_both_names(connected, google):
    google.add("a", "Milk")
    google.add("b", "Milk")
    sync(connected)
    google.tasks["a"]["title"] = "Oat milk"
    google.tasks["b"]["title"] = "Soy milk"
    for _ in range(2):
        sync(connected)
        assert names(connected, "grocery") == ["Oat milk", "Soy milk"]
    assert google.writes == []


def test_rename_with_completion_stocks_the_new_name(connected, google):
    google.add("a", "Milk")
    add(connected, "grocery", "Milk")
    add(connected, "grocery", "milk")
    sync(connected)
    google.tasks["a"]["title"] = "Oat milk"
    google.complete("a")
    sync(connected)
    assert (names(connected, "grocery"), names(connected, "pantry")) == ([], ["Oat milk"])
    assert google.writes == []


def test_rename_with_reopening_moves_the_old_stock_back(connected, google):
    google.add("a", "Milk")
    sync(connected)
    google.complete("a")
    sync(connected)
    google.tasks["a"].update(title="Oat milk", status="needsAction", completed=None)
    for _ in range(2):
        sync(connected)
        assert (names(connected, "grocery"), names(connected, "pantry")) == (["Oat milk"], [])
    assert google.writes == []


def test_connections_are_per_user(connected):
    sign_in(connected, "other@example.test")
    config = connected.get(f"{BASE}/config").json()
    assert (config["connected"], config["tasklist_id"]) == (False, None)
    assert connected.post(f"{BASE}/run").json()["status"] == "not_configured"


def test_setup_credentials_status_and_probe(user, google, monkeypatch):
    monkeypatch.delenv("GOOGLE_CLIENT_SECRET")
    assert user.get("/api/setup/status").json()["providers"]["google_tasks"]["configured"] is False
    saved = user.put("/api/setup/credentials", json={"google_client_secret": CLIENT_SECRET})
    assert saved.json()["google_client_secret"] == {"configured": True, "hint": "••••cret"}
    assert saved.json()["toggles"]["google_tasks"] is True
    assert_private(saved.text)
    with session() as db:
        row = db.get(AppSetting, "google_client_secret")
        assert row.is_secret and decrypt_value(row.value) == CLIENT_SECRET != row.value
    assert user.get("/api/setup/status").json()["providers"]["google_tasks"]["configured"] is True
    client_type = httpx.Client
    for error, status in (("invalid_grant", "ok"), ("invalid_client", "error")):
        monkeypatch.setattr(provider_health, "Client", lambda **kwargs: client_type(
            transport=httpx.MockTransport(lambda _: httpx.Response(400, json={"error": error})), **kwargs,
        ))
        assert user.post("/api/setup/test/google_tasks").json()["status"] == status
    off = user.put("/api/setup/credentials", json={"google_tasks_enabled": False}).json()
    assert off["toggles"]["google_tasks"] is False
    assert user.get(f"{BASE}/oauth/start").status_code == 503


def test_migration_0003_is_idempotent_and_drops_rows_that_outlived_a_restore(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(database, "engine", engine)
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(backend_dir / "alembic.ini")
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    try:
        command.upgrade(config, "head")
        assert "created_at" in {column["name"] for column in inspect(engine).get_columns("grocery_items")}
        columns = {column["name"] for column in inspect(engine).get_columns("google_tasks_connections")}
        assert columns == set(GoogleTasksConnection.__table__.columns.keys())
        with engine.begin() as conn:
            conn.execute(text(
                "INSERT INTO google_tasks_connections (user_id, refresh_token, snapshot) VALUES (1, 'x', '{}')"
            ))
        command.upgrade(config, "head")
        with engine.connect() as conn:
            assert conn.scalar(text("SELECT count(*) FROM google_tasks_connections")) == 1
        for _ in range(2):
            command.stamp(config, "0002")
            command.upgrade(config, "head")
            with engine.connect() as conn:
                assert conn.scalar(text("SELECT count(*) FROM google_tasks_connections")) == 0
                assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0004"
    finally:
        engine.dispose()
