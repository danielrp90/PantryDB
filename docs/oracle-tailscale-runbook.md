# Oracle Cloud and Tailscale deployment

PantryDB uses an Oracle Cloud Always Free Ampere A1 (ARM64) VM, a free
Tailscale tailnet, and a personal Google Drive within its free storage quota.
Compose publishes only `127.0.0.1:3000`; Tailscale **Serve**, not Funnel,
terminates HTTPS on the tailnet. PostgreSQL, FastAPI, and Ollama have no host
ports.

## 1. Provision the VM and private access

1. In your OCI home region, create a `VM.Standard.A1.Flex` Ubuntu ARM64 VM
   and keep the shape allocation and boot volume within the tenancy's Always
   Free limits. In the VCN security lists and any network security groups,
   allow outbound internet access for updates, Tailscale, and Drive. Do not
   allow public inbound traffic to the VM. Provision via the OCI instance
   console or, if bootstrapping over SSH, temporarily allow TCP 22 only from
   your admin IP and remove that rule after verifying private access.
2. Install [Docker Engine and the Compose plugin](https://docs.docker.com/engine/install/ubuntu/)
   from Docker's Ubuntu repository (use Engine 28 or newer for strict loopback
   publishing). Install [Tailscale](https://tailscale.com/kb/1031/install-linux)
   from its Ubuntu repository. Install the remaining packages:

   ```sh
   sudo apt update
   sudo apt install -y age rclone curl git python3 ufw
   sudo systemctl enable --now docker tailscaled
   sudo usermod -aG docker ubuntu
   sudo tailscale up --ssh
   ```

3. Enable MagicDNS and HTTPS certificates in the tailnet's DNS settings.
   Restrict access to the VM's TCP 443 and Tailscale SSH in your tailnet
   policy. Verify a new SSH session from a tailnet device (also activates
   `ubuntu`'s Docker group membership). Use UFW to deny incoming and allow
   outgoing traffic by default; do not add public allows for 22, 80, 443,
   3000, or the backend/database ports. Remove any temporary OCI SSH rule
   and confirm you can still connect over Tailscale. For a fresh UFW setup:

   ```sh
   sudo ufw default deny incoming
   sudo ufw default allow outgoing
   sudo ufw enable
   sudo ufw status verbose
   ```

   Docker manages its own
   firewall rules, so keep the loopback-only Compose binding rather than
   relying on UFW to hide Docker-published ports.

## 2. Start PantryDB

The units use `/opt/pantrydb` and the OCI Ubuntu image's `ubuntu` user.
If you use another layout, update the units' paths and user accordingly.
Run the following as `ubuntu`:

```sh
sudo install -d -o ubuntu -g ubuntu -m 0755 /opt/pantrydb
git clone https://github.com/danielrp90/PantryDB.git /opt/pantrydb
cd /opt/pantrydb
./setup.sh
chmod 600 .env
./deploy/deploy.sh
sudo ./deploy/tailscale-serve.sh
```

Register the exact `https://<machine>.<tailnet>.ts.net` origin in your
Google OAuth Web client, then enter it in `./setup.sh` as the Tailscale HTTPS
origin. Configure a Google sign-in email allowlist, keep demo sign-in off,
and decline the wizard's offer to start the base Compose stack. If opting
into Ollama, add `COMPOSE_PROFILES=llm` to `.env` so systemd preserves the
profile across reboots; `deploy.sh --with-llm` also enables it for one run.

Verify the HTTPS URL printed by Serve from a permitted tailnet device and
check it is inaccessible off-tailnet. The `--reset` option removes the
host's Serve configuration; use it only if this host's Serve is dedicated
to PantryDB.

```sh
sudo install -m 0644 deploy/pantrydb.service deploy/pantrydb-backup.service \
  deploy/pantrydb-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pantrydb.service
```

## 3. Enable and verify encrypted backups

1. On a trusted workstation, run `umask 077; age-keygen -o pantrydb-backup.key`.
   Keep the private key in offline storage with a recovery copy. Put only
   the printed `age1...` public recipient on the VM.
2. On the VM as `ubuntu` (not root), run `rclone config` to create a `drive`
   remote named `gdrive`. Complete the browser authorization using rclone's
   headless instructions if prompted. Use a dedicated backup folder; keep
   the rclone configuration (including OAuth tokens) private:

   ```sh
   chmod 600 "$HOME/.config/rclone/rclone.conf"
   rclone mkdir gdrive:PantryDB-Backups
   sudo install -d -m 0755 /etc/pantrydb
   sudo install -o ubuntu -g ubuntu -m 0600 deploy/backup.env.example /etc/pantrydb/backup.env
   nano /etc/pantrydb/backup.env  # replace the example age recipient
   sudo systemctl start pantrydb-backup.service
   sudo journalctl -u pantrydb-backup.service -n 30 --no-pager
   ./deploy/verify-backup.sh
   sudo systemctl enable --now pantrydb-backup.timer
   systemctl list-timers pantrydb-backup.timer
   ```

   If using a non-default rclone config file, set `RCLONE_CONFIG` in
   `/etc/pantrydb/backup.env` and make that file mode 600 too. The timer runs
   daily at 03:30 in the VM's time zone, plus up to 15 minutes of jitter.
   Every run uploads two files with the same UTC timestamp: the encrypted
   Postgres dump (`.dump.age`) and encrypted config bundle
   (`.config.tar.gz.age`) containing `.env`, `backup.env` and a manifest
   with the timestamp and Git revision, when available. Neither bundle
   contains the age identity or rclone's OAuth credentials. Retention
   applies to both backup types; Drive may move deleted files to Trash,
   so monitor the free quota. Keep the age identity offline, retain
   independent access to the Google account for Drive authorization, and
   keep separate private records of tailnet settings if needed. Browser
   data is not backed up by the VM.

3. Run `./deploy/verify-backup.sh` after setup and regularly from a trusted
   machine with access to the same remote. It exits nonzero unless the
   newest non-empty dump/config pair with a shared, valid, non-future UTC
   timestamp is recent (36 hours by default). Set
   `BACKUP_MAX_AGE_HOURS` in the private backup config or override it with
   `--max-age-hours N`. An off-VM check can detect missed backups even if
   OCI has reclaimed the VM. This checks remote metadata, not whether the
   contents can be restored; drill recovery separately.

### Rebuild after VM reclamation

Provision a fresh VM as in section 1. Clone PantryDB into `/opt/pantrydb`
as in section 2, but do not run `./setup.sh` or start the app. If recovering
an older snapshot, the encrypted config's `manifest.txt` identifies the
revision that produced it. Drill on a **disposable** machine with a fresh
database volume and no production stack.

Reauthorize rclone for the same Google Drive account and recreate the
remote name, keeping its config mode 600. Create a mode-600 bootstrap file
with `BACKUP_RCLONE_REMOTE=gdrive:PantryDB-Backups` (and `RCLONE_CONFIG` if
needed). Make `/etc/pantrydb` available and give the deployment user a
writable destination for the restored backup config:

```sh
sudo install -d -o ubuntu -g ubuntu -m 0755 /etc/pantrydb
```

Use the age identity from offline storage as a private mode-600 file and
run this command from the new checkout:

```sh
BACKUP_ENV_FILE="$HOME/pantrydb-bootstrap.env" \
BACKUP_AGE_IDENTITY=/path/to/pantrydb-backup.key \
  ./deploy/rebuild.sh --from-remote latest --restore-backup-env /etc/pantrydb/backup.env
```

The rebuild selects the same newest non-empty pair as the freshness
check. It stops if no complete pair with a valid, non-future timestamp
exists. Pass `--from-remote YYYYMMDDTHHMMSSZ` to require an exact pair
or `--dump PATH --config PATH` for already-downloaded encrypted files.
Add `--with-llm` to enable the Ollama profile for this run, and use `--yes`
only after verifying the desired files. Restore only from a Drive folder
or local files you trust: a public age recipient protects confidentiality
but does not authenticate who made the backup.

The command validates decryption and checks the dump's PostgreSQL archive
header before installing `.env` (and optionally `backup.env`) with mode 600.
If the database restore fails, it rolls back the config changes. On success,
it builds and starts the app and checks its local health. Verify expected pantry entries and
planned meals before cutover. If the Tailscale HTTPS origin changed,
update the Google OAuth client's allowed origin, the Tasks redirect URI
(if enabled), and the restored `.env`, then redeploy. Follow section 2 to re-enable
Tailscale Serve and the app service, check `RCLONE_CONFIG` in the restored
backup config, and repeat the backup service/timer steps above. Remove
the age identity from the VM and return it to offline storage once
recovery is verified. Use `deploy/restore.sh` for a database-only restore
on an already configured stack.

## 4. Update and troubleshoot

### Update from source

```sh
cd /opt/pantrydb
sudo systemctl start pantrydb-backup.service  # take a backup before updating
git pull --ff-only
sudo systemctl reload pantrydb.service
curl -fsS http://127.0.0.1:3000/api/health
sudo journalctl -u pantrydb.service -u pantrydb-backup.service -n 50 --no-pager
```

After an update that changes units, reinstall them and run
`sudo systemctl daemon-reload`. Never use `docker compose down -v` on the
production stack: it deletes persistent volumes.

### Roll out prebuilt images from GHCR (opt-in)

GitHub Actions publishes ARM64 and AMD64 images for each service from
`main`. This path only needs outbound access to GHCR: connect to the VM
over Tailscale SSH as `ubuntu`, with no change to the loopback binding or
tailnet access rules. If the GHCR packages are private, use a classic PAT
with only `read:packages` and access to both packages. Run
`docker login ghcr.io -u <github-user>` as `ubuntu` and enter the token
at the password prompt; don't put it in `.env` or a unit file.

```sh
cd /opt/pantrydb &&
  sudo systemctl start pantrydb-backup.service &&
  ./deploy/verify-backup.sh &&
  git pull --ff-only &&
  ./deploy/rollout.sh
```

To select a particular release, add `--tag 'sha-<shortsha>'` to the rollout
command, replacing the placeholder with the tag shown in GHCR. Use
`--with-llm` for a one-off or keep
`COMPOSE_PROFILES=llm` in `.env` for unattended runs. Use `--force` to
apply configuration changes when the images are unchanged. The rollout will not
apply images from different commits; if a release is still publishing,
retry once both images are available. If startup or the loopback health
check fails, the script restores both previously running images when
available, checks health again, and exits nonzero. After a verified rollback,
later runs skip the failed revision unless you pass `--force`. This does
not restore the database or undo migrations; keep a recent backup.

The timer will not roll out a release that changes the deployed backend's
Alembic heads. For these releases, replace `sha-<shortsha>` with the release
tag shown in GHCR, then take and verify a fresh backup before running the
rollout manually:

```sh
cd /opt/pantrydb &&
  sudo systemctl start pantrydb-backup.service &&
  ./deploy/verify-backup.sh &&
  git pull --ff-only &&
  ./deploy/rollout.sh --tag 'sha-<shortsha>' --allow-migrations
```

When no backend container exists, such as on a fresh bootstrap or after
`docker compose down`, run manually with `--allow-migrations` as well. Back
up any existing database first: there is no prior image to check or roll
back to.

If migration starts and image rollback fails, use the pre-rollout backup
with `./deploy/restore.sh` as described in section 3. Rollout and restore
will not run at the same time.

After the first successful GHCR rollout, retire the source-build unit if
you enabled it in section 2. Run `sudo systemctl edit pantrydb.service`
and add this drop-in so stopping the unit won't stop the containers:

```ini
[Service]
ExecStop=
```

Then run `sudo systemctl disable --now pantrydb.service`. Docker's restart
policies keep the containers running across reboots without rebuilding or
switching away from a pinned release. To return to source builds, disable
the rollout timer and remove the drop-in before re-enabling the source-build unit.

To opt into tracking `latest` automatically (every 15 minutes, plus up to
two minutes of jitter):

```sh
sudo install -m 0644 deploy/pantrydb-rollout.service deploy/pantrydb-rollout.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now pantrydb-rollout.timer
systemctl list-timers pantrydb-rollout.timer
sudo journalctl -u pantrydb-rollout.service -n 50 --no-pager
```

The service runs with `--unattended` and skips updates unless both the
backend and frontend are running, so it won't restart stopped services.
Leave the timer disabled if you want to stay on a pinned release. If it's
already enabled, run `sudo systemctl disable --now pantrydb-rollout.timer`
and wait for any active rollout to finish before pinning.
