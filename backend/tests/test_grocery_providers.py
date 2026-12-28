from decimal import Decimal
from threading import Barrier
from urllib.parse import parse_qs

import httpx
import pytest

from app import grocery_providers as providers
from app.integrations import IntegrationUnavailable, ProductMatch, StubGroceryProvider


@pytest.fixture
def mock_http(monkeypatch):
    client = httpx.Client

    def install(handler):
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(
            transport=httpx.MockTransport(handler), **kwargs,
        ))

    return install


@pytest.fixture
def kroger(monkeypatch):
    monkeypatch.setenv("KROGER_CLIENT_ID", "client")
    monkeypatch.setenv("KROGER_CLIENT_SECRET", "secret")
    monkeypatch.setenv("KROGER_LOCATION_ID", "001")
    monkeypatch.setenv("KROGER_FULFILLMENT", "csp")
    return providers.KrogerProvider()


@pytest.mark.parametrize(("size", "price"), [
    ("16 fl oz", "0.500000"),
    ("5 lb", "0.100000"),
    ("12 ct", "0.666667"),
    ("1/2 gal", "0.125000"),
    ("1 1/2 gal", "0.041667"),
    ("2 x 16 oz", "0.250000"),
    ("2 × 16 Oz.", "0.250000"),
    ("12 oz glass", "0.666667"),
    ("5 lb bag", "0.100000"),
    ("16 fl oz bottle", "0.500000"),
    ("each", "8.000000"),
    ("0 oz", None),
    ("1/0 lb", None),
    ("variable weight", None),
    (None, None),
])
def test_price_per_size(size, price):
    assert providers.price_per_size(8, size) == (Decimal(price) if price is not None else None)


def test_azure_public_requests_stock_mapping_and_limit(mock_http):
    seen = []

    def handler(request):
        seen.append(request.url.path)
        assert request.url.host == "api.azurestandard.com"
        assert "authorization" not in request.headers
        if request.url.path == "/category/24554":
            return httpx.Response(200, json={"id": 24554, "name": "Rolled Oats"})
        assert request.url.path == "/products"
        assert dict(request.url.params) == {"search": "oats", "limit": "6"}
        return httpx.Response(200, json=[None, {
            "name": "Rolled oats",
            "packaging": [
                {"code": "low", "stock": 2},
                {"code": "out", "stock": 0},
                {"size": "2 lb", "stock": 4},
                {"code": "bulk", "size": "2 lb", "stock": 4, "primary-category": 24554,
                 "price": {"retail": {"dollars": 8, "dollars-per-unit": 4, "unit": "pound"}}},
                {"code": "small", "size": "16 oz", "stock": 5, "price": {"retail": {"dollars": 5}}},
                {"code": "zero", "size": "8 oz", "price": {"retail": {"dollars": 0}}},
                {"code": "missing", "stock": 5},
            ],
        }])

    mock_http(handler)
    provider = providers.AzureStandardProvider()
    assert provider.name == "azure_standard"
    hits = provider.search(" oats ", limit=6)
    assert [hit.provider_product_id for hit in hits] == ["low", "out", "bulk", "small", "zero", "missing"]
    assert [hit.stock_status for hit in hits[:3]] == ["LOW", "OUT_OF_STOCK", "IN_STOCK"]
    assert hits[2] == ProductMatch(
        provider="azure_standard", provider_product_id="bulk", description="Rolled oats",
        category="Rolled Oats", size="2 lb", price=Decimal(8), size_unit="oz",
        unit_price=Decimal("0.25"), stock_status="IN_STOCK",
    )
    assert seen == ["/products", "/category/24554"]


@pytest.mark.parametrize(("early_stock", "early_price"), [(0, 1), (5, 6)])
def test_azure_limit_preserves_late_available_and_lower_priced_packages(mock_http, early_stock, early_price):
    def handler(request):
        assert request.url.path == "/products"
        return httpx.Response(200, json=[{
            "name": "Rolled oats",
            "packaging": [
                {"code": code, "stock": stock, "size": "16 oz", "price": {"retail": {"dollars": price}}}
                for code, stock, price in [
                    *((f"early-{i}", early_stock, early_price) for i in range(21)),
                    ("zero", 5, 0),
                    ("late", 5, 2),
                ]
            ],
        }])

    mock_http(handler)
    hits = providers.AzureStandardProvider().search("oats")
    assert len(hits) == 20
    assert hits[0].provider_product_id == "late"
    assert hits[0].unit_price == Decimal("0.125")
    if early_stock == 0:
        assert hits[1].provider_product_id == "zero"


