from decimal import Decimal
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app import google_tasks, recipes
from app.integrations import IntegrationUnavailable, ProductMatch, get_grocery_providers
from app.main import app
from app.models import GoogleTasksConnection, Product
from test_google_tasks import assert_private, connected, google, session, sign_in, sync, user

RECIPES = "/api/recipes"
HANDOFF = f"{RECIPES}/missing-to-cart"


def post_handoff(client, path=HANDOFF, **payload):
    response = client.post(path, json=payload)
    assert response.status_code == 200, response.text
    return response.json()


def grocery_names(client):
    return [item["name"] for item in client.get("/api/grocery").json()]


@pytest.mark.parametrize(("path", "body"), [(HANDOFF, {"ingredients": []}), (f"{RECIPES}/1/missing-to-cart", {})])
def test_handoff_requires_authentication(client, path, body):
    assert client.post(path, json=body).status_code == 401


@pytest.mark.parametrize("body", [
    {},
    {"recipe_id": 1, "ingredients": []},
    {"recipe_id": None, "ingredients": None},
    {"ingredients": [" "]},
    {"ingredients": ["rice"] * 101},
    {"ingredients": [], "selected_ingredients": ["rice"] * 101},
    {"ingredients": [], "stores": ["unknown"]},
])
def test_handoff_validates_source_and_options(signed_in, body):
    assert signed_in.post(HANDOFF, json=body).status_code == 422


@pytest.mark.parametrize("use_path", [False, True])
def test_saved_recipe_is_scoped_to_owner_and_uses_current_lists(user, use_path):
    client = user
    recipe = client.post(RECIPES, json={"name": "Rice bowls", "ingredients": ["Rice", "Beans", "Oil"]}).json()
    recipe_id = recipe["id"]
    path = f"{RECIPES}/{recipe_id}/missing-to-cart" if use_path else HANDOFF
    body = {} if use_path else {"recipe_id": recipe_id}
    client.post("/api/pantry", json={"name": "RICE"}).raise_for_status()
    client.post("/api/grocery", json={"name": "beans"}).raise_for_status()

    sign_in(client, "other@example.test")
    assert client.post(path, json=body).status_code == 404
    client.post("/api/pantry", json={"name": "OIL"}).raise_for_status()
    client.post("/api/grocery", json={"name": "Oil"}).raise_for_status()
    sign_in(client, "owner@example.test")

    first = post_handoff(client, path, **body, stores=[])
    assert first["recipe_id"] == recipe_id
    assert first["recipe_name"] == "Rice bowls"
    assert first["found_ingredients"] == ["rice"]
    assert first["missing_ingredients"] == first["selected_ingredients"] == ["beans", "oil"]
    assert first["added_to_grocery"] == ["oil"]
    assert first["already_in_grocery"] == ["beans"]
    assert first["google_tasks_sync"]["status"] == "not_configured"
    assert first["stores"] == []

    again = post_handoff(client, path, **body, stores=[])
    assert again["added_to_grocery"] == []
    assert again["already_in_grocery"] == ["beans", "oil"]
    assert again["google_tasks_sync"]["status"] == "skipped"
    assert grocery_names(client) == ["beans", "oil"]


def test_ad_hoc_selection_normalizes_and_filters_in_selection_order(signed_in):
    client = signed_in
    client.post("/api/pantry", json={"name": "Rice"}).raise_for_status()
    client.post("/api/grocery", json={"name": "OLIVE OIL"}).raise_for_status()
    result = post_handoff(
        client,
        ingredients=[" RICE ", "Olive  Oil", " OLIVE OIL ", "Beans", "Salt"],
        selected_ingredients=[" Beans ", "RICE", "olive oil", "Pepper", "BEANS"],
        add_to_grocery_list=False,
    )
    assert result["recipe_id"] is None and result["recipe_name"] is None
    assert result["found_ingredients"] == ["rice"]
    assert result["missing_ingredients"] == ["olive oil", "beans", "salt"]
    assert result["selected_ingredients"] == ["beans", "olive oil"]
    assert result["added_to_grocery"] == []
    assert result["already_in_grocery"] == ["olive oil"]
    assert result["google_tasks_sync"]["status"] == "skipped"
    assert [store["store"] for store in result["stores"]] == ["azure_standard", "kroger", "whole_foods", "walmart"]
    assert all([item["ingredient"] for item in store["items"]] == ["beans", "olive oil"]
               for store in result["stores"])
    assert grocery_names(client) == ["OLIVE OIL"]
    assert client.get(RECIPES).json() == []


