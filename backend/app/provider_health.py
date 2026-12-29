import json
import logging
import os
import subprocess
import sys
from base64 import b64decode
from concurrent.futures import Future
from contextlib import suppress
from threading import Event, Thread, get_ident
from time import monotonic
from typing import Callable, TypeVar

from httpx import Client, HTTPError, InvalidURL, Request, Timeout, TimeoutException

from .app_settings import MergedConfig, SetupProviderName, get_merged_config
from .db import DB
from .google_tasks import TOKEN_URL
from .grocery_providers import KrogerProvider
from .integrations import IntegrationUnavailable
from .llm_provider import LlmClient, LlmConfig, request_llm
from .setup import DefaultProviderHealthChecker, ProviderCheckResult, ProviderHealthChecker
from .themealdb import TheMealDBProvider

PROBE_TIMEOUT = 5.0
_AI_TEST_PNG = b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAEAAAABACAAAAACPAi4CAAAAKUlEQVR4nO3MQREAAAwCIPuX1hD77SAA6VEEAoFA"
    "IBAIBAKBQCAQfA8Gpwvw4pr3blgAAAAASUVORK5CYII="
)
_KEEP_WORKER_ENV = ("PATH", "PYTHONPATH", "HOME", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE")

_KEEP_PROBE = """
import json
import sys

try:
    import gkeepapi
except ImportError:
    raise SystemExit(2)

credentials = json.load(sys.stdin)
gkeepapi.Keep().authenticate(credentials["email"], credentials["master_token"], sync=False)
"""


T = TypeVar("T")


class ProbeError(Exception):
    pass


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutException("Provider deadline expired.")
    return remaining


def run_with_deadline(open_client: Callable[[], Client], work: Callable[[Client], T], deadline: float) -> T:
    """Run HTTP work in a worker thread so that the caller never waits past the deadline."""
    result = Future()
    cancelled = Event()
    client = None

    def run():
        nonlocal client
        try:
            with open_client() as active_client:
                client = active_client
                value = None if cancelled.is_set() else work(active_client)
        except BaseException as exc:
            result.set_exception(exc)
        else:
            result.set_result(value)

    worker = Thread(target=run, daemon=True)
    _remaining(deadline)
    worker.start()
    worker.join(timeout=max(0, deadline - monotonic()))
    if worker.is_alive():
        cancelled.set()
        if client is not None:
            # Closing the transport must not extend the caller's deadline.
            def close():
                with suppress(Exception):
                    client.close()

            Thread(target=close, daemon=True).start()
        raise TimeoutException("Provider deadline expired.")
    return result.result()


def _probe_http(provider: SetupProviderName, deadline: float, config: MergedConfig) -> None:
    def set_request_timeout(request: Request) -> None:
        request.extensions["timeout"] = Timeout(_remaining(deadline)).as_dict()

    base_url = "https://api.kroger.com" if provider == "kroger" else ""
    run_with_deadline(
        lambda: Client(base_url=base_url, timeout=PROBE_TIMEOUT, follow_redirects=False,
                       trust_env=provider not in {"ai_vision", "ollama"},
                       event_hooks={"request": [set_request_timeout]}),
        lambda client: _run_http_probe(provider, client, config),
        deadline,
    )


def _run_http_probe(provider: SetupProviderName, client: Client, config: MergedConfig) -> None:
    match provider:
        case "azure_standard":
            _probe_azure(client)
        case "kroger":
            _probe_kroger(client, config)
        case "whole_foods":
            _probe_whole_foods(client, config)
        case "themealdb":
            _probe_themealdb(client)
        case "ollama":
            _probe_ollama(client, config.llm_config() if config.llm_provider == "ollama" else None)
        case "ai_vision":
            _probe_ai_vision(client, config.llm_config())
        case "google_tasks":
            _probe_google_tasks(client, config)


def _probe_google_tasks(client: Client, config: MergedConfig) -> None:
    # Google checks the client credentials before the grant, so invalid_grant means they were accepted.
    response = client.post(TOKEN_URL, data={
        "client_id": config.google_client_id, "client_secret": config.google_client_secret,
        "grant_type": "refresh_token", "refresh_token": "pantrydb-connectivity-probe",
    })
    if response.status_code == 400 and response.json().get("error") == "invalid_grant":
        return
    response.raise_for_status()
    raise ValueError("Unexpected token response.")


def _probe_azure(client: Client) -> None:
    response = client.get("https://api.azurestandard.com/products", params={"search": "rice", "limit": 1})
    response.raise_for_status()
    if not isinstance(response.json(), list):
        raise ValueError


def _probe_kroger(client: Client, config: MergedConfig) -> None:
    client_id, client_secret, location_id, fulfillment = config.kroger_config
    token = KrogerProvider()._token(client, (client_id, client_secret))
    params = {"filter.term": "rice", "filter.limit": 1, "filter.locationId": location_id}
    if fulfillment:
        params["filter.fulfillment"] = fulfillment
    response = client.get("/v1/products", headers={"Authorization": f"Bearer {token}"}, params=params)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError


def _probe_whole_foods(client: Client, config: MergedConfig) -> None:
    response = client.get("https://www.wholefoodsmarket.com/api/search", params={
        "text": "milk", "store": config.whole_foods_store_id, "limit": 1,
    })
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        raise ValueError
    # An unknown store ID still answers 200, with no results.
    if not payload["results"]:
        raise ProbeError("Whole Foods returned no products. Check the store ID.")


def _model_tag(model: str) -> str:
    qualified = model.removeprefix("registry.ollama.ai/")
    if "/" in qualified:
        model = qualified
    if model.count("/") == 1:
        model = model.removeprefix("library/")
    return model if ":" in model.rsplit("/", 1)[-1] else f"{model}:latest"


def _probe_themealdb(client: Client) -> None:
    logger = logging.getLogger("httpx")
    probe_thread = get_ident()

    def allow_other_threads(_record: logging.LogRecord) -> bool:
        return get_ident() != probe_thread

    logger.addFilter(allow_other_threads)
    try:
        TheMealDBProvider(client=client, timeout=PROBE_TIMEOUT).search("chicken")
    finally:
        logger.removeFilter(allow_other_threads)


def _probe_ai_vision(client: Client, config: LlmConfig) -> None:
    if config.provider == "ollama":
        _probe_ollama(client, config)
        return
    url, payload = LlmClient(config).image_request("What color is this image? Answer in one word.", _AI_TEST_PNG, "image/png")
    response = request_llm(client, config, "POST", url, json=payload)
    if response.status_code in {401, 403}:
        raise ProbeError("API key was rejected by the AI provider.")
    if response.status_code == 429:
        raise ProbeError("The AI provider rate limit was reached. Try again later.")
    response.raise_for_status()
    try:
        content = response.json()["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ValueError from None
    if not isinstance(content, str) or not content.strip():
        raise ValueError


def _probe_ollama(client: Client, config: LlmConfig | None = None) -> None:
    config = config or LlmConfig.from_env(provider_override="ollama")
    response = request_llm(client, config, "GET", f"{config.base_url}/api/tags")
    response.raise_for_status()
    payload = response.json()
    models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(models, list):
        raise ValueError
    available = {
        _model_tag(name)
        for model in models if isinstance(model, dict)
        for name in (model.get("name"), model.get("model")) if isinstance(name, str)
    }
    if _model_tag(config.model) not in available:
        raise ProbeError("The configured Ollama model is not installed.")


def _probe_keep(config: MergedConfig) -> None:
    # gkeepapi's OAuth request has no timeout option. Bound it without downloading any notes.
    credentials = {
        "email": config.keep_email,
        "master_token": config.keep_master_token,
    }
    result = subprocess.run(
        [sys.executable, "-c", _KEEP_PROBE], timeout=PROBE_TIMEOUT,
        input=json.dumps(credentials).encode(), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        env={key: os.environ[key] for key in _KEEP_WORKER_ENV if key in os.environ},
    )
    if result.returncode == 2:
        raise ProbeError("Google Keep authentication requires gkeepapi, which is not installed.")
    if result.returncode:
        raise ProbeError("Google Keep authentication failed. Check the configured email and master token.")


class LiveProviderHealthChecker(DefaultProviderHealthChecker):
    def test(self, provider: SetupProviderName) -> ProviderCheckResult:
        result = self.status(provider)
        if not result.configured:
            return result

        start = monotonic()
        deadline = start + PROBE_TIMEOUT
        status = "error"
        try:
            if provider == "keep":
                _probe_keep(self.config)
            else:
                _probe_http(provider, deadline, self.config)
        except (TimeoutException, subprocess.TimeoutExpired):
            message = "Provider check timed out."
        except ProbeError as exc:
            message = str(exc)
        except (HTTPError, IntegrationUnavailable, InvalidURL, OSError, RecursionError, ValueError):
            message = "Provider check failed. Verify the configuration and try again."
        else:
            status = "ok"
            message = "Provider check succeeded."
        end = monotonic()
        if provider != "keep" and end > deadline:
            status = "error"
            message = "Provider check timed out."
        return ProviderCheckResult(
            provider=provider, configured=True, status=status, message=message,
            latency_ms=int((end - start) * 1000),
        )


def configured_provider_health_checker(db: DB) -> ProviderHealthChecker:
    try:
        return LiveProviderHealthChecker(get_merged_config(db, allow_unavailable=True))
    finally:
        db.rollback()
