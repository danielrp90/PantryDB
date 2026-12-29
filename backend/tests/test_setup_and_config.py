import json
import re
import shutil
import stat
import subprocess
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import httpx
import pytest
from google.oauth2 import id_token
from sqlalchemy.exc import SQLAlchemyError

from app import provider_health
from app.db import get_db, settings
from app.integrations import get_recipe_provider
from app.main import app
from app.setup import PROVIDERS, DefaultProviderHealthChecker, ProviderCheckResult, get_provider_health_checker
from app.themealdb import TheMealDBProvider

ROOT = Path(__file__).resolve().parents[2]
PROVIDER_ENV = {
    "azure_standard": {"AZURE_STANDARD_ENABLED": "yes"},
    "kroger": {"KROGER_CLIENT_ID": "private-id", "KROGER_CLIENT_SECRET": "private-secret",
               "KROGER_LOCATION_ID": "store-1"},
    "whole_foods": {"WHOLE_FOODS_STORE_ID": "10031"},
    "themealdb": {"THEMEALDB_ENABLED": "true"},
    "ollama": {"LLM_PROVIDER": "ollama"},
    "keep": {"KEEP_EMAIL": "private@example.test", "KEEP_MASTER_TOKEN": "private-token"},
    "google_tasks": {"GOOGLE_CLIENT_SECRET": "private-google-secret"},
}


@pytest.mark.parametrize(("allowlist", "status"), [
    ("demo@example.test", 200),
    ("different@example.test", 403),
    (" different@example.test, DEMO@EXAMPLE.TEST , ", 200),
    (" , ", 200),
])
def test_google_allowlist(client, monkeypatch, allowlist, status):
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    monkeypatch.setattr(settings, "google_client_id", "google-client")
    monkeypatch.setattr(settings, "allowed_emails", allowlist)
    monkeypatch.setattr(id_token, "verify_oauth2_token", lambda *_: {
        "sub": "google-user", "email_verified": True, "email": "Demo@Example.Test",
    })
    login = client.post("/api/auth/google", json={"credential": "mock"})
    assert login.status_code == status
    if status == 403:
        assert login.json() == {"detail": "This Google account is not allowed to sign in."}
        assert "set-cookie" not in login.headers
    else:
        assert client.get("/api/auth/me").status_code == 200
        monkeypatch.setattr(settings, "allowed_emails", "someone-else@example.test")
    assert client.get("/api/auth/me").status_code == 401


@pytest.fixture
def clean_provider_env(monkeypatch):
    for config in PROVIDER_ENV.values():
        for key in config:
            monkeypatch.delenv(key, raising=False)


def test_config_is_public_and_only_exposes_flags(client, monkeypatch, clean_provider_env):
    assert client.get("/api/config").json() == {
        "google_client_id": "", "dev_auth_enabled": True, "secure_cookies": False,
        "bootstrap_available": False,
        "allowed_emails_configured": False, "default_grocery_provider": "azure_standard",
        "features": dict.fromkeys(PROVIDERS, False),
    }
    monkeypatch.setattr(settings, "google_client_id", "public-id")
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    monkeypatch.setattr(settings, "secure_cookies", True)
    monkeypatch.setattr(settings, "allowed_emails", "private-allowlist@example.test")
    monkeypatch.setattr(settings, "default_grocery_provider", "kroger")
    for config in PROVIDER_ENV.values():
        for key, value in config.items():
            monkeypatch.setenv(key, value)
    response = client.get("/api/config")
    assert response.json() == {
        "google_client_id": "public-id", "dev_auth_enabled": False, "secure_cookies": True,
        "bootstrap_available": False,
        "allowed_emails_configured": True, "default_grocery_provider": "kroger",
        "features": dict.fromkeys(PROVIDERS, True),
    }
    assert "private" not in response.text
    assert isinstance(app.dependency_overrides[get_recipe_provider](), TheMealDBProvider)


def test_setup_status_readiness(client, monkeypatch, clean_provider_env):
    monkeypatch.setenv("KEEP_EMAIL", "private@example.test")
    response = client.get("/api/setup/status")
    assert response.status_code == 200
    assert response.json() == {
        "ready": True, "database": "ok", "auth": {
            "google_configured": False, "dev_auth_enabled": True,
            "allowed_emails_configured": False, "secure_cookies": False,
        },
        "providers": {provider: {
            "provider": provider, "configured": False, "status": "not_configured",
            "message": "Provider is not configured.", "latency_ms": None,
        } for provider in PROVIDERS},
    }
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    assert client.get("/api/setup/status").json()["ready"] is False
    monkeypatch.setattr(settings, "google_client_id", "public-id")
    assert client.get("/api/setup/status").json()["ready"] is True

    class FailedDatabase:
        def rollback(self):
            pass

        def execute(self, _statement):
            raise SQLAlchemyError("private database diagnostic")

    monkeypatch.setitem(app.dependency_overrides, get_db, FailedDatabase)
    failed = client.get("/api/setup/status")
    assert failed.status_code == 200
    assert failed.json()["database"] == "error"
    assert failed.json()["ready"] is False
    assert "private" not in failed.text
    assert client.get("/api/health").status_code == 503


