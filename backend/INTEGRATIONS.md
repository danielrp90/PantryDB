# PantryDB adapter contracts

The backend imports the protocols, DTOs, and default stubs from
[`app/integrations.py`](app/integrations.py). To plug in a real adapter, supply
it from the matching FastAPI dependency: `get_grocery_providers`,
`get_keep_client`, `get_recipe_provider`, or `get_llm_provider`. Tests can use
`app.dependency_overrides`. Unavailable services should raise
`IntegrationUnavailable` instead of exposing upstream errors or secrets.

```python
class GroceryProvider(Protocol):
    name: str
    def search(self, term: str, *, limit: int = 20) -> list[ProductMatch]: ...

class KeepSyncClient(Protocol):
    def is_configured(self, user_email: str) -> bool: ...
    def sync(self, user_email: str, lists: KeepLists,
             snapshot: KeepSyncSnapshot) -> KeepSyncResult: ...

class RecipeProvider(Protocol):
    def search(self, query: str) -> list[ExternalRecipe]: ...

class LLMProvider(Protocol):
    def suggest_meals(self, pantry_items: list[str], *,
                      preferences: str | None = None) -> list[MealSuggestion]: ...
    def suggest_searches(self, pantry_items: list[str], *, source: str | None = None,
                         preferences: str | None = None) -> list[str]: ...
    def recommend_items(self, pantry_items: list[str], candidates: list[str], *,
                        source: str | None = None,
                        preferences: str | None = None) -> list[ItemRecommendation]: ...
```

- **Catalog:** Register `azure_standard` and `kroger` independently. Return a
  product/pack ID stable within the provider and populate the stock status
  and numeric prices where available. PantryDB handles ranking and caching.
- **Keep:** A snapshot includes pantry and grocery entries, mains, the last
  sync time, and an opaque JSON cursor. Preserve a row's `ref` when editing it
  or moving it to the other list: this retains local quantity and price
  metadata. New rows have no `ref`; associate their remote IDs with the
  assigned local IDs on the next run. Omit deleted entries and never repeat a
  `ref`. Return `status="synced"` and the fully merged snapshot on success.
  The cursor is stored per account and must not contain credentials.
- **Recipes:** Return external title, source, optional HTTP(S) URL and
  ingredients. The backend normalizes and scores them with the saved recipes.
  To opt in to live TheMealDB search, register `app.themealdb.TheMealDBProvider`
  at application startup with
  `app.dependency_overrides[get_recipe_provider] = lambda: TheMealDBProvider()`.
  The adapter reads `THEMEALDB_API_KEY` from the backend process environment
  and defaults to TheMealDB's public key `1` for personal use. The default
  recipe provider remains offline unless you register the adapter.
- **Suggestions:** Only ingredient names, optional preferences, optional
  source, and candidate names are passed to the LLM. Suggested source labels
  include `azure_standard`, `kroger`, and `recipes`.
  `ItemRecommendation` contains `item`, optional `source`, and `reason`.
  The endpoints under `/api/suggestions` are `POST /meals`, `POST /searches`,
  and `POST /items`. The default returns an empty result for each.

The exploratory live adapters and their tests are preserved on the
[`devin/integrations-handoff` branch](https://github.com/danielrp90/PantryDB/tree/devin/integrations-handoff):
`backend/app/providers.py`, `backend/app/keep.py`, `backend/app/recipes.py`,
and `backend/tests/test_integrations.py`. They are not part of the running
backend on this branch.
