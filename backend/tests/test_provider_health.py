import base64
import json
import logging
import os
import subprocess
import sys
from pathlib import Path
from threading import Event, Thread
from time import monotonic

import httpx
import pytest

from app import provider_health as health
from app.llm_provider import LlmConfig
from app.setup import PROVIDERS

CONFIG = {
    "azure_standard": {"AZURE_STANDARD_ENABLED": "yes"},
    "kroger": {"KROGER_CLIENT_ID": "private-client", "KROGER_CLIENT_SECRET": "private-secret",
               "KROGER_LOCATION_ID": "private-store"},
    "whole_foods": {"WHOLE_FOODS_STORE_ID": "10031"},
    "themealdb": {"THEMEALDB_ENABLED": "true", "THEMEALDB_API_KEY": "private-meal/key"},
    "ollama": {"LLM_PROVIDER": "ollama"},
    "keep": {"KEEP_EMAIL": "private@example.test", "KEEP_MASTER_TOKEN": "private-master-token"},
    "google_tasks": {"GOOGLE_CLIENT_ID": "private-google-id", "GOOGLE_CLIENT_SECRET": "private-google-secret"},
    "ai_vision": {"LLM_PROVIDER": "openrouter", "LLM_API_KEY": "private-ai-key"},
}
HTTP_PROVIDERS = tuple(provider for provider in PROVIDERS if provider != "keep")


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    for config in CONFIG.values():
        for name in config:
            monkeypatch.delenv(name, raising=False)
    for name in ("KROGER_FULFILLMENT", "OLLAMA_BASE_URL", "OLLAMA_MODEL", "LLM_BASE_URL",
                 "LLM_MODEL", "LLM_API_KEY", "LLM_TIMEOUT"):
        monkeypatch.delenv(name, raising=False)
    read_ollama_config = LlmConfig.from_env
    monkeypatch.setattr(LlmConfig, "from_env", lambda **kwargs: read_ollama_config(tmp_path / "missing.ini", **kwargs))
    monkeypatch.setattr(health, "Client", lambda **_: pytest.fail("Unexpected HTTP probe"))
    monkeypatch.setattr(health.subprocess, "run", lambda *_, **__: pytest.fail("Unexpected Keep probe"))


@pytest.fixture
def mock_http(monkeypatch):
    def mock(handler):
        def client(**kwargs):
            assert kwargs["timeout"] == 5
            assert not kwargs["follow_redirects"]
            return httpx.Client(transport=httpx.MockTransport(handler), **kwargs)

        monkeypatch.setattr(health, "Client", client)
    return mock


def configure(monkeypatch, provider):
    for name, value in CONFIG[provider].items():
        monkeypatch.setenv(name, value)


@pytest.mark.parametrize("provider", PROVIDERS)
def test_status_is_local_and_unconfigured_test_does_not_probe(monkeypatch, provider):
    checker = health.LiveProviderHealthChecker()
    result = checker.status(provider)
    assert result.model_dump() == {
        "provider": provider, "configured": False, "status": "not_configured",
        "message": "Provider is not configured.", "latency_ms": None,
    }
    assert checker.test(provider) == result
    configure(monkeypatch, provider)
    result = checker.status(provider)
    assert result.model_dump() == {
        "provider": provider, "configured": True, "status": "ok",
        "message": "Configured; connectivity was not checked.", "latency_ms": None,
    }


@pytest.mark.parametrize(("provider", "host", "path", "params", "payload"), [
    ("azure_standard", "api.azurestandard.com", "/products", {"search": "rice", "limit": "1"}, []),
    ("themealdb", "www.themealdb.com", "/api/json/v1/private-meal%2Fkey/search.php",
     {"s": "chicken"}, {"meals": None}),
    ("ollama", "127.0.0.1", "/api/tags", {}, {"models": [{"name": "llama3.2:latest"}]}),
])
def test_public_api_and_ollama_probes(monkeypatch, mock_http, mock_llm_dns, provider, host, path, params, payload):
    mock_llm_dns({"localhost": ["127.0.0.1"]})
    configure(monkeypatch, provider)
    now = 1
    monkeypatch.setattr(health, "monotonic", lambda: now)

    def handle(request):
        nonlocal now
        assert request.method == "GET"
        assert request.url.host == host
        assert request.url.raw_path.split(b"?")[0].decode() == path
        assert dict(request.url.params) == params
        assert request.extensions["timeout"]["read"] == 5
        now += 0.125
        return httpx.Response(200, json=payload)

    mock_http(handle)
    result = health.LiveProviderHealthChecker().test(provider)
    assert result.model_dump() == {
        "provider": provider, "configured": True, "status": "ok",
        "message": "Provider check succeeded.", "latency_ms": 125,
    }


