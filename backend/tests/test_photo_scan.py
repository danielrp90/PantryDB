from base64 import b64decode
import json
from unittest.mock import Mock

import httpx
import pytest
import requests

from app import llm_provider
from app.photo_scan import MAX_BODY_SIZE, MAX_IMAGE_SIZE

SCAN = "/api/pantry/scan-photo"
BULK = "/api/pantry/bulk"
PNG = b"\x89PNG\r\n\x1a\nmock-image"
PHOTO = {"image": ("photo.png", PNG, "image/png")}
CANDIDATE = {"name": "Milk", "quantity": 2, "unit": "1 gallon", "category": "Dairy"}
GEMINI = "https://generativelanguage.googleapis.com/v1beta/openai/"


@pytest.fixture(autouse=True)
def clear_llm_env(monkeypatch):
    for key in ("LLM_BASE_URL", "LLM_MODEL", "LLM_TIMEOUT", "OLLAMA_BASE_URL", "OLLAMA_MODEL"):
        monkeypatch.delenv(key, raising=False)
    for key in ("LLM_PROVIDER", "LLM_API_KEY", "OLLAMA_ENABLED"):
        monkeypatch.setenv(key, "")


@pytest.fixture
def upstream(monkeypatch):
    post = Mock()
    post.return_value.status_code = 200
    post.return_value.json.return_value = {"choices": [{"message": {"content": json.dumps({"items": [CANDIDATE]})}}]}
    monkeypatch.setattr(llm_provider.LlmClient, "_post", staticmethod(post))
    return post


@pytest.fixture
def gemini(monkeypatch, upstream):
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_BASE_URL", GEMINI)
    monkeypatch.setenv("LLM_MODEL", "gemini-2.5-flash")
    monkeypatch.setenv("LLM_API_KEY", "mock-secret")
    return upstream


def test_authentication_precedes_photo_parsing_and_bulk_saving(client, gemini):
    response = client.post(SCAN, files=PHOTO)
    assert response.status_code == 401
    assert response.json() == {"detail": "Sign in to continue."}
    assert client.post(SCAN).status_code == 401
    assert client.post(BULK, json={"items": [{"name": "Milk"}]}).status_code == 401
    gemini.assert_not_called()


@pytest.mark.parametrize(("kwargs", "status", "code"), [
    ({"json": {}}, 415, "invalid_media_type"),
    ({"files": {"photo": PHOTO["image"]}}, 422, "invalid_upload"),
    ({"files": [("image", PHOTO["image"]), ("image", PHOTO["image"])]}, 422, "invalid_upload"),
    ({"content": b"--broken\r\n", "headers": {"Content-Type": "multipart/form-data; boundary=broken"}},
     422, "invalid_upload"),
    ({"content": b'--wrong\r\nContent-Disposition: form-data; name="image"\r\n\r\nphoto\r\n--wrong--\r\n',
      "headers": {"Content-Type": "multipart/form-data; boundary=expected"}}, 422, "invalid_upload"),
    ({"files": {"image": ("photo.gif", b"GIF89a", "image/gif")}}, 415, "unsupported_image"),
    ({"files": {"image": ("photo.png", b"not an image", "image/png")}}, 415, "unsupported_image"),
    ({"files": {"image": ("photo.jpg", PNG, "image/jpeg")}}, 415, "unsupported_image"),
    ({"files": {"image": ("photo.png", b"", "image/png")}}, 415, "unsupported_image"),
])
def test_upload_validation(signed_in, gemini, kwargs, status, code):
    response = signed_in.post(SCAN, **kwargs)
    assert response.status_code == status
    assert response.json()["detail"]["code"] == code
    gemini.assert_not_called()


@pytest.mark.parametrize("size", [MAX_IMAGE_SIZE + 1, MAX_BODY_SIZE + 1])
def test_photo_and_stream_size_caps(signed_in, gemini, size):
    def body():
        yield (b'--scan\r\nContent-Disposition: form-data; name="image"; filename="photo.png"\r\n'
               b'Content-Type: image/png\r\n\r\n' + PNG)
        yield b"x" * (size - len(PNG))
        yield b"\r\n--scan--\r\n"

    response = signed_in.post(SCAN, content=body(), headers={"Content-Type": "multipart/form-data; boundary=scan"})
    assert response.status_code == 413
    assert response.json()["detail"]["code"] == "image_too_large"
    gemini.assert_not_called()


