from base64 import b64encode
from contextlib import contextmanager
from io import StringIO
import json
from pathlib import Path
import re
import subprocess
from unittest.mock import Mock

import gpsoauth
import httpx
import pytest
from alembic import command
from alembic.config import Config
from cryptography.fernet import InvalidToken
from sqlalchemy import create_engine, delete, text
from sqlalchemy.exc import SQLAlchemyError

from app import auth, db, keep_worker, provider_health
from app.app_settings import decrypt_value, encrypt_value, save_settings
from app.db import get_db, settings
from app.llm_provider import LlmClient
from app.main import app
from app.models import AppSetting, User

CONFIG = "/api/config"
BOOTSTRAP = "/api/setup/bootstrap"
CREDENTIALS = "/api/setup/credentials"
KEEP_EXCHANGE = "/api/setup/keep/exchange"
KEEP_OAUTH = "oauth2_4/test-oauth-token"
GOOGLE_ID = "first-client.apps.googleusercontent.com"
NEXT_GOOGLE_ID = "next-client.apps.googleusercontent.com"
EMAIL = "owner@example.test"
SECRETS = {
    "kroger_client_id": "kroger-client-test",
    "kroger_client_secret": "kroger-secret-test",
    "keep_email": "keeper@example.test",
    "keep_master_token": "keep-token-test",
}


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    for name in (*SECRETS, "google_client_id", "allowed_emails", "kroger_location_id",
                 "azure_standard_enabled", "themealdb_enabled", "kroger_enabled", "keep_enabled",
                 "ollama_enabled", "llm_provider", "llm_base_url", "llm_model", "llm_api_key", "config_encryption_key",
                 "google_client_secret", "google_tasks_enabled"):
        monkeypatch.delenv(name.upper(), raising=False)


def test_restoring_0001_with_settings_table_reapplies_0002(monkeypatch):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(db, "engine", engine)
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(backend_dir / "alembic.ini")
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    try:
        command.upgrade(config, "head")
        with engine.begin() as conn:
            conn.execute(text("INSERT INTO users (subject, email, name) VALUES ('old', 'old@example.test', 'Old')"))
            conn.execute(text("INSERT INTO app_settings (key, value, is_secret) VALUES ('themealdb_enabled', 'true', false)"))
        for _ in range(2):
            command.stamp(config, "0001")
            command.upgrade(config, "head")
            with engine.connect() as conn:
                assert conn.execute(text("SELECT key, value FROM app_settings ORDER BY key")).all() == [
                    ("bootstrap_completed", "true"), ("themealdb_enabled", "true"),
                ]
                assert conn.scalar(text("SELECT version_num FROM alembic_version")) == "0008"
    finally:
        engine.dispose()


def test_encryption_uses_config_key_or_jwt_secret(monkeypatch):
    fallback = encrypt_value("stored value")
    assert fallback != encrypt_value("stored value")
    assert decrypt_value(fallback) == "stored value"
    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", "test-independent-key-for-credentials")
    with pytest.raises(InvalidToken):
        decrypt_value(fallback)
    independent = encrypt_value("stored value")
    monkeypatch.setattr(settings, "jwt_secret", "another-jwt-secret-for-testing-only")
    assert decrypt_value(independent) == "stored value"
    monkeypatch.delenv("CONFIG_ENCRYPTION_KEY")
    with pytest.raises(InvalidToken):
        decrypt_value(independent)


def test_bootstrap_validates_and_locks_after_first_sign_in(client, monkeypatch):
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    assert client.get(CONFIG).json()["bootstrap_available"] is True
    assert client.post(BOOTSTRAP, json={"google_client_id": "not-google"}).status_code == 422
    assert client.get(CONFIG).json()["bootstrap_available"] is True
    result = client.post(BOOTSTRAP, json={"google_client_id": GOOGLE_ID, "allowed_emails": EMAIL})
    assert result.status_code == 200
    assert result.json() == {
        "google_client_id": GOOGLE_ID, "allowed_emails_configured": True, "bootstrap_available": True,
    }
    assert EMAIL not in result.text
    assert client.get(CONFIG).json()["google_client_id"] == GOOGLE_ID
    assert client.get("/api/setup/status").json()["auth"] == {
        "google_configured": True, "dev_auth_enabled": False, "allowed_emails_configured": True,
        "secure_cookies": False,
    }
    assert client.post("/api/auth/dev-login").status_code == 404
    assert client.get("/api/auth/config").json()["google_client_id"] == GOOGLE_ID

    def verify(credential, _request, audience):
        assert audience == GOOGLE_ID
        return {"email": credential, "email_verified": True, "sub": "first-owner"}

    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verify)
    assert client.post("/api/auth/google", json={"credential": "denied@example.test"}).status_code == 403
    assert client.get(CONFIG).json()["bootstrap_available"] is True
    assert client.post("/api/auth/google", json={"credential": EMAIL.upper()}).status_code == 200
    assert client.get(CONFIG).json()["bootstrap_available"] is False
    assert client.post(BOOTSTRAP, json={"google_client_id": NEXT_GOOGLE_ID}).status_code == 409
    assert client.get(CONFIG).json()["google_client_id"] == GOOGLE_ID
    assert client.put(CREDENTIALS, json={"google_client_id": None}).json()["google_client_id"] == ""
    with contextmanager(app.dependency_overrides[get_db])() as db:
        db.execute(delete(User))
        db.commit()
    assert client.get(CONFIG).json()["bootstrap_available"] is False
    assert client.post(BOOTSTRAP, json={"google_client_id": GOOGLE_ID}).status_code == 409