@pytest.mark.parametrize(("weight", "rate", "expected_price", "expected_unit_price"), [
    ({"net": 4.5, "shipping": 6}, 11.76, "52.92", "0.735000"),
    ({"net": 12}, 12.511666666666667, "150.14", "0.781979"),
    ({"shipping": 6}, 11.76, None, "0.735000"),
    ({"net": "unknown"}, 11.76, None, "0.735000"),
    ({"net": 0}, 11.76, None, "0.735000"),
    ({"net": 4.5}, "unknown", None, None),
])
def test_azure_per_pound_rates_use_net_weight(mock_http, weight, rate, expected_price, expected_unit_price):
    mock_http(lambda _request: httpx.Response(200, json=[{
        "name": "Chicken Breast",
        "packaging": [{
            "code": "chicken", "size": "3 x 1 - 2 lb", "stock": 5, "weight": weight,
            "price": {"retail": {
                "per-pound": True, "dollars": rate, "dollars-per-unit": rate, "unit": "pound",
            }},
        }],
    }]))

    [match] = providers.AzureStandardProvider().search("chicken")
    assert match.price == (Decimal(expected_price) if expected_price is not None else None)
    assert match.unit_price == (Decimal(expected_unit_price) if expected_unit_price is not None else None)
    assert match.size_unit == "oz"


@pytest.mark.parametrize(("retail", "weight", "expected_price", "expected_unit_price"), [
    ({"dollars": 13.440860215053762, "dollars-per-unit": 12.5, "unit": "pound"},
     {"net": 0.93}, "12.50", "0.781250"),
    ({"dollars": 13.440860215053762, "dollars-per-unit": 0.78125, "unit": "oz"},
     {}, None, "0.781250"),
    ({"dollars": None, "dollars-per-unit": 12.5, "unit": "pound"},
     {"net": 0.93}, None, "0.781250"),
    ({"dollars": 16}, {"net": 0.93}, "14.88", "1.000000"),
    ({"dollars": 16, "dollars-per-unit": "unknown", "unit": "pound"},
     {"net": 0.93}, "14.88", "1.000000"),
])
def test_azure_per_pound_prefers_published_unit_rate(mock_http, retail, weight, expected_price, expected_unit_price):
    mock_http(lambda _request: httpx.Response(200, json=[{
        "name": "Chicken Thighs",
        "packaging": [{
            "code": "MT1183", "size": "1 lb", "stock": 5, "weight": weight,
            "price": {"retail": {"per-pound": True, **retail}},
        }],
    }]))

    [match] = providers.AzureStandardProvider().search("chicken thighs")
    assert match.price == (Decimal(expected_price) if expected_price is not None else None)
    assert match.unit_price == Decimal(expected_unit_price)
    assert match.size_unit == "oz"


def test_azure_limit_compares_dozen_and_count_prices_per_item(mock_http):
    mock_http(lambda _request: httpx.Response(200, json=[{
        "name": "Eggs",
        "packaging": [
            {"code": unit, "size": size, "stock": 5, "price": {"retail": {
                "per-pound": False, "dollars": price, "dollars-per-unit": unit_price, "unit": unit,
            }}}
            for unit, size, price, unit_price in [
                ("COUNT", "6 ct", 4.50, 0.75),
                ("dozen", "1 dozen", 7.71, 7.71),
                ("xdozen", "2 dozen", 17.04, 8.52),
            ]
        ],
    }]))

    hits = providers.AzureStandardProvider().search("eggs", limit=2)
    assert [(hit.provider_product_id, hit.price, hit.unit_price, hit.size_unit) for hit in hits] == [
        ("dozen", Decimal("7.71"), Decimal("0.642500"), "ct"),
        ("xdozen", Decimal("17.04"), Decimal("0.710000"), "ct"),
    ]


def test_azure_no_results_skips_categories(mock_http):
    def handler(request):
        assert request.url.path == "/products"
        return httpx.Response(200, json=[])

    mock_http(handler)
    assert providers.AzureStandardProvider().search("unmatched") == []


