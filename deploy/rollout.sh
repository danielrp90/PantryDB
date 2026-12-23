#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=deploy/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

usage='Usage: rollout.sh [--tag <tag>] [--with-llm] [--force] [--allow-migrations] [--unattended]'
tag=latest
force=false
allow_migrations=false
unattended=false
state_dir=${PANTRYDB_ROLLOUT_STATE_DIR:-${XDG_STATE_HOME:-$HOME/.local/state}/pantrydb}
failed_revision_file=$state_dir/failed-revision
while (($#)); do
    case $1 in
        --tag)
            [[ ${2:-} =~ ^[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,127}$ ]] || die "$usage"
            tag=$2
            shift
            ;;
        --with-llm) compose_profile=(--profile llm) ;;
        --force) force=true ;;
        --allow-migrations) allow_migrations=true ;;
        --unattended) unattended=true ;;
        *) die "$usage" ;;
    esac
    shift
done

compose_ghcr() {
    docker compose --env-file "$env_file" -f "$root/docker-compose.yml" \
        -f "$root/deploy/docker-compose.prod.yml" -f "$root/deploy/docker-compose.ghcr.yml" \
        "${compose_profile[@]}" "$@"
}

skip_unattended_if_stopped() {
    $unattended || return 0
    local running_backend running_frontend
    running_backend=$(compose_ghcr ps --status running -q backend)
    running_frontend=$(compose_ghcr ps --status running -q frontend)
    if [[ -z $running_backend || -z $running_frontend ]]; then
        printf '%s\n' 'Unattended rollout requires a running backend and frontend pair; run ./deploy/rollout.sh manually for bootstrap or recovery.'
        exit 0
    fi
}

running_image() {
    local container
    container=$(compose_ghcr ps -a -q "$1") || return 1
    if [[ -n $container ]]; then
        docker inspect --format '{{.Image}}' "$container"
    fi
}

release_image() {
    docker image inspect --format '{{.Id}} {{index .Config.Labels "org.opencontainers.image.revision"}}' "$1"
}

image_alembic_heads() {
    docker run --rm --network none --entrypoint alembic "$1" heads | LC_ALL=C sort
}

apply_images() {
    PANTRYDB_BACKEND_IMAGE=$1 PANTRYDB_FRONTEND_IMAGE=$2 \
        compose_ghcr up -d --no-build --remove-orphans
}

require_private_file "$env_file"
acquire_deploy_lock
export PANTRYDB_IMAGE_TAG=$tag
skip_unattended_if_stopped

prev_backend=$(running_image backend)
prev_frontend=$(running_image frontend)

if [[ -z $prev_backend && $allow_migrations == false ]]; then
    die 'No previous backend container is available to verify Alembic heads or roll back to. Take a backup if needed, then run ./deploy/rollout.sh with --allow-migrations.'
fi

refs=$(compose_ghcr config --format json | python3 -c '
import json
import sys

services = json.load(sys.stdin)["services"]
print(services["backend"]["image"], services["frontend"]["image"])
')
read -r backend_ref frontend_ref <<< "$refs"
compose_ghcr pull backend frontend
backend_release=$(release_image "$backend_ref")
frontend_release=$(release_image "$frontend_ref")
read -r backend backend_revision <<< "$backend_release"
read -r frontend frontend_revision <<< "$frontend_release"

[[ $backend_revision =~ ^[a-f0-9]{40}$ && $backend_revision == "$frontend_revision" ]] ||
    die 'Pulled backend and frontend are not from the same commit. Retry when both images are published.'

if [[ $force == false && -f $failed_revision_file &&
    $(<"$failed_revision_file") == "$backend_revision" ]]; then
    printf 'PantryDB revision %s previously failed and was rolled back; use --force to retry.\n' "$backend_revision"
    exit 0
fi

if [[ $force == false && $backend == "$prev_backend" && $frontend == "$prev_frontend" &&
    $(curl --silent --max-time 2 --output /dev/null --write-out '%{http_code}' \
        http://127.0.0.1:3000/api/health) == 200 ]]; then
    printf '%s\n' 'PantryDB images are already up to date.'
    exit 0
fi

if [[ -n $prev_backend && $prev_backend != "$backend" ]]; then
    prev_heads=$(image_alembic_heads "$prev_backend") ||
        die 'Could not inspect Alembic heads in the existing backend image; refusing rollout.'
    next_heads=$(image_alembic_heads "$backend") ||
        die 'Could not inspect Alembic heads in the target backend image; refusing rollout.'

    if [[ $prev_heads != "$next_heads" && $allow_migrations == false ]]; then
        die 'Alembic heads changed. Take a backup with sudo systemctl start pantrydb-backup.service, then re-run with --allow-migrations.'
    fi
fi

skip_unattended_if_stopped
if apply_images "$backend" "$frontend" && (wait_for_health); then
    rm -f -- "$failed_revision_file"
    exit 0
fi

recovery_hint=
if $allow_migrations; then
    recovery_hint=' Schema migrations may have been applied; restore from your pre-rollout backup using ./deploy/restore.sh.'
fi
[[ -n $prev_backend && -n $prev_frontend ]] ||
    die "PantryDB rollout failed; no complete previous image pair is available for rollback.$recovery_hint"
printf '%s\n' 'PantryDB rollout failed; restoring the previous images.' >&2
if apply_images "$prev_backend" "$prev_frontend" && (wait_for_health); then
    mkdir -p -- "$state_dir"
    printf '%s\n' "$backend_revision" > "$failed_revision_file"
    die 'PantryDB rollback succeeded.'
fi
die "PantryDB rollback failed; check Docker Compose logs and the database.$recovery_hint"
