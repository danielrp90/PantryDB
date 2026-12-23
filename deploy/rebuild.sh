#!/usr/bin/env bash
set -euo pipefail
umask 077

# shellcheck source=deploy/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

usage() {
    die 'Usage: rebuild.sh [--yes] [--with-llm] [--restore-backup-env PATH] {--from-remote [timestamp|latest] | --dump PATH --config PATH}'
}

remote=
dump=
config=
backup_env_target=
assume_yes=false
while (( $# )); do
    case $1 in
        --yes) assume_yes=true ;;
        --with-llm) compose_profile=(--profile llm) ;;
        --from-remote)
            [[ -z $remote ]] || usage
            remote=latest
            if [[ -n ${2:-} && $2 != -* ]]; then
                remote=$2
                shift
            fi
            ;;
        --dump|--config|--restore-backup-env)
            [[ -n ${2:-} && $2 != -* ]] || usage
            case $1 in
                --dump) [[ -z $dump ]] || usage; dump=$2 ;;
                --config) [[ -z $config ]] || usage; config=$2 ;;
                --restore-backup-env) [[ -z $backup_env_target ]] || usage; backup_env_target=$2 ;;
            esac
            shift
            ;;
        *) usage ;;
    esac
    shift
done
if [[ -n $dump || -n $config ]]; then
    [[ -n $dump && -n $config && -z $remote ]] || usage
else
    remote=${remote:-latest}
fi
[[ -z $remote || $remote == latest || $remote =~ ^[0-9]{8}T[0-9]{6}Z$ ]] || usage

: "${BACKUP_AGE_IDENTITY:?Set BACKUP_AGE_IDENTITY to the age private key file path.}"
require_private_file "$BACKUP_AGE_IDENTITY"
tmp=$(mktemp -d)
env_stage=
backup_env_stage=
restore_pending=false
cleanup_config_stage() {
    local stage=$1 target=$2
    [[ -n $stage ]] || return 0
    if $restore_pending; then
        if [[ -e $stage/previous || -L $stage/previous ]]; then
            if ! mv -fT -- "$stage/previous" "$target"; then
                printf 'Could not roll back %s; its previous copy is at %s.\n' "$target" "$stage/previous" >&2
                return 1
            fi
        else
            rm -f -- "$target" || return 1
        fi
    fi
    rm -rf -- "$stage"
}

cleanup() {
    local status=$?
    cleanup_config_stage "$env_stage" "$env_file" || status=1
    cleanup_config_stage "$backup_env_stage" "$backup_env_target" || status=1
    rm -rf -- "$tmp" || status=1
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -n $remote ]]; then
    load_backup_remote
    load_backup_inventory
    if [[ $remote == latest ]]; then
        prefix=$(latest_backup_pair "$(date -u +%s)") ||
            die 'No complete non-empty backup pair with a valid, non-future timestamp on the remote.'
        dump=$prefix.dump.age
        config=$prefix.config.tar.gz.age
    else
        dump=pantrydb-${remote}.dump.age
        config=pantrydb-${remote}.config.tar.gz.age
        [[ -n ${backup_sizes[$dump]:-} && -n ${backup_sizes[$config]:-} ]] ||
            die "Missing or empty dump or config backup for $remote."
    fi
    rclone_remote=${BACKUP_RCLONE_REMOTE%/}
    "${rclone_cmd[@]}" copyto "$rclone_remote/$dump" "$tmp/$dump"
    "${rclone_cmd[@]}" copyto "$rclone_remote/$config" "$tmp/$config"
    dump=$tmp/$dump
    config=$tmp/$config
fi

[[ $dump == *.dump.age && -f $dump && -s $dump ]] || die 'Expected a non-empty .dump.age file.'
[[ $config == *.config.tar.gz.age && -f $config && -s $config ]] ||
    die 'Expected a non-empty .config.tar.gz.age file.'
printf 'Dump: %s\nConfig: %s\n' "${dump##*/}" "${config##*/}"
if ! $assume_yes; then
    printf 'Replace .env and restore the bundled PantryDB database from these backups? [y/N] ' >&2
    if ! read -r answer || [[ $answer != [yY] && $answer != [yY][eE][sS] ]]; then
        die 'Rebuild cancelled.'
    fi
