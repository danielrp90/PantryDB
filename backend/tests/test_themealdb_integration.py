import httpx
import pytest

from app.integrations import ExternalRecipe, IntegrationUnavailable, RecipeProvider, get_recipe_provider
from app.main import app
from app.themealdb import TheMealDBProvider

MEAL_URL = "https://www.themealdb.com/meal/52795"


def test_search_parses_and_normalizes_recipes(monkeypatch):
    monkeypatch.delenv("THEMEALDB_API_KEY", raising=False)

    def handle(request):
        assert request.method == "GET"
        assert request.url.host == "www.themealdb.com"
        assert request.url.path == "/api/json/v1/1/search.php"
        assert request.url.params["s"] == "chicken & garlic"
        assert set(request.extensions["timeout"].values()) == {2.5}
        return httpx.Response(200, json={"meals": [{
            "idMeal": "52795",
            "strMeal": "Chicken Handi",
            "strSource": "https://example.test/not-the-canonical-url",
            "strIngredient1": "  Chicken   Breast  ",
            "strIngredient2": None,
            "strIngredient3": " Garlic ",
            "strIngredient4": "CHICKEN\tBREAST",
            "strIngredient5": " ",
            "strMeasure1": "2 pounds",
            "strIngredient20": "Green  Onion",
            "strIngredient21": "Ignored",
        }, {"idMeal": "52801", "strMeal": "Second recipe"}]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        provider: RecipeProvider = TheMealDBProvider(timeout=2.5, client=client)
        assert RecipeProvider in type(provider).__mro__
        assert provider.search("  chicken & garlic  ") == [
            ExternalRecipe(
                name="Chicken Handi", source="TheMealDB", url=MEAL_URL,
                ingredients=["chicken breast", "garlic", "green onion"],
            ),
            ExternalRecipe(name="Second recipe", source="TheMealDB", url="https://www.themealdb.com/meal/52801"),
        ]
        assert not client.is_closed


def test_api_key_can_be_configured_and_explicit_key_takes_precedence(monkeypatch):
    monkeypatch.setenv("THEMEALDB_API_KEY", "test-env-key")
    paths = []

    def handle(request):
        paths.append(request.url.path)
        return httpx.Response(200, json={"meals": None})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert TheMealDBProvider(client=client).search("missing") == []
        assert TheMealDBProvider(api_key="test-override", client=client).search("missing") == []
    assert paths == ["/api/json/v1/test-env-key/search.php", "/api/json/v1/test-override/search.php"]


def test_search_collapses_query_whitespace():
    def handle(request):
        assert request.url.params["s"] == "chicken breast garlic"
        return httpx.Response(200, json={"meals": None})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert TheMealDBProvider(client=client).search("  chicken   breast\t garlic  ") == []


def test_empty_query_does_not_call_upstream():
    def handle(_request):
        pytest.fail("Empty query should not call TheMealDB")

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        assert TheMealDBProvider(client=client).search(" \t ") == []


@pytest.mark.parametrize("status", [301, 401, 429, 503])
def test_non_success_http_status_raises_integration_unavailable(status):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(status))) as client:
        with pytest.raises(IntegrationUnavailable, match=r"^TheMealDB is unavailable\.$"):
            TheMealDBProvider(client=client).search("chicken")


@pytest.mark.parametrize("error", [httpx.ConnectError, httpx.ReadTimeout])
def test_transport_error_raises_integration_unavailable(error):
    def handle(request):
        raise error(str(request.url), request=request)

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        with pytest.raises(IntegrationUnavailable, match=r"^TheMealDB is unavailable\.$") as failure:
            TheMealDBProvider(api_key="test-private-key", client=client).search("chicken")
        assert failure.value.__suppress_context__


@pytest.mark.parametrize("body", [
    b"not JSON",
    b"[]",
    b"{}",
    b'{"meals": {}}',
    b'{"meals": ["not a meal"]}',
    b'{"meals": [{"idMeal": "../invalid", "strMeal": "Chicken"}]}',
    b'{"meals": [{"idMeal": "52795", "strMeal": null}]}',
    b'{"meals": [{"idMeal": "52795", "strMeal": "Chicken", "strIngredient1": 123}]}',
])
def test_malformed_json_or_unexpected_payload_raises_integration_unavailable(body):
    with httpx.Client(transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))) as client:
        with pytest.raises(IntegrationUnavailable):
            TheMealDBProvider(client=client).search("chicken")


@pytest.mark.parametrize("enabled", [None, "false", "true"])
def test_recipe_search_opts_in_to_themealdb(signed_in, monkeypatch, enabled):
    if enabled is not None:
        monkeypatch.setenv("THEMEALDB_ENABLED", enabled)
    searches = []

    def search(_provider, query):
        searches.append(query)
        if query == "offline":
            raise IntegrationUnavailable
        return [ExternalRecipe(name="Chicken Handi", source="TheMealDB", url=MEAL_URL)]

    monkeypatch.setattr(TheMealDBProvider, "search", search)
    empty = signed_in.get("/api/recipes/search").raise_for_status().json()
    assert empty == {"warning": None, "recipes": []}

    result = signed_in.get("/api/recipes/search", params={"q": "chicken"}).raise_for_status().json()
    if enabled == "true":
        assert [recipe["name"] for recipe in result["recipes"]] == ["Chicken Handi"]
        assert result["warning"] is None
        offline = signed_in.get("/api/recipes/search", params={"q": "offline"}).raise_for_status().json()
        assert offline == {
            "warning": "External recipe search is unavailable. Showing matching saved recipes.",
            "recipes": [],
        }
        assert searches == ["chicken", "offline"]
    else:
        assert result == {"warning": None, "recipes": []}
        assert searches == []


def test_recipe_search_scores_themealdb_results_and_preserves_saved_recipes(signed_in, monkeypatch):
    def handle(request):
        if request.url.params["s"] == "offline":
            return httpx.Response(503)
        return httpx.Response(200, json={"meals": [{
            "idMeal": "52795", "strMeal": "Chicken Handi",
            "strIngredient1": " Chicken   Breast ", "strIngredient2": " Garlic ",
        }]})

    with httpx.Client(transport=httpx.MockTransport(handle)) as client:
        monkeypatch.setitem(app.dependency_overrides, get_recipe_provider, lambda: TheMealDBProvider(client=client))
        signed_in.post("/api/pantry", json={"name": "Chicken Breast"}).raise_for_status()
        saved = signed_in.post("/api/recipes", json={"name": "Offline recipe"}).raise_for_status().json()

        live = signed_in.get("/api/recipes/search", params={"q": "chicken"}).raise_for_status().json()
        assert live == {"warning": None, "recipes": [{
            "id": None, "name": "Chicken Handi", "source": "TheMealDB", "url": MEAL_URL,
            "ingredients": ["chicken breast", "garlic"], "score": 0.5,
            "found_ingredients": ["chicken breast"], "missing_ingredients": ["garlic"],
            "servings": None, "instructions": None,
        }]}

        offline = signed_in.get("/api/recipes/search", params={"q": "offline"}).raise_for_status().json()
        assert offline == {
            "recipes": [saved],
            "warning": "External recipe search is unavailable. Showing matching saved recipes.",
        }