def test_azure_direct_category_cache_and_expiry(mock_http, monkeypatch):
    requested_categories = []
    now = 100.0
    monkeypatch.setattr(providers, "monotonic", lambda: now)

    category_ids = {"apples": 23035, "oats": 26272, "other": 99999}

    def handler(request):
        if request.url.path == "/products":
            term = request.url.params["search"]
            return httpx.Response(200, json=[{
                "name": term, "packaging": [{"code": term, "stock": 5, "primary-category": category_ids[term]}],
            }])
        requested_categories.append(request.url.path)
        if request.url.path == "/category/26272":
            return httpx.Response(200, json={"id": 26272, "name": "Oat Groats"})
        if request.url.path == "/category/23035":
            return httpx.Response(200, json={
                "id": 23035, "name": "Fuji Apples" if now == 100.0 else "Fresh Fuji Apples",
            })
        assert request.url.path == "/category/99999"
        return httpx.Response(404)

    mock_http(handler)
    provider = providers.AzureStandardProvider()
    assert provider.search("apples")[0].category == "Fuji Apples"
    assert requested_categories == ["/category/23035"]
    assert provider.search("apples")[0].category == "Fuji Apples"
    assert requested_categories == ["/category/23035"]
    assert provider.search("oats")[0].category == "Oat Groats"
    assert provider.search("other")[0].category == "Uncategorized"
    assert provider.search("other")[0].category == "Uncategorized"
    assert requested_categories == ["/category/23035", "/category/26272", "/category/99999"]
    now += 3600
    assert provider.search("apples")[0].category == "Fresh Fuji Apples"
    assert requested_categories == ["/category/23035", "/category/26272", "/category/99999", "/category/23035"]


def test_azure_fetches_distinct_categories_concurrently(mock_http):
    names = {23022: "Juicing Apples", 23035: "Fuji Apples"}
    concurrent_requests = Barrier(len(names))

    def handler(request):
        if request.url.path == "/products":
            return httpx.Response(200, json=[{
                "name": "Apples", "packaging": [
                    {"code": str(category), "stock": 5, "primary-category": category}
                    for category in names
                ],
            }])
        category = int(request.url.path.removeprefix("/category/"))
        concurrent_requests.wait(timeout=5)
        return httpx.Response(200, json={"id": category, "name": names[category]})

    mock_http(handler)
    assert [match.category for match in providers.AzureStandardProvider().search("apples")] == list(names.values())


def test_azure_category_failure_preserves_match_and_retries(mock_http):
    requested_categories = []

    def handler(request):
        if request.url.path == "/category/24554":
            requested_categories.append(request.url.path)
            if len(requested_categories) == 1:
                return httpx.Response(500)
            return httpx.Response(200, json={"id": 24554, "name": "Rolled Oats"})
        assert request.url.path == "/products"
        return httpx.Response(200, json=[{
            "name": "Oats", "packaging": [{"code": "CE655", "stock": 5, "primary-category": 24554}],
        }])

    mock_http(handler)
    provider = providers.AzureStandardProvider()
    [match] = provider.search("oats")
    assert match.category == "Uncategorized"
    assert provider.search("oats")[0].category == "Rolled Oats"
    assert requested_categories == ["/category/24554", "/category/24554"]


