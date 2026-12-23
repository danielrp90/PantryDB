# PantryDB

PantryDB is a personal web app for tracking household pantry inventory,
syncing grocery lists with Google Keep, finding recipes based on what you
already have, and planning meals. The Docker Compose stack runs FastAPI,
PostgreSQL, and the React frontend served via nginx. It requires no paid
services.

## Documentation

- [AGENTS.md](AGENTS.md) — rebuild purpose, constraints, ownership, and legacy codebase map.
- [System Design](docs/system-design.md) — architecture, data flow, and component design.
- [Deployment & Configuration](docs/deployment.md) — environment variables, secrets, and local/cloud deployment guidance.

## Run locally

Install Docker Engine or Docker Desktop with the Docker Compose plugin, then run:

```sh
cp .env.example .env
# Replace CHANGE_ME placeholders in .env (e.g. JWT_SECRET=$(openssl rand -hex 32)).
# For local development without Google OAuth, also set DEV_AUTH_ENABLED=true.
docker compose up -d --build --wait
```

- Open [http://localhost:3000](http://localhost:3000) for the frontend placeholder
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

Azure Standard is the default grocery provider and Kroger is selectable in
`PUT /api/settings/grocery-provider`. The backend currently ships empty
catalog and external recipe adapters, and an unconfigured Keep adapter.
Set `LLM_PROVIDER=ollama` and start Compose with the optional `llm` profile for
[local Ollama suggestions](backend/INTEGRATIONS.md#enable-suggestions).
The backend waits up to 180 seconds by default for Ollama; set `LLM_TIMEOUT`
in seconds to override this for your machine.
Manual lists, saved recipes, meal planning, and iCalendar export work without
them. See [integration contracts](backend/INTEGRATIONS.md) for the handoff.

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
