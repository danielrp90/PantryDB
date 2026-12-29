from datetime import date, timedelta
from decimal import Decimal
import json
from unittest.mock import Mock

from icalendar import Calendar
import pytest
import requests

from app.integrations import (
    ExternalRecipe, IntegrationUnavailable, ItemRecommendation, KeepItem, KeepItemRef,
    KeepSyncResult, KeepSyncSnapshot, MealSuggestion, ProductMatch, get_grocery_providers,
    get_keep_client, get_llm_provider, get_recipe_provider,
)
from app.llm_provider import LlmClient, LlmProviderError
from app.main import app


class FakeCatalog:
    def __init__(self, name):
        self.name = name

    def search(self, term, *, limit=20):
        assert limit == 20
        if term == "Offline":
            raise IntegrationUnavailable()
        assert term == "Oats"
        return [
            ProductMatch(
                provider=self.name, provider_product_id=code, description="Oats", category="Grains",
                unit_price=price / 2, stock_status=stock, size="2 lb", price=price,
            )
            for code, stock, price in [
                ("low", "LOW", 1), ("out", "Out of stock", 1), ("large", "HIGH", 4),
                ("small", "HIGH", 5), ("zero", "HIGH", 0),
            ]
        ]


def test_catalog_stubs_selection_ranking_and_cache(signed_in):
    client = signed_in
    path = "/api/products/search"
    settings = "/api/settings/grocery-provider"
    assert client.get(settings).json() == {"provider": "azure_standard"}
    assert client.post(path, json={"term": "Oats"}).json() == []
    item = client.post("/api/pantry", json={"name": "Oats"}).json()
    assert client.post(f"/api/pantry/{item['id']}/enrich").status_code == 404
    assert client.get("/api/pantry").json() == [item]

    app.dependency_overrides[get_grocery_providers] = lambda: {
        "azure_standard": FakeCatalog("azure_standard"), "kroger": FakeCatalog("kroger"),
    }
    hits = client.post(path, json={"term": "Oats"}).json()
    assert [match["provider_product_id"] for match in hits] == ["large", "small", "zero"]
    assert all(match["provider"] == "azure_standard" for match in hits)
    pantry = client.post(f"/api/pantry/{item['id']}/enrich").json()
    assert pantry["category"] == "Grains"
    assert Decimal(pantry["price"]) == 4
    assert pantry["size"] == "2 lb"
    assert pantry["product_id"] > 0
    grocery = client.post("/api/grocery", json={"name": "Oats"}).json()
    result = client.post(f"/api/grocery/{grocery['id']}/enrich").json()
    assert result["product_id"] == pantry["product_id"]
    assert client.put(settings, json={"provider": "kroger"}).status_code == 200
    assert client.post(path, json={"term": "Oats"}).json()[0]["provider"] == "kroger"
    assert client.post(path, json={"term": "Oats", "provider": "azure_standard"}).json()[0]["provider"] == "azure_standard"
    assert client.post(path, json={"term": "Offline"}).status_code == 503


class FakeRecipes:
    def search(self, query):
        if query == "offline":
            raise IntegrationUnavailable()
        if query != "rice":
            return []
        return [ExternalRecipe(
            name="Rice pilaf", source="Test catalog", url="https://example.test/pilaf", ingredients=[" Rice "],
        )]


def test_recipes_search_normalize_and_score(signed_in):
    client = signed_in
    assert client.get("/api/recipes").json() == []
    assert client.get("/api/recipes/search", params={"q": "rice"}).json() == {"recipes": [], "warning": None}
    client.post("/api/pantry", json={"name": "RICE"}).raise_for_status()
    custom = client.post("/api/recipes", json={
        "name": "Rice bowls", "ingredients": ["  Rice ", "Olive   Oil", "olive oil"],
    }).json()
    assert custom["score"] == 0.5
    assert custom["found_ingredients"] == ["rice"]
    assert custom["missing_ingredients"] == ["olive oil"]
    assert client.post("/api/recipes", json={"name": "Offline pantry meal"}).json()["score"] == 0
    assert client.get("/api/recipes/search", params={"q": "rice"}).json()["recipes"] == [custom]

    app.dependency_overrides[get_recipe_provider] = FakeRecipes
    found = client.get("/api/recipes/search", params={"q": "rice"}).json()
    assert [(item["name"], item["score"]) for item in found["recipes"]] == [("Rice pilaf", 1), ("Rice bowls", 0.5)]
    assert found["recipes"][0]["id"] is None
    assert client.get("/api/recipes/search", params={"q": "missing"}).json() == {"recipes": [], "warning": None}
    failed = client.get("/api/recipes/search", params={"q": "offline"}).json()
    assert failed["recipes"][0]["name"] == "Offline pantry meal"
    assert "unavailable" in failed["warning"]