@pytest.mark.parametrize("blocker", ["existing-user", "env"])
def test_bootstrap_rejects_existing_setup(client, monkeypatch, blocker):
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    if blocker == "existing-user":
        with contextmanager(app.dependency_overrides[get_db])() as db:
            db.add(User(subject="existing-user", email=EMAIL, name="Existing"))
            db.commit()
    else:
        monkeypatch.setenv("GOOGLE_CLIENT_ID", NEXT_GOOGLE_ID)
        with contextmanager(app.dependency_overrides[get_db])() as db:
            save_settings(db, {"google_client_id": ""})
            db.commit()
    assert client.get(CONFIG).json()["bootstrap_available"] is False
    assert client.post(BOOTSTRAP, json={"google_client_id": GOOGLE_ID}).status_code == 409


def test_bootstrap_can_be_corrected_until_someone_signs_in(client, monkeypatch):
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    typo = "typo@example.test"
    client.post(BOOTSTRAP, json={"google_client_id": GOOGLE_ID, "allowed_emails": typo}).raise_for_status()

    def verify(credential, _request, audience):
        if audience != NEXT_GOOGLE_ID:
            raise ValueError("unregistered client")
        return {"email": credential, "email_verified": True, "sub": credential}

    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verify)
    login = {"credential": EMAIL}
    assert client.post("/api/auth/google", json=login).status_code == 401

    fixed = client.post(BOOTSTRAP, json={"google_client_id": NEXT_GOOGLE_ID})
    assert fixed.status_code == 200
    assert fixed.json()["allowed_emails_configured"] is True
    assert client.post("/api/auth/google", json=login).status_code == 403
    assert client.get(CONFIG).json()["bootstrap_available"] is True

    cleared = client.post(BOOTSTRAP, json={"google_client_id": NEXT_GOOGLE_ID, "allowed_emails": ""})
    assert cleared.json()["allowed_emails_configured"] is False
    client.post(BOOTSTRAP, json={"google_client_id": NEXT_GOOGLE_ID, "allowed_emails": EMAIL}).raise_for_status()
    assert client.post("/api/auth/google", json=login).status_code == 200
    assert client.post(BOOTSTRAP, json={"google_client_id": GOOGLE_ID, "allowed_emails": ""}).status_code == 409
    config = client.get(CONFIG).json()
    assert config["google_client_id"] == NEXT_GOOGLE_ID and config["allowed_emails_configured"] is True


@pytest.mark.parametrize(("change", "status"), [
    ({"google_client_id": NEXT_GOOGLE_ID}, 401),
    ({"google_client_id": GOOGLE_ID, "allowed_emails": "other@example.test"}, 403),
])
def test_sign_in_does_not_lock_settings_replaced_during_verification(client, monkeypatch, change, status):
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    client.post(BOOTSTRAP, json={"google_client_id": GOOGLE_ID}).raise_for_status()

    def verify(*_):
        client.post(BOOTSTRAP, json=change).raise_for_status()
        return {"email": EMAIL, "email_verified": True, "sub": "stale"}

    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verify)
    assert client.post("/api/auth/google", json={"credential": "stale"}).status_code == status
    assert client.get(CONFIG).json()["bootstrap_available"] is True


@pytest.mark.parametrize(("has_user", "client_id", "locked"), [
    (False, GOOGLE_ID, False),
    (False, "", True),
    (True, GOOGLE_ID, True),
])
def test_upgrade_reopens_only_unused_bootstrap_claims(monkeypatch, has_user, client_id, locked):
    engine = create_engine("sqlite://")
    monkeypatch.setattr(db, "engine", engine)
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(backend_dir / "alembic.ini")
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    try:
        command.upgrade(config, "0003")
        with engine.begin() as conn:
            if has_user:
                conn.execute(text("INSERT INTO users (subject, email, name) VALUES ('old', 'old@example.test', 'Old')"))
            conn.execute(text(
                "INSERT INTO app_settings (key, value, is_secret) "
                "VALUES ('bootstrap_completed', 'true', false), ('google_client_id', :id, false)"
            ), {"id": client_id})
        command.upgrade(config, "head")
        with engine.connect() as conn:
            lock = conn.scalar(text("SELECT value FROM app_settings WHERE key = 'bootstrap_completed'"))
            assert (lock == "true") is locked
    finally:
        engine.dispose()


def test_bootstrap_rejects_demo_mode_without_any_users(client, monkeypatch):
    assert client.get(CONFIG).json()["bootstrap_available"] is False
    assert client.post(BOOTSTRAP, json={"google_client_id": GOOGLE_ID}).status_code == 409
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    assert client.get(CONFIG).json()["bootstrap_available"] is True


def test_unavailable_settings_do_not_open_bootstrap_or_fall_back_for_login(client, monkeypatch):
    class FailedDatabase:
        def rollback(self):
            pass

        def execute(self, _statement):
            raise SQLAlchemyError("private database diagnostic")

    monkeypatch.setitem(app.dependency_overrides, get_db, FailedDatabase)
    monkeypatch.setattr(settings, "google_client_id", GOOGLE_ID)
    assert client.get(CONFIG).json()["bootstrap_available"] is False
    response = client.post("/api/auth/google", json={"credential": "not-inspected"})
    assert response.status_code == 503
    assert "private database diagnostic" not in response.text


