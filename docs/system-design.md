# PantryDB system design

## Purpose and constraints

PantryDB helps a household track what it has, shop for what it is running low on, and decide what to cook with what is already in the pantry. Being on the grocery list means an item is low or out. Checking it off or marking it as purchased puts it into pantry inventory. PantryDB uses that inventory to suggest meals and can send missing ingredients back to the grocery list.

The budget is **$0**: use free/open-source images and dependencies and free service tiers only. Run locally with Docker Compose or [deploy privately with Oracle Cloud Always Free and Tailscale](free-tier-configuration.md).

## Local architecture: three core containers

The stack on `main` runs three core services by default, configured and started
through `./setup.sh`. On a first run, `./setup.sh` defaults Azure Standard and
TheMealDB prompts to **Yes** while keeping Kroger, local Ollama suggestions,
and Google Keep opt-in (bare `docker-compose.yml` leaves all external
integrations disabled by default). **Settings → Setup Checklist** reads
`GET /api/setup/status` (which Google Sign-In's **Test connection** button also
refreshes locally) and runs 5-second live connectivity probes for the six
providers via `POST /api/setup/test/{provider}`. Google Tasks and Google Keep
both support on-demand sync from Settings.

```mermaid
flowchart LR
    browser[Household browser]
    google[Google Sign-In]
    tasks[Google Tasks]
    keep[Google Keep]
    stores[Azure Standard and Kroger]
    recipes[TheMealDB]

    subgraph compose[Local Docker Compose]
        frontend[frontend: React, TypeScript, Vite]
        backend[backend: FastAPI]
        db[(db: PostgreSQL)]
        ollama[Ollama: optional llm profile]
        backend -->|Read and write| db
    end

    browser -->|Load single-page app| frontend
    frontend -->|Proxy /api/| backend
    browser -->|Sign in| google
    backend -->|Verify identity| google
    backend <-->|Per-account OAuth and on-demand sync| tasks
    backend <-->|On-demand checklist sync| keep
    backend -->|Live catalogs| stores
    backend -->|Recipe search| recipes
    backend -->|Opt-in suggestions| ollama
    backend -->|Download iCalendar file| browser
```

| Service | Responsibility |
| --- | --- |
| `frontend` | React, TypeScript, and Vite single-page app at `http://localhost:3000/`, built with `node:22-alpine` and served by `nginx:alpine`, which proxies `/api/`. |
| `backend` | FastAPI REST API on Python 3.11+: app authentication, workflow rules, database access, and integration adapters. |
| `db` | `postgres:16-alpine` with a persistent volume. Manage schema changes with Alembic migrations. |
| `ollama`, `ollama-init` (optional) | Internal model server and one-shot model setup behind the `llm` profile. |

## Core workflows and data flows

```mermaid
flowchart LR
    keep[Google Keep lists] <-->|Timestamp-based sync| lists[PantryDB list workflows]
    tasks[Google Tasks list] <-->|On-demand sync| lists
    lists <--> grocery[Grocery list: low or out]
    lists <--> pantry[Pantry inventory: on hand]
    grocery -->|Check off as bought| pantry
    grocery -->|Review for cart| decisions[Cart Decisions]
    decisions -->|Mark purchased| pantry
    pantry -->|Check off as used up| grocery
    pantry -->|Match normalized ingredients| finder[Recipe finder]
    finder -->|Select a scored recipe| plan[Weekly meal plan]
    plan -->|Add missing ingredients| grocery
    plan -->|Export scheduled meals| calendar[iCalendar download]
```

### Grocery, pantry, and list sync

Checking off a grocery item moves it out of the active grocery list and into the pantry. Checking off a pantry item as used up moves it back to the grocery list. Group list entries by category, keep quantities and pricing details where available, and estimate the grocery total from item prices multiplied by quantities.

