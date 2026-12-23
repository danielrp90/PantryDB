#!/usr/bin/env bash
set -euo pipefail

if [[ $# == 1 && $1 == --reset ]]; then
    tailscale serve reset
    exit
fi
if [[ $# != 0 ]]; then
    printf '%s\n' 'Usage: tailscale-serve.sh [--reset]' >&2
    exit 1
fi

fqdn=$(tailscale status --json | python3 -c '
import json, sys

status = json.load(sys.stdin)
fqdn = (status.get("Self") or {}).get("DNSName", "").rstrip(".")
if status.get("BackendState") != "Running" or not fqdn.endswith(".ts.net"):
    sys.exit("Tailscale must be connected with a tailnet DNS name before configuring Serve.")
print(fqdn)
')
tailscale serve --bg --https=443 http://127.0.0.1:3000
tailscale serve status
printf 'PantryDB: https://%s\n' "$fqdn"
