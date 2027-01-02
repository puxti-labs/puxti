# AGENTS.md

Context for AI coding assistants working on Puxti. Read before making
non-trivial changes.

## What Puxti does

Puxti is a Python CLI that builds a knowledge graph from a dbt project,
detects schema and semantic changes, and generates downstream updates as
reviewable GitHub PRs. Commands are registered in `src/puxti/cli/__init__.py`
(one module per command in `src/puxti/cli/`).

## Repo layout

- `src/puxti/cli/` — entry point. One Typer command per module (`capture.py`,
  `scan.py`, …); `_app.py` holds the Typer apps, `_shared.py` the console/runner
  helpers, and `__init__.py` assembles `app` (import order = help listing order).
  The `describe` overview displays entity IDs for use with other commands.
- `src/puxti/core/` — engine. `scanner.py` populates the graph from producer
  connectors; `capture.py` and `redefine.py` propagate changes; `corrector.py`
  fixes inferred definitions; `graph.py` is the high-level graph interface;
  `resolution.py` resolves cross-connector table, column and metric references
  at scan time; `ingestion.py` links dbt sources to the dlt tables they read and
  finds what reads one; `staleness.py` compares the graph's scan runs with the
  connectors' files now, for `scan --if-changed`, `health` and the MCP tools,
  and `git_state.py` reads the commit a scan read and whether origin's base
  branch moved past it (argument lists and a timeout; any failure is unknown). `bi_validate.py` checks BI specs against the dbt project's
  `target/` files for `puxti validate`, offline; `bi_impact.py` compares two
  dbt builds for `puxti impact --state`; both read the `target/` files through
  `dbt_artifacts.py`.
- `src/puxti/connectors/` — integrations. `dbt.py` parses manifests (models, sources, MetricFlow metrics) and
  generates SQL diffs; `github.py` opens PRs; `airflow.py` parses DAGs;
  `prisma.py` parses schema.prisma; `sql_views.py` parses CREATE VIEW files
  (sqlglot); `bi_specs.py` reads BI specs through `puxti-bi-core` and never
  writes them; `dlt.py` reads exported dlt schemas, never writes them. Each connector implements the interface in `base.py`;
  `registry.py` builds whatever `.puxti.yml` configures — the CLI never
  constructs a producer class directly (except capture's dbt, whose
  project_dir is flag/env-driven).
- `src/puxti/models.py` — pydantic entity, edge, and event types shared
  across modules.
- `src/puxti/propagation/engine.py` — orchestrates connectors during
  propagation.
- `src/puxti/settings.py` — pydantic settings, reads from `.env`.
- `src/puxti/workspace.py` — discovers and loads `.puxti.yml`.
- `tests/` — mirrors `src/puxti/`.
- `packages/` — uv workspace members, released with puxti under one version.
  `packages/puxti-bi-core/` holds the BI spec schema (datasets, charts, dashboards
  as YAML), its JSON Schema and the checks between specs (`checks.py`); it
  must never import `puxti`. puxti depends on
  it pinned to its own version (`tests/test_package_versions.py` checks the
  pin, so a release bumps it too). See `docs/bi-specs.md` and issue #28.
  After changing the spec models, run `make bi-schema` and commit the
  regenerated JSON Schema.

## Conventions

- Type hints on all function signatures. Run `uv run ruff check src/ packages/`
  to verify.
- Format with `uv run ruff format src/ packages/`.
- Pydantic for data models. No raw dicts crossing module boundaries.
- Use the structured logger, not `print`. CLI output formatting is the
  exception — Typer/Rich output is fine in `puxti/cli/`.
- Read environment via `Settings` in `settings.py`. Never read `os.environ`
  directly outside that file.
- Never commit `.env`, credentials, or `__pycache__/` directories.

## Running things

```bash
uv sync --all-packages --extra dev   # install with dev dependencies and workspace packages
uv run pytest                # all tests
uv run pytest tests/core/    # one module's tests
uv run ruff check src/ packages/   # lint
uv run ruff format src/ packages/  # format
```

The test suite is self-contained — the Knowledge Graph is a local SQLite
file, so no external services are required.

## Architectural rules

- **Read-first, write-on-confirm.** Commands that modify external state
  (PRs to user repos, writes to the knowledge graph) must show a plan and
  require confirmation before acting. `--dry-run` should always work.
  `capture` previews unified diffs and confirms PR creation separately from
  its earlier Knowledge Graph enrichment prompt; `redefine` previews its diffs
  and confirms before the PR. On both, `--dry-run` runs the real LLM calls and
  prints the same diffs a real run would, then stops before any Knowledge Graph
  or GitHub write.