[Google Tasks](deployment.md#google-tasks-recommended-list-sync) is the recommended sync provider. Each account connects through OAuth, selects one list, and syncs it on demand. Google Keep is optional and uses a separate master token.

`./setup.sh` (with `scripts/keep_token_helper.py` interactively) can configure `KEEP_EMAIL` and `KEEP_MASTER_TOKEN`, and `POST /api/setup/test/keep` can verify Keep authentication without downloading notes. The matching Google account can run live sync from Settings. PantryDB merges inventory with the configured grocery and pantry checklists and imports unchecked entries from the mains checklist. Checklist titles are matched case-insensitively, and missing checklists do not clear the corresponding local lists.

### Cart approval

[PR #11](https://github.com/danielrp90/PantryDB/pull/11) added the **Decisions** (default), **Grocery**, **Pantry**, **Recipes**, **Meal Planner**, and **Settings** tabs. **Cart Decisions** queues grocery items without pricing or a product link, plus items sent via **Review for Cart**. It compares results from `POST /api/products/search` and optional recommendations from `POST /api/suggestions/items`, with manual price and size entry when needed. Approval writes pricing and category via `PATCH /api/grocery/{id}`. Approvals and skips are browser-local per account, not shared across devices. **Mark Purchased** calls `POST /api/grocery/{id}/check` to move the item to Pantry; it does not place a store order.

[PR #12](https://github.com/danielrp90/PantryDB/pull/12) narrowed Vite's dev proxy to `/api/`, added a warning when deleting a recipe with scheduled meals, and made the app invalidate stale decisions and quotes when an item's normalized name changes.

### Product enrichment

The backend uses a pluggable `GroceryProvider` interface. `DEFAULT_GROCERY_PROVIDER=azure_standard` selects Azure Standard; accounts can select Kroger in **Settings**, or Whole Foods through `PUT /api/settings/grocery-provider` once a store ID is set. [PR #4](https://github.com/danielrp90/PantryDB/pull/4) added opt-in live Azure Standard and optional Kroger. See [provider configuration](deployment.md#grocery-catalogs).

PR #4 expands Azure Standard product results into packs and ranks available packs by lowest nonzero unit price before truncating. The backend filters low-stock and out-of-stock matches. Category resolution uses direct `GET /category/{id}` lookups with a one-hour cache including 404s, replacing earlier category paging. Grocery and pantry items remain usable without a catalog match.

### Recipe finder and meal planner

[TheMealDB](https://www.themealdb.com/) is the optional external recipe source; its public key `1` is for development and education. By default, `GET /api/recipes/search?q=...` searches saved recipes only. With [`THEMEALDB_ENABLED=true`](deployment.md#external-recipe-search), nonblank searches combine matching saved and remote recipes, de-duplicate remote results by URL, and fall back to matching saved recipes with a warning if TheMealDB is unavailable. Ingredient names normalize to lowercase `simple_id`; results show found and missing ingredients and a pantry score of `found / total` (zero if there are no ingredients).

Pick a scored recipe, schedule it in the weekly plan, and add its missing ingredients to the grocery list. Export scheduled meals as an iCalendar file for manual import. Direct Google Calendar API v3 export remains a target.

### Optional suggestions

[PR #5](https://github.com/danielrp90/PantryDB/pull/5) added local Ollama integration. The optional Compose `llm` profile starts `ollama` and one-shot `ollama-init`, which downloads `llama3.2` into `ollama_data` if needed and preloads it into memory. Ollama publishes no host port. The backend uses the offline stub unless a provider is configured. The default `LLM_TIMEOUT` is 180 seconds for CPU-only inference. Authenticated `POST /api/suggestions/{meals,searches,items}` endpoints return suggestions only and never mutate lists or carts. See [Ollama setup](deployment.md#optional-local-ollama-suggestions) or [OpenAI-compatible providers](deployment.md#optional-openai-compatible-suggestions).

## Authentication and security boundaries

- **PantryDB account:** Google Sign-In uses OAuth 2.0 / OpenID Connect. FastAPI verifies the Google identity, maps it to a local `users` record, and manages an app session or JWT. The backend scopes reads and writes of account-owned records by the authenticated `user_id`.
- **Google Tasks:** OAuth grants per-account access separately from sign-in. PantryDB stores the refresh token encrypted.
- **Google Keep:** PantryDB sign-in grants no Keep access. Sync requires a separate Keep master token and a matching Google account.
- **Google Calendar:** PantryDB sign-in grants no Calendar access. Direct export would require separately authorized OAuth or a service account with write access to the target calendar.

## Data model: PostgreSQL

This is a logical model, not an Alembic migration schema. The legacy mapping shows how SQL Server workflows correspond to PostgreSQL tables. The app does not automatically import legacy data.

```mermaid
erDiagram
    users ||..o{ pantry_items : owns
    users ||..o{ grocery_items : owns
    users ||..o{ sync_state : tracks
    users ||..o| google_tasks_connections : authorizes
    users ||..o{ meal_plans : schedules
    products |o..o{ pantry_items : enriches
    products |o..o{ grocery_items : enriches
    recipes ||..o{ meal_plans : selected_for
```

| Target table | Stores | Legacy SQL Server counterpart |
| --- | --- | --- |
| `users` | Local account ID and associated Google identity. | None; local app accounts are new. |
| `pantry_items` | Per-user inventory with `simple_id`, quantity, category, and an optional product reference. | `PantryList`. |
| `grocery_items` | Per-user shopping entries with `simple_id`, quantity, category, and an optional product reference. | `GroceryList`. |
| `products` | Catalog cache keyed by provider and provider product ID, with category, description, price, package size, unit price, and stock status. | Separates enrichment data from legacy list entries. |
| `sync_state` | Per-user Keep list mappings and last successful sync timestamps. | `ListUpdates` timestamp tracking, extended to per-user list mappings, including `MealPlannerMains`. |
| `google_tasks_connections` | Per-user encrypted refresh token, chosen task list, and sync snapshot. | None. |
| `recipes` | Recipe name, source, URL, and normalized ingredients. Calculate scores against the requesting user's current inventory. | Recipe details from the `MealPlannerOptions` workflow; pantry scores are computed rather than shared across users. |
| `meal_plans` | Per-user recipe selections and scheduled dates. | Builds on the `MealPlannerMains` ingredient list and `MealPlannerOptions` recipe suggestions. Neither is a weekly schedule. |

## Related documentation

- [Repository purpose and development guidelines](../AGENTS.md)
- [Rebuild acceptance test plan](acceptance-test-plan.md)
- [Deployment and configuration](deployment.md)
