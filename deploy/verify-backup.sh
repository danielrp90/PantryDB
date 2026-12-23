#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=deploy/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

max_age=
case $# in
    0) ;;
    2) [[ $1 == --max-age-hours && -n $2 ]] || die 'Usage: verify-backup.sh [--max-age-hours N]'
       max_age=$2 ;;
    *) die 'Usage: verify-backup.sh [--max-age-hours N]' ;;
esac

load_backup_remote
max_age=${max_age:-${BACKUP_MAX_AGE_HOURS:-36}}
[[ $max_age =~ ^[1-9][0-9]*$ ]] || die 'Maximum backup age must be a positive integer.'
load_backup_inventory
now=$(date -u +%s)

prefix=$(latest_backup_pair "$now") ||
    die 'No complete non-empty backup pair with a valid, non-future timestamp on the remote.'
epoch=$(backup_epoch "$prefix")
age_seconds=$((now - epoch))
age_hours=$(((age_seconds + 3599) / 3600))
if (( ${#age_hours} > ${#max_age} )) ||
    { (( ${#age_hours} == ${#max_age} )) && [[ $age_hours > $max_age ]]; }; then
    die "Latest backup pair $prefix is stale (limit: $max_age hours)."
fi

dump=$prefix.dump.age
config=$prefix.config.tar.gz.age
age_label="$((age_seconds / 3600))h $((age_seconds % 3600 / 60))m old"
printf 'dump: %s (%s bytes, %s)\nconfig: %s (%s bytes, %s)\n' \
    "$dump" "${backup_sizes[$dump]}" "$age_label" "$config" "${backup_sizes[$config]}" "$age_label"