fi

if ! age -d -i "$BACKUP_AGE_IDENTITY" -- "$dump" | python3 -c '
import sys

stream = sys.stdin.buffer
magic = stream.read(5)
while stream.read(65536):
    pass
if magic != b"PGDMP":
    sys.exit("Dump backup is not a PostgreSQL custom-format archive (missing PGDMP header).")
'; then
    die 'Could not decrypt the dump backup or validate its PostgreSQL format.'
fi
if ! age -d -i "$BACKUP_AGE_IDENTITY" -- "$config" | python3 -c '
import pathlib
import shutil
import sys
import tarfile

directory = pathlib.Path(sys.argv[1])
expected = {".env", "backup.env", "manifest.txt"}
try:
    with tarfile.open(fileobj=sys.stdin.buffer, mode="r|gz") as bundle:
        for member in bundle:
            if member.name not in expected or member.type not in (tarfile.REGTYPE, tarfile.AREGTYPE):
                sys.exit("Unexpected, duplicate or non-regular member in config backup.")
            expected.remove(member.name)
            with bundle.extractfile(member) as source, (directory / member.name).open("xb") as target:
                shutil.copyfileobj(source, target)
    while sys.stdin.buffer.read(65536):
        pass
except (tarfile.TarError, OSError):
    sys.exit("Could not read the config backup tar archive.")
if expected:
    sys.exit("Config backup is missing required members: " + ", ".join(sorted(expected)))
' "$tmp"; then
    die 'Could not decrypt and validate the config backup.'
fi

env_target=$env_file
env_file=$tmp/.env
require_private_file "$env_file"
require_bundled_db
env_file=$env_target

prepare_config_stage() {
    local source=$1 target=$2 stage=$3
    install -m 600 -T -- "$source" "$stage/restored"
    if [[ -e $target || -L $target ]]; then
        cp -a -- "$target" "$stage/previous"
    fi
}

if [[ -n $backup_env_target ]]; then
    [[ $(realpath -m -- "$backup_env_target") != "$(realpath -m -- "$env_target")" &&
       ! $backup_env_target -ef $BACKUP_AGE_IDENTITY &&
       ! $backup_env_target -ef ${RCLONE_CONFIG:-$HOME/.config/rclone/rclone.conf} ]] ||
        die 'Backup config destination must not replace .env, the age identity, or the rclone config.'
    [[ ! -e $backup_env_target || -f $backup_env_target ]] ||
        die 'Backup config destination must be a file.'
    backup_env_stage=$(mktemp -d -- "$(dirname -- "$backup_env_target")/.env.rebuild.XXXXXXXX")
    prepare_config_stage "$tmp/backup.env" "$backup_env_target" "$backup_env_stage"
fi
[[ ! -e $env_file || -f $env_file ]] || die '.env destination must be a file.'
env_stage=$(mktemp -d -- "$root/.env.rebuild.XXXXXXXX")
prepare_config_stage "$tmp/.env" "$env_file" "$env_stage"
restore_pending=true
mv -fT -- "$env_stage/restored" "$env_file"
if [[ -n $backup_env_stage ]]; then
    mv -fT -- "$backup_env_stage/restored" "$backup_env_target"
fi
require_private_file "$env_file"

compose up -d db
for ((attempt = 0; ; attempt++)); do
    # shellcheck disable=SC2016
    if compose exec -T db sh -ec 'pg_isready -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' >/dev/null 2>&1; then
        break
    fi
    (( attempt < 29 )) || die 'Bundled Postgres did not become ready.'
    sleep 2
done
# shellcheck disable=SC2016
age -d -i "$BACKUP_AGE_IDENTITY" -- "$dump" | compose exec -T db sh -ec '
    exec pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --no-acl --single-transaction
' || die 'Database restore failed; rolling back configuration changes.'
restore_pending=false
compose up -d --build --remove-orphans
wait_for_health
printf '%s\n' 'Remove the age identity from this VM and return it to offline storage.' \
    'Follow docs/oracle-tailscale-runbook.md to re-enable Tailscale Serve and the PantryDB systemd units.'
