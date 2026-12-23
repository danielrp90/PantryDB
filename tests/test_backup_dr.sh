#!/usr/bin/env bash
set -euo pipefail
umask 077

root=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
mkdir -p "$tmp"/{bin,checkout/deploy,remote/backups}
cp -- "$root"/deploy/{common,backup,verify-backup,rebuild}.sh "$tmp/checkout/deploy/"
scripts=$tmp/checkout/deploy
remote=$tmp/remote/backups

export BACKUP_ENV_FILE=$tmp/backup.env BACKUP_AGE_IDENTITY=$tmp/identity
export FIXTURE=$tmp RESTORED_DUMP=$tmp/restored.dump
age-keygen -o "$BACKUP_AGE_IDENTITY" 2>"$tmp/age-keygen.log"
printf '[local]\ntype = local\n' > "$tmp/rclone.conf"
printf 'BACKUP_RCLONE_REMOTE=local:%q\nBACKUP_AGE_RECIPIENT=%q\nRCLONE_CONFIG=%q\n' \
    "$remote" "$(age-keygen -y "$BACKUP_AGE_IDENTITY")" "$tmp/rclone.conf" > "$BACKUP_ENV_FILE"
cp -- "$root/.env.example" "$tmp/expected.env"
cp -- "$tmp/expected.env" "$tmp/checkout/.env"
printf 'PGDMP fixture Postgres dump\n' > "$tmp/expected.dump"

cat > "$tmp/bin/docker" <<'BASH'
#!/usr/bin/env bash
set -euo pipefail
[[ $1 == compose && $2 == --env-file ]]
env_file=$3
shift 3
while [[ $1 == -f || $1 == --profile ]]; do shift 2; done
cmp "$env_file" "$FIXTURE/expected.env"
case $1 in
    config)
        printf '{"services":{"backend":{"environment":{"DATABASE_URL":"postgresql://db/pantrydb"}},"db":{"environment":{"POSTGRES_DB":"pantrydb"}}}}\n'
        ;;
    up)
        [[ $* == 'up -d db' || $* == 'up -d --build --remove-orphans' ]]
        ;;
    exec)
        case $6 in
            *pg_dump*) cat "$FIXTURE/expected.dump" ;;
            *pg_isready*) [[ $6 == *'-h 127.0.0.1'* ]] ;;
            *pg_restore*)
                [[ $6 == *'--clean --if-exists --no-owner --no-acl --single-transaction'* ]]
                cat > "$RESTORED_DUMP"
                [[ ${FAIL_RESTORE:-0} != 1 ]]
                ;;
            *) exit 1 ;;
        esac
        ;;
    *) exit 1 ;;
esac
BASH
cat > "$tmp/bin/curl" <<'BASH'
#!/usr/bin/env bash
printf '200'
BASH
chmod +x "$tmp/bin/docker" "$tmp/bin/curl"
export PATH="$tmp/bin:$PATH"

expect_failure() {
    local pattern=$1
    shift
    if "$@" >"$tmp/failure.log" 2>&1; then
        printf 'Expected failure: %s\n' "$pattern" >&2
        exit 1
    fi
    if ! grep -Fq -- "$pattern" "$tmp/failure.log"; then
        cat "$tmp/failure.log" >&2
        exit 1
    fi
}

old=pantrydb-20000101T000000Z
non_timestamp=pantrydb-abcdefghTijklmnZ
touch -d '40 days ago' "$remote/$old.dump.age" "$remote/$old.config.tar.gz.age" \
    "$remote/$non_timestamp.dump.age" "$remote/$non_timestamp.config.tar.gz.age" "$remote/unrelated"
