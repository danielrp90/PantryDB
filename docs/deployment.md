# PantryDB deployment and configuration

This repository currently contains standalone Python prototype scripts, not a
deployable web app. The target is a $0-budget local Docker Compose stack. The
checkout does not yet include `docker-compose.yml`, Dockerfiles, database
migrations, or package manifests.

## Planned local deployment: Docker Compose

Use free/open-source container images and free tiers only. Run the stack
locally with Docker Compose until the rebuild is complete; no paid hosting.

| Service | Planned runtime and role |
| --- | --- |
| `frontend` | React, TypeScript, and Vite. Use a free `node` image for development and serve the built static assets with `nginx:alpine`. |
| `backend` | FastAPI on Python 3.11+ for the REST API, app authentication, external integrations, and scheduled or on-demand Google Keep sync. |
| `db` | PostgreSQL using `postgres:16-alpine`, with a persistent volume and schema migrations managed by a tool such as Alembic. |

The stack will use a local `.env` file. It is not currently listed in
`.gitignore`; add the ignore rule when Compose is introduced. The legacy
scripts do not use this file.

- **PantryDB accounts:** Google Sign-In (OAuth 2.0 / OpenID Connect) will
  authenticate PantryDB users. Signing in will not authorize Google Keep sync
  or Google Calendar API v3; configure and authorize each separately.
- **Grocery data:** A pluggable `GroceryProvider` will default to Azure
  Standard (`api.azurestandard.com`), with Kroger as an optional secondary
  provider.
- **Suggestions and search:** The target includes a zero-cost LLM.

Once the Compose files exist, follow [AT-1 in the acceptance test
plan](acceptance-test-plan.md#at-1-local-stack-boot--postgres-persistence).
From a fresh checkout, start the stack with `docker compose up --build`,
verify the frontend can reach the backend, and check that a pantry or grocery
item remains after `docker compose restart`. These are target checks, not
commands that work in the current checkout.

## Current setup: legacy Python prototype

No `requirements.txt` or `pyproject.toml` is shipped. Use a local Python
environment and install the packages needed by the scripts you intend to run:
`requests`, `pyodbc` (also requires a system SQL Server ODBC driver),
`gkeepapi`, `python-allrecipes` (imported as `allrecipes`), `google-auth`,
and `google-api-python-client`.
The separate `MealPickerGUI.py` demo needs Python's `tkinter` module and
system Tk support.

### Configuration reference

`Utility.py` loads `config.ini` next to the module by default.
`Utilities(config_file=...)` accepts a custom path when called from Python,
but the script entry points do not expose that option. No current Python
file reads environment variables for configuration.

**`config.ini` is tracked in Git despite its `.gitignore` rule.** The
checked-in file is incomplete. Use the sections needed by your script, and
never stage or commit local credentials or tokens.

| INI section | Keys read by the prototype |
| --- | --- |
| `[DB]` | `server`, `database`, `uid` |
| `[GoogleKeep]` | `email`, `password` |
| `[Kroger]` | `client_id`, `client_secret`, `scope`, `base_url`, `token_endpoint`, `product_endpoint` |
| `[GoogleCalendar]` | `service_account_file`, `MealPlanner` |
| `[AllRecipes]` | `remove_strings` |

### SQL Server

`DbApi.py` uses the first driver returned by `pyodbc.drivers()`. Make sure it
is a SQL Server driver and run under a Windows identity that has access to
the database: the connection uses `Trusted_Connection=Yes` even though it
reads `uid`. It does not read a database password. The prototype expects
`PantryList`, `GroceryList`, `ListUpdates`, `MealPlannerMains`, and
`MealPlannerOptions` to exist. No schema bootstrap is shipped.

### Integrations

- **Google Keep:** `GoogleKeepApi.py` uses `gkeepapi.Keep.login` with the
  legacy credentials. This is not PantryDB's planned Google Sign-In.
- **Kroger:** `KrogerApi.py` obtains a token with the client-credentials
  flow. `PantryUpdater.py` catches Kroger client initialization errors but
  later accesses the client during enrichment, so omitting Kroger
  configuration is not a reliable way to run pantry sync without it.
- **Google Calendar:** `GoogleCalendarAPI.py` uses Calendar API v3. Under
  `[GoogleCalendar]`, set `service_account_file` to the service-account JSON
  path (relative paths are resolved beside `Utility.py`) and `MealPlanner`
  to the target calendar ID. The service account needs access to that
  calendar, including write permission for event changes.
  `service_account_file.json` is a gitignored filename convention, not a
  required name. `credentials.json` is also ignored, but no current script
  reads it.
- **AllRecipes:** `remove_strings` is a comma-separated list of words that
  `AllRecipesApi.py` removes during ingredient normalization.
- **TheMealDB:** The separate experiment in `RecipeFinder_MealDBApi.py` takes
  an `api_key` constructor argument that defaults to `"1"`; it does not
  read this key from the INI.

### Local verification

From the repository root, run the mocked Google Keep suite. It does not
require live credentials.

```sh
python3 -m unittest tests.test_GoogleKeepApi
```

## Secrets and security hygiene

Never commit `.env`, `credentials.json`, service-account JSON keys (whatever
their filenames), or real credentials or tokens in `config.ini`. Check the
staged diff before committing: an ignore rule does not protect an
already-tracked file.
