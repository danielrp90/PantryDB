from decimal import Decimal

import httpx
import pytest

from app import grocery_providers as providers, provider_health as health
from app.integrations import IntegrationUnavailable

LINK = "https://www.amazon.com/gp/product/{}?fpw=alm&almBrandId=VUZHIFdob2xlIEZvb2Rz"
MILK = {"name": "Whole Milk, 64 FZ", "slug": "high-lawn-whole-milk-64-fz-b07d7byq61",
        "brand": "High Lawn", "regularPrice": 4.49}
CHICKEN = {"name": "Chicken Wings", "slug": "meat-chicken-wings-b07npks5kx", "uom": "lb",
           "regularPrice": 5.99, "salePrice": 4.99, "incrementalSalePrice": 4.49}
YOGURT = {"name": "Vanilla Yogurt, 4.9 OZ", "slug": "vanilla-yogurt-49-oz-b0787txcp5", "regularPrice": 3.49,
          "salePrice": 6.12, "saleMultiple": 2, "incrementalSalePrice": 5.51, "primeMultiple": 2}


@pytest.fixture
def mock_http(monkeypatch):
    client = httpx.Client

    def install(handler):
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(
            transport=httpx.MockTransport(handler), **kwargs,
        ))

    return install


@pytest.fixture(autouse=True)
def clean_env(monkeypatch):
    monkeypatch.delenv("WHOLE_FOODS_STORE_ID", raising=False)
    monkeypatch.delenv("WHOLE_FOODS_ENABLED", raising=False)


def results(*products):
    return lambda _request: httpx.Response(200, json={"results": list(products)})


def test_store_scoped_request_and_price_mapping(mock_http):
    def handler(request):
        assert request.url.host == "www.wholefoodsmarket.com"
        assert request.url.path == "/api/search"
        assert dict(request.url.params) == {"text": "food", "store": "10031", "limit": "60"}
        assert request.extensions["timeout"]["read"] == 6
        return results(MILK, CHICKEN, YOGURT)(request)

    mock_http(handler)
    milk, chicken, yogurt = providers.WholeFoodsProvider("10031").search(" food ", limit=200)

    assert (milk.provider_product_id, milk.description, milk.brand) == ("B07D7BYQ61", MILK["name"], "High Lawn")
    assert (milk.size, milk.size_unit, milk.price) == ("64 FZ", "fl oz", Decimal("4.49"))
    assert milk.unit_price == Decimal("0.070156")
    assert (milk.sale_price, milk.sale_quantity, milk.prime_price, milk.prime_quantity) == (None,) * 4
    assert milk.stock_status == "UNKNOWN"
    assert milk.product_url == LINK.format("B07D7BYQ61")

    assert (chicken.size, chicken.price, chicken.regular_price) == ("1 lb", Decimal("4.99"), Decimal("5.99"))
    assert (chicken.sale_price, chicken.sale_quantity) == (Decimal("4.99"), 1)
    assert (chicken.prime_price, chicken.prime_quantity) == (Decimal("4.49"), 1)
    assert chicken.unit_price == Decimal("0.311875")

    assert yogurt.price == yogurt.regular_price == Decimal("3.49")
    assert (yogurt.sale_price, yogurt.sale_quantity) == (Decimal("6.12"), 2)
    assert (yogurt.prime_price, yogurt.prime_quantity) == (Decimal("5.51"), 2)


def test_unusable_rows_and_fields(mock_http):
    mock_http(results(
        None,
        {"name": "No ASIN", "slug": "apples-bag-mm8a1lo9"},
        {"slug": "nameless-b07d7byq61"},
        {"name": "Mystery, Gluten Free", "slug": "mystery-b07d7hvysg", "regularPrice": "4", "salePrice": -1},
        {"name": "Water, 1 GL | Spring", "slug": "water-b07d7b4w8m", "regularPrice": 1.28},
    ))
    mystery, water = providers.WholeFoodsProvider("10031").search("x")

    assert (mystery.price, mystery.sale_price, mystery.size, mystery.unit_price) == (None,) * 4
    assert (water.size, water.size_unit, water.unit_price) == ("1 GL", "fl oz", Decimal("0.010000"))