@pytest.mark.parametrize("token_result", [200, 401, 403, 503, None])
def test_kroger_authenticates_then_probes_catalog(monkeypatch, mock_http, token_result):
    configure(monkeypatch, "kroger")
    monkeypatch.setenv("KROGER_FULFILLMENT", "ais")
    paths = []

    def handle(request):
        assert request.url.host == "api.kroger.com"
        paths.append(request.url.path)
        if request.url.path == "/v1/connect/oauth2/token":
            assert request.method == "POST"
            encoded = base64.b64encode(b"private-client:private-secret").decode()
            assert request.headers["Authorization"] == f"Basic {encoded}"
            assert request.content == b"grant_type=client_credentials&scope=product.compact"
            data = {"access_token": "private-bearer"} if token_result == 200 else {"error": "private-secret"}
            return httpx.Response(token_result or 200, json=data)
        assert request.method == "GET"
        assert request.headers["Authorization"] == "Bearer private-bearer"
        assert dict(request.url.params) == {
            "filter.term": "rice", "filter.limit": "1", "filter.locationId": "private-store",
            "filter.fulfillment": "ais",
        }
        return httpx.Response(200, json={"data": []})

    mock_http(handle)
    result = health.LiveProviderHealthChecker().test("kroger")
    assert paths == (["/v1/connect/oauth2/token", "/v1/products"] if token_result == 200
                     else ["/v1/connect/oauth2/token"])
    assert result.status == ("ok" if token_result == 200 else "error")
    assert result.latency_ms >= 0
    assert "private" not in result.model_dump_json()


@pytest.mark.parametrize(("token_seconds", "catalog_seconds", "expected_requests", "status"), [
    (2, 2, 2, "ok"),
    (2, 4, 2, "error"),
    (5, 0, 1, "error"),
])
def test_kroger_requests_share_total_deadline(
    monkeypatch, mock_http, token_seconds, catalog_seconds, expected_requests, status,
):
    configure(monkeypatch, "kroger")
    now = 0
    timeouts = []
    monkeypatch.setattr(health, "monotonic", lambda: now)

    def handle(request):
        nonlocal now
        timeouts.append(request.extensions["timeout"]["read"])
        if request.method == "POST":
            now += token_seconds
            return httpx.Response(200, json={"access_token": "private-bearer"})
        now += catalog_seconds
        return httpx.Response(200, json={"data": []})

    mock_http(handle)
    result = health.LiveProviderHealthChecker().test("kroger")
    assert timeouts == [5, 5 - token_seconds][:expected_requests]
    assert result.status == status
    assert result.latency_ms == now * 1000
    if status == "error":
        assert result.message == "Provider check timed out."


def test_http_probe_stops_waiting_for_trickling_body(monkeypatch):
    configure(monkeypatch, "azure_standard")
    monkeypatch.setattr(health, "PROBE_TIMEOUT", 0.15)
    reading = Event()
    closed = Event()
    done = Event()

    class Trickle(httpx.SyncByteStream):
        def __iter__(self):
            reading.set()
            try:
                for _ in range(100):
                    if closed.wait(0.01):
                        return
                    yield b" "
                yield b"[]"
            finally:
                done.set()

    class Transport(httpx.MockTransport):
        def close(self):
            closed.set()

    transport = Transport(lambda _: httpx.Response(200, stream=Trickle()))
    monkeypatch.setattr(health, "Client", lambda **kwargs: httpx.Client(transport=transport, **kwargs))
    start = monotonic()
    result = health.LiveProviderHealthChecker().test("azure_standard")
    assert monotonic() - start < 0.75
    assert result.status == "error"
    assert result.message == "Provider check timed out."
    assert reading.is_set()
    assert closed.wait(1)
    assert done.wait(1)


def test_themealdb_probe_does_not_log_api_key(monkeypatch, mock_http, caplog):
    configure(monkeypatch, "themealdb")
    request_seen = Event()
    other_log_emitted = Event()

    def handle(request):
        assert b"/private-meal%2Fkey/" in request.url.raw_path
        request_seen.set()
        assert other_log_emitted.wait(1)
        return httpx.Response(200, json={"meals": None})

    def log_concurrently():
        if request_seen.wait(1):
            logging.getLogger("httpx").info("Unrelated HTTPX log")
            other_log_emitted.set()

    mock_http(handle)
    with caplog.at_level(logging.INFO, logger="httpx"):
        log_thread = Thread(target=log_concurrently)
        log_thread.start()
        result = health.LiveProviderHealthChecker().test("themealdb")
        log_thread.join()
    assert result.status == "ok"
    assert "Unrelated HTTPX log" in caplog.text
    assert "private-meal" not in caplog.text