def test_provider_check_auth_defaults_and_override(client, monkeypatch, clean_provider_env):
    endpoint = "/api/setup/test/themealdb"
    assert client.post(endpoint).status_code == 401
    monkeypatch.setattr(settings, "allowed_emails", "different@example.test")
    client.post("/api/auth/dev-login").raise_for_status()
    assert client.post("/api/setup/test/nonexistent").status_code == 422
    assert client.post(endpoint).json()["status"] == "not_configured"
    monkeypatch.setenv("THEMEALDB_ENABLED", "true")

    def probe(request):
        assert request.url.host == "www.themealdb.com"
        return httpx.Response(200, json={"meals": None})

    monkeypatch.setattr(provider_health, "Client", lambda **kwargs: httpx.Client(
        transport=httpx.MockTransport(probe), **kwargs,
    ))
    checked = client.post(endpoint).json()
    assert isinstance(checked.pop("latency_ms"), int)
    assert checked == {
        "provider": "themealdb", "configured": True, "status": "ok",
        "message": "Provider check succeeded.",
    }

    class Checker(DefaultProviderHealthChecker):
        def test(self, provider):
            return ProviderCheckResult(provider=provider, configured=True,
                                       status="error", message="TheMealDB timed out.", latency_ms=15)

    monkeypatch.setitem(app.dependency_overrides, get_provider_health_checker, Checker)
    assert client.get("/api/setup/status").json()["providers"]["themealdb"]["status"] == "ok"
    assert client.post(endpoint).json() == {
        "provider": "themealdb", "configured": True, "status": "error",
        "message": "TheMealDB timed out.", "latency_ms": 15,
    }


@pytest.fixture
def wizard(tmp_path):
    shutil.copy(ROOT / "setup.sh", tmp_path)
    (tmp_path / "scripts").mkdir()
    shutil.copy(ROOT / "scripts" / "setup.py", tmp_path / "scripts")
    return tmp_path


def run_wizard(wizard, answers, *flags):
    return subprocess.run([str(wizard / "setup.sh"), *flags], cwd=wizard.parent,
                          input="\n".join([*answers, ""]), capture_output=True, text=True,
                          timeout=10)


def env_lines(wizard):
    return dict(line.split("=", 1) for line in (wizard / ".env").read_text().splitlines()
                if "=" in line and not line.startswith("#"))


def test_setup_generates_preserves_and_rotates_secrets(wizard):
    answers = [""] * 10
    first = run_wizard(wizard, answers)
    assert first.returncode == 0, first.stderr
    assert "App URL: http://localhost:3000" in first.stdout
    values = env_lines(wizard)
    assert re.fullmatch(r"[0-9a-f]{48}", values["POSTGRES_PASSWORD"])
    assert re.fullmatch(r"[0-9a-f]{64}", values["JWT_SECRET"])
    assert values["AZURE_STANDARD_ENABLED"] == values["THEMEALDB_ENABLED"] == "true"
    assert values["DEV_AUTH_ENABLED"] == "false"
    assert values["KEEP_MASTER_TOKEN"] == values["KROGER_CLIENT_SECRET"] == ""
    assert "DATABASE_URL" not in values
    env_path = wizard / ".env"
    env_path.chmod(0o644)
    with env_path.open("a") as file:
        file.write("# existing note\nCUSTOM_SETTING='keep me'\n")
    assert run_wizard(wizard, answers).returncode == 0
    updated = env_lines(wizard)
    assert updated == {**values, "CUSTOM_SETTING": "'keep me'"}
    assert "# existing note\n" in env_path.read_text()
    assert run_wizard(wizard, answers, "--rotate-secrets").returncode == 0
    rotated = env_lines(wizard)
    assert rotated["POSTGRES_PASSWORD"] != values["POSTGRES_PASSWORD"]
    assert rotated["JWT_SECRET"] != values["JWT_SECRET"]
    assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
    for filename in (".gitignore", ".dockerignore"):
        rules = (wizard / filename).read_text().splitlines()
        assert rules.count(".env") == rules.count(".env.*") == 1


