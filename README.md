# PantryDB

PantryDB is a local app for tracking pantry inventory, shopping, and planning
meals. The Docker Compose stack runs FastAPI, PostgreSQL, and the React
frontend served via nginx. It requires no paid services.

## Documentation

- [AGENTS.md](AGENTS.md) — rebuild purpose, constraints, ownership, and legacy codebase map.
- [System Design](docs/system-design.md) — architecture, data flow, and component design.
- [Deployment & Configuration](docs/deployment.md) — environment variables, secrets, and local deployment guidance.

## Run locally

Install Docker Engine or Docker Desktop with the Docker Compose plugin, then run:

```sh
cp .env.example .env
# Replace CHANGE_ME placeholders in .env (e.g. JWT_SECRET=$(openssl rand -hex 32)).
# For local development without Google OAuth, also set DEV_AUTH_ENABLED=true.
docker compose up -d --build --wait
```

- Open [http://localhost:3000/](http://localhost:3000/) for the React app
  and its [same-origin Swagger UI](http://localhost:3000/api/docs).
- For separate frontend development, use
  [http://localhost:8000/docs](http://localhost:8000/docs) and
  [http://localhost:8000/openapi.json](http://localhost:8000/openapi.json).
- Check the database connection through [API health](http://localhost:3000/api/health).
  The backend applies Alembic migrations before it starts serving requests.

Both published ports are bound to loopback. PostgreSQL is only available
inside Compose, and its `pgdata` volume persists across `docker compose down`.
The root-level SQL Server prototype remains in the repository; Compose starts
with a new PostgreSQL database and does not automatically import legacy data.

## Review your cart

The React, TypeScript, and Vite app ([PR #11](https://github.com/danielrp90/PantryDB/pull/11))
is built with `node:22-alpine` and served by `nginx:alpine`, which proxies
`/api/`. After signing in, use the **Decisions** (default), **Grocery**,
**Pantry**, **Recipes**, **Meal Planner**, and **Settings** tabs.

**Cart Decisions** queues items missing a price or product link and items
sent via **Review for Cart**. It queries `POST /api/products/search` and
`POST /api/suggestions/items`; enter the price and size manually if the
integrations return nothing or are unavailable. Approval saves pricing and
category via `PATCH /api/grocery/{id}`; approvals and skips are stored locally
in the browser per account. **Mark Purchased** moves the item to Pantry via
`POST /api/grocery/{id}/check`. No store orders are placed.

[PR #12](https://github.com/danielrp90/PantryDB/pull/12) narrowed Vite's dev
proxy to `/api/`, added a warning before deleting a recipe with
scheduled meals, and made the app clear stale cart decisions and quotes when an item's
normalized name changes.

## Consume the API

`DEV_AUTH_ENABLED` defaults to `false` so deployments are safe by default. For
local testing without Google OAuth, set `DEV_AUTH_ENABLED=true` in `.env`, then
run `POST /api/auth/dev-login` in Swagger and call other endpoints in the same
browser. For example, from a different allowed local frontend origin:

```js
await fetch('http://localhost:8000/api/auth/dev-login', {
  method: 'POST', credentials: 'include',
});
const pantry = await fetch('http://localhost:8000/api/pantry', {
  credentials: 'include',
}).then(response => response.json());
```

The API uses an HTTP-only session cookie, not a JavaScript token. Send
`credentials: 'include'` for cross-origin requests. Use `localhost` consistently
in both URLs so the browser considers them same-site. `CORS_ORIGINS` is a
comma-separated list of explicit origins; the defaults allow ports 3000, 5173,
and 8000 on localhost. If using the nginx frontend's `/api/` proxy, use relative URLs.

The OpenAPI schema documents pantry and grocery CRUD, bidirectional check-off
transfers, grocery summaries, recipe search and scoring, meal planning, and
hooks for the separately developed integrations. Exact decimal values such
as quantities and prices are returned as strings. To schedule a recipe, save
it with `POST /api/recipes`, then send its ID and date to `POST /api/meal-plans`.
`GET /api/meal-plans/export.ics` downloads an iCalendar file for manual import.

## Google Sign-In and integration status

Create a Google OAuth web client and add your frontend's local origin(s)
to Authorized JavaScript Origins. In the ignored `.env` file, set
`GOOGLE_CLIENT_ID`, replace the example `JWT_SECRET` with the result of
`openssl rand -hex 32`, and set `DEV_AUTH_ENABLED=false` if you don't want the
shared demo account. Restart with `docker compose up -d`.
The frontend can obtain its client ID from `GET /api/auth/config` and submit
the Google Identity Services ID token as `{"credential":"…"}` to
`POST /api/auth/google`. A PantryDB sign-in does not authorize Keep or Calendar.

- **Grocery catalogs:** `DEFAULT_GROCERY_PROVIDER=azure_standard` selects the
  default; accounts can select Kroger in **Settings** or via
  `PUT /api/settings/grocery-provider`.
  [PR #4](https://github.com/danielrp90/PantryDB/pull/4) added opt-in live
  Azure Standard lookups (`AZURE_STANDARD_ENABLED=true`, no credentials)
  and optional Kroger lookups. See the
  [provider setup](docs/deployment.md#grocery-catalogs).
- **Recipes:** Daniel chose [TheMealDB](https://www.themealdb.com/) (free,
  public key `1`) to replace AllRecipes (blocked; paid API only).
  [PR #7](https://github.com/danielrp90/PantryDB/pull/7) added the adapter,
  but the stack searches saved recipes only by default. With
  [`THEMEALDB_ENABLED=true`](docs/deployment.md#external-recipe-search),
  `GET /api/recipes/search?q=...` combines matching saved recipes with
  TheMealDB results for nonblank queries and falls back to saved recipes
  with a warning if TheMealDB is unavailable.
- **Suggestions:** [PR #5](https://github.com/danielrp90/PantryDB/pull/5) added
  optional local Ollama. Set `LLM_PROVIDER=ollama` and run
  `docker compose --profile llm up -d --build`. The one-shot `ollama-init`
  downloads `llama3.2` if needed and preloads it into memory. A blank
  `LLM_PROVIDER` uses the offline stub even if the profile is running. Authenticated
  `POST /api/suggestions/{meals,searches,items}` calls do not change lists or
  carts. [PR #14](https://github.com/danielrp90/PantryDB/pull/14) increased
  the default request timeout to 180 seconds; set `LLM_TIMEOUT` in seconds
  to override it. See [Ollama setup](docs/deployment.md#optional-local-ollama-suggestions).
- **Google Keep:** The adapter remains unconfigured. Manual lists, saved
  recipes, meal planning, and iCalendar export work without external adapters.

## Tests

From the repository root, using Python 3.11 or newer:

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r backend/requirements.txt -r backend/requirements-dev.txt
(cd backend && python -m pytest)
python -m unittest tests.test_LlmApi
python -m pip install gkeepapi==0.17.1  # only for the unchanged prototype
python3 -m unittest tests.test_GoogleKeepApi
```

The unchanged prototype suite currently has one known failure on `main`:
it calls `GoogleKeep.get_grocery_list()`, which no longer exists.