@pytest.mark.parametrize("provider", HTTP_PROVIDERS)
@pytest.mark.parametrize("failure", ["timeout", "http", "payload", "deep_json"])
def test_http_probe_errors_are_sanitized(monkeypatch, mock_http, provider, failure):
    configure(monkeypatch, provider)

    def handle(request):
        if provider == "kroger" and request.method == "POST":
            return httpx.Response(200, json={"access_token": "private-bearer"})
        if failure == "timeout":
            raise httpx.ReadTimeout("private timeout details", request=request)
        if failure == "http":
            return httpx.Response(503, text="private error details")
        if failure == "deep_json":
            depth = sys.getrecursionlimit() + 1
            return httpx.Response(200, text="[" * depth + '"private"' + "]" * depth)
        return httpx.Response(200, json={"private": "unexpected response"})

    mock_http(handle)
    result = health.LiveProviderHealthChecker().test(provider)
    assert result.configured and result.status == "error"
    assert isinstance(result.latency_ms, int) and result.latency_ms >= 0
    assert "private" not in result.model_dump_json()
    if failure == "timeout" and provider != "themealdb":
        assert result.message == "Provider check timed out."


@pytest.mark.parametrize(("model", "names", "status"), [
    ("library/llama3.2", [{"name": "llama3.2:latest"}], "ok"),
    ("registry.ollama.ai/library/llama3.2:latest", [{"name": "llama3.2:latest"}], "ok"),
    ("llama3.2", [{"name": "registry.ollama.ai/library/llama3.2:latest"}], "ok"),
    ("registry.ollama.ai/llama3.2", [{"name": "llama3.2:latest"}], "error"),
    ("team/llama3.2", [{"name": "llama3.2:latest"}], "error"),
    ("team/llama3.2", [{"name": "registry.ollama.ai/team/llama3.2:latest"}], "ok"),
    ("registry.ollama.ai/team/model", [{"name": "team/model:latest"}], "ok"),
    ("registry.example.test/library/llama3.2", [{"name": "llama3.2:latest"}], "error"),
    ("registry:5000/team/model", [{"model": "registry:5000/team/model:latest"}], "ok"),
    ("private-model:latest", [{"name": "private-model"}], "ok"),
    ("private-model:custom", [{"name": "private-model:latest"}], "error"),
    ("private-model:custom", [], "error"),
])
def test_ollama_uses_configured_url_and_matches_model_tags(monkeypatch, mock_http, mock_llm_dns, model, names, status):
    mock_llm_dns({"ollama.example.test": ["172.17.0.5"]})
    configure(monkeypatch, "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama.example.test:1234/")
    monkeypatch.setenv("OLLAMA_MODEL", model)
    monkeypatch.setenv("LLM_API_KEY", "private-ollama-key")

    def handle(request):
        assert str(request.url) == "http://172.17.0.5:1234/api/tags"
        assert request.headers["host"] == "ollama.example.test:1234"
        assert request.headers["Authorization"] == "Bearer private-ollama-key"
        return httpx.Response(200, json={"models": names})

    mock_http(handle)
    result = health.LiveProviderHealthChecker().test("ollama")
    assert result.status == status
    if status == "error":
        assert result.message == "The configured Ollama model is not installed."
    assert "private" not in result.model_dump_json()


def test_ai_vision_probe_pins_custom_dns_and_checks_it_again(monkeypatch, signed_in, mock_http, mock_llm_dns):
    mock_llm_dns({"vision.example.test": ["93.184.215.14"]})
    signed_in.put("/api/setup/credentials", json={
        "llm_provider": "openai_compatible", "llm_base_url": "https://vision.example.test/v1",
        "llm_model": "test-model", "llm_api_key": "test-vision-key",
    }).raise_for_status()
    seen = []

    def upstream(request):
        seen.append(request)
        assert str(request.url) == "https://93.184.215.14/v1/chat/completions"
        assert request.headers["host"] == "vision.example.test"
        assert request.extensions["sni_hostname"] == "vision.example.test"
        assert request.headers["authorization"] == "Bearer test-vision-key"
        return httpx.Response(200, json={"choices": [{"message": {"content": "White"}}]})

    mock_http(upstream)
    endpoint = "/api/setup/test/ai_vision"
    assert signed_in.post(endpoint).raise_for_status().json()["status"] == "ok"
    mock_llm_dns({"vision.example.test": ["127.0.0.1"]})
    assert signed_in.post(endpoint).raise_for_status().json()["status"] == "error"
    assert len(seen) == 1