def test_setup_rejects_wildcard_without_modifying_env(wizard):
    env_path = wizard / ".env"
    original = "CORS_ORIGINS=*\n"
    env_path.write_text(original)
    rejected = run_wizard(wizard, [""] * 10)
    assert rejected.returncode == 1
    assert "CORS_ORIGINS must contain explicit origins" in rejected.stderr
    assert env_path.read_text() == original


def test_setup_preserves_unchanged_interpolation_and_comments(wizard):
    env_path = wizard / ".env"
    original = (
        'PG_PASSWORD=example-password\n'
        'POSTGRES_PASSWORD = "${PG_PASSWORD}" # retained interpolation\n'
        'JWT_SECRET = "example-jwt-secret-long-enough-for-tests" # retained comment\n'
    )
    env_path.write_text(original)
    result = run_wizard(wizard, [""] * 10)
    assert result.returncode == 0, result.stderr
    assert env_path.read_text().startswith(original)


@pytest.fixture
def wizard_module():
    spec = spec_from_file_location("pantrydb_setup_wizard", ROOT / "scripts" / "setup.py")
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def dotenv_values():
    return {
        "WIZARD_TEST_QUOTE": "it's a quote",
        "WIZARD_TEST_BACKSLASH": r"path\to\target",
        "WIZARD_TEST_TRAILING": "it's a trailing backslash\\",
        "WIZARD_TEST_LITERAL": r'${WIZARD_REFERENCE} € "quoted" $$',
    }


def test_setup_round_trips_new_env_values(wizard_module, tmp_path, dotenv_values):
    path = tmp_path / ".env"
    wizard_module.write_env(path, [], dotenv_values)
    assert wizard_module.read_env(path.read_text().splitlines()) == dotenv_values


def test_setup_env_values_are_compose_compatible(wizard_module, tmp_path, dotenv_values, monkeypatch):
    if not shutil.which("docker") or subprocess.run(["docker", "compose", "version"], capture_output=True).returncode:
        pytest.skip("Docker Compose is not available")
    monkeypatch.setenv("WIZARD_REFERENCE", "substituted")
    for key in dotenv_values:
        monkeypatch.delenv(key, raising=False)
    path = tmp_path / ".env"
    lines = ['WIZARD_TEST_INTERPOLATED="${WIZARD_REFERENCE}"']
    wizard_module.write_env(path, lines, {**dotenv_values, "WIZARD_TEST_INTERPOLATED": "${WIZARD_REFERENCE}"})
    (tmp_path / "compose.yaml").write_text(
        "services:\n  example:\n    image: nginx\n    environment:\n"
        + "\n".join(f"      {key}: ${{{key}}}" for key in [*dotenv_values, "WIZARD_TEST_INTERPOLATED"])
        + "\n"
    )
    subprocess.run(["docker", "compose", "config", "--quiet"], cwd=tmp_path, check=True)
    result = subprocess.run(["docker", "compose", "config", "--environment"], cwd=tmp_path,
                            capture_output=True, check=True, text=True)
    values = dict(line.split("=", 1) for line in result.stdout.splitlines() if line.startswith("WIZARD_TEST_"))
    assert values == {**dotenv_values, "WIZARD_TEST_INTERPOLATED": "substituted"}


def test_setup_validates_existing_jwt_and_removes_old_database_url(wizard):
    env_path = wizard / ".env"
    env_path.write_text(
        "POSTGRES_PASSWORD=CHANGE_ME_LOCAL_DB_PASSWORD\n"
        "DATABASE_URL=postgresql+psycopg://pantrydb:CHANGE_ME_LOCAL_DB_PASSWORD@db:5432/pantrydb\n"
        "JWT_SECRET=short-value\n"
    )
    assert "JWT_SECRET of at least 32 characters" in run_wizard(wizard, [""] * 10).stderr
    assert run_wizard(wizard, [""] * 10, "--rotate-secrets").returncode == 0
    assert "DATABASE_URL" not in env_lines(wizard)


def test_setup_preserves_legacy_ollama_model(wizard):
    (wizard / ".env").write_text("LLM_PROVIDER=ollama\nLLM_MODEL=mistral\n")
    result = run_wizard(wizard, [""] * 11)
    assert result.returncode == 0, result.stderr
    assert "Ollama model [mistral]" in result.stdout
    assert env_lines(wizard)["OLLAMA_MODEL"] == "mistral"