def test_meal_plan_groceries_and_ics(signed_in):
    client = signed_in
    assert Calendar.from_ical(client.get("/api/meal-plans/export.ics").content).walk("VEVENT") == []
    assert client.get("/api/meal-plans").json() == []
    assert client.post("/api/meal-plans", json={"recipe_id": 123, "scheduled_date": "2027-01-06"}).status_code == 404
    client.post("/api/pantry", json={"name": "Rice"}).raise_for_status()
    recipe = client.post("/api/recipes", json={"name": "Beans, rice; & more", "ingredients": ["beans", "rice"]}).json()
    scheduled = date(2027, 1, 6)
    plan = client.post("/api/meal-plans", json={"recipe_id": recipe["id"], "scheduled_date": scheduled.isoformat()}).json()
    path = f"/api/meal-plans/{plan['id']}"
    assert client.get("/api/meal-plans", params={"start": "2027-01-01", "end": "2027-01-07"}).json() == [plan]
    assert client.get("/api/meal-plans", params={"start": "2027-01-07", "end": "2027-01-01"}).status_code == 422
    assert client.get("/api/meal-plans", params={"start": "2027-01-07"}).json() == []
    assert client.post(f"{path}/add-missing-to-grocery").json() == {"added": ["beans"]}
    assert client.post(f"{path}/add-missing-to-grocery").json() == {"added": []}
    exported = client.get("/api/meal-plans/export.ics")
    assert exported.headers["content-type"] == "text/calendar; charset=utf-8"
    [event] = Calendar.from_ical(exported.content).walk("VEVENT")
    assert event["SUMMARY"] == "Beans, rice; & more"
    assert event.decoded("DTSTART") == scheduled
    assert event.decoded("DTEND") == scheduled + timedelta(days=1)
    assert client.delete(path).status_code == 204
    assert client.delete(path).status_code == 404
    assert client.delete(f"/api/recipes/{recipe['id']}").status_code == 204


class FakeKeep:
    def is_configured(self, user_email):
        return user_email == "demo@pantrydb.local"

    def sync(self, user_email, lists, snapshot):
        assert self.is_configured(user_email) and lists.grocery == "Grocery"
        if snapshot.cursor.get("saved"):
            assert snapshot.last_synced_at is not None
            return KeepSyncResult(status="synced", message="Invalid", snapshot=KeepSyncSnapshot(pantry=[
                KeepItem(name="Invalid", ref=KeepItemRef(list_name="pantry", id=98765432)),
            ]))
        assert [item.name for item in snapshot.pantry] == ["Tomatoes"]
        assert snapshot.mains == ["Pasta"]
        rice = snapshot.grocery[0]
        assert rice.ref.list_name == "grocery" and rice.updated_at is not None
        return KeepSyncResult(status="synced", message="Merged the test lists.", snapshot=KeepSyncSnapshot(
            pantry=[rice],
            grocery=[KeepItem(name="Beans", category="Dry goods")],
            mains=["Rice"], cursor={"saved": True},
        ))


