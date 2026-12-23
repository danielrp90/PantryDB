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
ts=$(date -u +%Y%m%dT%H%M%SZ)
dump=$tmp/pantrydb-${ts}.dump.age
config=$tmp/pantrydb-${ts}.config.tar.gz.age
revision=$(git -C "$root" rev-parse --verify HEAD 2>/dev/null) || revision=unavailable

# shellcheck disable=SC2016
compose exec -T db sh -ec '
    exec pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom --no-owner --no-acl
' | age -r "$BACKUP_AGE_RECIPIENT" > "$dump"
python3 - "$env_file" "$backup_env_file" "$ts" "$revision" <<'PY' |
import io
import sys
import tarfile

env, backup_env, timestamp, revision = sys.argv[1:]
manifest = f"timestamp_utc={timestamp}\ngit_head={revision}\n".encode()
with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz") as bundle:
    bundle.add(env, arcname=".env", recursive=False)
    bundle.add(backup_env, arcname="backup.env", recursive=False)
    entry = tarfile.TarInfo("manifest.txt")
    entry.mode = 0o600
    entry.size = len(manifest)
    bundle.addfile(entry, io.BytesIO(manifest))
PY
    age -r "$BACKUP_AGE_RECIPIENT" > "$config"
[[ -s $dump && -s $config ]] || die 'An encrypted backup is empty; nothing was uploaded.'

"${rclone_cmd[@]}" copy "$tmp" "$BACKUP_RCLONE_REMOTE"
"${rclone_cmd[@]}" delete "$BACKUP_RCLONE_REMOTE" --min-age "${retention}d" \
    --include '/pantrydb-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z.dump.age' \
    --include '/pantrydb-[0-9][0-9][0-9][0-9][0-9][0-9][0-9][0-9]T[0-9][0-9][0-9][0-9][0-9][0-9]Z.config.tar.gz.age'
printf 'Uploaded %s and %s; applied %s-day retention.\n' "${dump##*/}" "${config##*/}" "$retention"