- **PRs as the output format.** Never push directly to a user's main
  branch. Generate PRs.
- **Skipped changes keep their reasons.** Producer connectors return
  `UnverifiedEntity` records with an `UnverifiedReason`, optional detail, and
  `is_source` (True for the changed entity's own model or view, False for a
  dependent, None when the connector cannot tell).
  Pass these through propagation to CLI/PR output without guessing the reason
  from the entity name; quote entity IDs and details as data when rendering.
- **Preserve view identity.** Column renames leave `CREATE VIEW` target names
  unchanged while updating column references in the query.
- **Connectors stay modular.** Don't couple connector logic to core
  propagation logic. Each connector implements `base.Connector`.
- **Validate LLM edge proposals.** The scanner logs and skips a proposal with an
  invalid relationship type, a missing description or a non-object entry,
  preserving valid edges and their confirmation step.
- **Two graph backends.** SQLite is the default; Postgres is opt-in via
  `DATABASE_URL` (`puxti[postgres]`). Don't add others.
- **No new dependencies without justification.** The package's install
  weight matters for OSS adoption. Discuss new deps in an issue first.

## Change planning — trace the full journey before coding

Before writing any implementation plan, list every layer the change touches
from data source to user output, and call out any layer where the current code
would silently fail or produce wrong output (wrong key in the manifest, a node
type the traversal doesn't visit, an unhandled `None`). Get agreement on scope
before writing steps.

Puxti's journey trace is:

**manifest / DAG file → connector parse → scanner → graph write → propagation
engine → connector diff → PR → what the user actually sees.**

A change is only done when every layer in its trace is real. The failure this
guards against is a layer that silently produces *no effect* — a `capture` that
walks the graph, finds the downstream models, and emits a PR whose diff is
empty; a `--dry-run` that prints a plan the real run doesn't execute; a
connector registered but never invoked by the engine. If a layer is deliberate
scaffolding, keep it on a branch — don't ship a CLI flag or a command that
promises behaviour the engine doesn't implement.

The same rule applies to anything Puxti *says*: `describe`/`correct` output and
generated PR bodies must describe what the tool actually did. A PR body claiming
a propagation that didn't happen is the same defect class as an empty diff.

## Security

Before committing any change, check for:

- **Injection.** Three surfaces here:
  - **SQL.** User- and manifest-derived strings (model names, column names,
    descriptions) reach the SQLite queries in `core/graph.py`. Always use
    parameterised queries; never f-string a value into SQL. A dbt model can be
    named anything.
  - **Shell.** Anywhere Puxti shells out (`dbt`, `git`, `gh`), pass argument
    lists — never a composed shell string, never `shell=True`.
  - **Rendered output.** Manifest content flows into PR titles, PR bodies, and
    SQL diffs. Escape/quote it at the boundary; a description field is data, not
    markup.
- **LLM prompt injection.** `describe` and `correct` feed user-controlled content
  (model descriptions, column comments, SQL) into a model. That content must never
  be able to override instructions, exfiltrate other context, or steer a tool call.
  Sanitise before it enters a prompt, and treat model output as untrusted input to
  the next stage — a suggested definition is a *claim to validate*, not a fact.
- **Secret exposure.** This is the sharpest edge for a CLI. The LLM API keys
  (Anthropic or any BYOK provider) and the GitHub token live in `Settings` and
  must never appear in logs, tracebacks,
  Rich output, a `config` dump, or — worst case — a generated PR body or commit
  message pushed to a user's repo. Redact by default; a `Settings` value is not
  printable. `health` and `config` report *presence and shape*, never values.
- **Write scope.** Puxti holds a token against someone else's repository. The
  token's scope is the only authorization layer there is. Every connector write
  must target a branch Puxti created and a PR Puxti opened — never a push to a
  default branch, never a force-push, never a write outside the workspace the
  user pointed at.
- **Shared state.** Module-level mutation (caches, singletons, a graph driver
  held at import) is unsafe once anything runs concurrently and hides state
  across CLI invocations in tests.

## Resilient long-running work (LLM, network, graph writes)

`try/except` is necessary but **not sufficient**: it catches neither a **hang**
(the call never returns) nor a **kill** (OOM, Ctrl-C, CI timeout — which runs
neither `except` nor `finally`). Both leave the graph half-written, which is the
worst failure Puxti has: a partially-propagated graph is silently wrong on the
*next* run, not the current one.

Before merging any LLM call, GitHub API call, or multi-step graph write, confirm
all four:

1. **Deadline.** Bound the call with an explicit timeout that the client actually
   honours — the timeout must be passed to the HTTP/SDK layer, or it times
   nothing.
2. **Terminal state.** Every failure path records a durable outcome. An `except`
   that only logs and returns is an invisible failure.
3. **Recovery.** Any multi-step graph write must be **idempotent and re-runnable**
   — a kill skips your cleanup, so the fix is a `scan`/`capture` that converges
   when re-run, not a rollback you hope executes. Prefer transactional writes;
   where that's not possible, make the next run detect and repair the partial
   state.
4. **Observability.** No failure path is silent, and the structured logger is the
   channel — not `print`, not a swallowed exception.

## Tunables and flags

- **Tunables are not flags.** A threshold, cap, or limit ships as a `const` in
  the module that uses it. Promote it to `Settings` **only** when a user genuinely
  needs to change it without editing code. Don't grow the config surface
  speculatively — every `.env` key is documentation debt and an OSS support
  question.
- **Add a flag only when a `git revert` can't do the job**: a kill switch for
  something that writes external state, or a staged rollout. A reversible,
  additive change ships without one.
- **Every non-kill-switch flag is born with a retirement trigger**, stated in the
  PR. Retiring means deleting the flag, the dead branch, *and* the doubled tests.

## Tests

**A task is not done until tests pass.** Write tests alongside code, not after.
Any change that adds or modifies behaviour adds or updates a test in the same
change. If a change genuinely needs no test (docs, comments, packaging), say so
explicitly rather than silently skipping it.

```bash
uv run pytest                # all tests (no external services needed)
uv run pytest tests/core/    # one module
```

- **Test the destructive path from both sides.** Every command that writes
  external state must be tested with `--dry-run` **on** (asserting nothing was
  written: no PR opened, no graph mutation) and **off** (asserting the write
  actually happened). A suite that only exercises the happy write path can't
  catch a `--dry-run` that lies, and a suite that only mocks the connector can't
  catch a write that never lands.
- **Test the wrong input, not just the right one.** A malformed manifest, a
  missing node, a cyclic dependency, a model the graph has never seen. These are
  the inputs a real dbt project produces.
- **Exercise the branch you gated.** A flagged or config-gated path that no test
  turns on is never executed in CI. Set it inside the test and restore it
  afterwards.
- Anything touching graph SQL gets an **integration** test that runs against a
  real SQLite database (in-memory or a tmp file) — asserting on a generated query
  *string* proves nothing about whether the database will accept it.

## Dead code

Orphaning a module is free and invisible, so it grows unbounded unless something
fails on it. Keep `ruff` clean (unused imports and locals are errors, not
warnings) and check for orphaned modules before pushing. If a file you introduced
is unreferenced, wire it up end-to-end or delete it — don't leave it for later.

## Documentation

**Update docs when functionality changes.** When a command gains a flag, a scope
changes, a model changes, or behaviour shifts — update the matching guide in
`docs/` (`configuration.md`, `commands.md`, `metrics.md`, `mcp.md`,
`limitations.md`), this file, and the README command table when a command is
added or removed, in the same step. Not later. The README stays short: pitch,
quick start, command table, links to the guides.

Config defaults are read from `settings.py`, not from prose — this file names
*which* setting gates a path, never asserts its current default value. Defaults
drift; docs about defaults rot.

## Git

**Never commit, push, or tag without explicit instruction.** Completing a change
does not imply permission to commit it. Show diffs and wait for confirmation.

- Work on a **feature branch cut from `main`**, in its own worktree, so parallel
  sessions stay isolated:
  ```bash
  git fetch origin && git worktree add ../puxti-<description> -b feat/<description> origin/main
  ```
  Do all work for the task inside that worktree. Never start a new task in the
  main checkout.
- **Never push to `main` directly**, and never merge your own PR — leave it open
  for review.
- Before opening a PR, rebase if needed:
  `git fetch origin && git log --oneline HEAD..origin/main`
- Clean up after merge: `git worktree remove ../puxti-<description>`

## Out of scope for this repo

- Hosted or multi-tenant functionality — that's not part of the OSS package
- Web UI or frontend code — Puxti is a CLI tool
- Real-time/streaming connectors — batch/file-based producers only
  (dbt, Airflow, Prisma schemas, SQL view files, BI specs, exported dlt schemas)
- Auth, license validation, or backend services — removed in v0.6.0

## Further reading

- `README.md` — pitch and quick start; `docs/` holds the user guides
- `docs/architecture.md` — deeper technical design (when present)
- GitHub issues — current work and discussions
