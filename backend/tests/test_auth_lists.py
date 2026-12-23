from decimal import Decimal

from app.auth import id_token
from app.db import settings


def test_openapi_cors_and_health(client):
    assert client.get("/docs").status_code == 200
    assert client.get("/api/docs").status_code == 200
    schema = client.get("/openapi.json").json()
    assert schema == client.get("/api/openapi.json").json()
    assert schema["paths"]["/api/pantry"]["get"]["security"]
    assert schema["components"]["securitySchemes"]["APIKeyCookie"]["in"] == "cookie"
    assert client.get("/api/health").json() == {"status": "ok"}
    origin = "http://localhost:5173"
    response = client.options("/api/pantry", headers={
        "Origin": origin, "Access-Control-Request-Method": "PATCH",
        "Access-Control-Request-Headers": "content-type",
    })
    assert response.headers["access-control-allow-origin"] == origin
    assert response.headers["access-control-allow-credentials"] == "true"
    assert client.post("/api/auth/dev-login", headers={"Origin": "https://untrusted.example"}).status_code == 403
    assert client.post("/api/auth/dev-login", headers={"Origin": origin}).status_code == 200


def test_demo_cookie_and_logout(client, monkeypatch):
    assert client.get("/api/auth/me").status_code == 401
    assert client.get("/api/pantry").status_code == 401
    assert client.get("/api/auth/config").json() == {"dev_auth_enabled": True, "google_client_id": ""}
    login = client.post("/api/auth/dev-login")
    assert login.status_code == 200
    assert login.json()["email"] == "demo@pantrydb.local"
    assert "HttpOnly" in login.headers["set-cookie"]
    assert client.get("/api/auth/me").json() == login.json()
    assert client.post("/api/auth/logout").status_code == 204
    assert client.get("/api/auth/me").status_code == 401
    client.post("/api/auth/dev-login").raise_for_status()
    alice = client.post("/api/auth/dev-login", json={"account": "alice"}).json()
    assert alice["email"] == "alice@pantrydb.local"
    alice_item = client.post("/api/pantry", json={"name": "Oats"}).json()
    bob = client.post("/api/auth/dev-login", json={"account": "bob"}).json()
    assert bob["id"] != alice["id"]
    assert client.get("/api/pantry").json() == []
    assert client.delete(f"/api/pantry/{alice_item['id']}").status_code == 404
    monkeypatch.setattr(settings, "dev_auth_enabled", False)
    assert client.get("/api/auth/me").status_code == 401
    assert client.post("/api/auth/dev-login").status_code == 404


def test_google_verification_upsert_and_account_isolation(client, monkeypatch):
    assert client.post("/api/auth/google", json={"credential": "test"}).status_code == 503
    monkeypatch.setattr(settings, "google_client_id", "google-client")

    def verify(credential, request, audience):
        assert audience == "google-client"
        if credential == "invalid":
            raise ValueError("invalid claim")
        return {
            "sub": "one" if credential == "updated" else credential,
            "email_verified": credential != "unverified",
            "email": "shared@example.test", "name": credential,
        }

    monkeypatch.setattr(id_token, "verify_oauth2_token", verify)
    assert client.post("/api/auth/google", json={"credential": "invalid"}).status_code == 401
    assert client.post("/api/auth/google", json={"credential": "unverified"}).status_code == 401
    first = client.post("/api/auth/google", json={"credential": "one"}).json()
    item = client.post("/api/pantry", json={"name": "Rice"}).json()
    updated = client.post("/api/auth/google", json={"credential": "updated"}).json()
    assert updated["id"] == first["id"]
    assert updated["name"] == "updated"
    second = client.post("/api/auth/google", json={"credential": "two"}).json()
    assert second["id"] != first["id"]
    assert client.get("/api/pantry").json() == []
    for method, suffix in (("PATCH", ""), ("DELETE", ""), ("POST", "/check"), ("POST", "/enrich")):
        assert client.request(method, f"/api/pantry/{item['id']}{suffix}", json={}).status_code == 404


def test_crud_price_summary_and_bidirectional_check(signed_in):
    client = signed_in
    assert client.get("/api/grocery").json() == []
    empty = client.get("/api/grocery/summary").json()
    assert Decimal(empty["estimated_total"]) == 0
    assert empty["categories"] == {}
    rice = client.post("/api/grocery", json={
        "name": "  Brown  Rice ", "category": "Dry Goods", "quantity": "2.5",
        "price": "3.20", "size": "2 lb", "unit_price": "1.6",
    }).json()
    assert rice["simple_id"] == "brown rice"
    client.post("/api/grocery", json={"name": "Peaches", "category": "Produce", "price": "2"}).raise_for_status()
    client.post("/api/grocery", json={"name": "Apples", "category": "Produce"}).raise_for_status()
    summary = client.get("/api/grocery/summary").json()
    assert Decimal(summary["estimated_total"]) == 10
    assert {k: Decimal(v) for k, v in summary["categories"].items()} == {"Dry Goods": 8, "Produce": 2}
    assert summary["unpriced_items"] == 1
    assert client.patch(f"/api/grocery/{rice['id']}", json={"quantity": None}).status_code == 422
    assert client.post("/api/pantry", json={"name": "fail", "quantity": 0}).status_code == 422
    pantry = client.post(f"/api/grocery/{rice['id']}/check").json()
    assert client.post(f"/api/grocery/{rice['id']}/check").status_code == 404
    assert Decimal(pantry["price"]) == Decimal("3.20") and pantry["size"] == "2 lb"
    patched = client.patch(f"/api/pantry/{pantry['id']}", json={"name": "White Rice", "price": None}).json()
    assert patched["simple_id"] == "white rice" and patched["price"] is None
    grocery = client.post(f"/api/pantry/{pantry['id']}/check").json()
    assert client.get("/api/pantry").json() == []
    assert grocery["name"] == "White Rice"
    assert client.delete(f"/api/grocery/{grocery['id']}").status_code == 204
    assert client.delete(f"/api/grocery/{grocery['id']}").status_code == 404


def test_invalid_recipe_url_returns_validation_error(signed_in):
    result = signed_in.post("/api/recipes", json={"name": "Soup", "url": "ftp://invalid.example"})
    assert result.status_code == 422
