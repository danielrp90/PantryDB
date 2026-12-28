from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Event
from unittest.mock import Mock

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from app import google_tasks, recipes
from app.grocery_providers import AzureStandardProvider
from app.integrations import IntegrationUnavailable, ProductMatch, get_grocery_providers
from app.main import app
from app.models import Base, GoogleTasksConnection, GroceryItem, Product, Recipe, User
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
    {"ingredients": [], "stores": ["kroger"] * 11},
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


@pytest.mark.parametrize("legacy", [False, True])
def test_concurrent_recipe_additions_deduplicate(tmp_path, monkeypatch, legacy):
    engine = create_engine(f"sqlite:///{tmp_path / 'grocery.db'}")
    Base.metadata.create_all(engine)
    with Session(engine) as db:
        owner = User(subject="owner", email="owner@example.test", name="Owner")
        db.add(owner)
        db.commit()
        user_id = owner.id

    first_read = Event()
    release_first = Event()
    second_started = Event()
    second_read = Event()
    grocery_ids = recipes.grocery_ids

    def pause_first_read(db, owner_id):
        existing = grocery_ids(db, owner_id)
        if not first_read.is_set():
            first_read.set()
            assert release_first.wait(5)
        else:
            second_read.set()
        return existing

    monkeypatch.setattr(recipes, "grocery_ids", pause_first_read)
    payload = recipes.RecipeMissingToCartBase(stores=[], sync_google_tasks=False)

    def add(second=False):
        with Session(engine) as db:
            if second:
                second_started.set()
                if legacy:
                    return recipes.add_missing(db, Recipe(ingredients=["oil"]), user_id)
            return recipes.missing_to_cart(payload, None, ["oil"], db, user_id, {}).added_to_grocery

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            first = pool.submit(add)
            try:
                assert first_read.wait(5)
                second = pool.submit(add, True)
                assert second_started.wait(5)
                assert not second_read.wait(0.2)
            finally:
                release_first.set()
            assert first.result(timeout=5) == ["oil"]
            assert second.result(timeout=5) == []
        with Session(engine) as db:
            assert db.scalars(select(GroceryItem.simple_id)).all() == ["oil"]
    finally:
        engine.dispose()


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
    assert fallback["item_url"] == "https://www.azurestandard.com/shop/search/olive%20oil"
    assert not fallback["matched"] and fallback["product_id"] is None
    assert remaining["item_url"] == "https://www.azurestandard.com/shop/search/salt%20%2B%20pepper"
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
        ("Azure Standard", "https://www.azurestandard.com/cart",
         "https://www.azurestandard.com/shop/search/mac%20%26%20cheese"),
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


def test_catalog_budget_stops_remaining_lookups_across_stores(signed_in, monkeypatch):
    clock = Mock(return_value=0.0)
    monkeypatch.setattr(recipes, "monotonic", clock)
    catalog_match = recipes._catalog_match

    def match_then_advance_clock(adapter, ingredient, deadline):
        result = catalog_match(adapter, ingredient, deadline)
        clock.return_value = recipes.CATALOG_LOOKUP_BUDGET_SECONDS
        return result

    monkeypatch.setattr(recipes, "_catalog_match", match_then_advance_clock)
    azure = Mock()
    azure.search.return_value = [match("azure_standard", "BE001", 2)]
    kroger = Mock()
    app.dependency_overrides[get_grocery_providers] = lambda: {"azure_standard": azure, "kroger": kroger}
    result = post_handoff(signed_in, ingredients=["Beans", "Olive Oil"], stores=["azure_standard", "kroger"])

    azure.search.assert_called_once_with("beans")
    kroger.search.assert_not_called()
    assert result["added_to_grocery"] == ["beans", "olive oil"]
    azure_store, kroger_store = result["stores"]
    for store in (azure_store, kroger_store):
        assert not store["catalog_available"]
        assert store["warning"] == "Catalog lookup timed out. Search for remaining items using their store links."
    first, fallback = azure_store["items"]
    assert first["matched"] and first["product_id"] is not None
    assert not fallback["matched"]
    assert fallback["item_url"] == "https://www.azurestandard.com/shop/search/olive%20oil"
    assert not any(item["matched"] for item in kroger_store["items"])
    assert kroger_store["items"][0]["item_url"] == "https://www.kroger.com/search?query=beans"


def test_catalog_budget_does_not_wait_for_a_slow_in_flight_lookup(signed_in):
    started = Event()
    release = Event()
    finished = Event()

    def slow_search(ingredient):
        started.set()
        try:
            assert release.wait(5)
            return [match("azure_standard", "BE001", 2)]
        finally:
            finished.set()

    azure = Mock()
    azure.search.side_effect = slow_search
    try:
        with session() as db:
            store, = recipes.store_handoffs(db, ["beans", "oil"], ["azure_standard"], {"azure_standard": azure}, 0.5)
            assert db.scalars(select(Product)).all() == []
        assert started.is_set() and not finished.is_set()
        azure.search.assert_called_once_with("beans")
        assert "timed out" in store.warning
        assert not any(item.matched for item in store.items)
    finally:
        release.set()
        if started.is_set():
            assert finished.wait(5)


