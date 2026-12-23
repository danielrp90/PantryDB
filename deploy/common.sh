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
    backup_env_file=${BACKUP_ENV_FILE:-/etc/pantrydb/backup.env}
    require_private_file "$backup_env_file"
    [[ $backup_env_file == /* ]] || backup_env_file=$PWD/$backup_env_file
    # shellcheck source=/dev/null
    source "$backup_env_file"
    [[ ${BACKUP_RCLONE_REMOTE:-} == ?*:?* ]] ||
        die 'BACKUP_RCLONE_REMOTE must name an rclone remote and a dedicated backup folder.'
    rclone_cmd=(rclone)
    if [[ -n ${RCLONE_CONFIG:-} ]]; then
        require_private_file "$RCLONE_CONFIG"
        rclone_cmd+=(--config "$RCLONE_CONFIG")
    fi
}

is_dump_backup_name() {
    [[ $1 =~ ^pantrydb-[0-9]{8}T[0-9]{6}Z\.dump\.age$ ]]
}

is_config_backup_name() {
    [[ $1 =~ ^pantrydb-[0-9]{8}T[0-9]{6}Z\.config\.tar\.gz\.age$ ]]
}

backup_epoch() {
    local stamp=${1:9:16}
    date -u -d "${stamp:0:4}-${stamp:4:2}-${stamp:6:2} ${stamp:9:2}:${stamp:11:2}:${stamp:13:2}Z" +%s
}

declare -A backup_sizes=()

load_backup_inventory() {
    local files size name
    files=$("${rclone_cmd[@]}" lsf --files-only --format sp "$BACKUP_RCLONE_REMOTE") ||
        die 'Could not list PantryDB backups on the remote.'
    backup_sizes=()
    while IFS=';' read -r size name; do
        if [[ $size =~ ^[1-9][0-9]*$ ]] && { is_dump_backup_name "$name" || is_config_backup_name "$name"; }; then
            backup_sizes[$name]=$size
        fi
    done <<< "$files"
}

latest_dump_backup_name() {
    local name latest=
    for name in "${!backup_sizes[@]}"; do
        is_dump_backup_name "$name" || continue
        [[ $name > $latest ]] && latest=$name
    done
    printf '%s' "$latest"
}

latest_backup_pair() {
    local now=$1 name prefix epoch latest=
    for name in "${!backup_sizes[@]}"; do
        is_dump_backup_name "$name" || continue
        prefix=${name%.dump.age}
        [[ $prefix > $latest && -n ${backup_sizes[$prefix.config.tar.gz.age]:-} ]] || continue
        epoch=$(backup_epoch "$prefix" 2>/dev/null) || continue
        (( epoch <= now )) || continue
        latest=$prefix
    done
    [[ -n $latest ]] || return 1
    printf '%s' "$latest"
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