def test_credentials_require_sign_in_and_never_echo_invalid_secrets(client):
    assert client.get(CREDENTIALS).status_code == 401
    assert client.put(CREDENTIALS, json=SECRETS).status_code == 401
    assert client.post("/api/auth/dev-login").status_code == 200
    invalid = client.put(CREDENTIALS, json={"kroger_client_secret": {"private": SECRETS["kroger_client_secret"]}})
    assert invalid.status_code == 422
    assert SECRETS["kroger_client_secret"] not in invalid.text
    assert client.put(CREDENTIALS, json={"google_client_id": "not-google"}).status_code == 422
    assert client.get(CREDENTIALS).json()["google_client_id"] == ""


@pytest.fixture
def google_client(client, monkeypatch):
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    monkeypatch.setenv("GOOGLE_CLIENT_ID", GOOGLE_ID)
    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", lambda credential, *_: {
        "email": credential, "sub": credential, "email_verified": True,
    })
    return client


@pytest.mark.parametrize("account", ["default", "another-demo"])
@pytest.mark.parametrize("field", ["google_client_id", "allowed_emails"])
def test_demo_session_cannot_change_google_settings(client, account, field):
    client.post("/api/auth/dev-login", json={"account": account}).raise_for_status()
    response = client.put(CREDENTIALS, json={field: None, "themealdb_enabled": True})
    assert response.status_code == 403
    assert client.get(CONFIG).json()["features"]["themealdb"] is False
    assert client.put(CREDENTIALS, json={"themealdb_enabled": True}).status_code == 200


def test_only_first_user_can_write_credentials_without_an_allowlist(google_client):
    other = "other@example.test"
    google_client.post("/api/auth/google", json={"credential": EMAIL}).raise_for_status()
    assert google_client.put(CREDENTIALS, json={"themealdb_enabled": True}).status_code == 200
    google_client.post("/api/auth/google", json={"credential": other}).raise_for_status()
    assert google_client.get(CREDENTIALS).status_code == 200
    response = google_client.put(CREDENTIALS, json={"allowed_emails": other, "themealdb_enabled": False})
    assert response.status_code == 403
    assert google_client.get(CONFIG).json()["features"]["themealdb"] is True
    google_client.post("/api/auth/google", json={"credential": EMAIL}).raise_for_status()
    assert google_client.put(CREDENTIALS, json={"allowed_emails": f"{EMAIL}, {other}"}).status_code == 200
    google_client.post("/api/auth/google", json={"credential": other}).raise_for_status()
    assert google_client.put(CREDENTIALS, json={"themealdb_enabled": False}).status_code == 200
    assert google_client.get(CONFIG).json()["features"]["themealdb"] is False


def test_keep_exchange_stores_and_masks_credentials(google_client, monkeypatch, capsys):
    google_client.post("/api/auth/google", json={"credential": EMAIL}).raise_for_status()
    google_client.put(CREDENTIALS, json={"keep_enabled": False}).raise_for_status()
    master_token = SECRETS["keep_master_token"]
    exchange = Mock(return_value={"Token": master_token})
    monkeypatch.setattr(gpsoauth, "exchange_token", exchange)
    original_session = app.dependency_overrides[get_db]
    sessions = []

    def capture_session():
        with contextmanager(original_session)() as session:
            sessions.append(session)
            yield session

    def run_worker(command, **kwargs):
        assert not sessions[-1].in_transaction()
        assert command[-2:] == ["-m", "app.keep_worker"]
        assert kwargs["timeout"] == 15 and kwargs["check"]
        assert kwargs["stderr"] == subprocess.DEVNULL
        assert KEEP_OAUTH not in command and KEEP_OAUTH not in kwargs["env"].values()
        monkeypatch.setattr(keep_worker.sys, "stdin", StringIO(kwargs["input"].decode()))
        keep_worker.main()
        return subprocess.CompletedProcess(command, 0, stdout=capsys.readouterr().out.encode())

    monkeypatch.setitem(app.dependency_overrides, get_db, capture_session)
    monkeypatch.setattr(keep_worker.subprocess, "run", run_worker)
    response = google_client.post(KEEP_EXCHANGE, json={"email": SECRETS["keep_email"], "oauth_token": KEEP_OAUTH})
    assert response.status_code == 200
    exchange.assert_called_once()
    email, oauth_token, android_id = exchange.call_args.args
    assert (email, oauth_token) == (SECRETS["keep_email"], KEEP_OAUTH)
    assert re.fullmatch(r"[0-9a-f]{16}", android_id)
    result = response.json()
    assert result["toggles"]["keep"] is True
    assert KEEP_OAUTH not in response.text
    for key in ("keep_email", "keep_master_token"):
        secret = SECRETS[key]
        assert secret not in response.text
        assert result[key] == {"configured": True, "hint": "••••" + secret[-4:]}
        with contextmanager(original_session)() as session:
            row = session.get(AppSetting, key)
            assert row.is_secret and row.value != secret
            assert decrypt_value(row.value) == secret
    with contextmanager(original_session)() as session:
        assert session.get(AppSetting, "keep_enabled").value == "true"
    assert google_client.get(CREDENTIALS).json() == result


@pytest.mark.parametrize(("email", "oauth_token"), [
    (EMAIL, "bad-prefix-private-token"),
    (EMAIL, f" {KEEP_OAUTH}"),
    (EMAIL, "oauth2_4/"),
    (EMAIL, {"private": KEEP_OAUTH}),
    ("   ", KEEP_OAUTH),
])
def test_keep_exchange_rejects_invalid_private_input(signed_in, monkeypatch, email, oauth_token):
    worker = Mock()
    monkeypatch.setattr(keep_worker.subprocess, "run", worker)
    response = signed_in.post(KEEP_EXCHANGE, json={"email": email, "oauth_token": oauth_token})
    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert set(error) == {"loc", "msg", "type"}
    assert KEEP_OAUTH not in response.text
    assert "bad-prefix-private-token" not in response.text
    worker.assert_not_called()


