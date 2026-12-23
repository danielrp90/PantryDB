from datetime import date, timedelta
from decimal import Decimal

import httpx
from gkeepapi import exception, node
from icalendar import Calendar

from app import keep, providers, recipes
from app.db import settings


def test_azure_search_enrichment_ranking_and_cache(signed_in, monkeypatch):
    client = signed_in
    seen = []

    def handler(request):
        seen.append(request.url.path)
        if request.url.path == "/categories":
            return httpx.Response(200, json=[{"id": 8, "name": "Grains"}])
        assert request.url.params["search"] == "Oats"
        return httpx.Response(200, json=[{
            "name": "Rolled oats",
            "packaging": [
                {"code": code, "size": "2 lb", "primary-category": 8, "stock": stock, "price": {
                    "retail": {"dollars": price, "dollars-per-unit": price / 2, "unit": "pound"},
                }}
                for code, stock, price in [
                    ("low", 1, 0.1), ("out", 0, 0.2), ("large", 5, 4), ("small", 6, 5), ("zero", 6, 0),
                ]
            ],
        }])

    http_client = httpx.Client
    monkeypatch.setattr(providers.httpx, "Client", lambda **kwargs: http_client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    assert client.get("/api/settings/grocery-provider").json() == {"provider": "azure_standard"}
    hits = client.post("/api/products/search", json={"term": "Oats"}).json()
    assert [match["provider_product_id"] for match in hits] == ["large", "small", "zero"]
    for list_name in ("pantry", "grocery"):
        item = client.post(f"/api/{list_name}", json={"name": "Oats"}).json()
        result = client.post(f"/api/{list_name}/{item['id']}/enrich").json()
        assert result["category"] == "Grains"
        assert Decimal(result["price"]) == 4
        assert result["size"] == "2 lb"
        assert result["product_id"] > 0
        if list_name == "pantry":
            product_id = result["product_id"]
        else:
            assert result["product_id"] == product_id
    assert seen == ["/products", "/categories"] * 3


def test_optional_kroger_transport_and_selection(signed_in, monkeypatch):
    client = signed_in
    monkeypatch.setattr(settings, "kroger_client_id", "")
    assert client.put("/api/settings/grocery-provider", json={"provider": "kroger"}).status_code == 200
    assert client.post("/api/products/search", json={"term": "Oats"}).status_code == 503
    for name in ("kroger_client_id", "kroger_client_secret", "kroger_location_id"):
        monkeypatch.setattr(settings, name, "configured")

    def handler(request):
        if request.url.path == "/v1/connect/oauth2/token":
            assert b"product.compact" in request.content
            return httpx.Response(200, json={"access_token": "mock-access"})
        assert request.headers["authorization"] == "Bearer mock-access"
        assert request.url.params["filter.locationId"] == "configured"
        return httpx.Response(200, json={"data": [{
            "productId": "123", "description": "Rolled oats", "categories": ["Grains"],
            "items": [{"price": {"regular": 4}, "size": "16 oz", "inventory": {"stockLevel": "HIGH"}}],
        }]})

    http_client = httpx.Client
    monkeypatch.setattr(providers.httpx, "Client", lambda **kwargs: http_client(
        transport=httpx.MockTransport(handler), **kwargs,
    ))
    hits = client.post("/api/products/search", json={"term": "Oats"}).json()
    assert hits[0]["provider"] == "kroger"
    assert Decimal(hits[0]["unit_price"]) == Decimal("0.25")


def test_enrichment_empty_and_unavailable_preserve_items(signed_in, monkeypatch):
    client = signed_in
    provider = providers.PROVIDERS["azure_standard"]
    monkeypatch.setattr(provider, "search", lambda _term: [])
    assert client.post("/api/products/search", json={"term": "Oats"}).json() == []
    item = client.post("/api/pantry", json={"name": "Oats", "price": 2}).json()
    assert client.post(f"/api/pantry/{item['id']}/enrich").status_code == 404

    def unavailable(_term):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(provider, "search", unavailable)
    assert client.post(f"/api/pantry/{item['id']}/enrich").status_code == 503
    assert client.get("/api/pantry").json() == [item]


def test_recipes_search_normalize_and_score(signed_in, monkeypatch):
    client = signed_in
    assert client.get("/api/recipes").json() == []
    client.post("/api/pantry", json={"name": "RICE"}).raise_for_status()
    custom = client.post("/api/recipes", json={
        "name": "Rice bowls", "ingredients": ["  Rice ", "Olive   Oil", "olive oil"],
    }).json()
    assert custom["score"] == 0.5
    assert custom["found_ingredients"] == ["rice"]
    assert custom["missing_ingredients"] == ["olive oil"]
    empty = client.post("/api/recipes", json={"name": "Empty"}).json()
    assert empty["score"] == 0

    def search(url, params, timeout):
        assert url.startswith("https://www.themealdb.com/")
        return httpx.Response(200, request=httpx.Request("GET", url), json={"meals": (
            [{"idMeal": "12", "strMeal": "Rice pilaf", "strIngredient1": "Rice", "strIngredient2": ""}]
            if params["s"] == "rice" else None
        )})

    monkeypatch.setattr(recipes.httpx, "get", search)
    found = client.get("/api/recipes/search", params={"q": "rice"}).json()
    assert [(item["name"], item["score"]) for item in found["recipes"]] == [("Rice pilaf", 1), ("Rice bowls", 0.5)]
    assert found["recipes"][0]["id"] is None
    assert client.get("/api/recipes/search", params={"q": "missing"}).json() == {"recipes": [], "warning": None}

    def offline(_query):
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(recipes, "external_recipes", offline)
    result = client.get("/api/recipes/search", params={"q": "rice"}).json()
    assert result["recipes"] == [custom] and "unavailable" in result["warning"]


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
    assert client.post(f"{path}/export/google-calendar").status_code == 503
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
    def __init__(self):
        self.notes = []
        self.fail = False

    def authenticate(self, email, token):
        assert email == "demo@pantrydb.local" and token == "keep-test-token"
        if self.fail:
            raise exception.LoginException("invalid token")

    def all(self):
        return self.notes

    def createList(self, title):
        note = node.List()
        note.title = title
        self.notes.append(note)
        return note

    def sync(self):
        pass


def test_keep_configuration_sync_and_remote_errors(signed_in, monkeypatch):
    client = signed_in
    config = "/api/sync/keep/config"
    run = "/api/sync/keep/run"
    assert client.get(config).json()["configured"] is False
    assert client.post(run).json()["status"] == "not_configured"
    assert client.put(config, json={"pantry": "Same", "grocery": "Same", "mains": "Mains"}).status_code == 422
    titles = {"pantry": "Pantry", "grocery": "Grocery", "mains": "Mains"}
    assert client.put(config, json=titles).json()["lists"] == titles
    client.put("/api/sync/keep/mains", json={"names": ["Pasta"]}).raise_for_status()
    monkeypatch.setattr(settings, "keep_email", "demo@pantrydb.local")
    monkeypatch.setattr(settings, "keep_master_token", "keep-test-token")
    service = FakeKeep()
    monkeypatch.setattr(keep.gkeepapi, "Keep", lambda: service)
    pantry = service.createList("Pantry")
    grocery = service.createList("Grocery")
    remote = grocery.add("Grains | Rice")
    local = client.post("/api/pantry", json={"name": "Tomatoes", "category": "Produce"}).json()
    beans = client.post("/api/pantry", json={"name": "Beans", "category": "Dry goods"}).json()
    assert client.post(run).json()["status"] == "synced"
    assert client.get("/api/grocery").json()[0]["name"] == "Rice"
    assert [entry.text for entry in pantry.items] == ["Dry goods | Beans", "Produce | Tomatoes"]
    remote.checked = True
    client.delete(f"/api/pantry/{local['id']}").raise_for_status()
    client.delete(f"/api/pantry/{beans['id']}").raise_for_status()
    assert client.post(run).json()["status"] == "synced"
    assert [item["name"] for item in client.get("/api/pantry").json()] == ["Rice"]
    assert client.get("/api/grocery").json() == []
    assert [entry.text for entry in pantry.items if not entry.deleted] == ["Grains | Rice"]
    assert client.get(config).json()["last_synced_at"]
    assert client.get(config).json()["mains"] == ["Pasta"]
    service.createList("Pantry")
    assert client.post(run).status_code == 409
    service.fail = True
    assert client.post(run).status_code == 502
