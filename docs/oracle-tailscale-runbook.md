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

In `setup.sh`, register the exact `https://<machine>.<tailnet>.ts.net`
origin in your Google OAuth web client and enter it as the Tailscale HTTPS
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
   rclone lsf gdrive:PantryDB-Backups
   sudo systemctl enable --now pantrydb-backup.timer
   systemctl list-timers pantrydb-backup.timer
   ```

   If using a non-default rclone config file, set `RCLONE_CONFIG` in
   `/etc/pantrydb/backup.env` and make that file mode 600 too. The timer runs
   daily at 03:30 in the VM's time zone, plus up to 15 minutes of jitter.
   Backups are UTC-stamped; retention applies only to matching backup files.
   Drive may move deleted files to Trash; monitor the free quota. The dump
   does not cover `.env`, tailnet settings, Drive tokens, or browser data;
   keep separate private recovery copies of required configuration.

3. Drill on a **disposable** PantryDB stack on a trusted recovery machine.
   Start the app revision that made the dump via `./deploy/deploy.sh` with
   a fresh database volume and no existing production stack on that machine.
   Download a `.dump.age` file with rclone and run the following from the
   disposable checkout (the identity file must be mode 600):

   ```sh
   BACKUP_AGE_IDENTITY=/path/to/pantrydb-backup.key \
     ./deploy/restore.sh /path/to/pantrydb-YYYYMMDDTHHMMSSZ.dump.age
   ```

   Alternatively, configure the Drive remote and a private backup config on
   the recovery machine (use `BACKUP_ENV_FILE` to point at it) and pass
   `--from-remote latest` or `--from-remote pantrydb-YYYYMMDDTHHMMSSZ.dump.age`.
   The restore prompts unless `--yes` is provided, replaces objects in the
   dump, restarts the backend, and checks API health. Verify expected pantry
   entries and planned meals, not just health. For a real disaster, restore
   to a fresh database before cutover, and return the identity to offline
   storage after recovery.

## 4. Update and troubleshoot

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
