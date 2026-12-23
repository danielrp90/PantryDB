import os
import subprocess
import sys
from time import monotonic

from httpx import Client, HTTPError, InvalidURL, TimeoutException

from .grocery_providers import KrogerProvider, _kroger_config
from .integrations import IntegrationUnavailable
from .llm_provider import LlmConfig
from .setup import DefaultProviderHealthChecker, ProviderCheckResult, ProviderHealthChecker, SetupProviderName
from .themealdb import TheMealDBProvider

PROBE_TIMEOUT = 5.0

_KEEP_PROBE = """
import os

try:
    import gkeepapi
except ImportError:
    raise SystemExit(2)

gkeepapi.Keep().authenticate(
    os.environ["KEEP_EMAIL"].strip(), os.environ["KEEP_MASTER_TOKEN"].strip(), sync=False,
)
"""


class ProbeError(Exception):
    pass


def _probe_azure(client: Client) -> None:
    response = client.get("https://api.azurestandard.com/products", params={"search": "rice", "limit": 1})
    response.raise_for_status()
    if not isinstance(response.json(), list):
        raise ValueError


def _probe_kroger(client: Client) -> None:
    client_id, client_secret, location_id, fulfillment = _kroger_config()
    token = KrogerProvider()._token(client, (client_id, client_secret))
    params = {"filter.term": "rice", "filter.limit": 1, "filter.locationId": location_id}
    if fulfillment:
        params["filter.fulfillment"] = fulfillment
    response = client.get("/v1/products", headers={"Authorization": f"Bearer {token}"}, params=params)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        raise ValueError


def _model_tag(model: str) -> str:
    if model.count("/") == 2:
        model = model.removeprefix("registry.ollama.ai/library/")
    elif model.count("/") == 1:
        model = model.removeprefix("library/")
    return model if ":" in model.rsplit("/", 1)[-1] else f"{model}:latest"


def _probe_ollama(client: Client) -> None:
    config = LlmConfig.from_env()
    headers = {"Authorization": f"Bearer {config.api_key}"} if config.api_key else {}
    response = client.get(f"{config.base_url}/api/tags", headers=headers)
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


def _probe_keep() -> None:
    # gkeepapi's OAuth request has no timeout option. Bound it without downloading any notes.
    result = subprocess.run(
        [sys.executable, "-c", _KEEP_PROBE], timeout=PROBE_TIMEOUT,
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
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
        status = "error"
        try:
            if provider == "keep":
                _probe_keep()
            else:
                base_url = "https://api.kroger.com" if provider == "kroger" else ""
                with Client(base_url=base_url, timeout=PROBE_TIMEOUT, follow_redirects=False) as client:
                    match provider:
                        case "azure_standard":
                            _probe_azure(client)
                        case "kroger":
                            _probe_kroger(client)
                        case "themealdb":
                            TheMealDBProvider(client=client, timeout=PROBE_TIMEOUT).search("chicken")
                        case "ollama":
                            _probe_ollama(client)
        except (TimeoutException, subprocess.TimeoutExpired):
            message = "Provider check timed out."
        except ProbeError as exc:
            message = str(exc)
        except (HTTPError, IntegrationUnavailable, InvalidURL, OSError, ValueError):
            message = "Provider check failed. Verify the configuration and try again."
        else:
            status = "ok"
            message = "Provider check succeeded."
        return ProviderCheckResult(
            provider=provider, configured=True, status=status, message=message,
            latency_ms=int((monotonic() - start) * 1000),
        )


def configured_provider_health_checker() -> ProviderHealthChecker:
    return LiveProviderHealthChecker()
