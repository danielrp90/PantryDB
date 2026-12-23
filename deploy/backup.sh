#!/usr/bin/env bash
set -euo pipefail
umask 077

# shellcheck source=deploy/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

require_private_file "$env_file"
require_bundled_db
load_backup_remote
: "${BACKUP_AGE_RECIPIENT:?Set BACKUP_AGE_RECIPIENT to the age public recipient.}"
retention=${BACKUP_RETENTION_DAYS:-30}
[[ $retention =~ ^[1-9][0-9]*$ ]] || die 'BACKUP_RETENTION_DAYS must be a positive integer.'

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
archive=$tmp/pantrydb-$(date -u +%Y%m%dT%H%M%SZ).dump.age

# shellcheck disable=SC2016
compose exec -T db sh -ec '
    exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --no-owner --no-acl
' | age -r "$BACKUP_AGE_RECIPIENT" > "$archive"
[[ -s $archive ]] || die 'Encrypted backup is empty; nothing was uploaded.'

"${rclone_cmd[@]}" copy "$archive" "$BACKUP_RCLONE_REMOTE"
"${rclone_cmd[@]}" delete "$BACKUP_RCLONE_REMOTE" --min-age "${retention}d" \
    --include '/pantrydb-????????T??????Z.dump.age'
printf 'Uploaded %s; applied %s-day retention.\n' "${archive##*/}" "$retention"