def test_keep_stub_and_snapshot_reconciliation(signed_in):
    client = signed_in
    config = "/api/sync/keep/config"
    run = "/api/sync/keep/run"
    assert client.get(config).json()["configured"] is False
    assert client.post(run).json()["status"] == "not_configured"
    assert client.put(config, json={"pantry": "Same", "grocery": "Same", "mains": "Mains"}).status_code == 422
    titles = {"pantry": "Pantry", "grocery": "Grocery", "mains": "Mains"}
    assert client.put(config, json=titles).json()["lists"] == titles
    client.put("/api/sync/keep/mains", json={"names": ["Pasta"]}).raise_for_status()
    client.post("/api/pantry", json={"name": "Tomatoes"}).raise_for_status()
    client.post("/api/grocery", json={"name": "Rice", "price": "3.25", "category": "Grains"}).raise_for_status()

    app.dependency_overrides[get_keep_client] = FakeKeep
    result = client.post(run).json()
    assert result["status"] == "synced" and result["last_synced_at"]
    [rice] = client.get("/api/pantry").json()
    assert rice["name"] == "Rice" and rice["price"] == "3.25"
    [beans] = client.get("/api/grocery").json()
    assert beans["name"] == "Beans" and beans["category"] == "Dry goods"
    assert client.get(config).json()["mains"] == ["Rice"]
    assert client.post(run).status_code == 502
    assert client.get("/api/pantry").json() == [rice]
    assert client.get("/api/grocery").json() == [beans]


class FakeLLM:
    def suggest_meals(self, pantry_items, *, preferences=None):
        assert pantry_items == ["rice"] and preferences == "quick"
        return [MealSuggestion(name="Rice bowl", ingredients=["rice"])]

    def suggest_searches(self, pantry_items, *, source=None, preferences=None):
        assert pantry_items == ["rice"] and preferences == "quick"
        if source == "offline":
            raise IntegrationUnavailable()
        return [f"{source} rice"]

    def recommend_items(self, pantry_items, candidates, *, source=None, preferences=None):
        assert pantry_items == ["rice"] and preferences == "quick"
        return [ItemRecommendation(item=candidates[0], source=source, reason="Pairs with rice")]


def test_suggestions_stub_and_all_llm_contract_methods(signed_in):
    client = signed_in
    base = "/api/suggestions"
    assert client.post(f"{base}/meals", json={}).json() == []
    assert client.post(f"{base}/searches", json={}).json() == []
    assert client.post(f"{base}/items", json={"candidates": []}).json() == []
    assert client.post(f"{base}/items", json={}).status_code == 422
    client.post("/api/pantry", json={"name": "Rice"}).raise_for_status()

    app.dependency_overrides[get_llm_provider] = FakeLLM
    assert client.post(f"{base}/meals", json={"preferences": "quick"}).json()[0]["name"] == "Rice bowl"
    for source in ("kroger", "azure_standard", "recipes"):
        body = {"source": source, "preferences": "quick"}
        assert client.post(f"{base}/searches", json=body).json() == [f"{source} rice"]
        assert client.post(f"{base}/items", json=body | {"candidates": ["Black beans", "Lentils"]}).json() == [
            {"item": "Black beans", "source": source, "reason": "Pairs with rice"},
        ]
    assert client.post(f"{base}/searches", json={"source": "offline", "preferences": "quick"}).status_code == 503


