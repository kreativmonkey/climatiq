# Contributing to ClimatIQ

Start with the [installation guide](README.md#get-started) and [heating permissions](docs/heating.md). The Home Assistant integration owns device access. The local app receives measurements and checks proposed adjustments.

## Project layout

| Path | Contents |
| --- | --- |
| `custom_components/climatiq/` | Home Assistant integration, setup dialogs, heating model and dashboard cards |
| `app/` | Local app, HTTP API and container definition |
| `integration_tests/` | Tests with synthetic measurements, simulated devices and browser fixtures |
| `scripts/package_ha.py` | File lists for the distribution archives |
| `docs/` | User guides, reference material and dashboard screenshots |

## Set up and test

Run these commands from the repository root with Nix flakes enabled. The development shell provides the tools. Initial setup downloads Python and browser dependencies.

```sh
nix develop -c just
nix develop -c just ha-setup
nix develop -c just ha-check
nix develop -c just ha-smoke
```

- `ha-check` builds the packages, runs Ruff and tests the app, integration and cards.
- `ha-smoke` installs the archives in a temporary local Home Assistant instance with simulated devices.
- `ha-package` builds the archives in `dist/`. Include any new guide linked from the packaged README in the integration file list.

To run a single test module after setup, use the test environment directly.

```sh
nix develop -c .venv/bin/python -m pytest -c /dev/null -p no:cacheprovider --asyncio-mode=auto -q integration_tests/test_integration.py
```

For dashboard changes, check narrow screens, Home Assistant languages and themes, and keyboard navigation.

## Prepare a contribution

Write public documentation in English. Use fictional entity IDs and synthetic observations. Keep private notes, measurements, models, credentials and identifying information out of commits. Review both the file list and the content before submitting changes.

```sh
git diff --cached --name-only
git diff --cached
```
