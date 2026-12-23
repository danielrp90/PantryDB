#!/usr/bin/env bash
set -euo pipefail
umask 077

# shellcheck source=deploy/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

usage() {
    die 'Usage: restore.sh [--yes] {path.dump.age | --from-remote [filename|latest]}'
}

is_backup_name() {
    [[ $1 =~ ^pantrydb-[0-9]{8}T[0-9]{6}Z\.dump\.age$ ]]
}

archive=
remote=
assume_yes=false
while (( $# )); do
    case $1 in
        --yes) assume_yes=true ;;
        --from-remote)
            [[ -z $archive && -z $remote ]] || usage
            remote=latest
            if [[ -n ${2:-} && $2 != -* ]]; then
                remote=$2
                shift
            fi
            ;;
        -*) usage ;;
        *)
            [[ -z $archive && -z $remote ]] || usage
            archive=$1
            ;;
    esac
    shift
done
[[ -n $archive || -n $remote ]] || usage

require_private_file "$env_file"
require_bundled_db
: "${BACKUP_AGE_IDENTITY:?Set BACKUP_AGE_IDENTITY to the age private key file path.}"
require_private_file "$BACKUP_AGE_IDENTITY"

tmp=
backend_stopped=false
cleanup() {
    local status=$?
    if $backend_stopped; then
        if ! compose start backend; then
            printf '%s\n' 'Could not restart the backend; check Compose status.' >&2
            status=1
        elif ! compose restart frontend; then
            printf '%s\n' 'Could not restart the frontend; check Compose status.' >&2
            status=1
        elif ! (wait_for_health); then
            status=1
        fi
    fi
    if [[ -n $tmp ]]; then
        rm -rf -- "$tmp"
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

if [[ -n $remote ]]; then
    load_backup_remote
    if [[ $remote == latest ]]; then
        files=$("${rclone_cmd[@]}" lsf --files-only "$BACKUP_RCLONE_REMOTE")
        remote=
        while IFS= read -r candidate; do
            if is_backup_name "$candidate" && [[ $candidate > $remote ]]; then
                remote=$candidate
            fi
        done <<< "$files"
        [[ -n $remote ]] || die 'No PantryDB backups found on the remote.'
    fi
    is_backup_name "$remote" || die 'Invalid remote backup filename.'
    tmp=$(mktemp -d)
    archive=$tmp/$remote
    "${rclone_cmd[@]}" copyto "${BACKUP_RCLONE_REMOTE%/}/$remote" "$archive"
fi

[[ $archive == *.dump.age && -f $archive && -s $archive ]] || die 'Expected a non-empty .dump.age file.'
if ! $assume_yes; then
    printf 'Restore %s into the PantryDB database, replacing backed-up objects? [y/N] ' "${archive##*/}" >&2
    if ! read -r answer || [[ $answer != [yY] && $answer != [yY][eE][sS] ]]; then
        die 'Restore cancelled.'
    fi
fi

acquire_deploy_lock
age -d -i "$BACKUP_AGE_IDENTITY" -- "$archive" > /dev/null
backend_stopped=true
compose stop backend
# shellcheck disable=SC2016
age -d -i "$BACKUP_AGE_IDENTITY" -- "$archive" | compose exec -T db sh -ec '
    exec pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --clean --if-exists --no-owner --no-acl --single-transaction
'
printf '%s\n' 'Database restored; restarting the backend.'