@pytest.mark.parametrize("failure", ["rejected", "timeout", "worker_error", "empty_token"])
def test_keep_exchange_sanitizes_failures(signed_in, monkeypatch, caplog, failure):
    master_token = SECRETS["keep_master_token"]
    diagnostic = f"Private diagnostics: {KEEP_OAUTH} {master_token}"

    def run_worker(command, **kwargs):
        assert kwargs["timeout"] == 15
        if failure == "timeout":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"], output=diagnostic.encode())
        if failure == "worker_error":
            raise subprocess.CalledProcessError(1, command, output=diagnostic.encode())
        result = {"Error": diagnostic}
        if failure == "empty_token":
            result["Token"] = " "
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(result).encode())

    monkeypatch.setattr(keep_worker.subprocess, "run", run_worker)
    before = signed_in.get(CREDENTIALS).json()
    response = signed_in.post(KEEP_EXCHANGE, json={"email": EMAIL, "oauth_token": KEEP_OAUTH})
    assert response.status_code == 502
    assert response.json() == {"detail": "Google Keep token exchange failed. Obtain a fresh OAuth token and retry."}
    assert KEEP_OAUTH not in caplog.text and master_token not in caplog.text
    assert signed_in.get(CREDENTIALS).json() == before


def test_keep_exchange_requires_sign_in_and_credential_write_access(google_client, monkeypatch):
    worker = Mock()
    monkeypatch.setattr(keep_worker.subprocess, "run", worker)
    payload = {"email": EMAIL, "oauth_token": KEEP_OAUTH}
    assert google_client.post(KEEP_EXCHANGE, json=payload).status_code == 401
    google_client.post("/api/auth/google", json={"credential": EMAIL}).raise_for_status()
    google_client.post("/api/auth/google", json={"credential": "other@example.test"}).raise_for_status()
    assert google_client.post(KEEP_EXCHANGE, json=payload).status_code == 403
    worker.assert_not_called()


def test_credentials_are_masked_encrypted_and_cleared_over_env(google_client, monkeypatch):
    signed_in = google_client
    signed_in.post("/api/auth/google", json={"credential": EMAIL}).raise_for_status()
    for key, value in SECRETS.items():
        monkeypatch.setenv(key.upper(), f"env-{value}")
    assert signed_in.get(CREDENTIALS).json()["keep_master_token"]["configured"] is True
    payload = SECRETS | {"allowed_emails": f"{EMAIL}, {EMAIL.upper()}", "kroger_location_id": "db-location"}
    response = signed_in.put(CREDENTIALS, json=payload)
    assert response.status_code == 200
    result = response.json()
    assert result["allowed_emails_count"] == 1
    assert result["kroger_location_id"] == "db-location"
    assert result["toggles"]["keep"] and result["toggles"]["kroger"]
    assert EMAIL not in response.text
    for key, secret in SECRETS.items():
        assert secret not in response.text
        assert result[key] == {"configured": True, "hint": "••••" + secret[-4:]}
        with contextmanager(app.dependency_overrides[get_db])() as db:
            row = db.get(AppSetting, key)
            assert row.is_secret and row.value != secret
            assert decrypt_value(row.value) == secret
    assert signed_in.get(CREDENTIALS).json() == result
    assert signed_in.put(CREDENTIALS, json={}).json() == result
    changed = signed_in.put(CREDENTIALS, json={
        "kroger_client_secret": "short", "keep_master_token": None, "allowed_emails": "",
    }).json()
    assert changed["kroger_client_secret"] == {"configured": True, "hint": "••••"}
    assert changed["keep_master_token"] == {"configured": False, "hint": None}
    assert changed["keep_email"] == result["keep_email"]
    assert changed["allowed_emails_count"] == 0
    assert signed_in.get(CONFIG).json()["features"]["keep"] is False

    monkeypatch.setenv("CONFIG_ENCRYPTION_KEY", "different-key-for-testing-only")
    assert signed_in.get(CREDENTIALS).json()["kroger_client_secret"] == {"configured": False, "hint": None}
    assert signed_in.get(CONFIG).json()["features"]["kroger"] is False


def test_settings_update_google_audience_and_existing_session_allowlist(client, monkeypatch):
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    client.post(BOOTSTRAP, json={"google_client_id": GOOGLE_ID}).raise_for_status()
    signed_in = client
    audiences = []

    def verify(credential, _request, audience):
        audiences.append(audience)
        return {"sub": credential, "email_verified": True, "email": credential}

    monkeypatch.setattr(auth.id_token, "verify_oauth2_token", verify)
    assert signed_in.post("/api/auth/google", json={"credential": EMAIL}).status_code == 200
    assert signed_in.put(CREDENTIALS, json={
        "google_client_id": NEXT_GOOGLE_ID, "allowed_emails": "next-owner@example.test",
    }).status_code == 200
    assert signed_in.get("/api/auth/me").status_code == 401
    assert signed_in.post("/api/auth/google", json={"credential": EMAIL}).status_code == 403
    assert signed_in.post("/api/auth/google", json={"credential": "next-owner@example.test"}).status_code == 200
    assert audiences == [GOOGLE_ID, NEXT_GOOGLE_ID, NEXT_GOOGLE_ID]


