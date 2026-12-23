# PantryDB system design

## Purpose and constraints

PantryDB helps a household track what it has, shop for what it is running low on, and decide what to cook with what is already in the pantry. Daniel keeps his grocery list in Google Assistant / Google Keep. Being on that list means an item is low or out. Checking it off or buying it through Azure Standard, Kroger, or manually puts it into pantry inventory. PantryDB uses that inventory to suggest meals and can send missing ingredients back to the grocery list.

The budget is **$0**: use free/open-source images and dependencies and free service tiers only. Run the rebuild locally with Docker Compose; no paid hosting. Rattle was considered and rejected.

## Target architecture: three containers

This is the design for the rebuild, not a description of what runs on `main` today. The browser and external services are outside the three-container stack.

```mermaid
flowchart LR
    browser[Household browser]
    google[Google Sign-In]
    keep[Google Keep]
    stores[Azure Standard and optional Kroger]
    recipes[Recipe sources and zero-cost LLM]
    calendar[Google Calendar API v3]

    subgraph compose[Local Docker Compose]
        frontend[frontend: React, TypeScript, Vite]
        backend[backend: FastAPI]
        db[(db: PostgreSQL)]
        backend -->|Read and write| db
    end

    browser -->|Load single-page app| frontend
    browser -->|REST API| backend
    browser -->|Sign in| google
    backend -->|Verify identity| google
    backend <-->|Sync lists| keep
    backend -->|Look up products| stores
    backend -->|Search and suggest meals| recipes
    backend -->|Export events| calendar
```

| Service | Responsibility | Bot ownership |
| --- | --- | --- |
| `frontend` | React, TypeScript, and Vite single-page app. Develop with a free `node` image; serve the built assets with a lightweight image such as `nginx:alpine`. The browser calls the backend API. | Robin: frontend and user workflow. |
| `backend` | FastAPI REST API on Python 3.11+: app authentication, workflow rules, database access, and integration adapters. | Product Engineer: API, authentication, business rules, database access, and Compose. Ken: Azure Standard, Kroger, recipe sources, a zero-cost LLM for suggestions and search, and scheduled or on-demand Keep sync. |
| `db` | `postgres:16-alpine` with a persistent volume. Manage schema changes with Alembic migrations. | Product Engineer: PostgreSQL and migrations. |

QA Engineer tests PRs against the acceptance plan. Technical Writer maintains documentation for users and contributors, including the README, deployment and configuration guidance, and this design page.

## Core workflows and data flows

```mermaid
flowchart LR
    keep[Google Keep lists] <-->|Timestamp-based sync| lists[PantryDB list workflows]
    lists <--> grocery[Grocery list: low or out]
    lists <--> pantry[Pantry inventory: on hand]
    grocery -->|Check off as bought| pantry
    purchase[Azure Standard, Kroger, or manual purchase] --> pantry
    pantry -->|Check off as used up| grocery
    pantry -->|Match normalized ingredients| finder[Recipe finder]
    finder -->|Select a scored recipe| plan[Weekly meal plan]
    plan -->|Add missing ingredients| grocery
    plan -->|Export scheduled meals| calendar[Google Calendar]
```

### Grocery, pantry, and Keep sync

Checking off a grocery item moves it out of the active grocery list and into the pantry. Checking off a pantry item as used up moves it back to the grocery list. Group list entries by category, keep quantities and pricing details where available, and estimate the grocery total from item prices multiplied by quantities.

Sync `Grocery List`, `Pantry List`, and `MealPlannerMains` in both directions. Compare changes using timestamps and track each user's list mappings and last successful sync in `sync_state`, so repeated syncs with no edits do not duplicate items or overwrite newer changes. Apply the same grocery and pantry transitions to check-offs from Keep. Verify a supported way to access personal Keep accounts before implementing the adapter. Alexa lists are out of scope.

### Product enrichment

The backend uses a pluggable `GroceryProvider` interface. Azure Standard is the default provider (`api.azurestandard.com`); Kroger is optional. Verify Azure Standard's endpoint paths, access requirements, and available fields before implementing its adapter.

