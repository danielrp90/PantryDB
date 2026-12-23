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
- **Suggestions:** Only ingredient names, optional preferences, optional
  source, and candidate names are passed to the LLM. Suggested source labels
  include `azure_standard`, `kroger`, and `recipes`.
  `ItemRecommendation` contains `item`, optional `source`, and `reason`.
  The endpoints under `/api/suggestions` are `POST /meals`, `POST /searches`,
  and `POST /items`. The default returns an empty result for each.

### Enable suggestions

For local suggestions without API charges, install Ollama and run
`ollama pull llama3.2`. Set `LLM_PROVIDER=ollama` and, if necessary,
`LLM_BASE_URL` to the Ollama address reachable from the backend.
The standalone default is `http://localhost:11434`. With Compose, put these
settings in the ignored `.env` file and restart the backend. Inside the
container, `localhost` is the backend itself; use
`http://host.docker.internal:11434` on Docker Desktop or a host/bridge address
reachable from the container on Linux. Keep the Ollama listener local to your
machine or private container network.

Optional settings are `LLM_MODEL` (Ollama default: `llama3.2`),
`LLM_TIMEOUT` (seconds, default 30), and `LLM_API_KEY`. You can opt in to
`LLM_PROVIDER=openai_compatible` with a local server URL (include its API path,
usually `/v1`) and its model name. With no URL this mode targets Groq; hosted
services receive the context you provide and can change their free-tier
limits. Never commit API keys. Leave `LLM_PROVIDER` unset for the empty stub.

The adapter lives in `app/llm_provider.py`. Legacy callers can also import
`LlmRecommender` from `LlmApi.py`; those callers can use provider-specific
helpers to rank already-fetched catalog or scored recipe results. The
recommender does not fetch from those providers or modify pantry records.

The exploratory live adapters and their tests are preserved on the
[`devin/integrations-handoff` branch](https://github.com/danielrp90/PantryDB/tree/devin/integrations-handoff):
`backend/app/providers.py`, `backend/app/keep.py`, `backend/app/recipes.py`,
and `backend/tests/test_integrations.py`. They are not part of the running
backend on this branch.