def test_live_toggles_and_credentials_drive_probes_and_clients(signed_in, monkeypatch, mock_llm_dns):
    mock_llm_dns({"localhost": ["127.0.0.1"]})
    seen = []

    def mock_http(request):
        seen.append(request.url.host)
        if request.url.path == "/v1/connect/oauth2/token":
            expected = b64encode(f"{SECRETS['kroger_client_id']}:{SECRETS['kroger_client_secret']}".encode()).decode()
            assert request.headers["Authorization"] == f"Basic {expected}"
            return httpx.Response(200, json={"access_token": "stub-access-token"})
        if request.url.path == "/v1/products":
            assert request.url.params["filter.locationId"] == "db-location"
            return httpx.Response(200, json={"data": []})
        if request.url.path == "/api/tags":
            return httpx.Response(200, json={"models": [{"name": "llama3.2:latest"}]})
        if request.url.host == "api.azurestandard.com":
            return httpx.Response(200, json=[])
        if request.url.host == "www.wholefoodsmarket.com":
            assert request.url.params["store"] == "10031"
            return httpx.Response(200, json={"results": [{"name": "Milk", "slug": "milk-b07d7hvysg"}]})
        assert request.url.host == "www.themealdb.com"
        return httpx.Response(200, json={"meals": None})

    def keep_probe(_command, **kwargs):
        assert json.loads(kwargs["input"]) == {"email": SECRETS["keep_email"], "master_token": SECRETS["keep_master_token"]}
        return type("Result", (), {"returncode": 0})()

    client_type = httpx.Client

    def mock_client(**kwargs):
        return client_type(transport=httpx.MockTransport(mock_http), **kwargs)

    monkeypatch.setattr(provider_health, "Client", mock_client)
    monkeypatch.setattr(provider_health.subprocess, "run", keep_probe)
    monkeypatch.setattr(httpx, "Client", mock_client)

    def llm_chat(self, _messages):
        assert self.config.provider == "ollama"
        return {"suggestions": [{"name": "Porridge", "ingredients": ["oats"]}]}

    monkeypatch.setattr(LlmClient, "chat_json", llm_chat)
    toggles = ("azure_standard", "themealdb", "kroger", "whole_foods", "keep", "ollama")
    for provider in toggles:
        assert signed_in.post(f"/api/setup/test/{provider}").json()["status"] == "not_configured"
    assert not seen
    payload = SECRETS | {"kroger_location_id": "db-location", "whole_foods_store_id": "10031"}
    payload |= {f"{key}_enabled": True for key in toggles}
    assert signed_in.put(CREDENTIALS, json=payload).status_code == 200
    assert signed_in.get(CONFIG).json()["features"] == dict.fromkeys((*toggles, "ai_vision"), True) | {
        "google_tasks": False,
    }
    for provider in toggles:
        assert signed_in.get("/api/setup/status").json()["providers"][provider]["status"] == "ok"
        assert signed_in.post(f"/api/setup/test/{provider}").json()["status"] == "ok"

    seen.clear()
    for provider in ("kroger", "azure_standard", "whole_foods"):
        assert signed_in.post("/api/products/search", json={"term": "oats", "provider": provider}).status_code == 200
    assert signed_in.get("/api/recipes/search", params={"q": "oats"}).status_code == 200
    assert {"api.kroger.com", "api.azurestandard.com", "www.wholefoodsmarket.com", "www.themealdb.com"}.issubset(seen)
    signed_in.post("/api/pantry", json={"name": "Oats"}).raise_for_status()
    assert signed_in.post("/api/suggestions/meals", json={}).json()[0]["name"] == "Porridge"

    seen.clear()
    assert signed_in.put(CREDENTIALS, json={f"{key}_enabled": False for key in toggles}).status_code == 200
    assert signed_in.get(CONFIG).json()["features"] == dict.fromkeys((*toggles, "google_tasks", "ai_vision"), False)
    assert signed_in.post("/api/setup/test/kroger").json()["status"] == "not_configured"
    assert signed_in.get("/api/recipes/search", params={"q": "oats"}).status_code == 200
    response = signed_in.post("/api/suggestions/meals", json={})
    assert response.status_code == 503
    assert "Settings → AI / Vision Provider" in response.json()["detail"]
    assert not seen


