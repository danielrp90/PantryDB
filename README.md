# PantryDB

PantryDB is a local app for tracking pantry inventory, shopping, and planning
meals. The Docker Compose stack runs FastAPI, PostgreSQL, and the React
frontend served via nginx. It requires no paid services.

## Documentation

- [AGENTS.md](AGENTS.md) — project purpose, architecture, and development guidelines.
- [System Design](docs/system-design.md) — architecture, data flow, and component design.
- [Deployment & Configuration](docs/deployment.md) — environment variables, secrets, and local deployment guidance.
- [Free-tier configuration](docs/free-tier-configuration.md) — $0 Oracle Cloud and Tailscale hosting, Google Sign-In, backups and recovery, providers, and CI.
- [Contributing](CONTRIBUTING.md) and [Security](SECURITY.md) — how to contribute and report vulnerabilities privately.

## Run locally

`./setup.sh` is the single entry point for local setup. Install Git, Python 3.10+
and Docker Engine or Docker Desktop with the Docker Compose plugin, then run:

```sh
git clone https://github.com/danielrp90/PantryDB.git
cd PantryDB
./setup.sh
```

The wizard generates local secrets, writes a private `.env`, walks through
sign-in and optional integrations (including `scripts/keep_token_helper.py` for
Google Keep master tokens), and offers to start Docker Compose (`--profile llm`
when Ollama is enabled). Run it again to update choices without changing
existing secrets, or pass `--rotate-secrets` to regenerate them.