def test_kroger_uses_store_fulfillment_and_cached_token(mock_http, kroger, monkeypatch):
    requests = []
    now = 100.0
    monkeypatch.setattr(providers, "monotonic", lambda: now)

    def item(stock, size="1 lb", price=3):
        return {"inventory": {"stockLevel": stock}, "size": size, "price": {"regular": price}}

    def product(product_id, *items):
        return {"productId": product_id, "description": "Oats", "categories": ["Grains"], "items": list(items)}

    def handler(request):
        requests.append(request.url.path)
        assert request.url.host == "api.kroger.com"
        if request.url.path == "/v1/connect/oauth2/token":
            assert request.method == "POST"
            assert request.headers["Authorization"].startswith("Basic ")
            assert parse_qs(request.content.decode()) == {
                "grant_type": ["client_credentials"], "scope": ["product.compact"],
            }
            return httpx.Response(200, json={"access_token": "mock-access", "expires_in": 120})
        assert request.url.path == "/v1/products"
        assert request.headers["Authorization"] == "Bearer mock-access"
        assert dict(request.url.params) == {
            "filter.term": "one two three four five six seven eight", "filter.limit": "4",
            "filter.locationId": "001", "filter.fulfillment": "csp",
        }
        return httpx.Response(200, json={"data": [
            None, product("no-items"), product("low", item("LOW")),
            product("out", item("TEMPORARILY_OUT_OF_STOCK")),
            product("bulk", item("OUT_OF_STOCK"), item("HIGH", "2 x 16 oz", 4)),
            product("small", item("HIGH")), product("free", item("HIGH", price=0)),
        ]})

    mock_http(handler)
    term = "one two three four five six seven eight nine"
    assert kroger.name == "kroger"
    hits = kroger.search(term, limit=4)
    assert [hit.provider_product_id for hit in hits] == ["low", "out", "bulk", "small"]
    assert hits[2].unit_price == Decimal("0.125")
    assert hits[2].category == "Grains"
    assert kroger.search(term, limit=4) == hits
    now += 120
    assert kroger.search(term, limit=4) == hits
    assert requests == ["/v1/connect/oauth2/token", "/v1/products", "/v1/products",
                        "/v1/connect/oauth2/token", "/v1/products"]


def test_kroger_prefers_cheaper_spaced_slash_multipack(mock_http, kroger):
    def handler(request):
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "mock-access"})
        return httpx.Response(200, json={"data": [{
            "productId": "123", "description": "Sparkling water", "items": [
                {"size": size, "price": {"regular": price}, "inventory": {"stockLevel": "HIGH"}}
                for size, price in [("12 oz", 3), ("12 / 12 oz", 18)]
            ],
        }]})

    mock_http(handler)
    [match] = kroger.search("sparkling water")
    assert match.size == "12 / 12 oz"
    assert match.price == Decimal("18")
    assert match.unit_price == Decimal("0.125000")
    assert match.size_unit == "oz"


def test_kroger_no_results_and_optional_fulfillment(mock_http, kroger, monkeypatch):
    monkeypatch.delenv("KROGER_FULFILLMENT")

    def handler(request):
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "mock-access"})
        assert "filter.fulfillment" not in request.url.params
        assert request.url.params["filter.limit"] == "20"
        return httpx.Response(200, json={"data": []})

    mock_http(handler)
    assert kroger.search("oats") == []


def test_kroger_prefers_confirmed_stock_over_cheaper_unknown_variant(mock_http, kroger):
    def handler(request):
        if request.url.path.endswith("/token"):
            return httpx.Response(200, json={"access_token": "mock-access"})
        return httpx.Response(200, json={"data": [{
            "productId": "123", "description": "Oats", "items": [
                {"size": "16 oz", "price": {"regular": 1}},
                {"size": "16 oz", "price": {"regular": 4}, "inventory": {"stockLevel": "HIGH"}},
                {"size": "16 oz", "price": {"regular": 5}, "inventory": {"stockLevel": "HIGH"}},
            ],
        }]})

    mock_http(handler)
    [match] = kroger.search("oats")
    assert match.stock_status == "HIGH"
    assert match.price == Decimal(4)


def test_kroger_without_credentials_and_blank_searches_make_no_requests(mock_http, kroger, monkeypatch):
    def unexpected(request):
        pytest.fail(f"unexpected request to {request.url.path}")

    mock_http(unexpected)
    monkeypatch.delenv("KROGER_CLIENT_ID")
    monkeypatch.delenv("KROGER_CLIENT_SECRET")
    monkeypatch.delenv("KROGER_LOCATION_ID")
    monkeypatch.delenv("KROGER_FULFILLMENT")
    azure = providers.AzureStandardProvider()
    assert azure.search("  ") == []
    assert kroger.search("  ") == []
    assert azure.search("oats", limit=0) == []
    with pytest.raises(IntegrationUnavailable, match="KROGER_LOCATION_ID"):
        kroger.search("oats")


@pytest.mark.parametrize(("provider", "response", "message"), [
    ("azure_standard", httpx.Response(503), "Azure Standard"),
    ("azure_standard", httpx.Response(200, json={"not": "a list"}), "Azure Standard"),
    ("kroger", httpx.Response(401), "Kroger"),
    ("kroger", httpx.Response(200, json={}), "Kroger"),
])
def test_upstream_errors_raise_contract_error(provider, response, message, mock_http, kroger):
    mock_http(lambda _request: response)
    adapter = kroger if provider == "kroger" else providers.AzureStandardProvider()
    with pytest.raises(IntegrationUnavailable, match=message):
        adapter.search("oats")


