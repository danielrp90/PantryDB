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
percent-encoded. Google Sign-In does not authorize Tasks or Keep; configure
list sync separately. Calendar export is an iCalendar download for manual
import.

To replace the generated secrets, run `./setup.sh --rotate-secrets`. This
invalidates app sessions. If `CONFIG_ENCRYPTION_KEY` is unset, changing
`JWT_SECRET` also makes stored integration credentials and Google Tasks
refresh tokens unreadable; plan to re-enter credentials and reconnect Tasks.
Keep an existing independent `CONFIG_ENCRYPTION_KEY` stable. If a
PostgreSQL volume already exists, change the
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
while the provider **Test connection** buttons call
`POST /api/setup/test/{provider}` to run 5-second live probes against
configured integrations (`google_tasks`, `azure_standard`, `kroger`,
`whole_foods`, `themealdb`, `ollama`, and `keep`; the Keep probe runs an isolated auth check using the backend image's
`gkeepapi` without downloading notes). Follow
[AT-1](acceptance-test-plan.md#at-1-local-stack-boot--postgres-persistence)
to check that list data survives `docker compose restart`.

### Browser setup and credential management

For a fresh database, leave the Google client ID blank and decline demo
sign-in in the wizard to use **First-Run Google Sign-In** on the sign-in
page. On the host at `http://localhost:3000`, create or select a Google
OAuth **Web application** client, add the app's exact origin under
**Authorized JavaScript origins**, and save the client ID and optional
email allowlist in the form. Keep the app private until the first successful
sign-in: the unauthenticated
[bootstrap API](../backend/INTEGRATIONS.md#setup-health-checks) stays
available until then so you can correct the saved settings. Alternatively,
set the client ID and allowlist in the wizard before making the app reachable. Google
Sign-In alone needs neither a client secret nor a redirect URI; Google's
Testing mode is not a substitute for PantryDB's email allowlist.

After signing in, use **Settings → Setup Checklist** to save supported
credentials (Google client ID and allowlist, Google Tasks client secret,
Kroger, and Keep) and enable or disable providers. These settings are
installation-wide and override the corresponding environment values. With a
Google sign-in allowlist, any listed account can edit installation credentials;
without one, only the first non-demo account can. Local demo accounts can
edit integration settings but not the Google sign-in client ID or allowlist.

### Google Tasks (recommended list sync)

1. In the Google Cloud project that owns the sign-in client, enable the
   [Google Tasks API](https://console.cloud.google.com/apis/library/tasks.googleapis.com)
   and add the `https://www.googleapis.com/auth/tasks` scope under
   **Google Auth Platform → Data Access**. For an External app in Testing,
   add the accounts that will authorize Tasks as test users.
2. Open **Settings → Setup Checklist → Google Tasks → Setup guide** and
   copy the exact redirect URI into the same Web client's **Authorized
   redirect URIs**. It ends in `/api/sync/tasks/oauth/callback` and must
   match the origin you use to open PantryDB.
3. Save the Web client's secret in that checklist entry and turn Google
   Tasks on. For environment-based setup, set `GOOGLE_CLIENT_SECRET` and,
   optionally, `GOOGLE_TASKS_ENABLED=true` in `.env`, then apply with
   `docker compose up -d` locally or `./deploy/deploy.sh` on the VM.
4. In **Settings → Google Tasks**, choose **Connect Google Tasks** and
   complete OAuth. Choose **Load Tasks lists**, select a list, choose
   **Save grocery list**, and then choose **Sync now**.

For External apps in Testing, Tasks refresh tokens expire after seven days.
Use **Reconnect Google Tasks** to authorize again without losing sync
history. See the [Tasks API and sync behavior](../backend/INTEGRATIONS.md#google-tasks-sync).

### Google Keep (optional list sync)

PantryDB uses an unofficial Keep adapter with a separate master token, not
your Google password. For browser-based setup, follow the token helper
instructions under **Settings → Setup Checklist → Google Keep → Setup
guide**. Save the Keep email and master token, turn Keep on, and choose
**Test connection** to check authentication. The setup API can also exchange
and save a short-lived token via
[`POST /api/setup/keep/exchange`](../backend/INTEGRATIONS.md#google-keep-token-exchange).
For host-based setup, use the wizard or set `KEEP_EMAIL` and
`KEEP_MASTER_TOKEN` in `.env`.

Sign in with the matching Google account. In **Settings → Google Keep**,
choose **Load Keep lists**, select the grocery, pantry, and mains checklists
or enter their titles, then choose **Save list titles**. In the **Setup
Checklist**, choose **Sync now** in the Google Keep entry. Google Tasks and
Keep both use PantryDB's grocery list; start with one sync provider.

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
are offline by default: starting the profile alone doesn't enable suggestions.
Enable Ollama in **Settings → Setup Checklist** or set `LLM_PROVIDER=ollama` in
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

### Optional OpenAI-compatible suggestions

With an OpenAI-compatible provider that offers a free tier, choose a model
that supports JSON responses and check the provider's current quotas and
billing settings before enabling it. In the ignored `.env` file, set
`LLM_PROVIDER=openai_compatible`, `LLM_BASE_URL` to the provider's API root
(including any path such as `/v1`, without `/chat/completions`),
`LLM_MODEL` to the model ID, and `LLM_API_KEY` if required. Keep the Ollama
toggle off and apply with `docker compose up -d` locally or
`./deploy/deploy.sh` on the VM; the `llm` profile isn't required. Hosted
providers receive the data included in suggestion requests; use local
Ollama if you want to keep that data on your host.

### Pantry photo scanning

Photo scanning uses the same settings and requires a vision-capable model.
For Gemini's free tier, use `LLM_PROVIDER=openai_compatible`,
`LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai/`,
an eligible vision model in `LLM_MODEL`, and your Gemini key in
`LLM_API_KEY`. For Groq or OpenRouter, set their OpenAI-compatible base
URL and select a vision model currently eligible for free requests. Verify
the model's availability, quota, and billing settings with the provider.
For local Ollama, enable Ollama as above and set `OLLAMA_MODEL` to a vision
model (for example, `gemma3:4b`); the default `llama3.2` is text-only.

An authenticated `POST /api/pantry/scan-photo` accepts one JPEG, PNG, or WebP
in the multipart `image` field (up to 10 MiB). The optional `mode` field
defaults to `pantry` for fridge and pantry photos. Use `mode=receipt` for
paper grocery receipts to read purchased line items and skip taxes, totals,
payment details, and discounts. Both modes send the photo to the configured
model and return the same suggested item format without saving it. PantryDB
does not save the photo. Use local Ollama if the photo should stay on your
host; hosted providers receive the photo and have their own data policies.
Review the suggestions and save only the confirmed items with
`POST /api/pantry/bulk`.

### Grocery catalogs

`DEFAULT_GROCERY_PROVIDER=azure_standard` selects the default provider; it
does not enable live lookup. [PR #4](https://github.com/danielrp90/PantryDB/pull/4)
added these settings for the live adapters; disabled providers still use
offline stubs. For environment-based setup, set the variables in `.env` and apply them with
`docker compose up -d`.

| Provider | Settings |
| --- | --- |
| Azure Standard | Enable it in **Setup Checklist** or set `AZURE_STANDARD_ENABLED=true` in `.env`. The public catalog requires no credentials. |
| Kroger (optional) | Save the client ID, client secret, and location ID in **Setup Checklist** and enable Kroger, or set `KROGER_CLIENT_ID`, `KROGER_CLIENT_SECRET`, and `KROGER_LOCATION_ID` in `.env`. `KROGER_FULFILLMENT` is optional. Searches are capped at eight words. |
| Whole Foods (optional) | Set `WHOLE_FOODS_STORE_ID` in `.env`, or save `whole_foods_store_id` with `PUT /api/setup/credentials`, to your numeric store ID. No credentials are needed. `WHOLE_FOODS_ENABLED=false` turns it off. The public search it reads is undocumented and may change. |

Azure Standard expands packages and ranks available packs by lowest
nonzero unit price before truncating; the backend filters low-stock and
out-of-stock matches. The adapter uses direct `GET /category/{id}` lookups
with a one-hour cache (including 404s) instead of paging `/categories`.

### External recipe search

[TheMealDB](https://www.themealdb.com/) is the optional external recipe source.
The setup wizard enables it by default. Change it in **Setup Checklist** or
set `THEMEALDB_ENABLED` in `.env` and apply it with `docker compose up -d`.
PantryDB defaults to key `1` if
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
