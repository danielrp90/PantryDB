import inspect
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import requests

from backend.app.integrations import IntegrationUnavailable, ItemRecommendation, LLMProvider, MealSuggestion
from LlmApi import LlmClient, LlmConfig, LlmProviderError, LlmRecommender


class TestLlmConfig(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.config_file = Path(directory.name) / "config.ini"
        env = patch.dict(os.environ, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_defaults_without_config_file(self):
        config = LlmConfig.from_env(self.config_file)
        self.assertEqual(config.provider, "ollama")
        self.assertEqual(config.base_url, "http://localhost:11434")
        self.assertEqual(config.model, "llama3.2")
        self.assertIsNone(config.api_key)
        self.assertEqual(config.timeout, 180.0)

    def test_config_fallback_and_environment_precedence(self):
        self.config_file.write_text(
            "[LLM]\nprovider=openai_compatible\nbase_url=http://localhost:1234/v1/\n"
            "model=local-model\napi_key=local-test-key\ntimeout=12.5\n"
        )
        config = LlmConfig.from_env(self.config_file)
        self.assertEqual(config, LlmConfig(
            provider="openai_compatible", base_url="http://localhost:1234/v1",
            model="local-model", api_key="local-test-key", timeout=12.5,
        ))
        os.environ.update(LLM_PROVIDER="OLLAMA", LLM_BASE_URL="http://localhost:11435",
                          LLM_MODEL="env-model", LLM_API_KEY="", LLM_TIMEOUT="3")
        config = LlmConfig.from_env(self.config_file)
        self.assertEqual(config, LlmConfig(base_url="http://localhost:11435", model="env-model", timeout=3))

    def test_invalid_provider_and_timeouts(self):
        with patch.dict(os.environ, {"LLM_PROVIDER": "unknown"}):
            with self.assertRaisesRegex(ValueError, "LLM_PROVIDER"):
                LlmConfig.from_env(self.config_file)
        for timeout in ("0", "-1", "abc", "nan", "inf"):
            with self.subTest(timeout=timeout), patch.dict(os.environ, {"LLM_TIMEOUT": timeout}):
                with self.assertRaisesRegex(ValueError, "LLM_TIMEOUT"):
                    LlmConfig.from_env(self.config_file)

    def test_ollama_specific_settings_precede_generic_settings(self):
        os.environ.update(LLM_PROVIDER="ollama", OLLAMA_BASE_URL="http://ollama:11434/",
                          OLLAMA_MODEL="llama3.2:1b", LLM_BASE_URL="http://localhost:1234", LLM_MODEL="generic")
        config = LlmConfig.from_env(self.config_file)
        self.assertEqual((config.base_url, config.model), ("http://ollama:11434", "llama3.2:1b"))

        os.environ.update(OLLAMA_BASE_URL="", OLLAMA_MODEL=" ")
        config = LlmConfig.from_env(self.config_file)
        self.assertEqual((config.base_url, config.model), ("http://localhost:1234", "generic"))

    def test_openai_compatible_ignores_ollama_settings(self):
        os.environ.update(LLM_PROVIDER="openai_compatible", OLLAMA_BASE_URL="http://ollama:11434",
                          OLLAMA_MODEL="llama3.2:1b", LLM_BASE_URL="http://localhost:1234/v1", LLM_MODEL="local")
        config = LlmConfig.from_env(self.config_file)
        self.assertEqual((config.base_url, config.model), ("http://localhost:1234/v1", "local"))

    def test_switching_to_ollama_ignores_openai_compatible_settings(self):
        os.environ.update(LLM_PROVIDER="openai_compatible", LLM_BASE_URL="https://example.test/v1",
                          LLM_MODEL="hosted-model", LLM_API_KEY="hosted-test-key", LLM_TIMEOUT="42")
        config = LlmConfig.from_env(self.config_file, provider_override="ollama")
        self.assertEqual(config, LlmConfig(timeout=42))

        os.environ.update(OLLAMA_BASE_URL="http://ollama:11434/", OLLAMA_MODEL="local-model")
        config = LlmConfig.from_env(self.config_file, provider_override="ollama")
        self.assertEqual(config, LlmConfig(base_url="http://ollama:11434", model="local-model", timeout=42))


class TestLlmClient(unittest.TestCase):
    messages = [{"role": "user", "content": "JSON please"}]

    @patch("backend.app.llm_provider.requests.post")
    def test_ollama_payload_and_fenced_json(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"message": {"content": '```json\n{"answer": 1}\n```'}}
        self.assertEqual(LlmClient(LlmConfig()).chat_json(self.messages), {"answer": 1})
        post.assert_called_once_with(
            "http://localhost:11434/api/chat", headers={}, timeout=180.0, allow_redirects=False,
            json={"model": "llama3.2", "messages": self.messages, "stream": False,
                  "options": {"temperature": 0.2}, "format": "json"},
        )

    @patch("backend.app.llm_provider.requests.post")
    def test_compatible_payload_and_bearer_auth(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"choices": [{"message": {"content": "{}"}}]}
        client = LlmClient(LlmConfig(provider="openai_compatible", api_key="test-key", timeout=5))
        self.assertEqual(client.chat_json(self.messages, temperature=0.5), {})
        post.assert_called_once_with(
            "https://api.groq.com/openai/v1/chat/completions",
            headers={"Authorization": "Bearer test-key"}, timeout=5, allow_redirects=False,
            json={"model": "llama-3.1-8b-instant", "messages": self.messages, "temperature": 0.5,
                  "response_format": {"type": "json_object"}},
        )

    @patch("backend.app.llm_provider.requests.post")
    def test_plain_text_mode_omits_json_option(self, post):
        post.return_value.status_code = 200
        post.return_value.json.return_value = {"message": {"content": "hello"}}
        client = LlmClient(LlmConfig())
        self.assertEqual(client.chat(self.messages, response_format_json=False), "hello")
        self.assertNotIn("format", post.call_args.kwargs["json"])

    @patch("backend.app.llm_provider.requests.post")
    def test_http_and_transport_errors_are_sanitized(self, post):
        client = LlmClient(LlmConfig())
        for status in (302, 429, 500):
            with self.subTest(status=status):
                post.return_value.status_code = status
                with self.assertRaisesRegex(LlmProviderError, f"HTTP {status}"):
                    client.chat(self.messages)
        post.side_effect = requests.Timeout("private request data")
        with self.assertRaisesRegex(LlmProviderError, "^Could not reach the LLM provider.$"):
            client.chat(self.messages)

    @patch("backend.app.llm_provider.requests.post")
    def test_invalid_http_json_and_missing_message_content(self, post):
        post.return_value.status_code = 200
        client = LlmClient(LlmConfig(provider="openai_compatible"))
        post.return_value.json.side_effect = ValueError
        with self.assertRaisesRegex(LlmProviderError, "Invalid LLM provider response"):
            client.chat(self.messages)
        post.return_value.json.side_effect = None
        for data in ({}, {"choices": []}, {"choices": [{"message": {"content": " "}}]}):
            with self.subTest(data=data):
                post.return_value.json.return_value = data
                with self.assertRaises(LlmProviderError):
                    client.chat(self.messages)

    def test_invalid_model_json_and_non_object_rejected(self):
        client = LlmClient(LlmConfig())
        for value in ("not json", "[]", "null"):
            with self.subTest(value=value), patch.object(client, "chat", return_value=value):
                with self.assertRaises(LlmProviderError):
                    client.chat_json(self.messages)


class TestLlmRecommender(unittest.TestCase):
    def setUp(self):
        self.client = Mock(spec=LlmClient)
        self.recommender = LlmRecommender(self.client)

    def prompt(self):
        return self.client.chat_json.call_args.args[0][0]["content"]

    def prompt_data(self):
        return json.loads(self.client.chat_json.call_args.args[0][1]["content"])

    def test_meal_protocol_and_grounded_suggestions(self):
        for method in ("suggest_meals", "suggest_searches", "recommend_items"):
            self.assertEqual(inspect.signature(getattr(LLMProvider, method)),
                             inspect.signature(getattr(LlmRecommender, method)))
        self.client.chat_json.return_value = {"suggestions": [
            None, {"name": " "}, {"name": " Chickpea stew ", "reason": " Quick meal ",
                                 "ingredients": ["chickpeas", " cumin ", "Chickpeas", 1]},
            {"name": "chickpea stew"},
        ]}
        suggestions = self.recommender.suggest_meals(["Chickpeas"], preferences="vegan")
        self.assertEqual(suggestions, [
            MealSuggestion(name="Chickpea stew", ingredients=["chickpeas", "cumin"], reason="Quick meal"),
        ])
        self.assertEqual(self.prompt_data(), {"pantry_items": ["Chickpeas"], "preferences": "vegan"})

    def test_protocol_searches_and_recommendations_use_only_supplied_context(self):
        self.client.chat_json.return_value = {"queries": ["a b c d e f g h i", "beans"]}
        self.assertEqual(self.recommender.suggest_searches(["rice"], source="kroger"),
                         ["a b c d e f g h", "beans"])
        self.assertEqual(self.prompt_data(), {"pantry_items": ["rice"], "source": "kroger", "preferences": None})
        self.client.chat_json.return_value = {"recommendations": [
            {"item": "Invented item"},
            {"item": " black beans ", "source": "Invented source", "reason": "Pairs with rice"},
            {"item": "Black beans"},
        ]}
        self.assertEqual(
            self.recommender.recommend_items(["rice"], ["Black beans"], source="azure_standard", preferences="quick"),
            [ItemRecommendation(item="Black beans", source="azure_standard", reason="Pairs with rice")],
        )
        self.assertEqual(self.prompt_data(), {
            "pantry_items": ["rice"], "candidates": ["Black beans"], "source": "azure_standard", "preferences": "quick",
        })

    def test_protocol_recommendations_preserve_candidate_whitespace(self):
        candidate = "Organic  Rolled Oats"
        for model_name in (candidate, "organic rolled oats"):
            with self.subTest(model_name=model_name):
                self.client.chat_json.return_value = {"recommendations": [{"item": model_name}]}
                result = self.recommender.recommend_items(["rice"], [candidate])
                self.assertEqual(result, [ItemRecommendation(item=candidate)])
                self.assertEqual(self.prompt_data()["candidates"], [candidate])

    def test_protocol_returns_ranked_items_and_meals_with_reasons(self):
        self.client.chat_json.return_value = {"recommendations": [
            {"item": "Rolled oats", "reason": "Works in overnight oats."},
            {"item": "Steel-cut oats", "reason": "An alternative for cooked porridge."},
        ]}
        for source in ("azure_standard", "kroger", "recipes"):
            with self.subTest(source=source):
                result = self.recommender.recommend_items(
                    ["milk"], ["Steel-cut oats", "Rolled oats"], source=source, preferences="quick breakfast",
                )
                self.assertEqual(result, [
                    ItemRecommendation(item="Rolled oats", source=source, reason="Works in overnight oats."),
                    ItemRecommendation(item="Steel-cut oats", source=source,
                                       reason="An alternative for cooked porridge."),
                ])
        self.client.chat_json.return_value = {"suggestions": [
            {"name": "Porridge", "ingredients": ["oats", "milk"], "reason": "Uses both pantry ingredients."},
            {"name": "Pancakes", "ingredients": ["milk", "flour"], "reason": "Uses pantry milk but needs flour."},
        ]}
        meals = self.recommender.suggest_meals(["oats", "milk"])
        self.assertEqual([(meal.name, meal.reason) for meal in meals], [
            ("Porridge", "Uses both pantry ingredients."),
            ("Pancakes", "Uses pantry milk but needs flour."),
        ])

    def test_protocol_empty_and_invalid_runtime_config(self):
        self.assertEqual(self.recommender.suggest_searches([]), [])
        self.assertEqual(self.recommender.recommend_items(["rice"], []), [])
        self.client.chat_json.assert_not_called()
        with patch.dict(os.environ, {"LLM_PROVIDER": "invalid"}), self.assertRaises(IntegrationUnavailable):
            LlmRecommender().suggest_searches(["rice"])

    def test_meals_with_empty_pantry_or_empty_response(self):
        self.assertEqual(self.recommender.suggest_meals([" "]), [])
        self.client.chat_json.assert_not_called()
        self.client.chat_json.return_value = {"suggestions": []}
        self.assertEqual(self.recommender.suggest_meals(["rice"]), [])

    def test_malformed_meals_queries_and_rankings_raise(self):
        self.client.chat_json.return_value = {"suggestions": {}, "queries": "not a list"}
        calls = [
            (self.recommender.suggest_meals, (["rice"],)),
            (self.recommender.suggest_kroger_search_queries, ("rice",)),
            (self.recommender.recommend_kroger_products, ("rice", [{"Product ID": "1"}])),
        ]
        for method, args in calls:
            with self.subTest(method=method.__name__), self.assertRaises(LlmProviderError):
                method(*args)

    def test_kroger_queries_limit_length_normalize_and_deduplicate(self):
        self.client.chat_json.return_value = {
            "queries": [123, " a  b c d e f g h i j ", "A b c d e f g h k", " rice ", "Beans", " "],
            "alternatives": ["brown rice", " Brown Rice ", "quinoa", None],
        }
        result = self.recommender.suggest_kroger_search_queries("rice", ["beans"], "organic", max_queries=2)
        self.assertEqual(result, {"queries": ["a b c d e f g h", "rice"],
                                  "alternatives": ["brown rice", "quinoa"]})
        self.assertEqual(self.prompt_data(), {"max_queries": 2, "item_name": "rice",
                                              "pantry_context": ["beans"], "preferences": "organic"})

    def test_azure_standard_queries_use_bulk_preference(self):
        self.client.chat_json.return_value = {"queries": [" bulk rolled oats ", "organic oats"]}
        self.assertEqual(
            self.recommender.suggest_azure_standard_search_queries("oats", bulk_preference=False),
            {"queries": ["bulk rolled oats", "organic oats"], "alternatives": []},
        )
        self.assertIn("Azure Standard", self.prompt())
        self.assertIs(self.prompt_data()["bulk_preference"], False)

    def test_recipe_queries_use_pantry_and_main_ingredients(self):
        self.client.chat_json.return_value = {"queries": ["Chickpea tomato stew"]}
        self.assertEqual(self.recommender.suggest_recipe_search_queries(
            ["chickpeas"], main_ingredients=["tomato"], preferences="quick",
        ), {"queries": ["Chickpea tomato stew"], "alternatives": []})
        self.assertIn("AllRecipes", self.prompt())
        self.assertEqual(self.prompt_data()["main_ingredients"], ["tomato"])
        self.assertEqual(self.prompt_data()["preferences"], "quick")

    def test_empty_queries_and_candidates_do_not_call_model(self):
        self.assertEqual(self.recommender.suggest_recipe_search_queries([]), {"queries": [], "alternatives": []})
        self.assertEqual(self.recommender.suggest_kroger_search_queries("rice", max_queries=0),
                         {"queries": [], "alternatives": []})
        self.assertEqual(self.recommender.recommend_recipes(["rice"], {}), {"recommendations": []})
        self.assertEqual(self.recommender.recommend_azure_standard_products("oats", []), {"recommendations": []})
        self.client.chat_json.assert_not_called()

    def test_kroger_recommendations_ground_products_and_filter_stock(self):
        product = {"Product ID": "001", "Description": "Rice", "Price": 2, "Price/Size": 0.25, "Stock": "HIGH"}
        products = [product, {"Product ID": "002", "Stock": "LOW"}, {"Product ID": "003", "Stock": "MEDIUM"}]
        self.client.chat_json.return_value = {"recommendations": [
            {"product_id": "invented", "reason": "fake"},
            {"product_id": "002"}, {"product_id": "001", "reason": " Lower unit price ", "Price": 0},
            {"product_id": "003"},
        ]}
        result = self.recommender.recommend_kroger_products("rice", products, top_n=1)
        self.assertEqual(result, {"recommendations": [
            {"product_id": "001", "product": product, "reason": "Lower unit price"},
        ]})
        self.assertNotIn("002", self.prompt_data()["candidates"])
        self.assertIn("Price/Size", self.prompt())

    def test_azure_standard_recommendations_accept_backend_products(self):
        product = {"provider_product_id": "A1", "description": "Organic oats",
                   "stock_status": "IN_STOCK", "unit_price": "2.50"}
        self.client.chat_json.return_value = {"recommendations": [
            {"product_id": "A1", "reason": "Bulk package"}, {"product_id": "A1"},
        ]}
        result = self.recommender.recommend_azure_standard_products("oats", [
            product, {"provider_product_id": "A2", "stock_status": "OUT_OF_STOCK"},
        ], "bulk")
        self.assertEqual(result, {"recommendations": [
            {"product_id": "A1", "product": product, "reason": "Bulk package"},
        ]})
        self.assertEqual(self.prompt_data()["candidates"], {"A1": product})
        self.assertEqual(self.prompt_data()["preferences"], "bulk")

    def test_product_prompts_compute_missing_unit_price_without_mutating_input(self):
        cases = [
            ("kroger", {"Product ID": "1", "Price": 3, "Size": "12 oz"}, 0.25, "oz"),
            ("kroger", {"Product ID": "1", "Price": 18, "Size": "12 / 12 oz"}, 0.125, "oz"),
            ("azure_standard", {"provider_product_id": "1", "price": "4", "package_size": "1/2 gal"}, 8, "gal"),
            ("azure_standard", {"provider_product_id": "1", "price": "4", "size": "2 liter",
                                "unit_price": "0"}, 2, "l"),
        ]
        self.client.chat_json.return_value = {"recommendations": [{"product_id": "1"}]}
        for provider, product, expected, unit in cases:
            with self.subTest(product=product):
                original = product.copy()
                result = self.recommender.recommend(provider, "recommend_items", item_name="milk",
                                                    product_list=[product])
                candidate = self.prompt_data()["candidates"]["1"]
                self.assertEqual(candidate["unit_price"], expected)
                self.assertEqual(candidate["unit_price_unit"], unit)
                self.assertEqual(product, original)
                self.assertEqual(result["recommendations"][0]["product"], original)

    def test_product_prompts_skip_unit_price_with_invalid_size_or_price(self):
        self.client.chat_json.return_value = {"recommendations": []}
        for price, size in ((None, "1 kg"), (0, "2 ct"), (-1, "1 lb"), ("nan", "1 qt"),
                            (5, "1/0 gal"), (5, "two pk"), (5, "0 g"), (5, "1 unknown")):
            with self.subTest(price=price, size=size):
                product = {"Product ID": "1", "Price": price, "Size": size}
                self.recommender.recommend_kroger_products("milk", [product])
                self.assertEqual(self.prompt_data()["candidates"]["1"], product)

    def test_recipe_recommendations_keep_source_facts_and_missing_substitutions(self):
        recipe = {"url": "https://www.allrecipes.com/recipe/123/example/",
                  "found": ["rice"], "missing": ["Egg"], "score": 0.5}
        self.client.chat_json.return_value = {"recommendations": [
            {"title": "Invented recipe"},
            {"title": "Rice bowl", "reason": "Uses rice", "url": "https://invalid.test",
             "substitutions": {"egg": " tofu ", "rice": "pasta"}},
        ]}
        result = self.recommender.recommend_recipes(["rice", "tofu"], {"Rice bowl": recipe}, "vegan")
        self.assertEqual(result, {"recommendations": [
            {"title": "Rice bowl", "recipe": recipe, "reason": "Uses rice", "substitutions": {"Egg": "tofu"}},
        ]})

    def test_recipe_substitutions_only_use_ingredients_in_the_pantry(self):
        recipes = {"Rice bowl": {"missing": ["Egg", "Scallions", "Pepper"]}}
        self.client.chat_json.return_value = {"recommendations": [
            {"title": "Rice bowl", "substitutions": {"egg": " TOFU ", "scallions": "chives", "pepper": None}},
        ]}
        for pantry, expected in ((["Tofu"], {"Egg": "Tofu"}), ([], {})):
            with self.subTest(pantry=pantry):
                result = self.recommender.recommend_recipes(pantry, recipes)
                self.assertEqual(result["recommendations"][0]["substitutions"], expected)

    def test_provider_specific_rankings_keep_model_order_and_reasons(self):
        products = [{"Product ID": "1"}, {"Product ID": "2"}]
        self.client.chat_json.return_value = {"recommendations": [
            {"product_id": "2", "reason": "Matches the requested size."},
            {"product_id": "1", "reason": "Alternative size."},
        ]}
        for recommend in (self.recommender.recommend_kroger_products,
                          self.recommender.recommend_azure_standard_products):
            with self.subTest(provider=recommend.__name__):
                result = recommend("oats", products)["recommendations"]
                self.assertEqual([(pick["product_id"], pick["reason"]) for pick in result], [
                    ("2", "Matches the requested size."), ("1", "Alternative size."),
                ])
        self.client.chat_json.return_value = {"recommendations": [
            {"title": "Porridge", "reason": "Uses both pantry ingredients."},
            {"title": "Pancakes", "reason": "Uses pantry milk but needs flour."},
        ]}
        recipes = {"Pancakes": {"missing": ["flour"], "score": 0.5}, "Porridge": {"missing": [], "score": 1}}
        result = self.recommender.recommend_recipes(["milk", "oats"], recipes)["recommendations"]
        self.assertEqual([(pick["title"], pick["reason"]) for pick in result], [
            ("Porridge", "Uses both pantry ingredients."), ("Pancakes", "Uses pantry milk but needs flour."),
        ])

    def test_dispatcher_routes_all_pairs_and_rejects_unknown_names(self):
        routes = [
            ("kroger", "suggest_queries", "suggest_kroger_search_queries"),
            ("kroger", "recommend_items", "recommend_kroger_products"),
            ("azure_standard", "suggest_queries", "suggest_azure_standard_search_queries"),
            ("azure_standard", "recommend_items", "recommend_azure_standard_products"),
            ("allrecipes", "suggest_queries", "suggest_recipe_search_queries"),
            ("allrecipes", "recommend_items", "recommend_recipes"),
        ]
        for integration, action, method in routes:
            with self.subTest(integration=integration, action=action), patch.object(self.recommender, method) as call:
                self.assertIs(self.recommender.recommend(integration, action, preferences="vegan"), call.return_value)
                call.assert_called_once_with(preferences="vegan")
        for integration, action in (("foo", "suggest_queries"), ("kroger", "foo")):
            with self.subTest(integration=integration, action=action), self.assertRaises(ValueError):
                self.recommender.recommend(integration, action)


if __name__ == "__main__":
    unittest.main()