def test_provider_configuration_is_independent(monkeypatch):
    monkeypatch.delenv("AZURE_STANDARD_ENABLED", raising=False)
    monkeypatch.delenv("KROGER_CLIENT_ID", raising=False)
    adapters = providers.configured_grocery_providers()
    assert all(isinstance(adapter, StubGroceryProvider) for adapter in adapters.values())
    monkeypatch.setenv("KROGER_CLIENT_ID", "test-client")
    monkeypatch.setenv("KROGER_CLIENT_SECRET", "test-secret")
    monkeypatch.setenv("KROGER_LOCATION_ID", "001")
    adapters = providers.configured_grocery_providers()
    assert isinstance(adapters["azure_standard"], StubGroceryProvider)
    assert isinstance(adapters["kroger"], providers.KrogerProvider)
    monkeypatch.setenv("AZURE_STANDARD_ENABLED", "true")
    assert isinstance(providers.configured_grocery_providers()["azure_standard"], providers.AzureStandardProvider)


def test_live_azure_registration_ranking_and_manual_fallback(signed_in, monkeypatch, mock_http):
    monkeypatch.setenv("AZURE_STANDARD_ENABLED", "true")

    def handler(request):
        term = request.url.params["search"]
        if term == "Offline":
            return httpx.Response(503)
        if term == "Missing":
            return httpx.Response(200, json=[])
        return httpx.Response(200, json=[{
            "name": "Oats", "packaging": [
                {"code": code, "stock": stock, "size": "12 oz glass", "price": {"retail": {"dollars": price}}}
                for code, stock, price in [("low", 1, 1), ("small", 5, 6), ("out", 0, 1), ("bulk", 5, 3)]
            ],
        }])

    mock_http(handler)
    path = "/api/products/search"
    results = signed_in.post(path, json={"term": "Oats"}).json()
    assert [match["provider_product_id"] for match in results] == ["bulk", "small"]
    assert signed_in.post(path, json={"term": "Missing"}).json() == []
    assert signed_in.post(path, json={"term": "Offline"}).status_code == 503
    item = signed_in.post("/api/pantry", json={"name": "Offline", "price": 2}).json()
    assert signed_in.post(f"/api/pantry/{item['id']}/enrich").status_code == 503
    assert signed_in.get("/api/pantry").json() == [item]


def test_azure_flags_non_food_departments_and_keeps_food_within_the_limit(mock_http):
    categories = {
        19446: ("Basil Seeds", 19401), 19401: ("Garden Seeds", 19159), 19159: ("Outdoor & Garden", None),
        29371: ("Dried Basil", 21244), 21244: ("Food", None),
    }

    def handler(request):
        if request.url.path == "/products":
            return httpx.Response(200, json=[
                {"name": name, "packaging": [{
                    "code": code, "stock": 5, "size": "1 oz", "primary-category": category,
                    "price": {"retail": {"dollars": price}},
                }]}
                for name, code, category, price in [
                    ("Basil Heirloom Seed", "GP1270", 19446, 1), ("Basil, Cut & Sifted", "HS1524", 29371, 5),
                ]
            ])
        category = int(request.url.path.removeprefix("/category/"))
        name, parent = categories[category]
        return httpx.Response(200, json={"id": category, "name": name, "parent": parent})

    mock_http(handler)
    provider = providers.AzureStandardProvider()
    assert [(match.category, match.non_food) for match in provider.search("basil")] == [
        ("Basil Seeds", True), ("Dried Basil", False),
    ]
    [match] = provider.search("basil", limit=1, food_first=True)
    assert match.provider_product_id == "HS1524"
    assert "non_food" not in match.model_dump()


