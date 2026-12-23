# PantryDB: purpose and system design

## Purpose & Constraints

PantryDB is a personal web app for managing household pantry inventory and
grocery lists, finding recipes based on what's on hand, and planning meals.
Keep it simple, usable, and easy to maintain. The budget is strictly $0:
use free/open-source container images and free tiers only. Run locally with
Docker Compose until the rebuild is finished; no paid hosting. Rattle was
considered and rejected.

## Target Architecture (3 Containers)

The local Compose stack is implemented. The React frontend is being developed
separately; this repository currently has an nginx placeholder that also
proxies API requests and documentation.

The backend implements Google Sign-In and the local workflows. Grocery
catalogs, external recipe search, Google Keep, and zero-cost LLM suggestions
are separate adapter work with [typed contracts](backend/INTEGRATIONS.md)
and offline stubs here. Direct Google Calendar export remains a target;
the implemented calendar export is an iCalendar download.

| Service | Owner | Responsibility |
| --- | --- | --- |
| `frontend` | Robin (Bot) | User workflow and React, TypeScript, and Vite single-page app. Currently `nginx:alpine` serves a minimal placeholder and proxies the backend API. |
| `backend` | Product Engineer (Bot) (FastAPI backend & compose); Ken (Bot) (integrations) | Product Engineer owns the FastAPI REST API on Python 3.11+, authentication, application rules, database access, and Docker Compose. Ken owns the Kroger, Azure Standard, and recipe integrations, a zero-cost LLM for suggestions and search, and scheduled or on-demand Google Keep sync. |
| `db` | Product Engineer (Bot) | PostgreSQL using the official `postgres:16-alpine` image and a persistent volume. Replaces SQL Server and its legacy `pyodbc` / Windows `Trusted_Connection` setup. Manage schema changes with migrations, such as Alembic. |

Use `docker-compose.yml` to run the three services locally. Put local environment
variables in `.env` and add that file to Git's ignore rules when setting up Compose.

## Authentication & Accounts

Use Google Sign-In (OAuth 2.0 / OpenID Connect) for PantryDB accounts. The
backend verifies the Google identity, maps it to a local user, and manages
the app session or JWT. Scope account-owned records and queries by `user_id`.
Signing in to PantryDB does not grant access to Google Keep or Google
Calendar; configure and authorize those integrations separately.

## Core Features & Workflows

- **Pantry & Grocery Lists:** Being on the grocery list means an item is low
  or out. Items become pantry inventory when checked off the grocery list or
  purchased via Azure Standard, Kroger, or manually. Manage quantities,
  categories, prices, package sizes, and unit prices (price per size), and
  estimate the grocery total from item prices and quantities.
- **Google Assistant / Google Keep Sync:** Daniel's grocery list lives in
  Google Assistant / Google Keep. Sync `Grocery List`, `Pantry List`, and
  `MealPlannerMains` bidirectionally, using timestamps to detect changes.
  Checking off a grocery item moves it to the pantry; checking off a pantry
  item moves it to the grocery list. Group list entries by category. Alexa
  lists are not needed. The legacy wrapper is not PantryDB's sign-in flow;
  verify supported access for personal Keep accounts before implementing sync.
- **Product Enrichment:** Use a pluggable `GroceryProvider` interface to
  look up product ID, category, description, price, package size, unit price,
  and stock status. Filter out low-stock and out-of-stock matches and prefer
  the lowest nonzero unit price. List items remain usable without a match.
  [Azure Standard](https://www.azurestandard.com/) is the default provider;
  its public API host is `api.azurestandard.com`. Verify endpoint paths,
  access requirements, and available fields before implementing the adapter.
  Keep Kroger as an optional secondary adapter.
- **Recipe Finder:** Search recipes, normalize ingredient names to a
  canonical lowercase `simple_id`, and score against current pantry
  inventory as `found / total` (zero for recipes with no ingredients).
  Show found and missing ingredients alongside the score.
- **Meal Picker & Planner:** Suggest meals from current pantry inventory,
  pick from scored recipe options, schedule meals for the week, and add
  missing ingredients to the grocery list.
- **Google Calendar Export:** Export scheduled meals as events to the user's
  calendar through Google Calendar API v3. Use separately authorized OAuth
  or a service account with write access to the target calendar.

## Data Model (PostgreSQL)

The Alembic schema defines these tables, replacing the workflows backed by `PantryList`,
`GroceryList`, `ListUpdates`, `MealPlannerMains`, and `MealPlannerOptions`
in SQL Server. Legacy rows are not imported automatically.

| Table | Stores |
| --- | --- |
| `users` | Local account ID and the associated Google identity. |
| `pantry_items` | Per-user inventory entries with `simple_id`, quantity, category, and optional product reference. |
| `grocery_items` | Per-user shopping entries with `simple_id`, quantity, category, and optional product reference for pricing. |
| `products` | Enrichment cache keyed by provider and provider product ID; holds category, description, price, package size, unit price, and stock status. |
| `sync_state` | Per-user Keep list mapping and last successful sync timestamps. |
| `recipes` | Recipe names, sources, URLs, and normalized ingredients. Pantry scores depend on the requesting user's current inventory. |
| `meal_plans` | Per-user recipe selections and scheduled dates for the weekly plan. |

## Legacy Codebase Map

These root-level files and tests belong to the pre-rebuild Python prototype:

- `PantryUpdater.py`: Keep list sync, product enrichment, and grocery totals.
- `DbApi.py`: SQL Server connection and table operations.
- `GoogleKeepApi.py`: Legacy `gkeepapi` login and checklist wrapper.
- `KrogerApi.py`: Kroger catalog lookup and product selection.
- `RecipeFinder.py` and `AllRecipesApi.py`: Allrecipes lookup, ingredient
  normalization, and pantry scoring; `RecipeFinder_MealDBApi.py` is a separate
  TheMealDB experiment.
- `MealPlanner.py`: Incomplete main-ingredient and recipe-option workflow.
- `MealPickerGUI.py`: Tkinter demo that uses hard-coded recipe options.
- `GoogleCalendarAPI.py`: Standalone service-account Calendar wrapper, not
  wired to the meal picker.
- `Utility.py`: Configuration, HTTP, and package-size helpers.
- `tests/`: Prototype tests. `config.ini` is tracked despite an ignore rule;
  do not put real credentials or tokens in it.

## Agent & Development Guidelines

- Keep secrets out of Git. Never commit `.env`, `credentials.json`,
  service-account keys, or tokens in `config.ini`.
- Use free/open-source dependencies and images only.
- Run the existing mocked Keep unit suite from the repo root:
  `python3 -m unittest tests.test_GoogleKeepApi`.
- QA Engineer (Bot) tests PRs against [PR #2](https://github.com/danielrp90/PantryDB/pull/2).
- Update this file as architectural decisions evolve. Keep proposed and
  implemented behavior distinct.
