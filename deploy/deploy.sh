#!/usr/bin/env bash
set -euo pipefail

# shellcheck source=deploy/common.sh
source "$(dirname -- "${BASH_SOURCE[0]}")/common.sh"

case ${1:-} in
    '') [[ $# == 0 ]] || die 'Usage: deploy.sh [--with-llm]' ;;
    --with-llm) [[ $# == 1 ]] || die 'Usage: deploy.sh [--with-llm]'; compose_profile=(--profile llm) ;;
    *) die 'Usage: deploy.sh [--with-llm]' ;;
esac

require_private_file "$env_file"
compose up -d --build --remove-orphans
compose ps
wait_for_health
