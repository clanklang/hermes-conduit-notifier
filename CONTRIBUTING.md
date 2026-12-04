# Contributing to hermes-conduit-notifier

This repo is the Conduit plugin for Hermes (`conduit_push`), the push relay
(`relay/`) and the rooms mailbox (`mailbox/`). The iPhone app is
[hermes-conduit](https://github.com/kaishi00/hermes-conduit).

## Connected features

Most features here have siblings in the app: a tool here and the voice modes
that call it there, a route here and the screen that reads it there. They are
listed in hermes-conduit's
[docs/FEATURE_MAP.md](https://github.com/kaishi00/hermes-conduit/blob/main/docs/FEATURE_MAP.md).
Nobody tends the map separately: each PR that changes a feature keeps its
entry current.

- Before changing a feature, find its entry there and put every sibling on
  your plan, the app's included, before writing code.
- Follow the entry's rulings. Changing a ruling is the maintainer's call;
  record their decision in the entry.
- In the PR, fill in Siblings: name the entry, or the hermes-conduit PR that
  adds or updates it, then for each sibling say done, not needed (and why),
  or a gap left open. "No mapped feature" is only for a change with no
  siblings in the app. A refactor that changes no behavior and no
  user-facing or model-facing text (tool descriptions and results included)
  has none and needs no new entry; if it moves a file the map lists, update
  that path in hermes-conduit.
- When the change alters an entry, update it in hermes-conduit. A feature
  with siblings in the app and no entry gets one there, and a fix that brings
  a sibling in line with an earlier change it missed adds that sibling to the
  entry.
- Text that describes a behavior is one of its siblings: tool descriptions and
  results the models read, README.md, and the app's briefings and Settings text.
- Conduit for desktop
  ([hermes-conduit-desktop](https://github.com/kaishi00/hermes-conduit-desktop))
  reads the same routes and tools the phone does. Check the feature map's
  Desktop app line when a change affects those routes or tools, and note any
  desktop changes or follow-ups in the PR. Keep the desktop compatible where
  it's cheap, but never hold or narrow a Conduit feature for it.

## Dashboard routes

Hermes loads `dashboard/plugin_api.py` by path (`dashboard/manifest.json`'s
`api`). It only loads `dashboard/api/`, one module per feature, and lists
them: the routes and the code behind them are in the modules
(notifier#443). `tests/test_api_layout.py` holds these rules.

- A route goes in its feature's module. A new feature gets a module of its
  own: add it to `MODULES` in `dashboard/api/__init__.py` and to
  plugin_api.py's list, in the same place.
- A module takes another's names through the module: `from . import core` at
  the top, then `core.TokenError`, never `from .core import TokenError`. So a
  test that replaces `api.core._calls_home` replaces it for every module.
- Every module is created before the first one runs, then they run in
  `MODULES` order. A module's top-level statements (a base class, a default, a
  constant made from another module's) may use only the modules above it; its
  functions may use any of them.
- Every route is on core's router (`router = core.router`), behind
  `core._note_conduit_request`; no module makes a router of its own. No two
  routes answer the same request, so the order never decides one.
- What three or more features use goes in `core`.
- A module stays under 150 KB, small enough for an agent or a reviewer to
  read whole. Past that, give part of it a module of its own.
- Tests and probes reach a name through its module:
  `api.watch_jobs.WATCH_JOB_TOOLS`, `monkeypatch.setattr(api.core, "_calls_home", ...)`,
  a probe's `hasattr(module.watch_audio, "_WatchAudioBridge")`.

A branch that still has the single file runs `git fetch origin`, merges main
from just before the split (f68d017), and takes the script from the split
itself, since f68d017 doesn't have it:
`git checkout 824948f -- scripts/split_plugin_api.py`. Then it runs
`python3 scripts/split_plugin_api.py write`, commits, merges the split
(824948f), where only its own changes conflict, and then merges main.
Merging main straight after the write would show main's later changes to
the modules as conflicts too.

## Plugin version

A version bump changes `plugin.yaml` and `dashboard/manifest.json` together
and adds a new entry on top of `CHANGELOG.md` (Conduit shows it as the update
notice). `conduit/notifications/events.py` reads its version from `plugin.yaml`, and the tests check
that the manifest and the changelog agree with it. Parallel PRs
often pick the same next number, so take the next free version on main right
before merging. CI fails a PR whose version main already has.

## Tests

Install uv and Node 22.13 or later (the relay and mailbox integration tests
need Node). From the checkout root:

    uv sync --project dev --locked
    uv run --project dev --locked python dev/test_lanes.py check-pins
    uv run --project dev --locked ruff check
    uv run --project dev --locked ruff format --check
    uv run --project dev --locked ty check --python dev/.venv
    uv run --project dev --locked python dev/test_lanes.py unit -q -n 4 --dist worksteal
    for shard in 1 2 3; do
        uv run --project dev --locked python dev/test_lanes.py "integration-$shard" -q -n 4 --dist worksteal
    done
    uv run --project dev --locked python dev/test_lanes.py personas -q -n 4 --dist worksteal
    (cd relay && npm test)
    (cd mailbox && npm test)

The dev lock uses Python 3.13 and does not install the plugin as a package.
Ruff and ty initially check the lane runner only; they do not require a
repo-wide cleanup. When changing a runtime pin, update the matching entry
in `dev/pyproject.toml` and regenerate the lock with `uv lock --project dev`.

Fast (including the changelog), three integration shards, Relay and Mailbox
run on every PR and push to main. New plugin test files default to the unit
lane; assign slower or service-dependent files to a shard in
`dev/test_lanes.py`. Pulse personas run on changes to Python sources, test
fixtures, dev tooling, and other inputs listed in the workflow, and nightly
or on demand. To inspect a lane's test IDs, use `--collect-only -q`
in place of the execution flags above.

## Upstream contract

`upstream/` runs the plugin against a real Hermes dashboard, so a Hermes change
that breaks us shows up from the daily canary rather than from users
(`.github/workflows/upstream-contract.yml`; it runs on every PR, and every
morning on the newest canary and release, opening one `upstream-break` issue
per failure). Every PR, because Hermes' install scan reads every file the
plugin ships: `upstream/test_install_scan.py` fails on a finding that would
hold the update, a README example included.

- `upstream/contract.yml` lists the Hermes modules and names the plugin imports
  and the routes it serves. That part is generated: after adding a Hermes
  import or a route, run `python3 upstream/contract.py write` and commit it
  (the plugin suite fails until you do). Say what a new integration point
  feeds in `notes`.
- A test of upstream behavior checks the behavior we need, never the broken
  one. When upstream breaks it and we work around it, list it under
  `known_failures` with its signature: it reports as a known failure until
  upstream fixes it, then fails so the workaround gets another look.
- Tests check where a request landed (which profile's settings it used), not
  only that it was answered.
- `upstream/acceptance_coordination.py` is not a test: it runs the
  coordination cases (a Bot Chat keeping its workstreams in step) against a
  host's real models, in a throwaway Hermes home, and writes what happened
  for a person to read. Run it on a test host after changing the watch, the
  board or the coordination rules; its docstring has the command.

The contract runs in four parallel lanes in Hermes's own environment:
dashboard, gateway, install (including the full install scan), and workers.
Locally (Linux or macOS), install the release or canary you want to check:

    ref=v0.23.6
    upstream/install-hermes.sh "$ref" /tmp/hermes
    for lane in dashboard gateway install workers; do
        HERMES_REF="$ref" HERMES_BIN=/tmp/hermes/.venv/bin/hermes \
            /tmp/hermes/.venv/bin/python dev/test_lanes.py "$lane" -rfEsxX -p no:cacheprovider
    done

## Fork PRs

Open a PR from a fork as a draft if it isn't ready for review. GitHub Actions
runs the test and Hermes compatibility checks on PRs; GitHub may require a
maintainer to approve a first-time contributor's runs.
Maintain branch protection with the stable `Tests required` and
`Hermes contract required` checks.
