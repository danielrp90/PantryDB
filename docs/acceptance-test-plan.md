# PantryDB Rebuild — End-to-End Acceptance Test Plan

This plan defines the browser-driven acceptance checks for the PantryDB rebuild (`frontend` React/Vite + `backend` FastAPI + `db` `postgres:16-alpine` via `docker compose`). All testing uses free/$0 tooling only.

## How to Run Against Partial PRs

Each case tags its **PR Area** and **Credentials** requirement so contributors can test the workflows relevant to a PR:

- **`fakes`**: Runnable offline with seeded data or stubbed/mocked external adapters (no external credentials required).
- **`live`**: Uses real provider access; some services need credentials. Store them in the app or local `.env`, never in Git. Skip or run with fakes when testing without live access.

| PR Scope | Cases to Run |
| --- | --- |
| Infra / Compose / DB migrations | AT-1 |
| Backend-only (API / data model) | Relevant case(s) via API / Swagger (`fakes`) |
| Frontend-only (UI / workflow) | AT-2 through AT-6, AT-9, AT-10 in browser (`fakes`) |
| Integration PR (Google / Azure Standard / Kroger) | Relevant case(s) in AT-2, AT-7, AT-8, AT-12 (`fakes`, then `live` when creds are available) |
| Full-stack / Release check | AT-1 through AT-12 in browser |

---

## Acceptance Test Cases

### AT-1: Local stack boot & Postgres persistence
- **Flow / PR Area:** Infrastructure (`docker-compose.yml`, `frontend`, `backend`, `db`)
- **Credentials:** `fakes`
- **Steps:**
  1. Run `./setup.sh` from the repo root to generate `.env` and enable local demo sign-in. If you decline the wizard's Compose launch, run `docker compose up --build` afterward.
  2. Open the frontend URL in the browser and hit the backend health endpoint.
  3. Create a grocery or pantry item, restart the containers (`docker compose restart`), and reload the page.
- **Expected Result:** All three containers start cleanly using free images, DB migrations apply without error, the frontend loads and talks to FastAPI, and the created item persists in PostgreSQL across restarts.

### AT-2: Google Sign-In & per-user data isolation
- **Flow / PR Area:** Accounts & Auth (`frontend` + `backend`, `users`)
- **Credentials:** `live` (real Google OAuth 2.0 / OIDC) or `fakes` (stubbed OIDC/JWT for partial PRs)
- **Steps:**
  1. Visit the app while signed out and attempt to view pantry or grocery lists.
  2. Complete Google Sign-In as User A and add a grocery item.
  3. Sign out, sign in as User B, and view the grocery and pantry lists.
- **Expected Result:** Unauthenticated access to user records is blocked. User A's Google identity maps to a local `users` record and active session/JWT. User B cannot see User A's items (all records scoped by `user_id`). Signing in does not authorize Google Tasks or Google Keep.

### AT-3: Grocery list — add low/out item & estimate total
- **Flow / PR Area:** Grocery List (`frontend` + `backend`, `grocery_items`)
- **Credentials:** `fakes`
- **Steps:**
  1. Open the Grocery List view (items here represent low or out-of-stock household items).
  2. Add two items with quantities, categories, and prices (or enriched product references).
- **Expected Result:** Items appear grouped by category with quantity, price, package size, and unit price where available. The estimated grocery total equals the sum of item prices × quantities.

### AT-4: Check off grocery item → moves to Pantry inventory
- **Flow / PR Area:** Grocery → Pantry transition (`frontend` + `backend`, `grocery_items` → `pantry_items`)
- **Credentials:** `fakes`
- **Steps:**
  1. From the Grocery List, check off an item as bought.
  2. Open the Pantry Inventory view.
- **Expected Result:** The item is removed from the active Grocery List and appears in `pantry_items` with its normalized `simple_id`, quantity, and category.

### AT-5: Check off pantry item → moves back to Grocery List
- **Flow / PR Area:** Pantry → Grocery transition (`frontend` + `backend`, `pantry_items` → `grocery_items`)
- **Credentials:** `fakes`
- **Steps:**
  1. From Pantry Inventory, mark an item as used / out of stock (check it off).
  2. Open the Grocery List view.
- **Expected Result:** The item leaves Pantry Inventory and appears on the Grocery List as low/out.