def test_setup_switch_to_ollama_does_not_reuse_openai_compatible_model(wizard):
    (wizard / ".env").write_text("LLM_PROVIDER=openai_compatible\nLLM_MODEL=hosted-model\n")
    result = run_wizard(wizard, [""] * 6 + ["y"] + [""] * 4)
    assert result.returncode == 0, result.stderr
    assert "Ollama model [llama3.2]" in result.stdout
    assert env_lines(wizard)["OLLAMA_MODEL"] == "llama3.2"


@pytest.mark.parametrize(("old_origins", "expected_origins"), [
    ("http://localhost:3000, https://pantry.example.ts.net, https://OTHER.example.ts.net:443",
     "http://localhost:3000"),
    ("https://pantry.example.ts.net,", "http://localhost:3000,http://localhost,http://localhost:5173"),
])
def test_setup_can_return_from_tailscale_to_local_demo(wizard, old_origins, expected_origins):
    (wizard / ".env").write_text(
        "GOOGLE_CLIENT_ID=public-id\n"
        f"CORS_ORIGINS={old_origins}\n"
        "SECURE_COOKIES=true\n"
        "DEV_AUTH_ENABLED=false\n"
    )
    result = run_wizard(wizard, ["n", "", "", "n", "y", *([""] * 6)])
    assert result.returncode == 0, result.stderr
    assert "Keep HTTPS-only cookies (SECURE_COOKIES) enabled?" in result.stdout
    assert "Enable local demo sign-in instead of Google?" in result.stdout
    values = env_lines(wizard)
    assert values["GOOGLE_CLIENT_ID"] == ""
    assert values["SECURE_COOKIES"] == "false"
    assert values["DEV_AUTH_ENABLED"] == "true"
    assert values["CORS_ORIGINS"] == expected_origins


@pytest.mark.parametrize("helper_output", [
    json.dumps({"email": "private@example.test", "master_token": "private-token"}),
    "KEEP_EMAIL=private@example.test\nKEEP_MASTER_TOKEN=private-token",
    "{}",
])
def test_setup_keep_helper(wizard_module, wizard, helper_output, monkeypatch, capsys):
    (wizard / "scripts" / "keep_token_helper.py").write_text(f"print({helper_output!r})\n")
    monkeypatch.setattr(wizard_module.sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr("builtins.input", lambda _: "")
    if helper_output == "{}":
        answers = iter(["private@example.test", "private-token"])
        monkeypatch.setattr(wizard_module, "ask", lambda *args, **kwargs: next(answers))
    assert wizard_module.keep_credentials(wizard, {}) == ("private@example.test", "private-token")
    output = capsys.readouterr()
    assert "private-token" not in output.out + output.err


def test_setup_tailscale_ollama_and_piped_keep(wizard):
    (wizard / "scripts" / "keep_token_helper.py").write_text("print('Unexpected helper invocation')\n")
    answers = ["public-id", "One@example.test, two@example.test", "https://pantry.example.ts.net",
               "", "", "y", "", "", "y", "private@example.test", "private-token", ""]
    result = run_wizard(wizard, answers)
    assert result.returncode == 0, result.stderr
    assert "docker compose --profile llm up -d --build" in result.stdout
    assert "private-token" not in result.stdout + result.stderr
    assert "Skipping the Google Keep token helper because stdin is not a terminal" in result.stdout
    assert "Run the Google Keep token helper?" not in result.stdout
    values = env_lines(wizard)
    assert values["GOOGLE_CLIENT_ID"] == "public-id"
    assert values["ALLOWED_EMAILS"] == "One@example.test,two@example.test"
    assert values["SECURE_COOKIES"] == "true"
    assert values["DEV_AUTH_ENABLED"] == "false"
    assert "https://pantry.example.ts.net" in values["CORS_ORIGINS"]
    assert values["LLM_PROVIDER"] == "ollama"
    assert values["OLLAMA_MODEL"] == "llama3.2"
    assert values["KEEP_EMAIL"] == "private@example.test"
    assert values["KEEP_MASTER_TOKEN"] == "private-token"


def test_setup_rejects_temporary_keep_token(wizard):
    answers = [*([""] * 8), "y", "private@example.test", "oauth2_4/temporary-test-token"]
    result = run_wizard(wizard, answers)
    assert result.returncode == 1
    assert "oauth2_4/... is a temporary OAuth token" in result.stderr
    assert "Run scripts/keep_token_helper.py interactively" in result.stderr
    assert "temporary-test-token" not in result.stdout + result.stderr
    assert not (wizard / ".env").exists()
