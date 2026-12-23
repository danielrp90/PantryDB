# PantryDB free-tier configuration

Run PantryDB for a household on a private, strictly $0 stack. Stay within the
Oracle Cloud, Tailscale, and Google Drive free limits; if free capacity isn't
available, wait or [run locally](deployment.md#local-deployment-docker-compose)
instead of provisioning paid resources.

| Component | Free tier used | Status on `main` |
| --- | --- | --- |
| Hosting | Oracle Cloud Always Free Ampere A1 ARM64 | Production Compose and systemd deployment merged ([#24](https://github.com/danielrp90/PantryDB/pull/24)). |
| Private HTTPS | Tailscale free tier with MagicDNS and Serve | Tailnet-only Serve helper merged in #24. |
| Sign-in | Google Cloud OAuth Web client in Testing mode | Google Sign-In and the setup wizard are available. |
| Backup and recovery | Personal Google Drive free storage, rclone, and age | Scheduled encrypted PostgreSQL backups and manual restore merged in #24. |
| Checks and deployments | GitHub Actions and optional code scanning for a public repository | CI merged ([#23](https://github.com/danielrp90/PantryDB/pull/23)); CD and CodeQL workflows not merged. Deployment is manual. |
| Grocery and recipe lookup | Azure Standard public catalog and TheMealDB development/test key | Both opt-in in Compose; enabled by default on a fresh wizard run. |
| Suggestions | Local Ollama on the VM | Optional Compose profile; no paid inference API. |

## 1. Provision the Oracle Cloud Always Free VM

In your OCI home region, create a `VM.Standard.A1.Flex` Ubuntu ARM64 VM.
Keep the OCPU, memory, and boot volume allocations within your tenancy's
Always Free limits. Follow the [VM provisioning steps](oracle-tailscale-runbook.md#1-provision-the-vm-and-private-access)
to install Docker Engine and the Compose plugin, install Tailscale, and give
the `ubuntu` user Docker access. Keep public inbound access closed after
bootstrap. The systemd units expect the `ubuntu` user and `/opt/pantrydb`.
Create the directory and clone as `ubuntu`:

```sh
sudo install -d -o ubuntu -g ubuntu -m 0755 /opt/pantrydb
git clone https://github.com/danielrp90/PantryDB.git /opt/pantrydb
```

Use the current Compose stack. The old SQL Server prototype was removed
in [#28](https://github.com/danielrp90/PantryDB/pull/28); Compose does not
import legacy data.

After configuring sign-in and providers below, start the stack with
[`./deploy/deploy.sh`](../deploy/deploy.sh). It builds with
[`docker-compose.yml`](../docker-compose.yml) and
[`deploy/docker-compose.prod.yml`](../deploy/docker-compose.prod.yml) and
checks API health. Only nginx publishes a host port, on
`127.0.0.1:3000`; FastAPI, PostgreSQL, and Ollama stay on the Compose
network. Install and enable [`deploy/pantrydb.service`](../deploy/pantrydb.service)
to start it on boot; see the [startup steps](oracle-tailscale-runbook.md#2-start-pantrydb).

## 2. Set up Tailscale MagicDNS and HTTPS

Join the VM and household devices to your free tailnet. In the Tailscale
admin console's DNS settings, enable **MagicDNS** and **HTTPS Certificates**.
Use the VM's full MagicDNS name to form its HTTPS origin,
`https://<machine>.<tailnet>.ts.net`. Restrict access to TCP 443 and
Tailscale SSH in your tailnet policy.

Once the app is running, run `sudo ./deploy/tailscale-serve.sh` from
`/opt/pantrydb`. The [script](../deploy/tailscale-serve.sh) uses Tailscale
**Serve** to terminate HTTPS and proxy to loopback. Never use Funnel for
PantryDB. Check that the printed URL works from an authorized tailnet device
and isn't reachable off the tailnet.

## 3. Configure Google OAuth in Testing mode

1. In Google Cloud's Google Auth Platform, choose an **External** audience,
   leave the app in **Testing**, and add household members as **Test users**.
   Google's test-user list does not restrict basic Sign in with Google scopes.
   Enforce household-only sign-in with PantryDB's `ALLOWED_EMAILS`.
2. Create a **Web application** OAuth Client ID. Under **Authorized JavaScript
   origins**, add the exact Tailscale HTTPS origin (scheme and hostname, no
   path or trailing slash). PantryDB does not use a callback URI or a client
   secret: the browser sends a Google ID token to PantryDB for verification.
3. Run [`./setup.sh`](../setup.sh) as `ubuntu` in `/opt/pantrydb`. Enter
   the OAuth client ID (`GOOGLE_CLIENT_ID`), the allowed Google accounts as
   a comma-separated list (`ALLOWED_EMAILS`), and the Tailscale HTTPS origin.
   The wizard adds the origin to `CORS_ORIGINS` and sets
   `SECURE_COOKIES=true`; keep `DEV_AUTH_ENABLED=false`. The wizard writes
   `.env` with mode 600. Select providers as below and decline the offer to
   launch base Compose; use the production deploy script instead.

Tailnet policy controls who can reach the app; PantryDB's email allowlist
controls whose Google sign-in it accepts. Keep both restricted to your
household. The Google Drive backup remote uses its own rclone authorization,
not the app's OAuth client or sign-in token.

## 4. Enable the $0 providers

| Provider | Configuration |
| --- | --- |
| Azure Standard | Answer Yes in the wizard or set `DEFAULT_GROCERY_PROVIDER=azure_standard` and `AZURE_STANDARD_ENABLED=true` for live public catalog lookup. No catalog credentials are required. |
| TheMealDB | Answer Yes or set `THEMEALDB_ENABLED=true`. If `THEMEALDB_API_KEY` is unset, PantryDB falls back to `1`, which [TheMealDB](https://www.themealdb.com/api.php) documents as a development/educational test key, not a production entitlement. Leave the integration off if your use requires a paid key. |
| Local Ollama (optional) | Enable Ollama in the wizard or set `LLM_PROVIDER=ollama`. Add `COMPOSE_PROFILES=llm` to `.env` to keep the profile enabled across systemd restarts and reloads. Alternatively, run `./deploy/deploy.sh --with-llm` for one deployment. |

For Ollama, `ollama-init` pulls the default model `llama3.2` if needed
and preloads it. The backend uses `http://ollama:11434` on the Compose
network; the defaults are `OLLAMA_KEEP_ALIVE=30m` and `LLM_TIMEOUT=180`
seconds. Leave Ollama off if your VM is short on RAM or disk space.

After deploying, sign in over HTTPS and open **Settings → Setup Checklist**.
It reads `GET /api/setup/status`; **Test connection** for a provider calls
`POST /api/setup/test/{provider}` (for example, `azure_standard`,
`themealdb`, or `ollama`). Test Google Sign-In by actually signing in;
the checklist only reports its configuration. See the
[deployment reference](deployment.md#local-deployment-docker-compose) for
provider options and troubleshooting.

## 5. Back up to Google Drive and recover after VM reclamation

### Enable scheduled encrypted backups

1. On a trusted workstation, generate an age key pair. Keep the private key
   offline and put only the public recipient on the VM. As `ubuntu`, use
   `rclone config` to authorize a Drive remote named `gdrive`, then run
   `rclone mkdir gdrive:PantryDB-Backups` to create a dedicated folder.
2. Install [`deploy/backup.env.example`](../deploy/backup.env.example) as
   `/etc/pantrydb/backup.env`, owned by `ubuntu` with mode 600. Set
   `BACKUP_RCLONE_REMOTE=gdrive:PantryDB-Backups` and
   `BACKUP_AGE_RECIPIENT` to the public recipient. Keep
   `BACKUP_RETENTION_DAYS=30` unless you need a different retention
   window. Set `RCLONE_CONFIG` only if using a non-default private rclone
   config file. Set `BACKUP_ENV_FILE` in the script's environment only if
   you need to override the backup config path.
3. Install [`deploy/pantrydb-backup.service`](../deploy/pantrydb-backup.service)
   and [`deploy/pantrydb-backup.timer`](../deploy/pantrydb-backup.timer).
   Start the service once and confirm a non-empty `.dump.age` appears in
   Drive before enabling the timer. The service runs
   [`./deploy/backup.sh`](../deploy/backup.sh), which encrypts the
   PostgreSQL dump with age before rclone uploads it. The timer runs daily
   at 03:30 VM time with up to 15 minutes of jitter. Check backup freshness
   and Drive quota, including Trash.

Keep private offline recovery copies of `.env` and `backup.env`, and
make sure you can reauthorize Drive on a new VM. The archive contains
PostgreSQL data only; it does not contain those files, your rclone tokens,
tailnet settings, or browser data. Follow the
[backup setup and restore drill](oracle-tailscale-runbook.md#3-enable-and-verify-encrypted-backups)
before relying on the backups. Record the deployed Git revision when updating
the app so you can select the revision that produced a dump.

### Recover manually if OCI reclaims the VM

1. Provision a replacement Always Free A1 VM and rejoin the tailnet. Check
   out the PantryDB revision that produced the chosen backup, restore your
   private configuration, reauthorize the Drive remote, and start the stack
   with a fresh bundled PostgreSQL database. Do not open the replacement to
   household traffic yet.
2. From `/opt/pantrydb`, temporarily make the offline key available as a
   private mode-600 file. Run the restore and confirm the prompt:

   ```sh
   BACKUP_AGE_IDENTITY=/path/to/private.key ./deploy/restore.sh --from-remote latest
   ```

   If restoring a particular backup, pass its name after `--from-remote`
   or replace that option and argument with the local path to
   `pantrydb-YYYYMMDDTHHMMSSZ.dump.age`. The
   [restore script](../deploy/restore.sh) replaces backed-up database
   objects and checks API health after restarting the backend.
3. If the hostname changed, update the Google client's Authorized
   JavaScript origin and the host's `CORS_ORIGINS` to match the new HTTPS
   origin, then rerun `./deploy/deploy.sh` to apply the app configuration.
   Configure Serve, sign in as a household member, and verify
   expected pantry items and planned meals before restoring household access.
   Remove the key from the VM and return it to offline storage. Install the
   units on the replacement VM before enabling the timer:

   ```sh
   sudo install -m 0644 deploy/pantrydb.service deploy/pantrydb-backup.service \
     deploy/pantrydb-backup.timer /etc/systemd/system/
   sudo systemctl daemon-reload
   sudo systemctl enable --now pantrydb.service
   sudo systemctl start pantrydb-backup.service
   ```

   Verify that the fresh encrypted dump is in Drive, then run
   `sudo systemctl enable --now pantrydb-backup.timer`.

**Open [PR #30](https://github.com/danielrp90/PantryDB/pull/30) — not on
`main`:** The proposed backup also uploads a same-timestamp encrypted
`.config.tar.gz.age` bundle with `.env`, `backup.env`, and a Git revision
manifest. It excludes the age private key and rclone credentials.
`deploy/verify-backup.sh` checks the freshness of both archive types
(`BACKUP_MAX_AGE_HOURS`, default 36 hours, or `--max-age-hours`).
`deploy/rebuild.sh --from-remote latest` prefers a matching pair, restores
the config and database on a fresh VM, and checks app health. Until that
PR merges, use the database-only recovery steps above.

## 6. Use free GitHub Actions CI, code scanning, and manual deployments

[`.github/workflows/ci.yml`](../.github/workflows/ci.yml) (merged in
[#23](https://github.com/danielrp90/PantryDB/pull/23)) runs on pushes and
pull requests to `main`, using GitHub-hosted runners for the public repo:

- Backend (Python 3.11): `python -m pytest` in `backend/`.
- Frontend (Node 22): `npm ci`, `npm run typecheck`, `npm test`, and
  `npm run build` in `frontend/`.
- Compose: `docker compose --env-file .env.example config --quiet`.

Code scanning is free for public repositories. To enable GitHub's default
CodeQL setup without a checked-in workflow, a repository administrator can
use **Settings → Advanced Security → Code Security → CodeQL analysis →
Set up → Default**. This is separate from the proposed checked-in workflow.

**Open [PR #26](https://github.com/danielrp90/PantryDB/pull/26) — not on
`main`:** It proposes `.github/workflows/codeql.yml` for Python and
JavaScript/TypeScript on pushes and PRs to `main` and weekly,
`.github/workflows/secret-scan.yml` for redacted Gitleaks scans of incoming
commits, and `.github/dependabot.yml` for weekly dependency updates.

**Open [PR #29](https://github.com/danielrp90/PantryDB/pull/29) — not on
`main`:** It proposes `.github/workflows/cd.yml` to publish
`pantrydb-backend` and `pantrydb-frontend` images for amd64 and arm64
to GHCR from `main`, tagged `latest` and `sha-<shortsha>`. The
`deploy/docker-compose.ghcr.yml` overlay selects images with
`PANTRYDB_IMAGE_TAG`, `PANTRYDB_BACKEND_IMAGE`, and
`PANTRYDB_FRONTEND_IMAGE`. The VM would pull them with
`deploy/rollout.sh` (optionally `--tag` for a pinned revision), with
revision matching, health checks, and rollback on failed startup or health
checks. The proposed `deploy/pantrydb-rollout.service` and
`deploy/pantrydb-rollout.timer` support opt-in, 15-minute polling for
`latest` without opening a public port.

After CI is green, deploy manually on the VM as `ubuntu`. From the
`main` checkout in `/opt/pantrydb`, take a backup first, then pull and reload:

```sh
./deploy/backup.sh &&
  git pull --ff-only &&
  sudo systemctl reload pantrydb.service
```

Check `curl -fsS http://127.0.0.1:3000/api/health` and sign in over the
tailnet. See the [update runbook](oracle-tailscale-runbook.md#4-update-and-troubleshoot)
if units changed or the health check fails.
