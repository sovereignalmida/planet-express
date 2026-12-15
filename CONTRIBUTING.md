# Contributing

## Dev setup

```bash
python3 -m venv venv
scripts/install_deps.sh venv/bin/python requirements-dev.lock
```

This installs exactly the versions `requirements-dev.lock` names, hash-checked: the runtime dependencies at the same pins
every host runs (`requirements.lock`), plus the setup wizard's, `ruff` and `pytest-xdist`. Then the checkout itself,
editable.

**Changing a dependency** (4.14): edit `pyproject.toml` if a floor or a new package is involved, then run
`scripts/lock.sh` (keeps every pin that still fits), `scripts/lock.sh --upgrade-package NAME` (one package) or
`scripts/lock.sh --upgrade` (everything); it needs [uv](https://docs.astral.sh/uv/) and prints the version changes for the
CHANGELOG. Never edit a lock by hand: CI runs `scripts/lock.sh --check`. Re-run `install_deps.sh` afterwards. A weekly CI
job (`deps-latest.yml`) tries the newest releases of everything and fails visibly if one would break PE; it never
commits. It also puts the `pe-*` commands in `venv/bin`. Editable is the only supported
install, because the code reads `templates/`, `static/` and `scripts/` from the checkout. Python 3.11+ is required — the
codebase uses newer syntax that older interpreters can't parse (see `deploy.sh`'s own preflight
check).

## Running lint and tests locally

```bash
venv/bin/ruff check .
venv/bin/pytest
```

Use the pinned ruff (`venv/bin/ruff`, from the `dev` extra). The rule set is that version's defaults, so another ruff
version would report different rules. pyproject.toml's `required-version` makes any other version refuse to run, so a
`uvx ruff` or a system ruff tells you so instead of rewriting files that have nothing to do with your change.

`venv/bin/pytest -n auto` runs the suite across every core: about 4 minutes on four cores, against 11-12 serially.
A test that writes shared state, such as a file in the source tree or a fixed socket path, must keep it per test
(`tmp_path`, or the `isolated_widgets` fixture for widget files): parallel workers share the checkout.

Both run in CI (`.github/workflows/ci.yml`) on every push/PR. The test suite is pure-logic only —
state-schema round-trips, safety-check allow/deny rules, notifier/dashboard/template rendering
against faked collaborators. It never touches a real Docker daemon, sudo, or systemd, so it can't
catch everything; see README.md's "What's tested, what isn't" section for what still requires a
manual pre-release check against a real host.

## Making a change

- Keep specs small and independent rather than bundling unrelated changes into one PR.
- If your change touches `planet_express/agents/bender.py`'s safety checks, sudo/execution scope, or
  `planet_express/agents/farnsworth.py`'s planning/approval logic, read the second-review gate in `CLAUDE.md` first
  — it applies to contributions too, not just the maintainer's own work.
- Add or update tests for any pure-logic change. If a change can only be verified against a real
  Docker/sudo environment, say so explicitly in the PR description rather than leaving it implied.

## Reporting bugs / proposing changes

Open a GitHub issue or PR. For anything touching safety/execution logic, include what you tested
it against (unit tests, a real homelab, both).