@pytest.mark.parametrize(("name", "size"), [
    ("Sparkling Water 8pk, 12 FZ", "8 x 12 FZ"),
    ("Tonic Water 4 Pack, 6.8 FZ | Crisp", "4 x 6.8 FZ"),
    ("Italian Soda, 11.2 Fl Oz, 4 Pack", "4 x 11.2 Fl Oz"),
    ("Sparkling Water, 12 Fl Oz (pack of 12)", "12 x 12 Fl Oz"),
    ("Protein Bars, 1.98-Ounce Bars, (Pack of 5)", "5 x 1.98 Ounce Bars"),
    ("Vegan Protein Bars (2.3 Ounce Bars, 12 Count)", None),
    ("Sparkling Water 8pk, 8 x 12 FZ", "8 x 12 FZ"),
    ("Sparkling Water 8pk 8 x 12 FZ", "8 x 12 FZ"),
    ("Sparkling Water 8pk, 8 X 12 FZ", "8 X 12 FZ"),
    ("Orange Juice Multipack, 8 FZ, 1 Count", None),
    ("Orange Juice Multipack, 8 x 12 FZ, 1 Count", "8 x 12 FZ"),
    ("Orange Juice Multipack, 1 Count, 8 FZ, 6 Count", "6 x 8 FZ"),
    ("Sparkling Water, 12 FZ Cans, 8 Count", "8 x 12 FZ Cans"),
    ("Sparkling Water 8ct, 12 FZ", "8 x 12 FZ"),
    ("Granola Bars 6 Count, 5.1 OZ", None),
    ("Strawberry Yogurt 4 Pack, 21.2 OZ", None),
    ("Drinkable Yogurt 4 Pack, 24 FZ", None),
    ("Organic Whole Milk 6pk, 48 FZ", None),
    ("Almond Flour Crackers 6 Pack, 4.9 OZ", None),
    ("Orange Juice Multipack, 8 FZ", None),
    ("Cream Soda, 4-pack", None),
    ("Protein Bars 12 Count, 1.8 OZ", None),
    ("Greek Yogurt 4 Pack, 5.3 OZ", None),
    ("Almond Milk 6pk, 8 FZ", None),
    ("Petit Pot Pudding, 8 Ounce, 2 Pack", None),
    ("Cheese Pizza Twin Pack, 25 OZ", None),
    ("Paper Towels 6ct, 110 CT", None),
    ("Fruit Gummies 4 Pack, 10 CT", None),
    ("Vitamin D3 60 Count, 60 CT", "60 CT"),
    ("Large Grade A Eggs, 12 CT", "12 CT"),
    ("Soda, 12 FZ, 6 Cans", "6 x 12 FZ"),
    ("Trash Bags 30GL, 35 CT", "35 CT"),
    ("Tall Kitchen Bags, 13 Gallon, 45 CT", "45 CT"),
    ("Freezer Bags 1 QT", None),
    ("Compostable Cups, 16 FZ, 20 CT", "20 CT"),
    ("Soda 8pk, total 96 FZ", "96 FZ"),
    ("Soda 8 Count, 96 FZ Total", "96 FZ Total"),
    ("Soda 8pk (Total of 96 Fl Oz)", "96 Fl Oz"),
    ("Soda 8pk, 12 FZ, 96 FZ total", "96 FZ total"),
    ("Soda 8pk, 96 FZ total, 12 FZ", "8 x 12 FZ"),
    ("Chicken Broth, 16 FZ / 2 Cups", "16 FZ"),
    ("Chicken Broth, 2 Cups, 16 FZ", "16 FZ"),
    ("Chicken Broth, 32 FZ (4 cups)", "32 FZ"),
    ("Chicken Broth 20 FZ, 2.5 Cups", "20 FZ"),
    ("Juice 6 Cups, 4 FZ", "6 x 4 FZ"),
    ("Apple Sauce, 4 OZ / 6 Cups", None),
    ("Red Wine Bag, 3 LT", "3 LT"),
    ("Bagged Chicken Broth, 32 FZ", "32 FZ"),
    ("Milk Bag, 1 GL", "1 GL"),
    ("Tall Kitchen Drawstring Bags, 13 Gallon, 45 CT", "45 CT"),
    ("Gallon Bags, 1 Gallon, 30 CT", "30 CT"),
    ("Sandwich Bags 1 QT, 50 CT", "50 CT"),
    ("Juice Multipacks, 8 FZ", None),
])
def test_multipack_sizes(mock_http, name, size):
    mock_http(results({"name": name, "slug": "item-b07d7byq61", "regularPrice": 9.6}))
    [match] = providers.WholeFoodsProvider("10031").search("x")

    assert match.size == size
    assert match.unit_price == providers.price_per_size(Decimal("9.60"), size)


@pytest.mark.parametrize(("name", "size", "unit", "unit_price"), [
    ("Phish Food Ice Cream, 1 PT", "1 PT", "fl oz", "0.600000"),
    ("Organic Chocolate Ice Cream, 1 pint", "1 pint", "fl oz", "0.600000"),
    ("Organic White Mushrooms 8oz", "8oz", "oz", "1.200000"),
    ("Vanilla Ice Cream Pint 16 oz", "16 oz", "oz", "0.600000"),
    ("Coconut Yogurt - 8 oz - Probiotic", "8 oz", "oz", "1.200000"),
    ("Kombucha - Mango - 16 fl oz Bottle - Raw", "16 fl oz Bottle", "fl oz", "0.600000"),
    ("Ice Cream, 14 oz (Frozen)", "14 oz", "oz", "0.685714"),
    ("Seltzer, 1 LT", "1 LT", "fl oz", "0.283906"),
    ("Soda, 12 Fl Oz, 1 Count, Packaging May Vary", "12 Fl Oz", "fl oz", "0.800000"),
    ("Protein Bar, 20g Protein", None, None, None),
    ("Organic Blueberries Pint", None, None, None),
    ("Berry Chantilly Cake 6in", None, None, None),
])
def test_size_formats(mock_http, name, size, unit, unit_price):
    mock_http(results({"name": name, "slug": "item-b07d7byq61", "regularPrice": 9.6}))
    [match] = providers.WholeFoodsProvider("10031").search("x")

    assert (match.size, match.size_unit) == (size, unit)
    assert match.unit_price == (Decimal(unit_price) if unit_price else None)


