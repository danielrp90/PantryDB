# PantryDB: purpose and system design

## Purpose & Constraints

PantryDB is a personal web app for managing household pantry inventory and
grocery lists, finding recipes based on what's on hand, and planning meals.
Keep it simple, usable, and easy to maintain. The budget is strictly $0:
use free/open-source container images and free tiers only. Run locally with
Docker Compose or use the [private $0 Oracle Cloud Always Free and Tailscale
deployment](docs/free-tier-configuration.md); no paid hosting.

## Local Architecture (Three Core Containers)

The local Compose stack on `main` runs React, FastAPI, and PostgreSQL.
`./setup.sh` (`scripts/setup.py`, [PR #19](https://github.com/danielrp90/PantryDB/pull/19))
is the single entry point for generating `.env`, configuring sign-in and
optional integrations, and starting Compose (`--profile llm` when Ollama is
enabled). The React frontend and Cart Decisions screen are implemented
([PR #11](https://github.com/danielrp90/PantryDB/pull/11)), and
**Settings → Setup Checklist** ([PR #21](https://github.com/danielrp90/PantryDB/pull/21))
reads `GET /api/setup/status` and triggers bounded 5-second live provider
probes via `POST /api/setup/test/{provider}` ([PR #20](https://github.com/danielrp90/PantryDB/pull/20)).

The backend implements Google Sign-In and the local workflows. Grocery and
recipe adapters use [typed contracts](backend/INTEGRATIONS.md). TheMealDB is
registered in `backend/app/main.py` and controlled by `THEMEALDB_ENABLED`.
The [recommended list sync](docs/deployment.md#google-tasks-recommended-list-sync)
is Google Tasks over per-account OAuth, configured and run in Settings.
Google Keep is an optional alternative, with setup via Settings, the wizard,
or `POST /api/setup/keep/exchange`. Local Ollama and OpenAI-compatible
suggestions are optional and off by default. Calendar export is an
iCalendar download; direct Google Calendar export is not implemented.

| Service | Responsibility |
| --- | --- |
| `frontend` | React, TypeScript, and Vite single-page app built with `node:22-alpine` and served by `nginx:alpine`, which proxies `/api/`. |
| `backend` | FastAPI REST API on Python 3.11+, authentication, application rules, database access, and integration adapters. |
| `db` | PostgreSQL using the official `postgres:16-alpine` image and a persistent volume. Replaces SQL Server and its legacy `pyodbc` / Windows `Trusted_Connection` setup. Manage schema changes with Alembic migrations. |

Run `./setup.sh` to create or update the ignored `.env` and start `docker-compose.yml`.
To opt in to suggestions, enable Ollama in `./setup.sh` (or set `LLM_PROVIDER=ollama`
and run `docker compose --profile llm up -d --build`). The profile adds internal
`ollama` and one-shot `ollama-init` to load `llama3.2`. A blank provider keeps
suggestions offline unless the Ollama toggle is enabled. The request timeout
defaults to 180 seconds (`LLM_TIMEOUT`, [PR #14](https://github.com/danielrp90/PantryDB/pull/14)). See the
[deployment guide](docs/deployment.md#optional-local-ollama-suggestions).

## Authentication & Accounts

Use Google Sign-In (OAuth 2.0 / OpenID Connect) for PantryDB accounts. The
backend verifies the Google identity, maps it to a local user, and manages
the app session or JWT. Scope account-owned records and queries by `user_id`.
Signing in to PantryDB does not grant access to Google Tasks, Keep, or
Calendar. Configure and authorize list sync separately.

## Core Features & Workflows

- **Pantry & Grocery Lists:** Being on the grocery list means an item is low
  or out. Items become pantry inventory when checked off the grocery list or
  purchased via Azure Standard, Kroger, or manually. Manage quantities,
  categories, prices, package sizes, and unit prices (price per size), and
  estimate the grocery total from item prices and quantities.
- **Cart Decisions:** Review unpriced or unlinked grocery items, or send an
  item via **Review for Cart**. Compare matches and optional suggestions or
  enter prices manually. Approvals and skips stay in browser storage per
  account. **Mark Purchased** moves the item to Pantry; it does not order
  anything. [PR #12](https://github.com/danielrp90/PantryDB/pull/12) narrowed
  the Vite proxy to `/api/`, added a warning before deleting recipes with
  scheduled meals, and made the app clear stale decisions and quotes after
  a normalized name change.
- **Google Tasks Sync (recommended):** Connect a Google account, select a
  Tasks list, and sync it with PantryDB's grocery list from Settings.
  Completing a task moves the item to the pantry; reopening it moves the
  item back to the grocery list.
- **Google Keep Sync (optional):** Sync the grocery and pantry checklists
  and import mains from Settings. Keep item IDs and the last synced state
  detect inventory changes.
  Checking off a grocery item moves it to the pantry; checking off a pantry
  item moves it to the grocery list. PantryDB sign-in does not grant Keep access; the
  adapter authenticates separately with the configured master token.
- **Product Enrichment:** Use a pluggable `GroceryProvider` interface to
  look up product ID, category, description, price, package size, unit price,
  and stock status. Filter out low-stock and out-of-stock matches and prefer
  the lowest nonzero unit price. List items remain usable without a match.
  `DEFAULT_GROCERY_PROVIDER=azure_standard` selects the default, but the
  live public catalog added in [PR #4](https://github.com/danielrp90/PantryDB/pull/4)
  is opt-in via `AZURE_STANDARD_ENABLED=true`. The adapter ranks packs
  before trimming results and caches direct category lookups instead of
  paging the category catalog. Kroger remains optional. Whole Foods is
  optional once a store ID is set; its items link to Amazon's Whole Foods
  storefront by ASIN.
- **Azure Standard Cart:** A signed-in Azure Standard account can have matched
  Shopping items added to its open order through the
  [cart push API](backend/INTEGRATIONS.md#azure-standard-account-cart). It
  does not place orders, and the frontend does not call it yet.
- **Recipe Finder:** [TheMealDB](https://www.themealdb.com/) is the optional
  external recipe source. Its default key
  `1` is for development and education.
  [PR #7](https://github.com/danielrp90/PantryDB/pull/7) added the adapter.
  `GET /api/recipes/search?q=...` searches saved recipes by default and
  includes TheMealDB matches for nonblank queries with
  [`THEMEALDB_ENABLED=true`](docs/deployment.md#external-recipe-search).
  Normalize ingredient names to a canonical lowercase `simple_id`, and score against current pantry
  inventory as `found / total` (zero for recipes with no ingredients).
  Show found and missing ingredients alongside the score.
- **Recipe URL import:** `POST /api/recipes/import/preview` returns an editable
  preview of a public recipe page, saved with `POST /api/recipes`. See the
  [contract and URL restrictions](backend/INTEGRATIONS.md#recipe-url-import).
  [Recipe photo scanning](backend/INTEGRATIONS.md#recipe-photo-scanning) uses a vision model to return the same editable preview from a photo.
- **Meal Picker & Planner:** Suggest meals from current pantry inventory,
  pick from scored recipe options, schedule meals for the week, and add
  missing ingredients to the grocery list.
- **Calendar Export:** Download scheduled meals as an iCalendar file for
  manual import. Direct Google Calendar API v3 export is a target and would
  require separate authorization with write access to the target calendar.

## Data Model (PostgreSQL)

The Alembic schema defines these tables, replacing the workflows backed by `PantryList`,
`GroceryList`, `ListUpdates`, `MealPlannerMains`, and `MealPlannerOptions`
in SQL Server. Legacy rows are not imported automatically.

| Table | Stores |
| --- | --- |
| `users` | Local account ID and the associated Google identity. |
| `pantry_items` | Per-user inventory entries with `simple_id`, quantity, category, and optional product reference. |
| `grocery_items` | Per-user shopping entries with `simple_id`, quantity, category, and optional product reference for pricing. |
| `products` | Enrichment cache keyed by provider and provider product ID; holds category, description, price, package size, unit price, stock status, and product page URL. |
| `sync_state` | Per-user Keep list mapping and last successful sync timestamps. |
| `google_tasks_connections` | Per-user encrypted Google Tasks refresh token, selected list, and last synced snapshot. |
| `recipes` | Recipe names, sources, URLs, normalized ingredients, and optional servings and instruction steps. Pantry scores depend on the requesting user's current inventory. |
| `meal_plans` | Per-user recipe selections and scheduled dates for the weekly plan. |

## Agent & Development Guidelines

- Keep secrets out of Git. Never commit `.env`, `credentials.json`,
  service-account keys, or tokens in `config.ini`.
- Use free/open-source dependencies and images only.
- Lead local setup instructions with `./setup.sh` as the single entry point.
- GitHub Actions CI ([`.github/workflows/ci.yml`](.github/workflows/ci.yml),
  [PR #23](https://github.com/danielrp90/PantryDB/pull/23)) runs on pushes and
  PRs to `main`: backend `pytest` (Python 3.11), frontend `npm run typecheck`,
  `npm test`, and `npm run build` (Node 22), and
  `docker compose --env-file .env.example config --quiet`.
- Run the LLM adapter tests from the repo root: `python -m unittest tests.test_LlmApi`.
- Use the [acceptance test plan](docs/acceptance-test-plan.md) for manual workflow checks.
- Update this file as architectural decisions evolve. Keep proposed and
  implemented behavior distinct.