def test_suggestions_enable_llm_by_configuration_and_hide_provider_errors(signed_in, monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    signed_in.post("/api/pantry", json={"name": "Rice"}).raise_for_status()
    monkeypatch.setattr(
        LlmClient, "chat_json",
        lambda self, messages: {"suggestions": [{"name": "Rice bowl", "ingredients": ["rice"]}]},
    )
    assert signed_in.post("/api/suggestions/meals", json={}).json() == [
        {"name": "Rice bowl", "ingredients": ["rice"], "reason": None},
    ]

    def unavailable(self, messages):
        raise LlmProviderError("internal details")

    monkeypatch.setattr(LlmClient, "chat_json", unavailable)
    response = signed_in.post("/api/suggestions/searches", json={"source": "kroger"})
    assert response.status_code == 503
    assert response.json() == {"detail": "Search suggestions are unavailable."}


@pytest.mark.parametrize(("provider", "base_url", "expected_url"), [
    ("groq", "", "https://api.groq.com/openai/v1"),
    ("openai_compatible", "https://vision.example.test/v1/", "https://vision.example.test/v1"),
])
def test_item_recommendations_use_saved_hosted_provider(
    signed_in, monkeypatch, mock_llm_dns, observed_db_sessions, provider, base_url, expected_url,
):
    mock_llm_dns({"vision.example.test": ["93.184.215.14"]})
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434")
    signed_in.put("/api/setup/credentials", json={"ollama_enabled": True}).raise_for_status()
    signed_in.put("/api/setup/credentials", json={
        "llm_provider": provider, "llm_base_url": base_url,
        "llm_model": "configured-model", "llm_api_key": "suggestions-test-key",
    }).raise_for_status()
    post = Mock()
    post.return_value.status_code = 200
    post.return_value.json.return_value = {"choices": [{"message": {
        "content": '{"recommendations":[{"item":"Beans","reason":"Pairs with rice."}]}',
    }}]}
    def check_session(*args, **kwargs):
        assert observed_db_sessions and all(not db.in_transaction() for db in observed_db_sessions)
        return post.return_value

    post.side_effect = check_session
    monkeypatch.setattr(LlmClient, "_post", staticmethod(post))
    signed_in.post("/api/pantry", json={"name": "Rice"}).raise_for_status()
    response = signed_in.post("/api/suggestions/items", json={"source": "kroger", "candidates": ["Beans"]})
    assert response.raise_for_status().json() == [
        {"item": "Beans", "source": "kroger", "reason": "Pairs with rice."},
    ]
    args, kwargs = post.call_args
    assert args == (f"{expected_url}/chat/completions",)
    assert kwargs["headers"] == {"Authorization": "Bearer suggestions-test-key"}
    assert kwargs["json"]["model"] == "configured-model"
    assert json.loads(kwargs["json"]["messages"][1]["content"])["pantry_items"] == ["rice"]


@pytest.mark.parametrize("settings", [
    {"llm_provider": ""},
    {"llm_provider": "gemini", "llm_api_key": ""},
    {"llm_provider": "openai_compatible", "llm_base_url": "https://api.openai.com/v1"},
    {"llm_provider": "ollama", "ollama_enabled": True},
])
def test_item_recommendations_give_actionable_ai_error(signed_in, monkeypatch, mock_llm_dns, settings):
    mock_llm_dns({"api.openai.com": ["93.184.215.14"]})
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434")
    post = Mock(side_effect=requests.ConnectionError("http://ollama:11434"))
    monkeypatch.setattr(LlmClient, "_post", staticmethod(post))
    signed_in.put("/api/setup/credentials", json=settings).raise_for_status()
    response = signed_in.post("/api/suggestions/items", json={"candidates": ["Beans"]})
    assert response.status_code == 503
    assert "Settings → AI / Vision Provider" in response.json()["detail"]
    assert "ollama:11434" not in response.text
    assert post.call_count == (1 if settings["llm_provider"] == "ollama" else 0)


@pytest.mark.parametrize(("suggestions", "expected_status", "expected_body"), [
    (
        [{"name": "Rice bowl", "ingredients": ["rice"], "reason": "Uses pantry rice."}],
        200,
        [{"name": "Rice bowl", "ingredients": ["rice"], "reason": "Uses pantry rice."}],
    ),
    ([], 200, []),
    (None, 503, {"detail": "Meal suggestions are unavailable."}),
])
def test_ollama_meal_suggestions_use_model_generation_limit(
    signed_in, monkeypatch, suggestions, expected_status, expected_body,
):
    monkeypatch.setenv("LLM_PROVIDER", "ollama")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://ollama:11434")
    monkeypatch.setenv("OLLAMA_MODEL", "deepseek-r1")
    signed_in.post("/api/pantry", json={"name": "Rice"}).raise_for_status()
    incomplete = '{"suggestions": ['
    complete = json.dumps({"suggestions": suggestions}) if suggestions is not None else incomplete
    tokens_needed = 1200

    def respond(url, *, json, **kwargs):
        assert url == "http://ollama:11434/api/chat"
        assert json["model"] == "deepseek-r1"
        assert json["format"] == "json"
        limit = json["options"].get("num_predict", -1)
        content = incomplete if 0 <= limit < tokens_needed else complete
        reply = Mock(status_code=200)
        reply.json.return_value = {"message": {"content": content}}
        return reply

    monkeypatch.setattr(LlmClient, "_post", staticmethod(respond))

    response = signed_in.post("/api/suggestions/meals", json={})
    assert response.status_code == expected_status
    assert response.json() == expected_body
