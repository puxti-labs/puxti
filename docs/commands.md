# Commands

A walk through every puxti command in the order you usually need them. Run `puxti <command> --help` for the full option list. Setup comes first: see [Configuration](configuration.md).

## Step 1 — Bootstrap the Knowledge Graph

Run this once before using `capture` or `redefine`. It reads your dbt manifest, populates the structural lineage graph, and uses the LLM to infer starter definitions for each model.

Two modes:

- **Interactive** — walks through each model one by one. The LLM proposes a definition; you confirm, edit, or skip before anything is written. Slower, higher accuracy. Recommended for first onboarding.
- **Auto** — generates all definitions in one pass, shows a summary table, and asks for a single confirmation before writing. Faster, but review carefully.

```bash
# Interactive mode
puxti scan --dbt-project-dir /path/to/dbt --interactive

# Auto mode
puxti scan --dbt-project-dir /path/to/dbt
```

Nothing is written to the Knowledge Graph without your explicit confirmation.

After definitions are confirmed, Puxti also proposes initial semantic edges between models and asks you to confirm those as a group.

An LLM edge proposal with an invalid relationship type or a missing description, or one that is not an object, is skipped with a warning. The remaining valid edges are still shown for confirmation before they are written.

When the dbt project defines MetricFlow metrics, scan imports them too. See [Metrics](metrics.md#metricflow-metrics-from-dbt).

With a `bi` connector configured, scan also reads the BI spec folder: datasets, charts and dashboards become entities linked to the dbt models, columns and metrics they read. This needs no LLM calls. See [BI specs](bi-specs.md#in-the-knowledge-graph).

`--dry-run` reads every configured producer and prints, per connector, how many models it would define and the estimated tokens and cost. It sends no prompts to the LLM (on Anthropic it calls the token counting endpoint for exact counts) and writes nothing to the Knowledge Graph.

### `scan` options

| Flag | Required | Description |
|------|----------|-------------|
| `--dbt-project-dir` | No | Path to dbt project root (overrides `.puxti.yml` and `DBT_PROJECT_DIR`) |
| `--interactive` / `-i` | No | Confirm each definition one by one (slower, higher accuracy) |
| `--dry-run` | No | Estimate token count and cost without running the scan |
| `--if-changed` | No | Skip the scan (exit 0) when no connector's inputs changed since the last completed scan. With `--dry-run`, exit 3 when a rescan is needed |
| `--allow-branch` | No | Scan into a shared Postgres graph from a branch other than `base_branch`. See [Scanning a shared graph](#scanning-a-shared-graph) |

### Scanning a shared graph

A Postgres graph (`DATABASE_URL`) is the team's reference, refreshed by CI from the base branch. A scan from a feature branch would write that branch's entities, lineage and definitions into it and replace the base branch's scan record, so the next `scan --if-changed` in CI would rescan from scratch. To prevent that, `puxti scan` against a Postgres graph checks the git branch of every scanned project's directory (its `project_dir`, an Airflow connector's `dags_dir`, or the current directory) and exits 1, before writing, when one is not on a base branch.

- The base branch is the `base_branch` of the configured connectors in `.puxti.yml`, `main` when none sets one. When connectors set different values, any of them counts. Without a `.puxti.yml` the base branch is `main`, so a repository whose default branch is another one needs a `.puxti.yml` that sets `base_branch`.
- A detached HEAD, common on CI builds, counts as the base branch when its commit is in the history of `origin/<base_branch>`, so a main-branch build still passes after newer commits land. A pull request build's merge commit is not, so it is refused, and so is any detached HEAD when `origin/<base_branch>` was not fetched.
- Outside a git repository the branch cannot be checked: the scan runs and prints a warning. When git is not installed, or refuses the repository (for example a `safe.directory` ownership check in a container), the scan exits 1 with git's reason.
- `--dry-run` and `--if-changed --dry-run` never write, so they are always allowed. `--if-changed` first checks staleness without writing: an up-to-date graph skips from any branch, and a stale one is refused from a feature branch.
- `--allow-branch` skips the check, for example when each branch scans into its own database.
- A SQLite graph is local to the machine and is never checked.

### Rescan only when the project changed

`--if-changed` hashes what each configured connector reads: the dbt `manifest.json` and every model's SQL file, `schema.prisma`, the `*.sql` files under `views_dir`, the DAG files, the BI spec files under `specs_dir`, and the dlt schema files in `schemas_dir`. Each hash also covers the connector's settings from `.puxti.yml` (a SQL `dialect` or `default_schema`, for example) and the puxti version, so a settings change or an upgrade triggers one rescan. It also covers which connectors are configured together, since references between them (a SQL view reading a Prisma table) resolve only when they are scanned in the same run. It compares each hash with the one stored by the last completed scan of that connector and skips when all of them match. LLM provider and model settings are not part of the hash.

```bash
puxti scan --if-changed
```

- dbt rewrites `generated_at`, `invocation_id` and each node's `created_at` on every parse, and `dbt compile` adds the compiled SQL. Those fields are left out of the hash, so `dbt parse` or `dbt compile` alone does not count as a change.
- A scan always runs when the Knowledge Graph is empty, when a connector has never been scanned from its current location, or when a connector's inputs cannot be read.
- A scan is recorded once it completes without an error, including when you decline the proposed definitions, since entities and lineage are written either way. `--dry-run` and a failed scan record nothing, and neither does a connector whose edge proposals hit the token limit or came back unusable. That connector's earlier record is dropped too, so the re-run the scanner asks for is not skipped.
- A scan drops the stored records for its connectors before it writes anything, including the records of other checkouts of the same project (another clone or worktree), which share its entities. A scan that fails or comes back incomplete therefore leaves no record to skip on.
- `puxti purge` drops the stored hashes for what it removes, so the next `--if-changed` run rescans.

A changed project still stops at the usual confirmation prompts. Run the scan from a terminal, or a git hook that has one:

```bash
# .git/hooks/post-merge (chmod +x): rescan after a pull that changed the project
dbt parse --project-dir path/to/dbt --quiet && puxti scan --if-changed
```

puxti runs git against the repository holding each project directory, whatever repository the hook was started for: it ignores `GIT_DIR`, `GIT_WORK_TREE`, `git -c` settings and the other variables git sets for a hook. A project whose git directory lives elsewhere, reached only through `GIT_DIR`, records no commit for its scans.

With a shared Postgres graph, this hook only rescans on the base branch. On a feature branch with changes it exits 1, since a scan from there would write the branch into the team's graph. See [Scanning a shared graph](#scanning-a-shared-graph).

In CI, where nobody can answer the prompts, use `--dry-run` as a staleness check. It exits 0 when the Knowledge Graph is up to date, 3 when a rescan is needed (after printing the cost estimate), and 1 on an error. It needs the same `DATABASE_URL` as the graph it checks, and only reads it: the check creates no file, table or migration, so a read-only database role works.

```yaml
# .github/workflows/puxti-staleness.yml
name: puxti staleness
on: [pull_request]
jobs:
  check:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: astral-sh/setup-uv@v5
      - run: uv tool install 'puxti[postgres]' && uv tool install dbt-duckdb
      # dbt parse needs a profile: point DBT_PROFILES_DIR at one for CI
      - run: dbt parse --project-dir path/to/dbt
      # The API key is used only for the cost estimate when a rescan is needed
      - run: puxti scan --if-changed --dry-run --dbt-project-dir path/to/dbt
        env:
          DATABASE_URL: ${{ secrets.PUXTI_DATABASE_URL }}
          ANTHROPIC_API_KEY: ${{ secrets.ANTHROPIC_API_KEY }}
```

---

## Step 1b — Link upstream producers (optional, but recommended)

If your dbt sources are loaded by Airflow DAGs, declare the cross-system link once:

```bash
puxti link --from task.airflow.salesforce_sync.extract_opportunities --to source.clariva.raw_opportunities --description "Extracts Salesforce opportunities. amount is a roll-up of OpportunityLineItem.TotalPrice post Q1 2024 migration."
```

Puxti creates a `FEEDS` edge in the Knowledge Graph connecting the Airflow task to the dbt source. When you later run `puxti capture` on a change to `raw_opportunities.amount`, the generated PR will include full cross-system context.

### `link` options

| Flag | Required | Description |
|------|----------|-------------|
| `--from` | Yes | Entity producing data (`task.airflow.<dag>.<task>` or `model.<project>.<name>`) |
| `--to` | Yes | Entity receiving data (`source.<project>.<table>` or `model.<project>.<name>`) |
| `--description` / `-d` | Yes | Semantic description of the relationship — what data flows and what it means |

---

## Step 1c — Query impact before making a change (optional)

Before running `capture` or `redefine`, you can see exactly what depends on an entity — no LLM calls, no changes made:

```bash
# Show all dependents of an entity
puxti impact model.jaffle_shop.orders

# Scope to a specific change type
puxti impact model.jaffle_shop.orders --change-type rename
puxti impact model.jaffle_shop.orders --change-type redefine
puxti impact model.jaffle_shop.orders --change-type drop

# JSON output (same shape as the MCP impact_of_change tool)
puxti impact model.jaffle_shop.orders --json
```

Output shows each dependent entity, its hop distance from the target, and whether the relationship is semantic (concept-level) or structural (lineage/SQL reference). Structural dependents are followed all the way downstream, so a model's downstream models and the BI datasets, charts and dashboards built on it all appear, each at its shortest hop. Run it on a column ID (`model.jaffle_shop.orders.amount`) to see the charts that read that column. With `--change-type`, structural dependents are flagged as primary risk for `rename` and `drop`; semantic dependents for `redefine`.

### `impact` options

| Flag | Required | Description |
|------|----------|-------------|
| `<entity>` | Yes, unless `--state` | Entity ID to analyze (positional argument) |
| `--change-type` | No | One of `rename`, `redefine`, `drop`, `type_change` — scopes the risk annotation |
| `--state` | No | Folder with a base build's `manifest.json` (and `catalog.json`). Compares it with the current `target/` and lists the BI specs the change breaks or affects; takes no `<entity>` or `--change-type` |
| `--specs-dir` | With `--state` | Spec folder, defaulting as for `validate` |
| `--dbt-project-dir` | With `--state` | dbt project whose `target/` is the current build, defaulting as for `validate` |
| `--json` | No | Output as JSON (for an entity, the same shape as the MCP `impact_of_change` tool) |

### Impact of a dbt change on BI specs

In a pull request's CI job, compare its dbt build with production's, offline: no Knowledge Graph, no LLM calls, and puxti runs no dbt command itself. A spec the change breaks (a removed model, column or dbt metric, or a type that no longer fits) exits 1; a spec on a changed or downstream model is listed as affected. See [BI specs](bi-specs.md#impact-of-a-dbt-change-in-ci).

```bash
dbt build --select state:modified+ --defer --state prod-target   # catalog.json must reflect the PR's SQL
dbt docs generate
puxti impact --state prod-target --dbt-project-dir .
```

---

## Validate BI specs (optional)

Check the BI spec folder against itself and the dbt project, offline, with no LLM calls and no Knowledge Graph. Errors exit 1, so it can gate CI; see [BI specs](bi-specs.md#validate-in-ci) for every check.

```bash
dbt parse && dbt docs generate   # catalog.json makes column and type checks complete
puxti validate --dbt-project-dir .
```

### `validate` options

| Flag | Required | Description |
|------|----------|-------------|
| `--specs-dir` | No | Spec folder. Defaults to the `bi` connector's folder in `.puxti.yml`, else `bi/` in the dbt project |
| `--dbt-project-dir` | No | dbt project whose `target/manifest.json` and `target/catalog.json` are read. Defaults to `.puxti.yml`, then `DBT_PROJECT_DIR` |
| `--json` | No | Output as JSON (same shape as the MCP `validate_bi_specs` tool) |

---

## Define and bind a metric before it exists (optional)

See [Metrics](metrics.md#define-a-metric-before-it-exists) for `puxti define` and `puxti bind`.

---

## Step 2a — Capture a column rename

```bash
puxti capture --entity "model.jaffle_shop.orders.order_date" --before "order_date" --after "recorded_date" --description "Renamed to clarify this is the date the order was recorded in the system, not the transaction date." --repo "your-org/your-dbt-repo"
```

Puxti will:

1. Refuse the rename if the model already has a `recorded_date` column, before any LLM call (see [Rename safety checks](#rename-safety-checks))
2. Call the LLM to enrich your description and reason about affected entities
3. Scan your dbt models for references to `order_date`
4. Generate diffs replacing all occurrences with `recorded_date`, plus the matching `schema.yml` changes: the column's entry (with its tests, description, meta and contract `data_type`), model constraint column lists, and `relationships` tests on other models that point at the renamed column
5. Show unified diffs and any models needing manual review, then ask for confirmation
6. Open PRs in the configured repositories only after an explicit `y`

Declining or leaving the PR prompt blank creates no branches or PRs. This is
separate from the earlier Knowledge Graph prompt: cancelling PR creation does
not undo enrichment you already chose to save.

`--dry-run` shows the cost estimate, then runs steps 1 to 4 for real and prints
the same diffs and manual-review list a real run would. It never saves the
enrichment and never calls GitHub, so it needs neither `--repo` nor
`GITHUB_TOKEN`. It makes the same LLM call as a real run, so it costs the same.

### Rename safety checks

- **New name already exists.** If the renamed model's SQL already outputs `recorded_date`, or its YAML documents it, the rename is refused before the LLM call and the command exits with an error that says where the name was found. A stale `columns:` entry counts, because dbt keeps only the last of two entries with the same name. A downstream model with the same problem is listed as unverified and left unchanged, and everything else still propagates. A model that no longer has `order_date`, because an earlier rename PR already changed it, is not refused, so re-running capture still reaches its dependents.
- **Rewrite no longer parses.** A model whose SQL parsed before the rename and does not parse after it is listed as unverified and left unchanged.

### Renames reach direct dependents only

A rename rewrites the source model and the models that `ref()` it directly. Models further downstream are listed as unverified, because without column lineage puxti cannot tell whether their `order_date` comes from the renamed column. To reach the next level, merge the first PR and run the same `capture` command on the intermediate model's column. That model already outputs `recorded_date`, so it is reported as unchanged and its own dependents are rewritten.

### `capture` options

| Flag | Required | Description |
|------|----------|-------------|
| `--entity` / `-e` | Yes | Full entity ID (e.g. `model.project.model.column`) |
| `--before` | Yes | Value before the change (old column name) |
| `--after` | Yes | Value after the change (new column name) |
| `--description` / `-d` | Yes | Human description of what the change means and why |
| `--repo` | No | GitHub repo for the PR (`owner/repo`) — required unless `--dry-run` or set in `.puxti.yml` |
| `--base-branch` | No | Base branch for the PR (default: `main`, or from `.puxti.yml`) |
| `--dbt-project-dir` | No | Path to dbt project root (overrides `.puxti.yml` and `DBT_PROJECT_DIR`) |
| `--repo-subdir` | No | Subdirectory of the repo where the dbt project lives (e.g. `analytics`), so PR file paths are relative to the repo root. Overrides `repo_subdir` in `.puxti.yml` |
| `--dry-run` | No | Show the cost estimate and the generated diffs without saving to the Knowledge Graph or calling GitHub. Calls the LLM |

---

## Step 2b — Redefine what an entity means

Use this when the *meaning* of an entity changes — not a rename, a conceptual shift (e.g. a revenue metric now excludes refunds).

```bash
puxti redefine --entity "model.jaffle_shop.orders.gross_revenue" --description "gross_revenue now excludes refunds — only settled transactions count." --repo "your-org/your-dbt-repo"
```

Puxti will:

1. Traverse the semantic graph to find downstream entities whose meaning is now affected
2. Walk the structural ancestor chain upstream for passthrough changes
3. Generate SQL diffs with depth-aware confidence annotations
4. Show the unified diffs, then ask for confirmation
5. Open a PR with both upstream passthrough diffs and downstream semantic diffs only after an explicit `y`, then save the new definition

Declining or leaving the prompt blank opens no PR and saves nothing.

`--dry-run` shows the affected entities and the cost estimate, then generates and
prints the same diffs a real run would. It never saves the definition and never
calls GitHub, so it needs neither `--repo` nor `GITHUB_TOKEN`. It makes the same
LLM calls as a real run, so it costs the same.

### `redefine` options

| Flag | Required | Description |
|------|----------|-------------|
| `--entity` / `-e` | Yes | Entity ID whose meaning is changing |
| `--description` / `-d` | Yes | What the entity now means |
| `--repo` | No | GitHub repo for the PR (`owner/repo`) — required unless `--dry-run` or set in `.puxti.yml` |
| `--base-branch` | No | Base branch for the PR (default: `main`, or from `.puxti.yml`) |
| `--dbt-project-dir` | No | Path to dbt project root (overrides `.puxti.yml` and `DBT_PROJECT_DIR`) |
| `--dry-run` | No | Show the cost estimate and the generated diffs without saving the definition or calling GitHub. Calls the LLM |

---

## Step 2c — Correct an inaccurate definition

Use this when Puxti inferred a wrong definition during scan, or when you want to refine one without triggering code propagation.

```bash
puxti correct --entity "model.jaffle_shop.orders"
```

If you classify the correction as a real change in meaning, `correct` prints the
matching `redefine` command and asks `Run it now?`. Answering `y` runs `redefine`
with the repo from `.puxti.yml`, which shows its diffs and asks again before
opening the PR, so a script must answer both prompts. Closed input at either
prompt cancels without writing anything.

### `correct` options

| Flag | Required | Description |
|------|----------|-------------|
| `--entity` / `-e` | Yes | Entity ID to correct |
| `--project` / `-p` | No | Validate the entity belongs to this project before proceeding |

---

## Step 3 — Inspect the Knowledge Graph

```bash
# Full overview — all entities grouped by project, all semantic edges
puxti describe

# Filter overview to a single project
puxti describe --project jaffle_shop

# Single entity — full definition, incoming and outgoing edges
puxti describe --entity "model.jaffle_shop.orders"
```

The overview includes an `Entity ID` column for each project and for proposed
metrics. Use these IDs with `capture`, `redefine`, `correct` or `describe --entity`.

---

## Step 3b — Visualize the graph

Render the Knowledge Graph as a self-contained, interactive HTML page:

```bash
puxti graph -o kg.html          # write the page
puxti graph -o kg.html --open   # write it and open in your browser
puxti graph --project jaffle_shop -o kg.html   # limit to one project
```

The page has an interactive force-directed view of your entities and their lineage
and semantic relationships. Click a node to see its definition, relationships, and
definition history. It is read-only, has no external dependencies (open it in any
browser, no server needed), and proposed metrics from `puxti define` are shown with a
distinct style so intent-vs-implemented is visible at a glance.

### `graph` options

| Flag | Required | Description |
|------|----------|-------------|
| `--output` / `-o` | No | Path to write the HTML file to (default: `puxti-graph.html`) |
| `--project` / `-p` | No | Only include entities from this project |
| `--open` | No | Open the generated file in your browser |

---

## Step 4 — Purge project data

```bash
# Remove a single project
puxti purge --project jaffle_shop

# Wipe the entire Knowledge Graph
puxti purge --all
```

---

## Use the graph from a coding agent

`puxti mcp serve` and `puxti mcp init` are covered in [MCP](mcp.md).