"$scripts/backup.sh"
[[ ! -e $remote/$old.dump.age && ! -e $remote/$old.config.tar.gz.age && -f $remote/unrelated ]]
[[ -f $remote/$non_timestamp.dump.age && -f $remote/$non_timestamp.config.tar.gz.age ]]
dumps=("$remote"/pantrydb-[0-9]*.dump.age)
[[ ${#dumps[@]} == 1 && -s ${dumps[0]} ]]
dump=${dumps[0]}
config=${dump%.dump.age}.config.tar.gz.age
[[ -s $config ]]
stamp=${dump##*/pantrydb-}
stamp=${stamp%.dump.age}
age -d -i "$BACKUP_AGE_IDENTITY" "$config" |
    tar -xzO manifest.txt | grep -Fx "timestamp_utc=$stamp" >/dev/null
"$scripts/verify-backup.sh"
expect_failure 'must be a positive integer' "$scripts/verify-backup.sh" --max-age-hours 0

rm -- "$tmp/checkout/.env"
future=$remote/pantrydb-$(date -u -d '2 hours' +%Y%m%dT%H%M%SZ)
invalid=$remote/pantrydb-$(date -u +%Y)1399T000000Z
unpaired_dump=$remote/pantrydb-$(date -u -d '10 minutes ago' +%Y%m%dT%H%M%SZ).dump.age
unpaired_config=$remote/pantrydb-$(date -u -d '20 minutes ago' +%Y%m%dT%H%M%SZ).config.tar.gz.age
for prefix in "$future" "$invalid"; do
    cp -- "$dump" "$prefix.dump.age"
    cp -- "$config" "$prefix.config.tar.gz.age"
done
cp -- "$dump" "$unpaired_dump"
cp -- "$config" "$unpaired_config"
"$scripts/verify-backup.sh" > "$tmp/verified.log"
grep -F "dump: ${dump##*/} " "$tmp/verified.log"
grep -F "config: ${config##*/} " "$tmp/verified.log"
"$scripts/rebuild.sh" --yes --restore-backup-env "$tmp/restored-backup.env" > "$tmp/rebuild.log"
grep -Fx "Dump: ${dump##*/}" "$tmp/rebuild.log"
grep -Fx "Config: ${config##*/}" "$tmp/rebuild.log"
cmp -- "$tmp/expected.env" "$tmp/checkout/.env"
cmp -- "$BACKUP_ENV_FILE" "$tmp/restored-backup.env"
cmp -- "$tmp/expected.dump" "$RESTORED_DUMP"
[[ $(stat -c %a -- "$tmp/checkout/.env") == 600 && $(stat -c %a -- "$tmp/restored-backup.env") == 600 ]]

rm -- "$tmp/checkout/.env" "$RESTORED_DUMP"
expect_failure 'Rebuild cancelled' "$scripts/rebuild.sh" --dump "$dump" --config "$config" </dev/null
ln -s expected.env "$tmp/.env"
tar -cz -C "$tmp" .env | age -r "$(age-keygen -y "$BACKUP_AGE_IDENTITY")" > "$tmp/unsafe.config.tar.gz.age"
expect_failure 'Unexpected, duplicate or non-regular member' "$scripts/rebuild.sh" \
    --yes --dump "$dump" --config "$tmp/unsafe.config.tar.gz.age"
printf 'not an encrypted file\n' > "$tmp/corrupt.dump.age"
expect_failure 'Could not decrypt the dump backup' "$scripts/rebuild.sh" \
    --yes --dump "$tmp/corrupt.dump.age" --config "$config"
[[ ! -e $tmp/checkout/.env && ! -e $RESTORED_DUMP ]]

printf 'previous app configuration\n' > "$tmp/previous.env"
printf 'previous backup configuration\n' > "$tmp/previous-backup.env"
cp -- "$tmp/previous.env" "$tmp/checkout/.env"
cp -- "$tmp/previous-backup.env" "$tmp/restored-backup.env"
printf 'not a PostgreSQL archive\n' | age -r "$(age-keygen -y "$BACKUP_AGE_IDENTITY")" > "$tmp/not-pg.dump.age"
expect_failure 'missing PGDMP header' "$scripts/rebuild.sh" --yes --dump "$tmp/not-pg.dump.age" --config "$config" \
    --restore-backup-env "$tmp/restored-backup.env"
cmp -- "$tmp/previous.env" "$tmp/checkout/.env"
cmp -- "$tmp/previous-backup.env" "$tmp/restored-backup.env"
[[ ! -e $RESTORED_DUMP ]]
expect_failure 'Database restore failed' env FAIL_RESTORE=1 "$scripts/rebuild.sh" --yes --dump "$dump" --config "$config" \
    --restore-backup-env "$tmp/restored-backup.env"
cmp -- "$tmp/expected.dump" "$RESTORED_DUMP"
cmp -- "$tmp/previous.env" "$tmp/checkout/.env"
cmp -- "$tmp/previous-backup.env" "$tmp/restored-backup.env"
[[ $(stat -c %a -- "$tmp/checkout/.env") == 600 && $(stat -c %a -- "$tmp/restored-backup.env") == 600 ]]
rm -- "$tmp/checkout/.env" "$tmp/restored-backup.env"
expect_failure 'Database restore failed' env FAIL_RESTORE=1 "$scripts/rebuild.sh" --yes --dump "$dump" --config "$config" \
    --restore-backup-env "$tmp/restored-backup.env"
[[ ! -e $tmp/checkout/.env && ! -e $tmp/restored-backup.env ]]

mv -- "$dump" "$tmp/dump.age"
expect_failure 'No complete non-empty backup pair' "$scripts/verify-backup.sh"
expect_failure 'No complete non-empty backup pair' "$scripts/rebuild.sh" --yes --from-remote latest
stale=$remote/pantrydb-$(date -u -d '2 days ago' +%Y%m%dT%H%M%SZ)
cp -- "$tmp/dump.age" "$stale.dump.age"
cp -- "$config" "$stale.config.tar.gz.age"
expect_failure 'is stale' "$scripts/verify-backup.sh"
"$scripts/verify-backup.sh" --max-age-hours 72
"$scripts/rebuild.sh" --yes --from-remote latest > "$tmp/rebuild.log"
grep -Fx "Dump: ${stale##*/}.dump.age" "$tmp/rebuild.log"
expect_failure 'Missing or empty dump or config' "$scripts/rebuild.sh" --yes --from-remote "$stamp"
mv -- "$tmp/dump.age" "$dump"
rm -- "$config" "$stale.config.tar.gz.age"
expect_failure 'No complete non-empty backup pair' "$scripts/verify-backup.sh"
touch -- "$config"
expect_failure 'No complete non-empty backup pair' "$scripts/verify-backup.sh"

printf '%s\n' 'DR smoke test passed (real age/rclone with a local remote; Compose mocked).'
