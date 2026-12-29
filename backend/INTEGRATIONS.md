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
    def checklists(self, user_email: str) -> list[KeepChecklist]: ...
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

- **Catalog:** Register `azure_standard`, `kroger`, and `whole_foods` independently. Return a
  product/pack ID stable within the provider and populate the stock status
  and numeric prices where available. PantryDB handles ranking and caching.
  Set `non_food=True` for products that aren't food; recipe
  handoffs skip them, along with obvious seed packets and plant starts.
- **Keep:** A snapshot includes pantry and grocery entries, mains, the last
  sync time, and an opaque JSON cursor. Preserve a row's `ref` when editing it
  or moving it to the other list: this retains local quantity and price
  metadata. New rows have no `ref`; associate their remote IDs with the
  assigned local IDs on the next run. Omit deleted entries and never repeat a
  `ref`. Return `status="synced"` and the fully merged snapshot on success.
  The cursor is stored per account and must not contain credentials.
  `GET /api/sync/keep/lists` returns
  `{"lists": [{"id": "...", "title": "..."}]}` for the title picker: checklists
  that are not trashed or archived, sorted by title ignoring case. Titles
  shared by two or more such checklists (ignoring case and surrounding spaces)
  are omitted because sync rejects them as ambiguous; rename one in Keep to
  list it. It returns 502 if Keep is not configured or cannot be reached.
- **Recipes:** Return external title, source, optional HTTP(S) URL and
  ingredients. The backend normalizes and scores them with the saved recipes.
  To opt in to live TheMealDB search, set `THEMEALDB_ENABLED=true` in the
  local Compose `.env` or the backend process environment. The adapter
  uses TheMealDB's public development and educational key `1` unless you set
  `THEMEALDB_API_KEY`. Without the opt-in, recipe search stays offline.
- **Suggestions:** Only ingredient names, optional preferences, optional
  source, and candidate names are passed to the LLM. Suggested source labels
  include `azure_standard`, `kroger`, and `recipes`.
  `ItemRecommendation` contains `item`, optional `source`, and `reason`.
  The endpoints under `/api/suggestions` are `POST /meals`, `POST /searches`,
  and `POST /items`. Meals and item recommendations are returned best first
  with a reason for each pick. `POST /items` takes candidate names and returns
  recommendations only; it never adds items to a list or cart.

### Recipe URL import

Both calls require a session. Preview fetches and parses the page but saves
nothing; save the edited result with `POST /api/recipes`, sending each
ingredient's `name` as a string.

```text
POST /api/recipes/import/preview {url: string}
  -> {name: string, source: string, url: string,
      ingredients: [{original: string, name: string}],
      servings: string | null, instructions: string[] | null}
  422 {detail: string}: URL not allowed, no recipe found, or too slow to read
  502 {detail: string}: the page could not be downloaded
  503 {detail: string}: too many imports in progress; try again
```

`POST /api/recipes` also accepts optional `servings` (up to 100 characters)
and `instructions` (up to 100 steps of 2000 characters each). Every recipe
response includes both, as `null` when unknown.