@pytest.mark.parametrize(("path", "size", "non_food"), [
    (["Rennet", "Yogurt, Kefir, & Cheese-making Supplies", "Kitchen", "Household & Family"], "1 oz", False),
    (["Yogurt Starter", "Yogurt, Kefir, & Cheese-making Supplies", "Kitchen", "Household & Family"], "1 box", False),
    (["Fennel Seeds, Whole", "Fennel Seeds", "Single Herbs", "Herbs", "Nutritional Supplements"], "1 lb", False),
    (["Psyllium Seed Husks", "Single Herbs", "Herbs", "Nutritional Supplements"], "1 lb", False),
    (["Gelatin", "Protein Powders & Bars", "Nutritional Supplements"], "1 lb", False),
    (["Cheesecloth", "Cheese-making Supplies", "Kitchen", "Household & Family"], "1.6 oz", True),
    (["Fenugreek Seeds, Capsules", "Fenugreek Seeds", "Single Herbs", "Herbs", "Nutritional Supplements"], "90 caps", True),
    (["Holy Basil, Tincture, Extract", "Holy Basil", "Single Herbs", "Herbs", "Nutritional Supplements"], "1 floz", True),
    (["Psyllium Seed Husks", "Single Herbs", "Herbs", "Nutritional Supplements"], "12 x 180 veg caps", True),
    (["Ashwagandha Root, Gummies", "Ashwagandha Root", "Single Herbs", "Herbs", "Nutritional Supplements"], "60 ct", True),
    (["Fennel Seeds", "Herb Seeds", "Garden Seeds", "Outdoor & Garden"], "0.5 g", True),
])
def test_azure_keeps_culinary_categories_in_non_food_departments(mock_http, path, size, non_food):
    def handler(request):
        if request.url.path == "/products":
            return httpx.Response(200, json=[{
                "name": "Ingredient", "packaging": [{"code": "A1", "stock": 5, "size": size, "primary-category": 1}],
            }])
        category = int(request.url.path.removeprefix("/category/"))
        parent = category + 1 if category < len(path) else None
        return httpx.Response(200, json={"id": category, "name": path[category - 1], "parent": parent})

    mock_http(handler)
    [match] = providers.AzureStandardProvider().search("ingredient")
    assert match.non_food is non_food


@pytest.mark.parametrize(("food_first", "expected"), [
    (False, ["SEED1", "SEED2"]),
    (True, ["FOOD", "SEED1"]),
])
def test_azure_prefers_food_when_trimming_only_on_request(mock_http, food_first, expected):
    def handler(request):
        if request.url.path == "/products":
            return httpx.Response(200, json=[
                {"name": "Basil", "packaging": [{"code": code, "stock": 5, "price": price, "primary-category": category}]}
                for code, price, category in [("SEED1", 1, 2), ("SEED2", 2, 2), ("FOOD", 9, 1)]
            ])
        category = int(request.url.path.removeprefix("/category/"))
        name = {1: "Food", 2: "Outdoor & Garden"}[category]
        return httpx.Response(200, json={"id": category, "name": name, "parent": None})

    mock_http(handler)
    results = providers.AzureStandardProvider().search("basil", limit=2, food_first=food_first)
    assert [match.provider_product_id for match in results] == expected


@pytest.mark.parametrize("category", [{"id": 1}, [1], "1", None])
def test_azure_ignores_malformed_primary_category(mock_http, category):
    mock_http(lambda request: httpx.Response(200, json=[{
        "name": "Basil", "packaging": [{"code": "A1", "stock": 5, "primary-category": category}],
    }]))
    [match] = providers.AzureStandardProvider().search("basil")
    assert (match.provider_product_id, match.non_food) == ("A1", False)


def test_azure_trim_keeps_in_stock_non_food_over_unavailable_food(mock_http):
    def handler(request):
        if request.url.path == "/products":
            return httpx.Response(200, json=[
                {"name": "Cucumber", "packaging": [{"code": code, "stock": stock, "price": price, "primary-category": category}]}
                for code, stock, price, category in [
                    ("OUT1", 0, 1, 1), ("OUT2", 0, 1, 1), ("SEED1", 5, 2, 2), ("SEED2", 5, 3, 2), ("FOOD", 5, 9, 1),
                ]
            ])
        category = int(request.url.path.removeprefix("/category/"))
        name = {1: "Food", 2: "Outdoor & Garden"}[category]
        return httpx.Response(200, json={"id": category, "name": name, "parent": None})

    mock_http(handler)
    results = providers.AzureStandardProvider().search("cucumber", limit=3, food_first=True)
    assert [match.provider_product_id for match in results] == ["FOOD", "SEED1", "SEED2"]