Look up the provider's product ID, category, description, price, package size, unit price, and stock status. Filter out low-stock and out-of-stock matches and prefer the lowest nonzero unit price. Grocery and pantry items remain usable without a catalog match, including items entered manually.

### Recipe finder and meal planner

Search recipe sources and use a zero-cost LLM for suggestions and search. Normalize ingredient names to a canonical lowercase `simple_id`, then compare recipes with the user's current pantry inventory. For each recipe, show the found and missing ingredients and the score: `found / total`, or `0` for a recipe with no ingredients.

Pick a scored recipe and schedule it for a day in the weekly plan. Add only its missing ingredients to the user's grocery list. Export scheduled meals as events through Google Calendar API v3 using separately authorized access to the target calendar.

## Authentication and security boundaries

- **PantryDB account:** Google Sign-In uses OAuth 2.0 / OpenID Connect. FastAPI verifies the Google identity, maps it to a local `users` record, and manages an app session or JWT. The backend scopes reads and writes of account-owned records by the authenticated `user_id`.
- **Google Keep:** PantryDB sign-in grants no Keep access. Authorize sync separately once supported access for personal Keep accounts is verified. The prototype's `gkeepapi` login is not the app's sign-in mechanism.
- **Google Calendar:** PantryDB sign-in grants no Calendar access. Export uses separately authorized OAuth or a service account with write access to the target calendar.

## Target data model: PostgreSQL

This is a logical model, not an Alembic migration schema. The legacy mapping describes the workflows that move to PostgreSQL; it does not prescribe a row-for-row migration.

```mermaid
erDiagram
    users ||..o{ pantry_items : owns
    users ||..o{ grocery_items : owns
    users ||..o{ sync_state : tracks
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
| `recipes` | Recipe name, source, URL, and normalized ingredients. Calculate scores against the requesting user's current inventory. | Recipe details from the `MealPlannerOptions` workflow; pantry scores are computed rather than shared across users. |
| `meal_plans` | Per-user recipe selections and scheduled dates. | Builds on the `MealPlannerMains` ingredient list and `MealPlannerOptions` recipe suggestions. Neither is a weekly schedule. |

## Current state vs. target state

The current code is a root-level Python prototype backed by SQL Server, not the Compose stack. Its scripts map to these target responsibilities:

| Legacy file(s) | Current role | Target replacement |
| --- | --- | --- |
| `PantryUpdater.py` | Keep list sync, product enrichment, and grocery totals. | FastAPI list workflow, Keep sync, and product enrichment services. |
| `DbApi.py` | SQL Server table operations using `pyodbc` and Windows `Trusted_Connection`. | PostgreSQL data access scoped by account and Alembic migrations. |
| `GoogleKeepApi.py` | `gkeepapi` login and checklist wrapper. | Separately authorized Keep adapter, subject to supported personal-account access. |
| `KrogerApi.py` | Kroger catalog lookup and product selection. | Optional Kroger adapter behind `GroceryProvider`, alongside the default Azure Standard adapter. |
| `RecipeFinder.py`, `AllRecipesApi.py`, `RecipeFinder_MealDBApi.py` | Allrecipes lookup and pantry scoring, plus a separate TheMealDB experiment. | Backend recipe search, normalization, and pantry scoring. |
| `MealPlanner.py`, `MealPickerGUI.py` | Incomplete ingredient/recipe workflow and a Tkinter demo with hard-coded options. | FastAPI weekly planning and React meal picker. |
| `GoogleCalendarAPI.py` | Standalone service-account Calendar wrapper, not connected to the meal picker. | Calendar export from the saved weekly plan. |
| `Utility.py` | Configuration, HTTP, and package-size helpers. | Backend settings and utilities used by the integration adapters. |

## Related documentation

- [Repository purpose, ownership, and development guidelines](../AGENTS.md)
- [Rebuild acceptance test plan](acceptance-test-plan.md)
