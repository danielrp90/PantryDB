# Contributing to PantryDB

Use [GitHub Issues](https://github.com/danielrp90/PantryDB/issues) for bugs
and feature requests. For a bug, include the app version or commit, your
setup (local Compose or VM), steps to reproduce, and what you expected.
Remove account details, hostnames, and secrets from logs or screenshots.
Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md).

1. Fork and clone the repository, then create a branch from `main`.
2. Follow the [local setup](README.md#run-locally). Use local demo sign-in
   or the test doubles for changes that don't need a live provider.
3. Keep changes focused and update tests, documentation, and examples
   alongside any behavior or configuration changes. Never commit `.env`,
   provider credentials, recovery keys, or personal data.
4. Run the [CI checks](README.md#tests-and-ci) and any relevant cases in the
   [acceptance test plan](docs/acceptance-test-plan.md). Open a pull request
   against `main` with a summary and the checks you ran.
