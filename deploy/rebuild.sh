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
cleanup() {
    [[ -z $env_stage ]] || rm -f -- "$env_stage"
    [[ -z $backup_env_stage ]] || rm -f -- "$backup_env_stage"
    rm -rf -- "$tmp"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -n $remote ]]; then
    load_backup_remote
    load_backup_inventory
    if [[ $remote == latest ]]; then
        for name in "${!backup_sizes[@]}"; do
            is_dump_backup_name "$name" || continue
            match=${name%.dump.age}.config.tar.gz.age
            if [[ -n ${backup_sizes[$match]:-} && $name > $dump ]]; then
                dump=$name
                config=$match
            fi
        done
        if [[ -z $dump ]]; then
            dump=$(latest_backup_name dump)
            config=$(latest_backup_name config)
            [[ -n $dump && -n $config ]] || die 'No non-empty dump and config backups found on the remote.'
            printf '%s\n' 'No matching timestamp pair found; using the latest dump and config independently.' >&2
        fi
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

age -d -i "$BACKUP_AGE_IDENTITY" -- "$dump" >/dev/null || die 'Could not decrypt the dump backup.'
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
if [[ -n $backup_env_target ]]; then
    [[ $(realpath -m -- "$backup_env_target") != "$(realpath -m -- "$env_target")" &&
       ! $backup_env_target -ef $BACKUP_AGE_IDENTITY &&
       ! $backup_env_target -ef ${RCLONE_CONFIG:-$HOME/.config/rclone/rclone.conf} ]] ||
        die 'Backup config destination must not replace .env, the age identity, or the rclone config.'
    [[ ! -e $backup_env_target || -f $backup_env_target ]] ||
        die 'Backup config destination must be a file.'
    backup_env_stage=$(mktemp -- "$(dirname -- "$backup_env_target")/.env.rebuild.XXXXXXXX")
    install -m 600 -T -- "$tmp/backup.env" "$backup_env_stage"
fi
[[ ! -e $env_file || -f $env_file ]] || die '.env destination must be a file.'
env_stage=$(mktemp -- "$root/.env.rebuild.XXXXXXXX")
install -m 600 -T -- "$tmp/.env" "$env_stage"
mv -fT -- "$env_stage" "$env_file"
if [[ -n $backup_env_stage ]]; then
    mv -fT -- "$backup_env_stage" "$backup_env_target"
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
'
compose up -d --build --remove-orphans
wait_for_health
printf '%s\n' 'Remove the age identity from this VM and return it to offline storage.' \
    'Follow docs/oracle-tailscale-runbook.md to re-enable Tailscale Serve and the PantryDB systemd units.'