@pytest.mark.parametrize(("upstream_status", "expected_status", "message"), [
    (200, "ok", "Provider check succeeded."),
    (401, "error", "API key was rejected by the AI provider."),
    (403, "error", "API key was rejected by the AI provider."),
    (429, "error", "The AI provider rate limit was reached. Try again later."),
])
def test_ai_vision_connection_tests_saved_model(
    signed_in, mock_http, observed_db_sessions, upstream_status, expected_status, message,
):
    endpoint = "/api/setup/test/ai_vision"
    assert signed_in.post(endpoint).raise_for_status().json()["status"] == "not_configured"
    signed_in.put("/api/setup/credentials", json={
        "llm_provider": "openrouter", "llm_api_key": "private-ai-key", "llm_model": "some-test-model",
    }).raise_for_status()

    def handle(request):
        assert observed_db_sessions and all(not db.in_transaction() for db in observed_db_sessions)
        assert request.method == "POST"
        assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer private-ai-key"
        assert request.headers["X-Title"] == "PantryDB"
        payload = json.loads(request.content)
        assert payload["model"] == "some-test-model"
        image = payload["messages"][0]["content"][1]["image_url"]["url"]
        assert image.startswith("data:image/png;base64,iVBORw0KGgo")
        assert 0 < request.extensions["timeout"]["read"] <= 5
        return httpx.Response(upstream_status, json={"choices": [{"message": {"content": "White"}}]})

    mock_http(handle)
    response = signed_in.post(endpoint)
    assert response.status_code == 200
    result = response.json()
    assert result["configured"] and result["provider"] == "ai_vision"
    assert result["status"] == expected_status
    assert result["message"] == message
    assert "private-ai-key" not in response.text


@pytest.mark.parametrize(("code", "expected"), [
    (0, "Provider check succeeded."),
    (1, "Google Keep authentication failed. Check the configured email and master token."),
    (2, "Google Keep authentication requires gkeepapi, which is not installed."),
    (None, "Provider check timed out."),
])
def test_keep_probe_bounds_request_and_discards_diagnostics(monkeypatch, code, expected):
    configure(monkeypatch, "keep")
    monkeypatch.setenv("JWT_SECRET", "private-backend-secret")
    monkeypatch.setenv("SSL_CERT_FILE", "/example/ca.pem")
    allowed = ("PATH", "PYTHONPATH", "HOME", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE")

    def run(args, **kwargs):
        assert args == [health.sys.executable, "-c", health._KEEP_PROBE]
        assert "private" not in str(args)
        assert json.loads(kwargs.pop("input")) == {
            "email": "private@example.test", "master_token": "private-master-token",
        }
        assert kwargs == {"timeout": 5, "env": {key: os.environ[key] for key in allowed if key in os.environ},
                          "stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
        if code is None:
            raise subprocess.TimeoutExpired(args, 5, stderr="private diagnostics")
        return subprocess.CompletedProcess(args, code, stderr="private diagnostics")

    monkeypatch.setattr(health.subprocess, "run", run)
    result = health.LiveProviderHealthChecker().test("keep")
    assert result.configured and result.status == ("ok" if code == 0 else "error")
    assert result.message == expected
    assert result.latency_ms >= 0
    assert "private" not in result.model_dump_json()


def test_keep_worker_authenticates_without_syncing(monkeypatch, tmp_path):
    configure(monkeypatch, "keep")
    module = Path(tmp_path) / "gkeepapi.py"
    module.write_text(
        "class Keep:\n"
        "    def authenticate(self, email, token, *, sync):\n"
        "        assert email == 'private@example.test'\n"
        "        assert token == 'private-master-token'\n"
        "        assert sync is False\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path))
    # Run the actual worker with a stand-in for the dependency, not the network.
    with subprocess.Popen(
        [health.sys.executable, "-c", health._KEEP_PROBE], cwd=tmp_path, stdin=subprocess.PIPE,
    ) as worker:
        worker.communicate(b'{"email": "private@example.test", "master_token": "private-master-token"}', timeout=5)
        assert worker.returncode == 0