Pages are read from `schema.org/Recipe` data or a
[`recipe-scrapers`](https://github.com/hhursev/recipe-scrapers) site scraper.
`name` is the lowercase ingredient with quantities, units and preparation notes
removed; it is a heuristic, so let users correct it before saving.

Only `http` and `https` URLs on their default ports are fetched. Every address
the host resolves to must be public, the connection uses a checked address,
and each redirect is checked again. Downloads are limited to 5 redirects,
5 MiB and 15 seconds. `HTTP_PROXY`/`HTTPS_PROXY` are ignored.

### Recipe photo scanning

`POST /api/recipes/scan-photo` requires a session and a `multipart/form-data`
body with exactly one file field, `image` (JPEG, PNG, or WebP, at most 10 MiB).
Use a photo of a printed or handwritten recipe. The image is sent to the
configured vision-capable AI provider for transcription; the endpoint does
not save the image or recipe.

```text
200 {name: string, source: "Photo", url: null,
     ingredients: [{original: string, name: string}],
     servings: string | null, instructions: string[] | null}
```

This is the same editable preview schema as URL import (whose `url` is a
string). Ingredient names use the same normalization, and blank lines and
section headings ending in `:` are skipped. Both previews cap original
ingredient text at 500 characters. The photo preview includes up to 100
ingredients with names of at most 200 characters, a title of at most 200
characters (`"Scanned Recipe"` if only ingredients are found), servings of
at most 100 characters, and up to 100 nonblank instruction steps of at most
2000 characters each. To save, send the edited preview to `POST /api/recipes`
with `ingredients` mapped to the edited `name` strings.

An unauthenticated request returns `401 {"detail":"Sign in to continue."}`.
Scan errors use `{"detail":{"code":string,"message":string}}`:

| Status | Code | Meaning |
| --- | --- | --- |
| 409 | `vision_not_supported` | The configured model does not accept images. |
| 413 | `image_too_large` | The photo exceeds the upload limit. |
| 415 | `invalid_media_type` | The request is not multipart form data. |
| 415 | `unsupported_image` | The file type or image signature is unsupported. |
| 422 | `invalid_upload` | The multipart body is malformed or does not contain exactly one file named `image`. |
| 422 | `no_recipe_found` | No recipe title or ingredient lines were recognized. |
| 502 | `invalid_model_output` | The AI returned a malformed or oversized recipe response. |
| 502 | `ai_provider_unavailable` | The AI provider request failed. |
| 503 | `ai_not_configured` | The provider or required credentials are not configured. |

### Google Tasks sync

Google Tasks is the recommended list-sync integration. It uses the official
API with per-account OAuth, separate from PantryDB sign-in and from Keep.
In the Google Cloud project that owns the
sign-in client ID, enable the Google Tasks API, add the
`https://www.googleapis.com/auth/tasks` scope to the consent screen, and add
`<origin>/api/sync/tasks/oauth/callback` as an authorized redirect URI
(`GET /api/sync/tasks/config` returns the exact value; it is `https` when
`SECURE_COOKIES=true`). Then set `GOOGLE_CLIENT_SECRET` in `.env`, or save
`google_client_secret` in **Settings → Setup Checklist → Google Tasks** or
with `PUT /api/setup/credentials`. See the
[browser setup guide](../docs/deployment.md#google-tasks-recommended-list-sync)
for enabling, connecting, selecting a list, and syncing from Settings.

```text
All endpoints require a session.

GET /api/sync/tasks/oauth/start -> {auth_url: string, redirect_uri: string}
  503 when not configured
GET /api/sync/tasks/oauth/callback?state=&code=&error=
  303 to /?tasks=connected or /?tasks=denied
  400 invalid, expired or other-account state; 502 exchange failed; 503
DELETE /api/sync/tasks/connection -> 204
  Forgets the token, selected list and sync snapshot.
GET /api/sync/tasks/config -> Config
PUT /api/sync/tasks/config {tasklist_id: string, tasklist_title: string} -> Config
  409 when not connected
GET /api/sync/tasks/lists -> {lists: [{id: string, title: string}]}
  502 when not connected or Google cannot be reached
POST /api/sync/tasks/run (no body)
  -> {status: "synced" | "not_configured", message: string,
      last_synced_at: datetime | null}
  409 when no list is selected, a sync for the account is already running, or
  local data changed during sync; 502
Config = {configured: bool, connected: bool, tasklist_id: string | null,
          tasklist_title: string | null, last_synced_at: datetime | null,
          redirect_uri: string}
```

Sync matches names without regard to case or spacing:

- Open tasks appear on the grocery list; new grocery items become tasks.
- Completed tasks move the matching grocery item to the pantry, or add one.
  Existing pantry stock is never duplicated. Reopening a task moves the item
  back to the grocery list.
- Checking a grocery item off locally completes its task, deleting it deletes
  the task, and renames carry over in both directions.
- Deleting an open task removes its grocery item unless that was renamed.
- Tasks with blank titles or titles over 200 characters are ignored.

### Gmail grocery receipts and Walmart cart links

Enable the Gmail API in the Google Cloud project that owns PantryDB's OAuth
client ID. Add the `https://www.googleapis.com/auth/gmail.readonly` scope to
the consent screen and register the exact callback URL returned by
`GET /api/integrations/gmail/status` (normally
`<origin>/api/integrations/gmail/oauth/callback`). Gmail uses the same
client ID and secret as Google Tasks, but has separate per-account consent
and does not require Google Tasks to be enabled. Start OAuth while signed in
and navigate to the returned `auth_url` in the same browser.

```text
Gmail endpoints require a PantryDB session.

GET /api/integrations/gmail/status
  -> {configured: bool, connected: bool, scope_granted: bool,
      last_synced_at: datetime | null, redirect_uri: string}
GET /api/integrations/gmail/oauth/start -> {auth_url: string, redirect_uri: string}
  503 if the shared Google OAuth client credentials are missing.
GET /api/integrations/gmail/oauth/callback?state=&code=&error=
  303 to /?gmail=connected or /?gmail=denied; 400 invalid, expired, or reused state.
DELETE /api/integrations/gmail/connection -> 204
  Removes the Gmail token locally and attempts to revoke it at Google unless
  the PantryDB account has a Google Tasks refresh token. Google can revoke
  other scopes granted to the same OAuth project by the Google account.
  Imported inventory and deduplication records remain.
POST /api/integrations/gmail/sync
  Optional body: {max_messages?: integer (1–100, default 25),
                  lookback_days?: integer (1–365, default 30)}
  -> {status: "ok" | "not_configured", scanned_messages: integer,
      imported_receipts: integer, skipped_receipts: integer,
      items_added: integer, items_updated: integer, walmart_item_ids_captured: integer,
      last_synced_at: datetime | null, message: string | null}
  409 if a sync is already running, the connection changed, or inventory would overflow;
  422 invalid body; 502 Gmail authorization or request failed.

POST /api/integrations/walmart/cart-link (no session required)
  Body: {items: [{us_item_id: string, quantity?: integer}]}
  -> {cart_url: string, item_count: integer, items: [{us_item_id: string, quantity: integer}]}
  IDs are 1–20 ASCII digits. Provide 1–100 entries with integer quantities of
  1–99 (default 1). Duplicate IDs are combined in first-seen order; invalid
  input or a combined quantity over 99 returns 422. item_count counts distinct IDs.

POST /api/integrations/walmart/cart-link/from-grocery (session required; no body)
  -> {cart_url: string | null,
      included_items: [{grocery_item_id: integer, name: string, us_item_id: string, quantity: integer}],
      skipped_items: [{grocery_item_id: integer, name: string,
                       reason: "no_walmart_item_id" | "invalid_quantity" | "cart_limit"}]}
```

Sync imports supported Walmart, Whole Foods Market, and Club Publix emails'
inline receipt items into the signed-in account's pantry. Gmail message IDs
and retailer order IDs prevent repeated imports. Already-imported message
IDs and terminal skips are filtered out before fetching. Unrecognized
messages and order duplicates found during parsing are counted as skipped
and recorded so later syncs can reach older messages. Receipts require a
Gmail authentication result aligned with the retailer's domain. Gmail
attachments are not downloaded. Individual messages are capped at 5 MiB
before parsing and each fetch has a 90-second wall-clock limit.
Walmart items with recognized `usItemId`s are linked in the product cache.
The grocery cart uses a grocery item's Walmart link when present, or an
unambiguous match in the same account's pantry. It skips quantities that are
not whole numbers from 1 through 99. Both cart endpoints only generate a
`https://affil.walmart.com/cart/addToCart?items=ITEMID|QTY,...` URL; they do
not contact Walmart or place orders.

### Azure Standard account cart

`POST /api/sync/azure-standard/cart/push` uses the stored, encrypted session
cookies from the Azure Standard sign-in. It reads the account's `open` order
(creating one only when none exists) and sets each matched SKU to the Shopping
quantity, so repeating a push does not duplicate lines. It never places the
order. Price increases are not accepted automatically.

```text
POST /api/sync/azure-standard/cart/push
{item_ids?: int[] | null}   // omit for every Shopping item; [] pushes nothing

200
{order_id: string | null, order_created: bool,
 cart_url: "https://www.azurestandard.com/cart",
 pushed: int, updated: int, skipped: int, message: string,
 items: [{item_id: int, name: string | null,
          status: "pushed" | "updated" | "skipped",
          reason: null | "not_found" | "unmatched" | "not_azure_standard" |
                  "invalid_quantity" | "already_in_cart" | "multiple_cart_lines" |
                  "price_increased" | "rejected" | "unconfirmed" | "not_attempted",
          message: string | null, sku: string | null,
          cart_quantity: int | null, previous_quantity: int | null,
          product_url: string | null}]}
409 {detail}  // sign-in required or expired, or another account request is running
502 {detail}  // the cart could not be loaded or a new order was refused
```

Cart Decisions approvals live in the browser, so send `item_ids` to push only
approved items. Items sharing a SKU are added together.

`GET /api/sync/azure-standard/status?check_catalog=true` adds
`catalog_status` (`reachable`, `unreachable`, `disabled`) and `account_status`
(`signed_in`, `session_expired`, `not_signed_in`, from the stored session).
`POST /api/setup/test/azure_standard` reports catalog reachability in `status`
and adds `account_status` (also `unverified`) and `account_message` after
checking the session with Azure Standard. Both probes share one 5-second
budget, so a slow catalog can leave the account `unverified`.

Azure Standard catalog matches carry a `product_url` for the product page.
Matches cached without one gain it on the next search or cart push.

### Google Keep token exchange

Google Keep is an optional integration that uses an unofficial adapter.
`POST /api/setup/keep/exchange` accepts `{"email":"you@example.com","oauth_token":"oauth2_4/<short-lived-token>"}`
from a signed-in account permitted to manage installation credentials. It
exchanges a token obtained through the
[gpsoauth Alternative Flow](https://github.com/simon-weber/gpsoauth#alternative-flow),
saves the email and encrypted master token, enables Keep, and returns
credential status rather than the token. Send the request over localhost
or HTTPS and treat both tokens as secrets. The browser setup guide uses
the local helper instead of this endpoint. See
[Google Keep setup](../docs/deployment.md#google-keep-optional-list-sync).

### Setup health checks

The app wires a live checker into `app.setup.get_provider_health_checker`.
It can be overridden with a FastAPI dependency that returns a
`ProviderHealthChecker`. Both methods accept a
`SetupProviderName` (`azure_standard`, `kroger`, `whole_foods`,
`themealdb`, `ollama`, `keep`, or `google_tasks`) and return `ProviderCheckResult`.

- `status(provider)` is used by public endpoints. Check local configuration
  only; do not contact providers or include credentials in messages.
- `test(provider)` is used by the signed-in check endpoint. Configured
  providers are probed with short timeouts; responses include elapsed time
  and a sanitized message. The Google Tasks probe checks OAuth client
  credentials without using an account's refresh token. Ollama must list
  the configured model. The Keep
  check uses `gkeepapi` from the backend image and authenticates without
  syncing notes.

For Keep setup, install `gpsoauth` in the Python environment that runs
`./setup.sh` and follow its token helper's prompts. The helper uses a
short-lived Google OAuth token, not your Google password. Run it through
`./setup.sh` so the wizard captures the resulting master token instead of
displaying it in your terminal.

```text
GET /api/config
{google_client_id: string, dev_auth_enabled: bool, secure_cookies: bool,
 bootstrap_available: bool, allowed_emails_configured: bool,
 default_grocery_provider: "azure_standard" | "kroger" | "whole_foods",
 features: {azure_standard: bool, kroger: bool, whole_foods: bool, themealdb: bool, ollama: bool, keep: bool, google_tasks: bool}}

GET /api/setup/status
{ready: bool, database: "ok" | "error",
 auth: {google_configured: bool, dev_auth_enabled: bool,
        allowed_emails_configured: bool, secure_cookies: bool},
 providers: {azure_standard: Check, kroger: Check, whole_foods: Check, themealdb: Check,
             ollama: Check, keep: Check, google_tasks: Check}}

POST /api/setup/test/{provider} (session required; no request body)
Check = {provider: SetupProviderName, configured: bool,
         status: "ok" | "not_configured" | "error", message: string,
         latency_ms: integer | null}
```

`ready` means the database responds and Google or local demo sign-in is
configured; optional integrations do not block readiness.

When `bootstrap_available` is true, `POST /api/setup/bootstrap` takes a
`google_client_id` and an optional comma-separated `allowed_emails` string.
It is unauthenticated, so keep the instance private until the first sign-in.
The request can be repeated to correct either value until an account signs in;
`GET /api/config` then reports both a `google_client_id` and
`bootstrap_available: true`. On a repeat request, omitting `allowed_emails`
keeps the saved list and `""` clears it.

```text
POST /api/setup/bootstrap (no session)
{google_client_id: string, allowed_emails?: string}
200 {google_client_id: string, allowed_emails_configured: bool, bootstrap_available: true}
409 {detail: "Initial setup has already been completed."}
422 {detail: [{loc, msg, type}]}
```

The first successful sign-in locks bootstrap permanently. A rejected Google
credential or a disallowed email does not. `POST /api/auth/google` returns
401 if the client ID changes while it is verifying a credential. A
preconfigured `GOOGLE_CLIENT_ID` and `DEV_AUTH_ENABLED=true` also block
bootstrap.

Signed-in users can read credential status with `GET /api/setup/credentials`.
To write with `PUT /api/setup/credentials`, a Google account must be
allowlisted, or be the first registered user if the allowlist is empty.
Demo accounts can configure integrations but cannot change sign-in settings.
Omitted fields are unchanged;
send an empty string or `null` to clear a credential and override its
environment default, or `false` to disable an integration. API responses
return only status and masked hints for secrets. Settings are shared across
the installation and take effect without restarting. Keep
`CONFIG_ENCRYPTION_KEY` stable and back it up separately from the database.
When it is unset, the key is derived from `JWT_SECRET`; replacing that
secret then makes any saved provider secrets unreadable until re-entered.
Unreadable credentials report as unconfigured; the backend does not use the
older environment defaults in their place.

The setup wizard runs `python3 scripts/keep_token_helper.py` from the repo
root without arguments when stdin is a terminal and the helper is present
and selected. The helper
inherits stdin, should send prompts to stderr, and should write only one JSON
object (`{"email": "...", "master_token": "..."}`) to stdout on success.
`KEEP_EMAIL=...` and `KEEP_MASTER_TOKEN=...` lines also work. The wizard
captures stdout without printing the token and falls back to manual entry if
the helper fails or stdin is piped. Manual entry requires a master token,
not a temporary `oauth2_4/...` OAuth token.

### Configure AI for suggestions and photo scans

Hosted presets do not require Ollama or changes to `.env`. Use a free-tier
account and API key for Gemini, Groq, or OpenRouter; the provider's limits
and privacy terms apply. The provider receives the photos or suggestion
context you submit.

The authenticated Settings API uses `GET /api/setup/credentials` for the
current `llm_provider`, `llm_base_url`, `llm_model`, and masked
`llm_api_key: {configured, hint}`. Its `ai_presets` array supplies each
hosted preset's `id`, `label`, `base_url`, `default_model`,
`requires_api_key`, and `docs_url`.

Send updates with `PUT /api/setup/credentials`. For a hosted preset, pass
`llm_provider` (`gemini`, `groq`, or `openrouter`) and the new
`llm_api_key`. Preset API roots are fixed; leave `llm_base_url` blank
or send the canonical value in `ai_presets`. The model can be overridden.
For `openai_compatible`, provide a public HTTPS API root (usually ending
in `/v1`) and a vision-capable model. A save that selects this provider or
changes its URL returns `422` unless a public HTTPS URL is in effect (sent,
already saved, or from `LLM_BASE_URL`). A key is optional for a custom
server that does not require authentication. Ollama allows local and
Compose addresses, but not link-local or cloud metadata endpoints.
Changing the base URL clears the old API key unless a replacement is
included in the same request. Omit unchanged fields when saving the
same provider. On a provider switch, omitted AI overrides are cleared so
the previous provider's credentials and endpoint are not reused.
Use `llm_provider: ""` to turn AI off, or send `ollama` together with
`ollama_enabled: true` to opt into Ollama. A hosted provider selected in
Settings or via the environment takes precedence over the local toggle.
The installation's credential-writer rules apply, and keys are encrypted
at rest.

After saving, `POST /api/setup/test/ai_vision` (no request body) returns
`{provider, configured, status, message, latency_ms}`. The `status` is
`ok`, `not_configured`, or `error`. A hosted test sends a built-in
sample image to the selected model and counts toward its request quota;
an Ollama test checks for the installed model.

#### Local Ollama

To enable local suggestions without API charges, set `LLM_PROVIDER=ollama`
in the ignored `.env` file and run:

```sh
docker compose --profile llm up -d --build
docker compose --profile llm logs -f ollama-init
```

The first run downloads `llama3.2` to the `ollama_data` volume.
`ollama-init` preloads the model even if it is already downloaded; wait for
it to finish before requesting suggestions. Ollama keeps the model in memory
for 30 minutes by default in Compose (`OLLAMA_KEEP_ALIVE`). The backend
leaves the generation limit to Ollama. Set `OLLAMA_MODEL` in
the ignored `.env` file to use another local model. Ollama has no published
port: the backend reaches it via `http://ollama:11434` on the Compose
network by default. Without the profile, that internal service is not
started. If no AI provider is configured, photo scans and suggestions
that need a model return an actionable setup error.
The LLM request timeout defaults to 180 seconds to accommodate CPU-only
inference. Set `LLM_TIMEOUT` in seconds to override it, including in Compose.

Compose defaults to `http://ollama:11434` and `llama3.2`, independently of
`LLM_BASE_URL` and `LLM_MODEL`. Outside Compose, set `LLM_PROVIDER=ollama`
to enable suggestions. With Ollama configured directly, its
settings fall back from `OLLAMA_BASE_URL` to `LLM_BASE_URL` to
`http://localhost:11434`, and from `OLLAMA_MODEL` to `LLM_MODEL` to
`llama3.2`. You can optionally set `LLM_API_KEY`. For hosted environment
configuration, set `LLM_PROVIDER` and `LLM_API_KEY`; override preset
models with `LLM_MODEL`. Set `LLM_BASE_URL` for
`openai_compatible`, which requires an explicit public HTTPS URL in the
web app. Never commit API keys.

The adapter lives in `app/llm_provider.py`. Legacy callers can also import
`LlmRecommender` from `LlmApi.py`; those callers can use provider-specific
helpers to rank already-fetched catalog or scored recipe results. The
recommender does not fetch from those providers or modify pantry records.

### Grocery provider configuration

Azure Standard is selected by default. To enable live lookups against its
public catalog, set `AZURE_STANDARD_ENABLED=true` in the local `.env`.
To enable Kroger, set `KROGER_CLIENT_ID`, `KROGER_CLIENT_SECRET`, and
`KROGER_LOCATION_ID`. Optionally set `KROGER_FULFILLMENT` to a Kroger
fulfillment filter. Disabled providers remain offline stubs.
`DEFAULT_GROCERY_PROVIDER=kroger` changes the initial selection; users can
still select either provider for their account. Run `docker compose up -d`
after editing `.env` so Compose applies the updated environment.

#### Whole Foods

Set `WHOLE_FOODS_STORE_ID` to a numeric store ID, or save
`whole_foods_store_id` with `PUT /api/setup/credentials`. It applies to the
whole installation. `WHOLE_FOODS_ENABLED=false` turns the provider off. No
credentials are needed: the adapter reads the undocumented public search at
`wholefoodsmarket.com/api/search`, which can change without notice.

Product IDs are ASINs, and `product_url` opens the item in Amazon's Whole
Foods storefront. One link adds nothing to a cart. Search results carry
`regular_price`, `sale_price` with `sale_quantity`, and `prime_price` with
`prime_quantity` (totals for that quantity). `price` is the single-item,
non-Prime price. Only `price`, `size`, and `unit_price` are cached. Weighed
items are priced per unit with a size such as `1 lb`. `size` and `unit_price`
are null when a title does not say whether its amount is one item or the whole
pack, and bag or container capacity is never read as the amount sold. The search reports no
stock, so the status is `UNKNOWN`.

The runtime grocery adapters live in [`app/grocery_providers.py`](app/grocery_providers.py).
