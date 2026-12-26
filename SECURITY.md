# Security policy

## Supported versions

Security fixes are applied to the `main` branch.

## Reporting a vulnerability

If the repository has GitHub private vulnerability reporting enabled, use
the [private reporting form](https://github.com/danielrp90/PantryDB/security/advisories/new).
Otherwise, ask the maintainers for a private reporting channel without
sharing details. Do not post vulnerabilities in public issues, pull
requests, or discussions.

Include the affected commit or image tag, the impact, and enough detail
for a maintainer to reproduce the issue. Redact secrets, account details,
and private hostnames. Use the [issue tracker](https://github.com/danielrp90/PantryDB/issues)
for ordinary bugs.

## Running PantryDB privately

Keep demo sign-in off outside local development, complete the first sign-in
before making a new installation reachable, and use an account allowlist on
shared deployments. Follow the [private deployment and backup runbook](docs/oracle-tailscale-runbook.md)
for HTTPS, tailnet access, and encrypted backups.