- Open [http://localhost:3000/](http://localhost:3000/) for the React app
  and its [same-origin Swagger UI](http://localhost:3000/api/docs).
- For a local demo without Google, leave the OAuth client ID blank and accept
  the demo sign-in prompt. To set up Google Sign-In in the browser instead,
  leave both Google and demo sign-in unconfigured. Use the first-run form
  at localhost and sign in before making the app reachable to anyone else. See
  [browser setup and credential management](docs/deployment.md#browser-setup-and-credential-management).
- After signing in, open **Settings → Setup Checklist** to verify database and
  sign-in readiness (`GET /api/setup/status`) and run live **Test connection**
  probes (`POST /api/setup/test/{provider}`) for configured integrations.
- To run Vite alongside Compose, use Node 22 and run `npm ci`, then
  `npm run dev -- --port 5173`, from `frontend/`. Vite proxies `/api/`
  through the Compose frontend on port 3000.
- Check the database connection through [API health](http://localhost:3000/api/health).
  The backend applies Alembic migrations before it starts serving requests.

Only the frontend proxy publishes a host port, bound to loopback. FastAPI
and PostgreSQL are available only on the Compose network. The PostgreSQL
`pgdata` volume persists across `docker compose down`.
Compose starts with a new PostgreSQL database and does not automatically
import data from the former SQL Server prototype.

## Review your cart

The React, TypeScript, and Vite app ([PR #11](https://github.com/danielrp90/PantryDB/pull/11))
is built with `node:22-alpine` and served by `nginx:alpine`, which proxies
`/api/`. After signing in, use the **Decisions** (default), **Grocery**,
**Pantry**, **Recipes**, **Shopping**, and **Settings** tabs.

**Cart Decisions** queues items missing a price or product link and items
sent via **Review for Cart**. It queries `POST /api/products/search` and
`POST /api/suggestions/items`; enter the price and size manually if the
integrations return nothing or are unavailable. Approval saves pricing and
category via `PATCH /api/grocery/{id}`; approvals and skips are stored locally
in the browser per account. **Mark Purchased** moves the item to Pantry via
`POST /api/grocery/{id}/check`. No store orders are placed.

**Shopping** groups approved groceries into Azure Standard, Kroger, and Whole
Foods carts with estimated subtotals and store links. Review unassigned items
in Decisions or preview a Walmart cart link and see which groceries Walmart
could not match or include.

[PR #12](https://github.com/danielrp90/PantryDB/pull/12) narrowed Vite's dev
proxy to `/api/`, added a warning before deleting a recipe with
scheduled meals, and made the app clear stale cart decisions and quotes when an item's
normalized name changes.

## Consume the API

`DEV_AUTH_ENABLED` defaults to `false` so deployments are safe by default. For
local testing without Google OAuth, set `DEV_AUTH_ENABLED=true` in `.env`, then
apply the change with `docker compose up -d`. Demo sign-in requires a local
HTTP setup without Google Sign-In. Run `POST /api/auth/dev-login` in Swagger
and call other endpoints in the same browser. For example, from the Compose frontend:

```js
await fetch('/api/auth/dev-login', { method: 'POST' });
const pantry = await fetch('/api/pantry').then(response => response.json());
```

The API uses an HTTP-only session cookie, not a JavaScript token. Send
`credentials: 'include'` for cross-origin requests. Use `localhost` consistently
in both URLs so the browser considers them same-site. `CORS_ORIGINS` is a
comma-separated list of explicit origins; the defaults allow localhost on
ports 80, 3000, and 5173. Use relative URLs with the frontend's `/api/` proxy.

The OpenAPI schema documents pantry and grocery CRUD, bidirectional check-off
transfers, grocery summaries, recipe search and scoring, meal planning, and
hooks for the separately developed integrations. Exact decimal values such
as quantities and prices are returned as strings. To schedule a recipe, save
it with `POST /api/recipes`, then send its ID and date to `POST /api/meal-plans`.
`GET /api/meal-plans/export.ics` downloads an iCalendar file for manual import.

## Google Sign-In and integration status

Run `./setup.sh` to configure Google Sign-In, optional email allowlists, and
integrations. The frontend reads runtime settings from `GET /api/config` (the
backend also retains `GET /api/auth/config` as a two-field sign-in endpoint)
and submits the Google Identity Services ID token as `{"credential":"…"}` to
`POST /api/auth/google`. Signing in does not authorize Google Tasks, Keep, or Calendar.

In **Settings → Setup Checklist**, `GET /api/setup/status` reports database,
sign-in, and provider configuration locally. Google Sign-In's **Test connection**
button refreshes `GET /api/setup/status` without contacting Google, while the
provider **Test connection** buttons call `POST /api/setup/test/{provider}`
to run bounded 5-second live probes against configured providers
(`google_tasks`, `azure_standard`, `kroger`, `whole_foods`, `themealdb`,
`ollama`, and `keep`).
The Google Tasks probe checks the OAuth client credentials, not your
account's authorization or sync.

- **Google Tasks (recommended):** Enable the Google Tasks API and configure
  OAuth with the same Google Web client as sign-in. In **Settings → Setup
  Checklist**, save the client secret and enable Google Tasks; in **Settings →
  Google Tasks**, connect your Google account, select one grocery list, and
  choose **Sync now**. See [Google Tasks setup](docs/deployment.md#google-tasks-recommended-list-sync).
- **Grocery catalogs:** `DEFAULT_GROCERY_PROVIDER=azure_standard` selects the
  default; accounts can select Kroger in **Settings** or via
  `PUT /api/settings/grocery-provider`.
  [PR #4](https://github.com/danielrp90/PantryDB/pull/4) added opt-in live
  Azure Standard lookups (`AZURE_STANDARD_ENABLED=true`, no credentials)
  and optional Kroger lookups. Whole Foods lookups and product links turn
  on once a store ID is set. See the
  [provider setup](docs/deployment.md#grocery-catalogs).
- **Recipes:** [TheMealDB](https://www.themealdb.com/) provides optional
  recipe search. The default key `1` is for development and education.
  Setup enables it by default. With
  [`THEMEALDB_ENABLED=true`](docs/deployment.md#external-recipe-search),
  `GET /api/recipes/search?q=...` combines matching saved recipes with
  TheMealDB results for nonblank queries and falls back to saved recipes
  with a warning if TheMealDB is unavailable.
- **Suggestions:** [PR #5](https://github.com/danielrp90/PantryDB/pull/5) added
  optional local Ollama. Set `LLM_PROVIDER=ollama` and run
  `docker compose --profile llm up -d --build`. The one-shot `ollama-init`
  downloads `llama3.2` if needed and preloads it into memory. A blank
  `LLM_PROVIDER` uses the offline stub unless Ollama is enabled in Settings.
  Authenticated `POST /api/suggestions/{meals,searches,items}` calls do not change lists or
  carts. [PR #14](https://github.com/danielrp90/PantryDB/pull/14) increased
  the default request timeout to 180 seconds; set `LLM_TIMEOUT` in seconds
  to override it. See [Ollama setup](docs/deployment.md#optional-local-ollama-suggestions)
  or [OpenAI-compatible providers](docs/deployment.md#optional-openai-compatible-suggestions).
- **Google Keep (optional):** Keep uses a separate master token through an
  unofficial integration. Configure it in **Settings → Setup Checklist** or
  with `./setup.sh`; the setup API also supports exchanging a short-lived
  token at `POST /api/setup/keep/exchange`. See
  [Google Keep setup](docs/deployment.md#google-keep-optional-list-sync).

Manual lists, saved recipes, meal planning, and iCalendar export work
without external adapters.

## Tests and CI

GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs on
pushes and pull requests to `main`:

- **Backend tests:** Python 3.11, `python -m pytest` in `backend/`.
- **Frontend checks:** Node 22, `npm ci`, `npm run typecheck`, `npm test`, and
  `npm run build` in `frontend/`.
- **Docker Compose config:** `docker compose --env-file .env.example config --quiet`.

To run the checks locally from the repository root (Python 3.11+ and Node 22):

```sh
python3 -m venv .venv
. .venv/bin/activate
python -m pip install -r backend/requirements.txt -r backend/requirements-dev.txt
(cd backend && python -m pytest)
(cd frontend && npm ci && npm run typecheck && npm test && npm run build)
docker compose --env-file .env.example config --quiet
python -m unittest tests.test_LlmApi
```

## License

PantryDB is licensed under the MIT License. See [LICENSE](LICENSE).