### AT-6: Manual purchase / direct pantry entry (no store match)
- **Flow / PR Area:** Manual Pantry Entry (`frontend` + `backend`, `pantry_items`)
- **Credentials:** `fakes`
- **Steps:**
  1. Add a purchased item directly to Pantry Inventory manually without selecting a store product.
  2. Refresh the page and open Recipe Finder.
- **Expected Result:** The item saves cleanly without a `products` reference, persists across reloads, and participates in recipe matching via its normalized `simple_id`.

### AT-7: Product enrichment — Azure Standard (default) & Kroger (secondary)
- **Flow / PR Area:** Store Enrichment (`backend` `GroceryProvider` + `frontend`, `products`)
- **Credentials:** `fakes` (stubbed provider responses) and `live` (`api.azurestandard.com` / Kroger API)
- **Steps:**
  1. Add or purchase an item and run product enrichment using the default Azure Standard adapter.
  2. Repeat using the optional Kroger adapter.
  3. Test an item whose catalog results include out-of-stock/low-stock matches and multiple in-stock sizes, plus an item with no catalog match.
- **Expected Result:** In-stock matches populate `products` (product ID, category, description, price, package size, unit price, stock status). Low-stock and out-of-stock matches are filtered out, the lowest nonzero unit price is preferred, and unmatched items remain usable on lists.

### AT-8: Optional Google Keep bidirectional sync
- **Flow / PR Area:** Google Keep Sync (`backend` + `frontend` sync trigger, `sync_state`)
- **Credentials:** `fakes` (mocked Keep client) and `live` (real Google Keep credentials)
- **Steps:**
  1. Add an item to the configured Google Keep grocery checklist and choose **Sync now** under **Settings → Setup Checklist → Google Keep**.
  2. Check off an item in PantryDB and trigger sync again.
  3. Verify `Grocery List`, `Pantry List`, and `MealPlannerMains` after repeated syncs with no new edits.
- **Expected Result:** Keep additions appear in PantryDB's Grocery List; PantryDB check-offs reflect back in Keep. Timestamps in `sync_state` prevent duplicate entries and avoid overwriting newer changes.

### AT-9: Recipe suggestions & pantry scoring
- **Flow / PR Area:** Recipe Finder (`frontend` + `backend`, `recipes` + `pantry_items`)
- **Credentials:** `fakes`
- **Steps:**
  1. Ensure Pantry Inventory contains a known set of ingredients (including mixed-case names).
  2. Open Recipe Finder and search for recipes.
- **Expected Result:** Ingredient names normalize to lowercase `simple_id`. Each recipe displays its pantry match score (`found / total`, or `0` if a recipe has no ingredients) along with the lists of found and missing ingredients.

### AT-10: Meal picker, weekly plan & missing ingredients to grocery list
- **Flow / PR Area:** Meal Planner (`frontend` + `backend`, `meal_plans` + `grocery_items`)
- **Credentials:** `fakes`
- **Steps:**
  1. Select a suggested recipe from Recipe Finder and schedule it on a day in the weekly meal plan.
  2. Trigger "Add missing ingredients to Grocery List".
- **Expected Result:** The meal is saved in `meal_plans` for the scheduled date, and only the recipe's missing ingredients are added to the user's Grocery List.

### AT-11: Calendar file export
- **Flow / PR Area:** Calendar export (`backend` + `frontend`, iCalendar)
- **Credentials:** `fakes` (no external calendar credentials)
- **Steps:**
  1. With at least one meal scheduled, choose **Export .ics** in **Meal Planner**.
  2. Open the downloaded file in a calendar app or inspect it for the scheduled dates.
- **Expected Result:** The file includes an all-day event for each scheduled meal. PantryDB does not write to an external calendar.

### AT-12: Recommended Google Tasks list sync
- **Flow / PR Area:** Google Tasks Sync (`backend` + `frontend`, `google_tasks_connections`)
- **Credentials:** `fakes` (mocked Tasks/OAuth) or `live` ([Google Tasks setup](deployment.md#google-tasks-recommended-list-sync))
- **Steps:**
  1. Connect Google Tasks, load lists, and save a test list in **Settings → Google Tasks**.
  2. Create an open task there and run **Sync now** in PantryDB. Complete the task in Google Tasks and sync again.
  3. Reopen the task in Google Tasks and sync, then run another sync without changing anything.
- **Expected Result:** The open task appears in Grocery, completion moves it to Pantry, and reopening moves it back to Grocery. Repeated syncs do not duplicate it.