@pytest.mark.parametrize(("provider", "base_url"), [
    ("", ""),
    ("invalid", ""),
    ("openai_compatible", ""),
    ("openai_compatible", GEMINI),
    ("openai_compatible", "https://openrouter.ai/api/v1"),
    ("openai_compatible", "https://api.openai.com/v1"),
    ("gemini", ""),
    ("groq", ""),
    ("openrouter", ""),
])
def test_unconfigured_provider_or_key(signed_in, upstream, monkeypatch, provider, base_url):
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    response = signed_in.post(SCAN, files=PHOTO)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "ai_not_configured"
    assert "Settings → AI / Vision Provider" in response.json()["detail"]["message"]
    upstream.assert_not_called()


@pytest.mark.parametrize(("provider", "base_url", "model"), [
    ("gemini", GEMINI.rstrip("/"), "gemini-3.5-flash-lite"),
    ("groq", "https://api.groq.com/openai/v1", "qwen/qwen3.8-27b"),
    ("openrouter", "https://openrouter.ai/api/v1", "google/gemma-4-26b-a4b-it:free"),
])
def test_gui_hosted_presets_override_ollama_and_stale_env(signed_in, upstream, monkeypatch, provider, base_url, model):
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434")
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_BASE_URL", "https://old.example.test/v1")
    monkeypatch.setenv("LLM_MODEL", "stale-model")
    monkeypatch.setenv("LLM_API_KEY", "stale-key")
    signed_in.put("/api/setup/credentials", json={"ollama_enabled": True}).raise_for_status()
    signed_in.put("/api/setup/credentials", json={
        "llm_provider": provider, "llm_api_key": "preset-test-key", "ollama_enabled": True,
    }).raise_for_status()

    assert signed_in.post(SCAN, files=PHOTO).raise_for_status().json() == {"items": [dict(CANDIDATE, quantity="2")]}
    args, kwargs = upstream.call_args
    assert args == (f"{base_url}/chat/completions",)
    assert kwargs["json"]["model"] == model
    assert kwargs["headers"] == {"Authorization": "Bearer preset-test-key"} | (
        {"X-Title": "PantryDB"} if provider == "openrouter" else {}
    )
    image = kwargs["json"]["messages"][0]["content"][1]
    assert image["type"] == "image_url"
    media_type, encoded = image["image_url"]["url"].split(",", 1)
    assert media_type == "data:image/png;base64"
    assert b64decode(encoded) == PNG


