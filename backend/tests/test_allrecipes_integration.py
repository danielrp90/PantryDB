import json
import unittest
from unittest.mock import Mock

import requests

from app.allrecipes import AllRecipesProvider, normalize_ingredients
from app.integrations import ExternalRecipe, IntegrationUnavailable, RecipeProvider, get_recipe_provider

BASE_URL = "https://www.allrecipes.com"
SEARCH_URL = f"{BASE_URL}/search"
RICE_URL = f"{BASE_URL}/recipe/1/rice/"
SALAD_URL = f"{BASE_URL}/salad-recipe-2"


def response(text="", status=200):
    result = requests.Response()
    result.encoding = "utf-8"
    result._content = text.encode(result.encoding)
    result.status_code = status
    return result


def json_ld(data):
    return f'<script type="application/ld+json">{json.dumps(data)}</script>'


def search_html(*urls):
    return "".join(f'<a href="{url}">Recipe</a>' for url in urls)


class TestAllRecipesProvider(unittest.TestCase):
    def setUp(self):
        self.session = Mock(spec=requests.Session)
        self.provider = AllRecipesProvider(session=self.session)

    def test_conforms_to_recipe_provider(self):
        provider: RecipeProvider = self.provider
        self.assertIn(RecipeProvider, type(provider).__mro__)

    def test_search_encodes_query_and_deduplicates_and_bounds_recipe_requests(self):
        provider = AllRecipesProvider(max_results=2, session=self.session)
        self.session.get.side_effect = [
            response(search_html(
                "/recipe/1/rice/?ref=search",
                f"{BASE_URL}/recipe/1/another-slug/#ingredients",
                "/rice-recipe-1",
                "https://example.org/recipe/9/offsite/",
                "https://www.allrecipes.com@example.org/recipe/9/offsite/",
                "https://[invalid/recipe/9/",
                "/recipes/side-dishes/",
                "//allrecipes.com/salad-recipe-2",
                "/recipe/3/soup/",
            )),
            response(json_ld({"@type": "Recipe", "name": "Rice", "recipeIngredient": ["1 cup rice"]})),
            response(json_ld({"@type": "Recipe", "name": "Salad", "recipeIngredient": ["1 cup kale"]})),
        ]

        self.assertEqual(provider.search("  rice & greens  "), [
            ExternalRecipe(name="Rice", source="AllRecipes", url=RICE_URL, ingredients=["rice"]),
            ExternalRecipe(name="Salad", source="AllRecipes", url=SALAD_URL, ingredients=["kale"]),
        ])
        search, rice, salad = self.session.get.call_args_list
        self.assertEqual([call.args[0] for call in (search, rice, salad)], [SEARCH_URL, RICE_URL, SALAD_URL])
        self.assertEqual(search.kwargs["params"], {"q": "rice & greens"})
        for call in (search, rice, salad):
            self.assertTrue(call.kwargs["headers"]["User-Agent"].startswith("Mozilla/5.0"))
            self.assertGreater(call.kwargs["timeout"], 0)

    def test_default_limit_is_five(self):
        links = [f"/recipe/{number}/rice/" for number in range(1, 8)]
        detail = json_ld({"@type": "Recipe", "name": "Rice", "recipeIngredient": []})
        self.session.get.side_effect = [response(search_html(*links))] + [response(detail)] * 5
        self.assertEqual(len(self.provider.search("rice")), 5)
        self.assertEqual(self.session.get.call_count, 6)

    def test_recipe_json_ld_shapes(self):
        recipe = {
            "@type": ["Thing", "https://schema.org/Recipe"],
            "name": " Rice &amp; Peas ",
            "recipeIngredient": ["½ cup rice", None, "¼ cup peas"],
        }
        for data in (recipe, {"@graph": [{"@type": "WebPage"}, recipe]}, [None, {"@type": "WebPage"}, recipe]):
            with self.subTest(data=data):
                self.session.get.side_effect = [
                    response(search_html(RICE_URL)),
                    response(json_ld({"@type": "WebPage"}) + json_ld(data)),
                ]
                self.assertEqual(self.provider.search("rice"), [
                    ExternalRecipe(name="Rice & Peas", source="AllRecipes", url=RICE_URL, ingredients=["rice", "peas"]),
                ])

    def test_html_fallback_for_malformed_json_ld(self):
        self.session.get.side_effect = [
            response(search_html(RICE_URL)),
            response("""
                <script type="application/ld+json">{"not valid JSON"</script>
                <h1>Rice &amp; <span>Peas</span></h1>
                <ul>
                  <li class="mntl-structured-ingredients__list-item">
                    <span data-ingredient-quantity="true">1</span><span data-ingredient-unit="true">cup</span>
                    <span data-ingredient-name="true">rice, rinsed</span>
                  </li>
                  <li><span class="ingredients-item-name">½ cup peas</span></li>
                </ul>
                <meta itemprop="recipeIngredient" content="1 tbsp olive oil">
            """),
        ]
        self.assertEqual(self.provider.search("rice"), [
            ExternalRecipe(
                name="Rice & Peas", source="AllRecipes", url=RICE_URL, ingredients=["rice", "peas", "olive oil"],
            ),
        ])

    def test_empty_query_and_zero_limit_make_no_requests(self):
        self.assertEqual(self.provider.search(" \t "), [])
        self.assertEqual(AllRecipesProvider(max_results=0, session=self.session).search("rice"), [])
        self.session.get.assert_not_called()

    def test_no_recipe_links_returns_empty_list(self):
        self.session.get.return_value = response('<a href="/about">About</a>')
        self.assertEqual(self.provider.search("nothing"), [])
        self.session.get.assert_called_once()

    def test_search_http_errors_propagate(self):
        for status in (402, 403, 429, 500, 503):
            with self.subTest(status=status):
                self.session.get.return_value = response(status=status)
                with self.assertRaisesRegex(IntegrationUnavailable, "AllRecipes is unavailable") as error:
                    self.provider.search("rice")
                self.assertEqual(error.exception.__cause__.response.status_code, status)

    def test_search_timeout_propagates(self):
        self.session.get.side_effect = requests.Timeout("Search timed out")
        with self.assertRaises(IntegrationUnavailable) as error:
            self.provider.search("rice")
        self.assertIsInstance(error.exception.__cause__, requests.Timeout)

    def test_detail_failures_do_not_discard_other_results(self):
        self.session.get.side_effect = [
            response(search_html(
                RICE_URL, "/recipe/3/timeout/", "/recipe/4/broken/", "/recipe/5/invalid/", SALAD_URL,
            )),
            response(status=403),
            requests.Timeout("Recipe timed out"),
            response('<script type="application/ld+json">nonsense</script><h1>Not a usable recipe'),
            response(json_ld({"@type": "Recipe", "name": "X" * 201, "recipeIngredient": ["rice"]})),
            response(json_ld({"@type": "Recipe", "name": "Salad", "recipeIngredient": ["1 head lettuce"]})),
        ]
        self.assertEqual(self.provider.search("leaves"), [
            ExternalRecipe(name="Salad", source="AllRecipes", url=SALAD_URL, ingredients=["lettuce"]),
        ])