@pytest.mark.parametrize(("ingredients", "selection", "missing"), [([], None, []), (["oil"], [], ["oil"])])
def test_empty_recipe_or_selection_has_no_side_effects(signed_in, ingredients, selection, missing):
    catalog = Mock()
    app.dependency_overrides[get_grocery_providers] = lambda: {"azure_standard": catalog}
    result = post_handoff(signed_in, ingredients=ingredients, selected_ingredients=selection)
    assert result["missing_ingredients"] == missing
    assert result["selected_ingredients"] == result["added_to_grocery"] == []
    assert result["google_tasks_sync"]["status"] == "skipped"
    assert all(store["items"] == [] for store in result["stores"])
    assert grocery_names(signed_in) == []
    catalog.search.assert_not_called()


def test_sync_pushes_new_groceries_and_honors_opt_out(connected, google):
    no_sync = post_handoff(connected, ingredients=["Beans"], sync_google_tasks=False, stores=[])
    assert no_sync["added_to_grocery"] == ["beans"]
    assert no_sync["google_tasks_sync"]["status"] == "skipped"
    assert google.writes == []

    result = post_handoff(connected, ingredients=["Beans", "Olive Oil"], stores=[])
    assert result["added_to_grocery"] == ["olive oil"]
    assert result["already_in_grocery"] == ["beans"]
    assert result["google_tasks_sync"]["status"] == "synced"
    assert google.titles() == ["beans", "olive oil"]


@pytest.mark.parametrize(("selection", "expected_selected"), [
    (None, ["oil", "rice"]),
    (["rice", "beans", "oil"], ["rice", "oil"]),
])
def test_sync_refreshes_recipe_and_store_handoffs_after_stock_changes(connected, google, selection, expected_selected):
    google.add("beans-task", "beans")
    google.add("rice-task", "rice")
    google.complete("rice-task")
    sync(connected)
    assert grocery_names(connected) == ["beans"]
    assert [item["name"] for item in connected.get("/api/pantry").json()] == ["rice"]

    google.complete("beans-task")
    google.tasks["rice-task"].update(status="needsAction", completed=None)
    result = post_handoff(
        connected, ingredients=["beans", "oil", "rice"], selected_ingredients=selection, stores=["walmart"],
    )

    assert result["google_tasks_sync"]["status"] == "synced"
    assert result["added_to_grocery"] == ["oil"]
    assert result["already_in_grocery"] == ["beans"]
    assert result["found_ingredients"] == ["beans"]
    assert result["missing_ingredients"] == ["oil", "rice"]
    assert result["selected_ingredients"] == expected_selected
    assert [item["ingredient"] for item in result["stores"][0]["items"]] == expected_selected
    assert grocery_names(connected) == ["oil", "rice"]


@pytest.mark.parametrize("reason", ["no_list", "invalid_token", "disabled"])
def test_sync_checks_configuration_without_upstream_requests(connected, google, monkeypatch, reason):
    if reason == "disabled":
        monkeypatch.setenv("GOOGLE_TASKS_ENABLED", "false")
    else:
        with session() as db:
            connection = db.scalars(select(GoogleTasksConnection)).one()
            if reason == "no_list":
                connection.tasklist_id = None
            else:
                connection.refresh_token = "invalid ciphertext"
            db.commit()
    google.requests.clear()
    result = post_handoff(connected, ingredients=["oil"], stores=[])
    assert result["added_to_grocery"] == ["oil"]
    assert result["google_tasks_sync"]["status"] == "not_configured"
    assert google.requests == []


@pytest.mark.parametrize("failure", ["upstream", "busy", "integration"])
def test_sync_failure_preserves_grocery_addition_and_handoff(connected, google, monkeypatch, failure):
    if failure == "upstream":
        google.fail = lambda request: True
    elif failure == "busy":
        with session() as db:
            user_id = db.scalars(select(GoogleTasksConnection.user_id)).one()
        monkeypatch.setattr(google_tasks, "SYNCING", {user_id})
    else:
        monkeypatch.setattr(recipes, "sync_tasks", Mock(side_effect=IntegrationUnavailable("private-refresh-token")))

    result = post_handoff(connected, ingredients=["oil"], stores=["walmart"])
    assert result["added_to_grocery"] == ["oil"]
    assert result["google_tasks_sync"]["status"] == "failed"
    assert_private(str(result))
    assert grocery_names(connected) == ["oil"]
    assert result["stores"][0]["items"][0]["item_url"] == "https://www.walmart.com/search?q=oil"