def test_keyless_openai_compatible_server(signed_in, upstream, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai_compatible")
    monkeypatch.setenv("LLM_BASE_URL", "https://vision.example.test/v1")
    response = signed_in.post(SCAN, files=PHOTO)
    assert response.status_code == 200
    assert response.json() == {"items": [dict(CANDIDATE, quantity="2")]}
    assert upstream.call_args.args == ("https://vision.example.test/v1/chat/completions",)
    assert upstream.call_args.kwargs["headers"] == {}


@pytest.mark.parametrize(("provider", "base_url", "addresses"), [
    ("gemini", "https://unexpected.example.test/v1", []),
    ("openai_compatible", "https://private.example.test/v1", ["192.168.1.2"]),
    ("ollama", "http://metadata-alias.example.test", ["169.254.169.254"]),
])
def test_unsafe_env_photo_destinations_are_blocked_before_http(signed_in, monkeypatch, mock_llm_dns,
                                                               provider, base_url, addresses):
    monkeypatch.setenv("LLM_PROVIDER", provider)
    monkeypatch.setenv("LLM_BASE_URL", base_url)
    monkeypatch.setenv("LLM_API_KEY", "test-secret")
    mock_llm_dns({"private.example.test": addresses, "metadata-alias.example.test": addresses})
    client_type = httpx.Client

    def no_http(_request):
        pytest.fail("An unsafe AI request reached the HTTP transport.")

    monkeypatch.setattr(llm_provider.httpx, "Client", lambda **kwargs: client_type(
        transport=httpx.MockTransport(no_http), **kwargs,
    ))
    response = signed_in.post(SCAN, files=PHOTO)
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "ai_not_configured"


@pytest.mark.parametrize(("mime", "image"), [
    ("image/jpeg", b"\xff\xd8\xffmock"),
    ("image/png", PNG),
    ("image/webp", b"RIFF\x00\x00\x00\x00WEBPmock"),
])
def test_scan_returns_parsed_candidates_without_saving(signed_in, gemini, mime, image):
    response = signed_in.post(SCAN, files={"image": ("photo", image, mime)})
    assert response.status_code == 200
    assert response.json() == {"items": [dict(CANDIDATE, quantity="2")]}
    args, kwargs = gemini.call_args
    assert args == (f"{GEMINI}chat/completions",)
    assert kwargs["headers"] == {"Authorization": "Bearer mock-secret"}
    assert kwargs["allow_redirects"] is False
    assert kwargs["json"]["model"] == "gemini-2.5-flash"
    assert "response_format" not in kwargs["json"]
    message = kwargs["json"]["messages"][0]
    assert message["role"] == "user"
    assert message["content"][0]["type"] == "text"
    assert '"items"' in message["content"][0]["text"]
    assert "fridge or pantry photo" in message["content"][0]["text"]
    image_part = message["content"][1]
    assert image_part["type"] == "image_url"
    prefix, encoded = image_part["image_url"]["url"].split(",", 1)
    assert prefix == f"data:{mime};base64"
    assert b64decode(encoded) == image
    assert signed_in.get("/api/pantry").json() == []


@pytest.mark.parametrize(("mode", "phrase"), [
    ("pantry", "fridge or pantry photo"),
    ("receipt", "itemized grocery purchase lines"),
])
def test_explicit_scan_mode_selects_prompt(signed_in, gemini, mode, phrase):
    response = signed_in.post(SCAN, data={"mode": mode}, files=PHOTO)
    assert response.status_code == 200
    assert response.json() == {"items": [dict(CANDIDATE, quantity="2")]}
    prompt = gemini.call_args.kwargs["json"]["messages"][0]["content"][0]["text"]
    assert phrase in prompt
    assert '"items"' in prompt
    assert signed_in.get("/api/pantry").json() == []


@pytest.mark.parametrize("mode", ["", "Receipt", "other"])
def test_invalid_mode_is_rejected_without_calling_provider(signed_in, gemini, mode):
    response = signed_in.post(SCAN, data={"mode": mode}, files=PHOTO)
    assert response.status_code == 422
    assert response.json()["detail"]["code"] == "invalid_mode"
    gemini.assert_not_called()


def test_maximum_photo_stays_in_memory(signed_in, gemini, monkeypatch):
    def no_rollover(_file):
        pytest.fail("Upload attempted to spool to disk")

    monkeypatch.setattr("tempfile.SpooledTemporaryFile.rollover", no_rollover)
    image = PNG.ljust(MAX_IMAGE_SIZE, b"x")
    assert signed_in.post(SCAN, files={"image": ("photo.png", image, "image/png")}).status_code == 200


def test_ollama_uses_gui_override_and_supports_empty_results(signed_in, upstream, monkeypatch):
    monkeypatch.setenv("LLM_BASE_URL", GEMINI)
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434/")
    monkeypatch.setenv("OLLAMA_MODEL", "gemma3:4b")
    upstream.return_value.json.return_value = {"choices": [{"message": {"content": '```json\n{"items":[]}\n```'}}]}
    signed_in.put("/api/setup/credentials", json={"ollama_enabled": True}).raise_for_status()
    response = signed_in.post(SCAN, files=PHOTO)
    assert response.status_code == 200
    assert response.json() == {"items": []}
    args, kwargs = upstream.call_args
    assert args == ("http://ollama:11434/v1/chat/completions",)
    assert kwargs["json"]["model"] == "gemma3:4b"
    assert kwargs["headers"] == {}


@pytest.mark.parametrize("content", [
    "not JSON: mock-secret", "[]", "{}", '{"items": null}', '{"items":[{"name":"Milk"}]}',
    *(json.dumps({"items": [dict(CANDIDATE, quantity=value)]}) for value in (True, "2", 0, -1, 1.2345, float("inf"))),
    json.dumps({"items": [dict(CANDIDATE, extra="unexpected")]}),
    json.dumps({"items": [dict(CANDIDATE, name=" ")]}),
    json.dumps({"items": [CANDIDATE] * 101}),
])
def test_invalid_model_output_is_not_exposed(signed_in, gemini, content):
    gemini.return_value.json.return_value = {"choices": [{"message": {"content": content}}]}
    response = signed_in.post(SCAN, files=PHOTO)
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == "invalid_model_output"
    assert "mock-secret" not in response.text


@pytest.mark.parametrize(("status", "error"), [
    (400, "this model does not support images; mock-secret"),
    (404, {"message": "No endpoints found that support image input; mock-secret"}),
    (422, {"code": "unsupported_modality", "message": "mock-secret"}),
])
def test_text_only_model_returns_actionable_error(signed_in, gemini, status, error):
    gemini.return_value.status_code = status
    gemini.return_value.json.return_value = {"error": error}
    response = signed_in.post(SCAN, files=PHOTO)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "vision_not_supported"
    assert "mock-secret" not in response.text


@pytest.mark.parametrize("failure", ["transport", "unauthorized", "malformed_response"])
def test_upstream_failures_are_sanitized(signed_in, gemini, failure):
    if failure == "transport":
        gemini.side_effect = requests.Timeout("mock-secret")
    elif failure == "unauthorized":
        gemini.return_value.status_code = 401
        gemini.return_value.json.return_value = {"error": {"message": "mock-secret"}}
    else:
        gemini.return_value.json.return_value = {"choices": []}
    response = signed_in.post(SCAN, files=PHOTO)
    assert response.status_code == 502
    assert response.json()["detail"]["code"] == (
        "invalid_model_output" if failure == "malformed_response" else "ai_provider_unavailable"
    )
    assert "mock-secret" not in response.text


def test_bulk_creates_normalized_account_owned_items_in_request_order(signed_in):
    response = signed_in.post(BULK, json={"items": [
        {"name": " Milk ", "quantity": "2", "size": "1 gallon", "category": "Dairy"}, {"name": "Apples"},
    ]})
    assert response.status_code == 201
    milk, apples = response.json()
    assert milk == {
        "id": milk["id"], "name": "Milk", "simple_id": "milk", "quantity": "2.000", "size": "1 gallon",
        "category": "Dairy", "price": None, "unit_price": None, "product_id": None,
            "product_url": None,
    }
    assert apples["name"] == "Apples"
    assert apples["category"] == "Uncategorized"
    assert apples["quantity"] == "1.000"
    assert {row["id"] for row in signed_in.get("/api/pantry").json()} == {milk["id"], apples["id"]}
    signed_in.post("/api/auth/dev-login", json={"account": "other"}).raise_for_status()
    assert signed_in.get("/api/pantry").json() == []


def test_bulk_accepts_scan_candidates_directly_and_prefers_explicit_size(signed_in, gemini):
    scan = signed_in.post(SCAN, files=PHOTO)
    scan.raise_for_status()
    candidate = scan.json()["items"][0]
    saved = signed_in.post(BULK, json={"items": [
        candidate, dict(candidate, size="2 quarts"), dict(candidate, size=None),
    ]})
    assert saved.status_code == 201
    assert [item["size"] for item in saved.json()] == ["1 gallon", "2 quarts", None]


@pytest.mark.parametrize("items", [[], [{"name": "Apples"}] * 101, [{"name": "Milk"}, {"name": "Rice", "quantity": 0}]])
def test_invalid_bulk_payload_saves_nothing(signed_in, items):
    assert signed_in.post(BULK, json={"items": items}).status_code == 422
    assert signed_in.get("/api/pantry").json() == []
