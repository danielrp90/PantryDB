# PantryDB deployment and configuration

These instructions apply to the Docker Compose stack on `main`. The local
stack requires no paid services. PostgreSQL replaces SQL Server and does not
automatically import legacy data.

For the complete $0 stack, see the [free-tier configuration guide](free-tier-configuration.md).
For VM setup and operational commands, see the
[Oracle and Tailscale runbook](oracle-tailscale-runbook.md).

## Local deployment: Docker Compose

Use free/open-source container images and free tiers only. Run the stack
locally with Docker Compose; no paid hosting.

| Service | Runtime and role |
| --- | --- |
| `frontend` | React, TypeScript, and Vite built with `node:22-alpine`; `nginx:alpine` serves the app and proxies `/api/`. |
| `backend` | FastAPI for the REST API, app authentication, and workflows. Runs Alembic migrations at startup. |
| `db` | `postgres:16-alpine`; uses the persistent `pgdata` volume and has no published port. |

`./setup.sh` is the single entry point for local setup. Install Python 3.10+
and Docker with the Compose plugin, then run `./setup.sh`.
The wizard writes a private `.env` (mode `0600`) and offers to start Compose.
It guides you through Google Sign-In and the optional email allowlist, an
optional Tailscale HTTPS origin (enabling `SECURE_COOKIES`), or local demo
sign-in when no Google client ID or secure cookies are configured. It also
configures Azure Standard, TheMealDB, optional local Ollama, Kroger, and
Google Keep. When configuring Google Keep interactively, `./setup.sh` can run
`scripts/keep_token_helper.py` (requires `gpsoauth`: `python -m pip install gpsoauth`)
to exchange a short-lived `oauth2_4/...` token from `gpsoauth`'s Alternative
Flow for `KEEP_MASTER_TOKEN` instead of using a Google password. Compose
derives its database URL from the PostgreSQL settings unless you explicitly
set `DATABASE_URL`. For a custom PostgreSQL username or password with
URL-reserved characters, set `DATABASE_URL` explicitly with those credentials
percent-encoded. Google Sign-In does not authorize Keep or Calendar. Keep
credentials can be configured and tested, while bidirectional Keep list sync
still uses an unconfigured adapter; Calendar export is an iCalendar download
for manual import.

To replace the generated secrets, run `./setup.sh --rotate-secrets`. This
invalidates app sessions. If a PostgreSQL volume already exists, change the
database role's password to match the new `.env` before restarting; Compose
only applies `POSTGRES_PASSWORD` when initializing a new volume.

