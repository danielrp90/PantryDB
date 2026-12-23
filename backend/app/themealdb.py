import os
from contextlib import nullcontext
from urllib.parse import quote

import httpx

from .app_settings import get_merged_config
from .db import DB
from .integrations import ExternalRecipe, IntegrationUnavailable, RecipeProvider, get_recipe_provider

_BASE_URL = "https://www.themealdb.com"


def _parse_meal(meal: object) -> ExternalRecipe:
    if not isinstance(meal, dict):
        raise ValueError("Invalid meal")
    meal_id = meal.get("idMeal")
    if not isinstance(meal_id, str) or not (meal_id.isascii() and meal_id.isdecimal()):
        raise ValueError("Invalid meal ID")

    ingredients: dict[str, None] = {}
    for index in range(1, 21):
        raw = meal.get(f"strIngredient{index}")
        if raw is None:
            continue
        if not isinstance(raw, str):
            raise ValueError("Invalid meal ingredient")
        if simple_id := " ".join(raw.lower().split()):
            ingredients[simple_id] = None

    return ExternalRecipe(
        name=meal.get("strMeal"),
        source="TheMealDB",
        url=f"{_BASE_URL}/meal/{meal_id}",
        ingredients=list(ingredients),
    )


class TheMealDBProvider(RecipeProvider):
    def __init__(
        self, *, api_key: str | None = None, timeout: float = 6.0, client: httpx.Client | None = None,
    ):
        configured_key = api_key if api_key is not None else os.getenv("THEMEALDB_API_KEY", "1")
        self._api_key = configured_key.strip() or "1"
        self._timeout = timeout
        self._client = client

    def search(self, query: str) -> list[ExternalRecipe]:
        query = " ".join(query.split())
        if not query:
            return []

        try:
            with (nullcontext(self._client) if self._client is not None else httpx.Client()) as client:
                response = client.get(
                    f"{_BASE_URL}/api/json/v1/{quote(self._api_key, safe='')}/search.php",
                    params={"s": query},
                    timeout=self._timeout,
                    follow_redirects=False,
                )
                response.raise_for_status()
                payload = response.json()

            if not isinstance(payload, dict) or "meals" not in payload:
                raise ValueError("Missing meals")
            meals = payload["meals"]
            if meals is None:
                return []
            if not isinstance(meals, list):
                raise ValueError("Invalid meals")
            return [_parse_meal(meal) for meal in meals]
        except (httpx.HTTPError, ValueError):
            raise IntegrationUnavailable("TheMealDB is unavailable.") from None


def configured_recipe_provider(db: DB = None) -> RecipeProvider:
    if get_merged_config(db).themealdb_enabled:
        return TheMealDBProvider()
    return get_recipe_provider()