def test_hosted_env_takes_precedence_over_saved_legacy_ollama_toggle(signed_in, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("LLM_MODEL", "test-env-model")
    monkeypatch.setenv("LLM_API_KEY", "test-env-key")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434")
    monkeypatch.delenv("OLLAMA_MODEL", raising=False)

    initial = signed_in.get(CREDENTIALS).raise_for_status().json()
    assert initial["llm_provider"] == "gemini"
    assert initial["llm_api_key"]["configured"]
    data = signed_in.put(CREDENTIALS, json={"ollama_enabled": True}).raise_for_status().json()
    assert data["llm_provider"] == "gemini"
    assert data["llm_base_url"] == ""
    assert data["llm_model"] == "test-env-model"
    assert data["llm_api_key"] == initial["llm_api_key"]
    assert data["toggles"]["ollama"] and data["toggles"]["ai_vision"]

    restored = signed_in.put(CREDENTIALS, json={"ollama_enabled": False}).raise_for_status().json()
    assert restored["llm_provider"] == "gemini"
    assert restored["llm_api_key"] == initial["llm_api_key"]
    with contextmanager(app.dependency_overrides[get_db])() as session:
        assert session.get(AppSetting, "llm_api_key") is None

    data = signed_in.put(CREDENTIALS, json={"llm_provider": "gemini", "llm_api_key": "test-saved-key",
                                            "ollama_enabled": True}).raise_for_status().json()
    assert data["llm_provider"] == "gemini"
    assert data["toggles"]["ollama"] and data["toggles"]["ai_vision"]


def test_legacy_ollama_toggle_preserves_saved_hosted_overrides(signed_in, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "gemini")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:4b")
    overrides = {
        "llm_base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "llm_model": "hosted-model",
        "llm_api_key": "test-hosted-key",
    }
    status = signed_in.put(CREDENTIALS, json=overrides).raise_for_status().json()
    assert status["llm_provider"] == "gemini"
    assert status["llm_base_url"] == overrides["llm_base_url"]
    assert status["llm_model"] == overrides["llm_model"]
    assert status["llm_api_key"]["configured"]

    status = signed_in.put(CREDENTIALS, json={"ollama_enabled": True}).raise_for_status().json()
    assert status["llm_provider"] == "gemini"
    assert status["llm_base_url"] == overrides["llm_base_url"]
    assert status["llm_model"] == overrides["llm_model"]
    assert status["llm_api_key"]["configured"]
    restored = signed_in.put(CREDENTIALS, json={"ollama_enabled": False}).raise_for_status().json()
    assert restored["llm_provider"] == "gemini"
    assert restored["llm_base_url"] == overrides["llm_base_url"]
    assert restored["llm_model"] == overrides["llm_model"]
    assert restored["llm_api_key"]["configured"]

    status = signed_in.put(CREDENTIALS, json={"llm_provider": "gemini", **overrides}).raise_for_status().json()
    assert status["llm_provider"] == "gemini"
    reenabled = signed_in.put(CREDENTIALS, json={"ollama_enabled": True}).raise_for_status().json()
    assert reenabled["llm_provider"] == "gemini"
    assert all(reenabled[key] == status[key] for key in overrides)


def test_toggling_saved_ollama_preserves_custom_credentials(signed_in, mock_llm_dns):
    mock_llm_dns({"ollama.custom.test": ["172.17.0.5"]})
    custom = {
        "llm_provider": "ollama", "ollama_enabled": True,
        "llm_base_url": "http://ollama.custom.test:11434", "llm_model": "custom-model",
        "llm_api_key": "test-local-key",
    }
    configured = signed_in.put(CREDENTIALS, json=custom).raise_for_status().json()
    assert configured["llm_api_key"]["configured"]
    disabled = signed_in.put(CREDENTIALS, json={"ollama_enabled": False}).raise_for_status().json()
    assert disabled["llm_provider"] == ""
    restored = signed_in.put(CREDENTIALS, json={"ollama_enabled": True}).raise_for_status().json()
    assert restored["llm_provider"] == "ollama"
    assert all(restored[key] == configured[key] for key in ("llm_base_url", "llm_model", "llm_api_key"))


def test_reenabling_ollama_accepts_local_base_url(signed_in, mock_llm_dns):
    mock_llm_dns({"ollama": ["172.17.0.5"]})
    signed_in.put(CREDENTIALS, json={"llm_provider": "ollama", "ollama_enabled": False}).raise_for_status()
    base_url = "http://ollama:11434"
    updated = signed_in.put(CREDENTIALS, json={"ollama_enabled": True, "llm_base_url": base_url})
    status = updated.raise_for_status().json()
    assert status["llm_provider"] == "ollama"
    assert status["llm_base_url"] == base_url
    assert status["toggles"]["ai_vision"]


def test_ai_vision_credentials_encrypted_masked_and_reset_on_switch(signed_in, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_BASE_URL", "https://legacy.example.test/v1")
    monkeypatch.setenv("LLM_MODEL", "old-model")
    monkeypatch.setenv("LLM_API_KEY", "test-env-secret")
    signed_in.put(CREDENTIALS, json={"ollama_enabled": True}).raise_for_status()
    key = "test-vision-secret-1234"
    response = signed_in.put(CREDENTIALS, json={"llm_provider": "gemini", "llm_api_key": key})
    data = response.raise_for_status().json()
    assert data["llm_provider"] == "gemini"
    assert data["llm_base_url"] == data["llm_model"] == ""
    assert data["llm_api_key"] == {"configured": True, "hint": "••••1234"}
    assert data["toggles"]["ai_vision"] and not data["toggles"]["ollama"]
    assert [preset["id"] for preset in data["ai_presets"]] == ["gemini", "groq", "openrouter"]
    assert all(preset["base_url"].startswith("https://") and preset["requires_api_key"] for preset in data["ai_presets"])
    assert key not in response.text
    assert signed_in.get(CREDENTIALS).json() == data
    with contextmanager(app.dependency_overrides[get_db])() as session:
        row = session.get(AppSetting, "llm_api_key")
        assert row.is_secret and key not in row.value
        assert decrypt_value(row.value) == key
        assert session.get(AppSetting, "ollama_enabled").value == "false"

    assert signed_in.put(CREDENTIALS, json={"llm_model": "tuned-model"}).json()["llm_api_key"] == data["llm_api_key"]
    switched = signed_in.put(CREDENTIALS, json={"llm_provider": "groq"}).raise_for_status().json()
    assert switched["llm_model"] == ""
    assert switched["llm_api_key"] == {"configured": False, "hint": None}
    assert not switched["toggles"]["ai_vision"]
    cleared = signed_in.put(CREDENTIALS, json={"llm_provider": ""}).raise_for_status().json()
    assert cleared["llm_provider"] == ""
    assert not cleared["toggles"]["ollama"]


@pytest.mark.parametrize("base_url", [{}, {"llm_base_url": ""}, {"llm_base_url": "   "}, {"llm_base_url": None}])
@pytest.mark.parametrize("previous", [None, "gemini"])
def test_openai_compatible_requires_base_url(signed_in, previous, base_url):
    if previous:
        signed_in.put(CREDENTIALS, json={"llm_provider": previous, "llm_api_key": "test-old-key"}).raise_for_status()
    before = signed_in.get(CREDENTIALS).raise_for_status().json()

    response = signed_in.put(CREDENTIALS, json={
        "llm_provider": "openai_compatible", "llm_api_key": "test-secret-value", **base_url,
    })

    assert response.status_code == 422
    assert "HTTPS base URL" in response.json()["detail"]
    assert "test-secret-value" not in response.text
    assert signed_in.get(CREDENTIALS).json() == before


def test_openai_compatible_keeps_saved_base_url_and_rejects_clearing_it(signed_in, mock_llm_dns):
    mock_llm_dns({"vision.example.test": ["93.184.215.14"]})
    url = "https://vision.example.test/v1"
    before = signed_in.put(CREDENTIALS, json={
        "llm_provider": "openai_compatible", "llm_base_url": url, "llm_api_key": "test-saved-key",
    }).raise_for_status().json()

    for payload in ({"llm_base_url": ""}, {"llm_provider": "openai_compatible", "llm_base_url": ""}):
        assert signed_in.put(CREDENTIALS, json=payload).status_code == 422
        assert signed_in.get(CREDENTIALS).json() == before
    resaved = signed_in.put(CREDENTIALS, json={"llm_provider": "openai_compatible"})
    assert resaved.raise_for_status().json() == before


@pytest.mark.parametrize("base_url", ["", "http://vision.example.test/v1"])
def test_ollama_toggle_cannot_bypass_openai_compatible_url_rules(signed_in, mock_llm_dns, base_url):
    mock_llm_dns({"vision.example.test": ["93.184.215.14"]})
    before = signed_in.put(CREDENTIALS, json={
        "llm_provider": "openai_compatible", "llm_base_url": "https://vision.example.test/v1",
        "llm_api_key": "test-saved-key",
    }).raise_for_status().json()

    response = signed_in.put(CREDENTIALS, json={"ollama_enabled": True, "llm_base_url": base_url})

    assert response.status_code == 422
    assert signed_in.get(CREDENTIALS).json() == before


@pytest.mark.parametrize(("env_url", "status"), [
    ("https://vision.example.test/v1", 200),
    ("", 422),
    ("http://vision.example.test/v1", 422),
    ("https://localhost/v1", 422),
])
def test_openai_compatible_env_base_url_must_be_valid(signed_in, monkeypatch, mock_llm_dns, env_url, status):
    mock_llm_dns({"vision.example.test": ["93.184.215.14"]})
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_BASE_URL", env_url)

    for payload in ({"llm_provider": "openai_compatible"}, {"llm_base_url": ""}):
        assert signed_in.put(CREDENTIALS, json=payload).status_code == status
    signed_in.put(CREDENTIALS, json={"themealdb_enabled": True}).raise_for_status()


@pytest.mark.parametrize("source", ["env", "saved"])
def test_openai_compatible_inherited_base_url_must_resolve_publicly(signed_in, monkeypatch, mock_llm_dns, source):
    url = "https://vision.example.test/v1"
    if source == "env":
        monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
        monkeypatch.setenv("LLM_BASE_URL", url)
    else:
        mock_llm_dns({"vision.example.test": ["93.184.215.14"]})
        signed_in.put(CREDENTIALS, json={
            "llm_provider": "openai_compatible", "llm_base_url": url,
        }).raise_for_status()
    before = signed_in.get(CREDENTIALS).raise_for_status().json()
    mock_llm_dns({"vision.example.test": ["192.168.1.2"]})

    response = signed_in.put(CREDENTIALS, json={"llm_provider": "openai_compatible", "llm_api_key": "test-new-key"})

    assert response.status_code == 422
    assert "restricted address" in response.json()["detail"]
    assert signed_in.get(CREDENTIALS).json() == before


@pytest.mark.parametrize("url", ["ftp://example.test", "https://", "https://name:password@example.test", "https://x/?x=1"])
def test_invalid_ai_base_url_does_not_echo_input(signed_in, url):
    response = signed_in.put(CREDENTIALS, json={"llm_base_url": url})
    assert response.status_code == 422
    assert url not in response.text


@pytest.mark.parametrize(("provider", "url"), [
    ("gemini", "https://different.example.test/v1"),
    ("groq", "https://api.groq.com/another-path"),
    ("openrouter", "http://openrouter.ai/api/v1"),
    ("openai_compatible", "http://public.example.test/v1"),
    ("openai_compatible", "https://localhost/v1"),
    ("openai_compatible", "https://10.0.0.1/v1"),
    ("openai_compatible", "https://[fc00::1]/v1"),
    ("openai_compatible", "https://169.254.169.254/v1"),
    ("openai_compatible", "https://mixed.example.test/v1"),
    ("ollama", "http://169.254.169.254"),
    ("ollama", "http://[fd00:ec2::254]"),
    ("ollama", "http://metadata.google.internal"),
    ("ollama", "http://metadata-alias.example.test"),
])
def test_ai_credentials_reject_unsafe_destinations(signed_in, mock_llm_dns, provider, url):
    mock_llm_dns({
        "mixed.example.test": ["93.184.215.14", "::1"],
        "metadata-alias.example.test": ["169.254.169.254"],
    })
    response = signed_in.put(CREDENTIALS, json={
        "llm_provider": provider, "llm_base_url": url, "llm_api_key": "test-secret-value",
    })
    assert response.status_code == 422
    assert "test-secret-value" not in response.text
    assert not signed_in.get(CREDENTIALS).raise_for_status().json()["llm_api_key"]["configured"]


def test_changing_ai_base_url_clears_key_unless_replaced(signed_in, monkeypatch, mock_llm_dns):
    mock_llm_dns({"first.example.test": ["93.184.215.14"], "second.example.test": ["93.184.215.15"]})
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_API_KEY", "test-env-fallback-key")
    first_url = "https://first.example.test/v1"
    second_url = "https://second.example.test/v1"
    saved = signed_in.put(CREDENTIALS, json={"llm_base_url": first_url, "llm_api_key": "test-old-key"})
    assert saved.raise_for_status().json()["llm_api_key"]["configured"]
    same = signed_in.put(CREDENTIALS, json={"llm_base_url": f"{first_url}/"})
    assert same.raise_for_status().json()["llm_api_key"] == saved.json()["llm_api_key"]
    changed = signed_in.put(CREDENTIALS, json={"llm_base_url": second_url})
    assert changed.raise_for_status().json()["llm_api_key"] == {"configured": False, "hint": None}
    updated = signed_in.put(CREDENTIALS, json={"llm_base_url": first_url, "llm_api_key": "test-new-1234"})
    assert updated.raise_for_status().json()["llm_api_key"] == {"configured": True, "hint": "••••1234"}


@pytest.mark.parametrize("provider", ["gemini", "groq", "openrouter"])
def test_explicit_preset_url_preserves_saved_api_key(signed_in, provider):
    saved = signed_in.put(CREDENTIALS, json={"llm_provider": provider, "llm_api_key": "test-preset-key-1234"})
    status = saved.raise_for_status().json()
    assert status["llm_base_url"] == ""
    preset = next(preset for preset in status["ai_presets"] if preset["id"] == provider)
    for base_url in (f"{preset['base_url']}/", ""):
        updated = signed_in.put(CREDENTIALS, json={"llm_base_url": base_url}).raise_for_status().json()
        assert updated["llm_base_url"] == base_url
        assert updated["llm_api_key"] == {"configured": True, "hint": "••••1234"}
        assert updated["toggles"]["ai_vision"]


@pytest.mark.parametrize("env_prefix", ["OLLAMA", "LLM"])
def test_switch_to_ollama_preserves_env_routing_for_scans_suggestions_and_probe(signed_in, monkeypatch, mock_llm_dns, env_prefix):
    mock_llm_dns({"ollama": ["172.17.0.5"]})
    base_url = "http://ollama:11434"
    model = "gemma3:4b"
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("LLM_API_KEY", "test-ollama-env-key")
    for key in ("OLLAMA_BASE_URL", "OLLAMA_MODEL"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv(f"{env_prefix}_BASE_URL", base_url)
    monkeypatch.setenv(f"{env_prefix}_MODEL", model)
    signed_in.put(CREDENTIALS, json={
        "llm_provider": "gemini", "llm_api_key": "test-gemini-key", "llm_model": "gemini-model",
    }).raise_for_status()

    data = signed_in.put(CREDENTIALS, json={
        "llm_provider": "ollama", "ollama_enabled": True,
    }).raise_for_status().json()
    assert data["llm_base_url"] == base_url
    assert data["llm_model"] == model
    assert data["llm_api_key"] == {"configured": False, "hint": None}

    calls = []

    def respond(url, *, json, headers, **_):
        calls.append(url)
        assert headers == {}
        assert json["model"] == model
        if url == f"{base_url}/api/chat":
            body = {"message": {"content": '{"recommendations":[{"item":"Beans","reason":"Good choice"}]}'}}
        else:
            assert url == f"{base_url}/v1/chat/completions"
            prompt = json["messages"][0]["content"][0]["text"]
            content = (
                '{"name":"Beans","ingredients":["beans"],"servings":null,"instructions":null}'
                if prompt.startswith("Transcribe a recipe") else '{"items":[]}'
            )
            body = {"choices": [{"message": {"content": content}}]}
        reply = Mock(status_code=200)
        reply.json.return_value = body
        return reply

    def probe(request):
        assert request.url.host == "172.17.0.5"
        assert request.headers["host"] == "ollama:11434"
        calls.append(f"{base_url}{request.url.path}")
        assert request.method == "GET"
        assert "authorization" not in request.headers
        return httpx.Response(200, json={"models": [{"name": model}]})

    monkeypatch.setattr(LlmClient, "_post", staticmethod(respond))
    monkeypatch.setattr(provider_health, "Client", lambda **kwargs: httpx.Client(
        transport=httpx.MockTransport(probe), **kwargs,
    ))
    photo = {"image": ("photo.png", b"\x89PNG\r\n\x1a\nmock-image", "image/png")}
    assert signed_in.post("/api/pantry/scan-photo", files=photo).raise_for_status().json() == {"items": []}
    assert signed_in.post("/api/recipes/scan-photo", files=photo).raise_for_status().json()["name"] == "Beans"
    result = signed_in.post("/api/suggestions/items", json={"candidates": ["Beans"]}).raise_for_status().json()
    assert result[0]["item"] == "Beans"
    assert signed_in.post("/api/setup/test/ai_vision").raise_for_status().json()["status"] == "ok"
    assert calls == [f"{base_url}/v1/chat/completions"] * 2 + [f"{base_url}/api/chat", f"{base_url}/api/tags"]