Open [http://localhost:3000/](http://localhost:3000/) for the app or
[http://localhost:3000/api/docs](http://localhost:3000/api/docs) for Swagger.
Only the frontend proxy binds to host loopback at `127.0.0.1:3000`;
FastAPI and PostgreSQL have no published ports. Verify
[API health](http://localhost:3000/api/health), then open
**Settings → Setup Checklist** to inspect local database, sign-in, and provider
readiness (`GET /api/setup/status`). Google Sign-In's **Test connection**
button refreshes `GET /api/setup/status` locally without contacting Google,
while the five provider **Test connection** buttons call
`POST /api/setup/test/{provider}` to run 5-second live probes against
configured integrations (`azure_standard`, `kroger`, `themealdb`, `ollama`, and
`keep`; the Keep probe runs an isolated `gkeepapi` auth check without
downloading notes and requires `gkeepapi` to be installed in the backend
environment, as the default backend image in `backend/Dockerfile` and
`backend/requirements.txt` omits it). Follow
[AT-1](acceptance-test-plan.md#at-1-local-stack-boot--postgres-persistence)
to check that list data survives `docker compose restart`.

### React frontend and Cart Decisions

[PR #11](https://github.com/danielrp90/PantryDB/pull/11) is merged. The
**Decisions** tab opens by default alongside **Grocery**, **Pantry**,
**Recipes**, **Meal Planner**, and **Settings**. **Cart Decisions** lets you
review unpriced or unlinked grocery items, compare catalog or LLM results,
or enter pricing manually. Approvals and skips stay in browser local
storage per account. **Mark Purchased** moves approved items into Pantry
without ordering from a store. See the [cart workflow](system-design.md#cart-approval).
[PR #12](https://github.com/danielrp90/PantryDB/pull/12) is merged: it
narrows the Vite dev proxy to `/api/`, warns before deleting recipes with
scheduled meals, and clears stale cart decisions and quotes after a normalized
name change.

### Optional local Ollama suggestions

[PR #5](https://github.com/danielrp90/PantryDB/pull/5) is merged. Suggestions
are offline by default: a blank `LLM_PROVIDER` uses the offline stub even
if you start the profile. To enable them, set `LLM_PROVIDER=ollama` in
`.env` and run:

```sh
docker compose --profile llm up -d --build
docker compose --profile llm logs -f ollama-init
```

The `llm` profile starts `ollama` and one-shot `ollama-init`. Wait for
`ollama-init` to finish; it downloads `llama3.2` if absent into the
`ollama_data` volume and preloads the model before the first suggestion.
The Compose server retains the model in memory for 30 minutes by default
(`OLLAMA_KEEP_ALIVE`). The backend leaves the generation limit to Ollama.
Ollama has no host port; the backend uses
`http://ollama:11434` on the Compose network. Use `OLLAMA_BASE_URL` or
`OLLAMA_MODEL` to override the Compose defaults. OpenAI-compatible
`LLM_BASE_URL` and `LLM_MODEL` do not change these defaults.
[PR #14](https://github.com/danielrp90/PantryDB/pull/14)
raised the default request timeout to 180 seconds in both Compose and the
backend. Override it with `LLM_TIMEOUT` in seconds. The frontend nginx proxy
has 200-second read and send timeouts. Set `LLM_API_KEY` only for a provider
that needs it. Authenticated
`POST /api/suggestions/{meals,searches,items}` calls only return suggestions;
they do not modify lists or carts. See the
[adapter contracts](../backend/INTEGRATIONS.md#enable-suggestions).

### Grocery catalogs

`DEFAULT_GROCERY_PROVIDER=azure_standard` selects the default provider; it
does not enable live lookup. [PR #4](https://github.com/danielrp90/PantryDB/pull/4)
added these settings for the live adapters; disabled providers still use
offline stubs. Set the variables in `.env` and apply them with
`docker compose up -d`.

| Provider | Settings |
| --- | --- |
| Azure Standard | `AZURE_STANDARD_ENABLED=true` opts in (defaults to `false`); the public catalog requires no credentials. |
| Kroger (optional) | Set `KROGER_CLIENT_ID`, `KROGER_CLIENT_SECRET`, and `KROGER_LOCATION_ID`. `KROGER_FULFILLMENT` is optional. Searches are capped at eight words. |

Azure Standard expands packages and ranks available packs by lowest
nonzero unit price before truncating; the backend filters low-stock and
out-of-stock matches. The adapter uses direct `GET /category/{id}` lookups
with a one-hour cache (including 404s) instead of paging `/categories`.

### External recipe search

Daniel chose [TheMealDB](https://www.themealdb.com/) in place of AllRecipes
(blocked; paid API only).
The setup wizard enables it by default. Change `THEMEALDB_ENABLED` in `.env`
and apply it with `docker compose up -d`. PantryDB defaults to key `1` if
`THEMEALDB_API_KEY` is unset. TheMealDB documents this as a
[development and educational test key](https://www.themealdb.com/api.php).

`GET /api/recipes/search?q=...` returns matching saved recipes. With TheMealDB
enabled, it also searches TheMealDB for nonblank
queries. The adapter calls
`/api/json/v1/{key}/search.php?s=...` on `www.themealdb.com` with a six-second
timeout. When TheMealDB is unavailable, the API returns matching saved recipes
and a warning.

### Continuous integration

GitHub Actions ([`../.github/workflows/ci.yml`](../.github/workflows/ci.yml))
validates pushes and pull requests to `main` across three jobs:

- **Backend tests:** Python 3.11, `python -m pytest` in `backend/`.
- **Frontend checks:** Node 22, `npm ci`, `npm run typecheck`, `npm test`, and
  `npm run build` in `frontend/`.
- **Docker Compose config:** `docker compose --env-file .env.example config --quiet`.

## Secrets and security hygiene

Never commit `.env`, `credentials.json`, service-account JSON keys (whatever
their filenames), or real credentials or tokens in `config.ini`. Check the
staged diff before committing: an ignore rule does not protect an
already-tracked file.
