#!/usr/bin/env bash

die() {
    printf '%s\n' "$*" >&2
    exit 1
}

require_private_file() {
    [[ -f $1 && ! -L $1 && -r $1 && $(stat -c %a -- "$1") == 600 ]] ||
        die "$1 must be a readable regular file with mode 600."
}

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd) || exit 1
env_file=$root/.env
compose_profile=()

acquire_deploy_lock() {
    exec 9<"$root"
    flock -n 9 || die 'Another PantryDB rollout or restore is in progress.'
}

compose() {
    docker compose --env-file "$env_file" -f "$root/docker-compose.yml" \
        -f "$root/deploy/docker-compose.prod.yml" "${compose_profile[@]}" "$@"
}

require_bundled_db() {
    compose config --format json | python3 -c '
import json
import sys
from urllib.parse import unquote, urlsplit

try:
    services = json.load(sys.stdin)["services"]
    url = urlsplit(services["backend"]["environment"]["DATABASE_URL"])
    database = unquote(url.path.removeprefix("/"), errors="strict")
    expected_database = services["db"]["environment"]["POSTGRES_DB"]
except (KeyError, ValueError):
    sys.exit("Could not determine the database target from the Compose configuration.")
if url.hostname != "db":
    sys.exit("DATABASE_URL must point to db: these scripts only back up or restore the bundled db container.")
if database != expected_database:
    sys.exit("DATABASE_URL database name must match POSTGRES_DB: refusing to back up or restore the wrong database.")
'
}

load_backup_remote() {
    local config=${BACKUP_ENV_FILE:-/etc/pantrydb/backup.env}
    require_private_file "$config"
    # shellcheck source=/dev/null
    source "$config"
    [[ ${BACKUP_RCLONE_REMOTE:-} == ?*:?* ]] ||
        die 'BACKUP_RCLONE_REMOTE must name an rclone remote and a dedicated backup folder.'
    rclone_cmd=(rclone)
    if [[ -n ${RCLONE_CONFIG:-} ]]; then
        require_private_file "$RCLONE_CONFIG"
        rclone_cmd+=(--config "$RCLONE_CONFIG")
    fi
}

wait_for_health() {
    local attempt
    for ((attempt = 0; attempt < 30; attempt++)); do
        if [[ $(curl --silent --max-time 2 --output /dev/null --write-out '%{http_code}' \
            http://127.0.0.1:3000/api/health) == 200 ]]; then
            printf '%s\n' 'PantryDB health check: HTTP 200'
            return 0
        fi
        sleep 2
    done
    die 'PantryDB did not return HTTP 200 at http://127.0.0.1:3000/api/health.'
}
