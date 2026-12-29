import json
import os
import secrets
import subprocess
import sys
from functools import wraps
from pathlib import Path
from time import monotonic, sleep

from pydantic import TypeAdapter

from .integrations import (
    GKeepSyncClient, IntegrationUnavailable, KeepChecklist, KeepChecklistItem, KeepListNotFound, KeepLists,
    KeepSyncSnapshot,
)

EXCHANGE_TIMEOUT = 15.0
SYNC_TIMEOUT = 20.0
REQUEST_TIMEOUT = 5.0
RATE_LIMIT_RETRIES = 1
_WORKER_ENV = (
    "PATH", "HOME", "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "all_proxy", "no_proxy",
)
_CHECKLISTS = TypeAdapter(list[KeepChecklist])
_LIST_ITEMS = TypeAdapter(list[KeepChecklistItem])
_READ_ITEMS = TypeAdapter(list[KeepChecklistItem] | None)
_REMOVED_IDS = TypeAdapter(list[str] | None)


def _run_worker(payload: dict, *, timeout: float = SYNC_TIMEOUT) -> bytes:
    result = subprocess.run(
        [sys.executable, "-m", "app.keep_worker"],
        cwd=Path(__file__).resolve().parents[1],
        input=json.dumps(payload).encode(),
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        timeout=timeout,
        check=True,
        env={name: os.environ[name] for name in _WORKER_ENV if name in os.environ},
    )
    return result.stdout


def run_keep_exchange(email: str, oauth_token: str) -> str:
    try:
        response = json.loads(_run_worker({
            "action": "exchange", "email": email, "oauth_token": oauth_token,
        }, timeout=EXCHANGE_TIMEOUT))
    except (OSError, subprocess.SubprocessError, ValueError):
        response = None
    token = response.get("Token") if isinstance(response, dict) else None
    if not isinstance(token, str) or not token.strip():
        raise IntegrationUnavailable("Google Keep token exchange failed. Obtain a fresh OAuth token and retry.")
    return token.strip()


def run_keep_sync(email: str, master_token: str, lists: KeepLists, snapshot: KeepSyncSnapshot) -> KeepSyncSnapshot:
    return KeepSyncSnapshot.model_validate_json(_run_worker({
        "email": email,
        "master_token": master_token,
        "lists": lists.model_dump(mode="json"),
        "snapshot": snapshot.model_dump(mode="json"),
    }))


def run_keep_checklists(email: str, master_token: str) -> list[KeepChecklist]:
    return _CHECKLISTS.validate_json(_run_worker({
        "action": "checklists", "email": email, "master_token": master_token,
    }))


def run_keep_list_items(email: str, master_token: str, list_title: str) -> list[KeepChecklistItem]:
    items = _READ_ITEMS.validate_json(_run_worker({
        "action": "read_list", "email": email, "master_token": master_token, "list_title": list_title,
    }))
    if items is None:
        raise KeepListNotFound("Google Keep checklist not found.")
    return items


def run_keep_remove_items(email: str, master_token: str, list_title: str, items: list[KeepChecklistItem]) -> list[str]:
    removed = _REMOVED_IDS.validate_json(_run_worker({
        "action": "remove_items", "email": email, "master_token": master_token, "list_title": list_title,
        "items": _LIST_ITEMS.dump_python(items, mode="json"),
    }))
    if removed is None:
        raise KeepListNotFound("Google Keep checklist not found.")
    return removed


def _is_rate_limited(response, oauth_request: bool) -> bool:
    if response.status_code == 429:
        return True
    if oauth_request:
        return False
    try:
        payload = response.json()
    except ValueError:
        return False
    error = payload.get("error") if isinstance(payload, dict) else None
    return isinstance(error, dict) and error.get("code") == 429


def _bounded_request(request, deadline: float, oauth_url: str):
    @wraps(request)
    def send(session, method, url, **kwargs):
        for attempt in range(RATE_LIMIT_RETRIES + 1):
            remaining = deadline - monotonic()
            if remaining <= 0:
                raise TimeoutError("Keep sync deadline exceeded.")
            kwargs["timeout"] = min(REQUEST_TIMEOUT, remaining)
            response = request(session, method, url, **kwargs)
            if not _is_rate_limited(response, url == oauth_url):
                return response
            response.close()
            if attempt == RATE_LIMIT_RETRIES or deadline - monotonic() <= 0.25:
                raise TimeoutError("Keep rate limit retry budget exhausted.")
            sleep(0.25)

    return send


def main():
    import gpsoauth
    import requests

    payload = json.load(sys.stdin)
    if payload.get("action") == "exchange":
        response = gpsoauth.exchange_token(payload["email"], payload["oauth_token"], secrets.token_hex(8))
        json.dump(response, sys.stdout)
        return
    # Both libraries create their own Sessions. Limit them only in this isolated worker.
    requests.Session.request = _bounded_request(requests.Session.request, monotonic() + SYNC_TIMEOUT, gpsoauth.AUTH_URL)
    action = payload.get("action")
    if action == "checklists":
        checklists = GKeepSyncClient._checklists(payload["email"], payload["master_token"])
        sys.stdout.write(_CHECKLISTS.dump_json(checklists).decode())
        return
    if action in {"read_list", "remove_items"}:
        args = payload["email"], payload["master_token"], payload["list_title"]
        try:
            if action == "read_list":
                output = _READ_ITEMS.dump_json(GKeepSyncClient._read_list_items(*args))
            else:
                items = _LIST_ITEMS.validate_python(payload["items"])
                output = _REMOVED_IDS.dump_json(GKeepSyncClient._remove_list_items(*args, items))
        except KeepListNotFound:
            output = b"null"
        sys.stdout.write(output.decode())
        return
    snapshot = GKeepSyncClient._sync(
        payload["email"], payload["master_token"],
        KeepLists.model_validate(payload["lists"]), KeepSyncSnapshot.model_validate(payload["snapshot"]),
    )
    sys.stdout.write(snapshot.model_dump_json())


if __name__ == "__main__":
    main()