def test_bag_capacity_is_priced_per_bag(mock_http):
    mock_http(results({"name": "Trash Bags 30GL, 35 CT", "slug": "bags-b07d7byq61", "regularPrice": 11.29}))
    [match] = providers.WholeFoodsProvider("10031").search("bags")

    assert (match.size_unit, match.unit_price) == ("ct", Decimal("0.322571"))


def test_multipack_unit_price_covers_every_container(mock_http):
    mock_http(results({"name": "Water 8pk, 12 FZ", "slug": "water-b07d7byq61", "regularPrice": 9.6}))
    [match] = providers.WholeFoodsProvider("10031").search("water")

    assert match.unit_price == Decimal("0.100000")


def test_blank_term_and_limit(mock_http):
    mock_http(results(MILK, CHICKEN))
    provider = providers.WholeFoodsProvider("10031")
    assert provider.search("  ") == []
    assert provider.search("milk", limit=0) == []
    assert [match.provider_product_id for match in provider.search("milk", limit=1)] == ["B07D7BYQ61"]


@pytest.mark.parametrize("store_id", ["", "0", "0000000000", "abc", "１２３", "12345678901"])
def test_invalid_store_id_never_searches(mock_http, store_id):
    mock_http(lambda _: pytest.fail("Unexpected request"))
    with pytest.raises(IntegrationUnavailable):
        providers.WholeFoodsProvider(store_id).search("milk")


@pytest.mark.parametrize("response", [
    httpx.Response(500), httpx.Response(302, headers={"location": "/"}),
    httpx.Response(200, text="<html>"), httpx.Response(200, json={"results": None}), None,
])
def test_upstream_failures(mock_http, response):
    def handler(request):
        if response is None:
            raise httpx.ReadTimeout("slow", request=request)
        return response

    mock_http(handler)
    with pytest.raises(IntegrationUnavailable):
        providers.WholeFoodsProvider("10031").search("milk")


def test_probe_rejects_unknown_store(monkeypatch):
    client = httpx.Client
    monkeypatch.setenv("WHOLE_FOODS_STORE_ID", "99999999")
    monkeypatch.setattr(health, "Client", lambda **kwargs: client(
        transport=httpx.MockTransport(results()), **kwargs,
    ))
    result = health.LiveProviderHealthChecker().test("whole_foods")
    assert (result.status, result.message) == ("error", "Whole Foods returned no products. Check the store ID.")


def test_search_enrich_and_item_links(signed_in, mock_http):
    mock_http(results(MILK))
    assert signed_in.put("/api/setup/credentials", json={"whole_foods_store_id": "abc"}).status_code == 422
    assert signed_in.put("/api/setup/credentials", json={"whole_foods_store_id": "0"}).status_code == 422
    saved = signed_in.put("/api/setup/credentials", json={"whole_foods_store_id": " 10031 "})
    assert saved.json()["whole_foods_store_id"] == "10031"
    assert saved.json()["toggles"]["whole_foods"] is True

    [match] = signed_in.post("/api/products/search", json={"term": "milk", "provider": "whole_foods"}).json()
    assert match["product_url"] == LINK.format("B07D7BYQ61")
    assert (match["price"], match["regular_price"], match["sale_price"]) == ("4.49", "4.49", None)

    item = signed_in.post("/api/grocery", json={"name": "Milk"}).json()
    assert item["product_url"] is None
    linked = signed_in.patch(f"/api/grocery/{item['id']}", json={"product_id": match["product_id"]})
    assert linked.json()["product_url"] == LINK.format("B07D7BYQ61")
    assert signed_in.get("/api/grocery").json()[0]["product_url"] == LINK.format("B07D7BYQ61")

    assert signed_in.put("/api/settings/grocery-provider", json={"provider": "whole_foods"}).status_code == 200
    enriched = signed_in.post(f"/api/grocery/{item['id']}/enrich").json()
    assert (enriched["price"], enriched["size"]) == ("4.49", "64 FZ")
    assert enriched["product_url"] == LINK.format("B07D7BYQ61")
    moved = signed_in.post(f"/api/grocery/{item['id']}/check").json()
    assert moved["product_url"] == LINK.format("B07D7BYQ61")
    renamed = signed_in.patch(f"/api/pantry/{moved['id']}", json={"name": "Oat drink"}).json()
    assert renamed["product_url"] is None

    assert signed_in.put("/api/setup/credentials", json={"whole_foods_enabled": False}).status_code == 200
    assert signed_in.post("/api/products/search", json={"term": "milk", "provider": "whole_foods"}).json() == []