class TestNormalizeIngredients(unittest.TestCase):
    def test_strips_measurements_preparation_and_parentheticals_and_deduplicates(self):
        self.assertEqual(normalize_ingredients([
            "1½ cups (packed (optional)) finely Chopped Spinach",
            "¼ tsp. SALT and   pepper, to taste",
            "1 1/2 fluid ounces of Olive   Oil",
            "2–3 cloves of Garlic, minced",
            "1 (14-ounce) can diced Tomatoes",
            "½ cup spinach",
            "&frac12; cup tomatoes",
            "",
            "chopped and sliced",
            "1 tablespoon",
        ]), ["spinach", "salt", "pepper", "olive oil", "garlic", "tomatoes"])

    def test_empty_ingredients(self):
        self.assertEqual(normalize_ingredients([]), [])

    def test_preserves_compound_ingredient_names(self):
        self.assertEqual(normalize_ingredients(["1 package macaroni and cheese mix"]), ["macaroni and cheese mix"])

    def test_splits_salt_and_freshly_ground_black_pepper(self):
        self.assertEqual(normalize_ingredients(["salt and freshly ground black pepper to taste"]), [
            "salt", "black pepper",
        ])

    def test_does_not_treat_cloves_as_a_second_unit(self):
        self.assertEqual(normalize_ingredients(["1 teaspoon cloves"]), ["cloves"])

    def test_strips_a_container_unit_after_a_measurement(self):
        self.assertEqual(normalize_ingredients([
            "1 8-ounce package cream cheese",
            "1 12-ounce can of tomatoes",
            "1 8-ounce package",
        ]), ["cream cheese", "tomatoes", "package"])

    def test_strips_ranges_with_whitespace_before_the_dash(self):
        for dash in ("-", "–", "—"):
            with self.subTest(dash=dash):
                self.assertEqual(normalize_ingredients([f"2 {dash} 3 cloves garlic"]), ["garlic"])


def test_allrecipes_provider_with_recipe_search_dependency(signed_in):
    from app.main import app

    session = Mock(spec=requests.Session)
    session.get.side_effect = [
        response(search_html(RICE_URL)),
        response(json_ld({"@type": "Recipe", "name": "Rice", "recipeIngredient": ["1 cup rice"]})),
        response(status=429),
    ]
    app.dependency_overrides[get_recipe_provider] = lambda: AllRecipesProvider(session=session)
    signed_in.post("/api/pantry", json={"name": "Rice"}).raise_for_status()
    saved = signed_in.post("/api/recipes", json={"name": "Offline rice"}).json()

    result = signed_in.get("/api/recipes/search", params={"q": "rice"}).json()
    assert result["warning"] is None
    assert result["recipes"][0]["source"] == "AllRecipes"
    assert result["recipes"][0]["url"] == RICE_URL
    assert result["recipes"][0]["score"] == 1

    result = signed_in.get("/api/recipes/search", params={"q": "rice"}).json()
    assert result["recipes"] == [saved]
    assert result["warning"] == "External recipe search is unavailable. Showing matching saved recipes."