def match(provider, code, price, stock="HIGH"):
    return ProductMatch(
        provider=provider, provider_product_id=code, description="Example product",
        size="2 lb", price=price * 2, unit_price=price, stock_status=stock,
    )


def test_catalog_handoffs_rank_cache_and_keep_partial_results(signed_in):
    azure = Mock()
    azure.search.side_effect = [
        [match("azure_standard", "unavailable", 1, "Low stock"), match("azure_standard", "expensive", 5),
         match("azure_standard", "BE/001", 2), match("azure_standard", "zero", 0)],
        IntegrationUnavailable("private upstream detail"),
    ]
    kroger = Mock()
    kroger.search.side_effect = [[match("kroger", "12/34", 3)], [], []]
    app.dependency_overrides[get_grocery_providers] = lambda: {"azure_standard": azure, "kroger": kroger}
    result = post_handoff(
        signed_in, ingredients=["Beans", "Olive Oil", "Salt + Pepper"],
        stores=["kroger", "azure_standard", "kroger"], add_to_grocery_list=False,
    )
    kroger_store, azure_store = result["stores"]
    assert kroger_store["store"] == "kroger"
    assert kroger_store["catalog_available"] and kroger_store["warning"] is None
    assert kroger_store["cart_url"] == "https://www.kroger.com/cart"
    assert kroger_store["items"][0]["item_url"] == "https://www.kroger.com/p/-/12%2F34"
    assert not kroger_store["items"][1]["matched"]
    assert kroger_store["items"][1]["item_url"] == "https://www.kroger.com/search?query=olive+oil"
    assert [call.args for call in kroger.search.call_args_list] == [("beans",), ("olive oil",), ("salt + pepper",)]

    assert azure_store["store"] == "azure_standard"
    assert not azure_store["catalog_available"]
    assert azure_store["warning"] and "private upstream detail" not in azure_store["warning"]
    assert azure_store["cart_url"] == "https://www.azurestandard.com/cart"
    ranked, fallback, remaining = azure_store["items"]
    assert ranked == {
        "ingredient": "beans", "matched": True, "product_id": ranked["product_id"], "provider_product_id": "BE/001",
        "description": "Example product", "price": "4", "size": "2 lb", "unit_price": "2", "stock_status": "HIGH",
        "item_url": "https://www.azurestandard.com/shop/search/BE%2F001",
    }
    assert ranked["product_id"] > 0
    assert fallback["item_url"] == "https://www.azurestandard.com/shop/search/olive+oil"
    assert not fallback["matched"] and fallback["product_id"] is None
    assert remaining["item_url"] == "https://www.azurestandard.com/shop/search/salt+%2B+pepper"
    assert [call.args for call in azure.search.call_args_list] == [("beans",), ("olive oil",)]

    with session() as db:
        cached = {product.provider: product for product in db.scalars(select(Product))}
        assert set(cached) == {"azure_standard", "kroger"}
        assert cached["azure_standard"].id == ranked["product_id"]
        assert cached["azure_standard"].price == Decimal("4")
        assert cached["kroger"].id == kroger_store["items"][0]["product_id"]


def test_unconfigured_stores_offer_search_and_cart_or_storefront_links(signed_in):
    result = post_handoff(signed_in, ingredients=["Mac & Cheese"], add_to_grocery_list=False)
    expected = [
        ("Azure Standard", "https://www.azurestandard.com/cart", "https://www.azurestandard.com/shop/search/mac+%26+cheese"),
        ("Kroger", "https://www.kroger.com/cart", "https://www.kroger.com/search?query=mac+%26+cheese"),
        ("Whole Foods", "https://www.amazon.com/alm/storefront?almBrandId=VUZHIFdob2xlIEZvb2Rz",
         "https://www.amazon.com/s?k=mac+%26+cheese&i=wholefoods"),
        ("Walmart", "https://www.walmart.com/cart", "https://www.walmart.com/search?q=mac+%26+cheese"),
    ]
    for store, (name, cart_url, item_url) in zip(result["stores"], expected, strict=True):
        assert store["display_name"] == name
        assert store["action_type"] == "item_links"
        assert store["cart_url"] == cart_url
        assert not store["catalog_available"] and store["warning"] is None
        assert store["items"] == [{
            "ingredient": "mac & cheese", "matched": False, "product_id": None, "provider_product_id": None,
            "description": None, "price": None, "size": None, "unit_price": None, "stock_status": None,
            "item_url": item_url,
        }]