@pytest.mark.parametrize(("description", "size", "non_food"), [
    ("Herb, Basil, Cinnamon, Heirloom Seed", "100 seeds", False),
    ("Genovese Basil Seeds", "1/4 tsp", True),
    ("Basil, Sweet, Organic", '4" pot', False),
    ("Seed Garlic, Chesnok Red Hardneck", "1 lb", False),
    ("Sweet Basil Essential Oil, Organic", "1 floz", True),
    ("Holy Basil, Biodynamic", "1 floz", True),
])
def test_catalog_handoffs_skip_non_food_matches(signed_in, description, size, non_food):
    seeds = match("azure_standard", "GP1270", 1).model_copy(
        update={"description": description, "size": size, "non_food": non_food},
    )
    food = match("azure_standard", "HS1524", 5)
    azure = Mock()
    azure.search.side_effect = [[seeds, food], [seeds]]
    app.dependency_overrides[get_grocery_providers] = lambda: {"azure_standard": azure}
    [store] = post_handoff(
        signed_in, ingredients=["basil", "thai basil"], stores=["azure_standard"], add_to_grocery_list=False,
    )["stores"]
    matched, unmatched = store["items"]
    assert matched["provider_product_id"] == "HS1524"
    assert not unmatched["matched"] and unmatched["product_id"] is None
    assert unmatched["item_url"] == "https://www.azurestandard.com/shop/search/thai%20basil"


@pytest.mark.parametrize(("description", "size"), [
    ("Sesame Seeds, Black, Organic", "1 lb"),
    ("Grapeseed Oil, Vegetable Seed Oil Blend", "16 floz"),
    ("Cumin Seed, Whole", "2 oz"),
])
def test_culinary_seeds_still_match(signed_in, description, size):
    food = match("kroger", "1", 1).model_copy(update={"description": description, "size": size})
    kroger = Mock()
    kroger.search.return_value = [food]
    app.dependency_overrides[get_grocery_providers] = lambda: {"kroger": kroger}
    [store] = post_handoff(signed_in, ingredients=["seeds"], stores=["kroger"], add_to_grocery_list=False)["stores"]
    assert store["items"][0]["matched"]


@pytest.mark.parametrize(("description", "size", "category"), [
    ("Salmon Recipe Cat Food", "3 oz", "Uncategorized"),
    ("Basil Chicken Bites", "3 oz", "Pet Care"),
    ("Sweet Basil Essential Oil", "1 floz", "Uncategorized"),
    ("Herb Potting Soil for Basil", "8 qt", "Uncategorized"),
    ("Lemon Basil All-Purpose Cleaner", "28 floz", "Uncategorized"),
    ("Basil Scented Refill", "28 floz", "Cleaning Products"),
    ("Zinnia Flower Seeds", "1 g", "Uncategorized"),
    ("Basil, Genovese Seed", "1 packet", "Uncategorized"),
    ("Basil, Genovese", "1 g", "Garden & Patio"),
])
def test_catalog_handoffs_skip_non_food_from_other_providers(signed_in, description, size, category):
    kroger = Mock()
    kroger.search.return_value = [
        match("kroger", "1", 1).model_copy(update={"description": description, "size": size, "category": category}),
    ]
    app.dependency_overrides[get_grocery_providers] = lambda: {"kroger": kroger}
    [store] = post_handoff(signed_in, ingredients=["basil"], stores=["kroger"], add_to_grocery_list=False)["stores"]
    assert not store["items"][0]["matched"]


@pytest.mark.parametrize(("description", "size", "category"), [
    ("Active Dry Yeast", "1 packet", "Baking Goods"),
    ("Chia Seeds, Black", "12 oz", "Natural & Organic"),
    ("Hibiscus Flower, Cut & Sifted", "1 lb", "Hibiscus Flowers, Cut & Sifted"),
    ("Bleached All-Purpose Flour", "5 lb", "Baking Goods"),
    ("Real Yogurt, Starter Culture", "1 packet", "Yogurt Starter"),
])
def test_culinary_items_from_other_providers_still_match(signed_in, description, size, category):
    kroger = Mock()
    kroger.search.return_value = [
        match("kroger", "1", 1).model_copy(update={"description": description, "size": size, "category": category}),
    ]
    app.dependency_overrides[get_grocery_providers] = lambda: {"kroger": kroger}
    [store] = post_handoff(signed_in, ingredients=["basil"], stores=["kroger"], add_to_grocery_list=False)["stores"]
    assert store["items"][0]["matched"]


def test_azure_handoffs_search_food_first(signed_in):
    azure = Mock(spec=AzureStandardProvider)
    azure.name = "azure_standard"
    azure.search.return_value = []
    app.dependency_overrides[get_grocery_providers] = lambda: {"azure_standard": azure}
    post_handoff(signed_in, ingredients=["basil"], stores=["azure_standard"], add_to_grocery_list=False)
    azure.search.assert_called_once_with("basil", food_first=True)
