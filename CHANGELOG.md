# Changelog

## [Unreleased]

### Added

- **dlt connector: the ingestion layer above dbt sources.** `connectors.dlt` in `.puxti.yml` reads the schemas a dlt pipeline exports (YAML or JSON). Tables and columns become entities, nested tables depend on their parent, and `puxti scan` links each dbt source to the dlt table it reads by dataset and table name, listing the tables no source reads. `puxti impact` works from a dlt table or column, and `puxti capture` on one lists what reads it for review by hand, without a repo or GitHub token. Set `dataset_name`, since dlt schema files do not record it; it takes one name, or a mapping of schema name to dataset. See [Configuration](docs/configuration.md#dlt). ([#123](https://github.com/puxti-labs/puxti/issues/123))

### Fixed

- **A re-scan no longer keeps lineage the files dropped.** `puxti scan` only added edges, so a model that stopped using a `ref()`, an edited SQL view, or a deleted or renamed model stayed in `puxti impact` and `puxti capture`. Each connector's lineage is now replaced in one transaction, and the first scan after upgrading cleans existing graphs. Entities and definitions are kept. A connector that finds nothing keeps its lineage and warns, and links to a connector the scan did not read are kept. Two repositories that share a graph and configure the same connector other than dbt now replace each other's lineage for it; give each its own graph. Airflow DAG and SQL view files that cannot be parsed are now logged instead of skipped silently. `puxti scan` also lists unresolved references when `sql_views` is the only connector. ([#131](https://github.com/puxti-labs/puxti/issues/131))

## [0.24.0] — 2026-12-29

### Changed

- `puxti describe`, `puxti graph` and the MCP tools `describe_entity` and `definition_history` now report `created_by` as `parsed`, `llm_inferred`, `user_confirmed` or `user_created`. Opening a SQLite or Postgres graph for writing performs a one-way migration. `import` becomes `parsed`, `scan` becomes `llm_inferred`, `llm` becomes `user_confirmed` and `user` becomes `user_created`. Legacy `correct` becomes `user_created` for definitions and `user_confirmed` for semantic edges.

### Fixed

- `puxti describe` now shows full entity IDs for ordinary entities in the overview, including when filtered by project.

## [0.23.0] — 2026-11-30

### Added

- **Each scan run records the git commit it scanned, and staleness names what changed.** `puxti scan` records the commit and branch of the checkout per connector, or null outside a git repository or when the scanned inputs have uncommitted changes. The MCP graph tools return them as `scanned_commit` and `scanned_branch`, `puxti health` prints `graph describes main@abc1234`, and the `puxti-analytics` skill cites it in the provenance footer. On a shared graph, `base_moved` (and the health output) says whether `origin/<base_branch>` has moved past the graph, so the agent can tell "main moved past the graph" from "your branch differs from the graph". Scan runs also record the file hash, the settings hash and the puxti version apart, so health reports `files changed`, `connector settings changed` or `scanned with puxti X, this is puxti Y` instead of one combined reason. A puxti version difference alone does not make a shared graph stale; `scan --if-changed` still rescans on it. New nullable `scan_runs` columns are added to existing SQLite and Postgres graphs on connect. Rerun `puxti mcp init --force` to pick up the skill. See [MCP](docs/mcp.md#staleness). ([#108](https://github.com/puxti-labs/puxti/issues/108))
- **MCP tools and `puxti health` report whether the Knowledge Graph is stale.** Every response from the five graph tools (`search_entities`, `impact_of_change`, `consumers`, `definition_history`, `describe_entity`) now carries (except an argument error, such as an unknown `type` for `search_entities`, which is answered without reading the graph) `scanned_at`, the last completed scan (the oldest across connectors); `stale`, true when a connector's files differ from that scan; and `graph`, `"local"` (SQLite) or `"shared"` (Postgres). It compares the hash `scan --if-changed` records, so a change to fingerprinted content, such as a model edit in `target/manifest.json`, flips it, but only contents count: a graph scanned in CI or another worktree matches identical files. `stale` is null when puxti cannot compare, such as a manifest not built yet. `puxti health` prints whether the graph is up to date, and warns with a reason per connector when it is not, without failing. The `puxti-analytics` skill tells the agent to say when an answer may not reflect the user's files, and to suggest `puxti scan` only for a local graph: on a shared graph, a scan from a branch would overwrite the team's reference. Rerun `puxti mcp init --force` to pick it up. The fingerprint now leaves out per-machine values (the checkout path, a seed's `root_path`, the manifest's `user_id`, `env` and `dbt_version`), so the first `scan --if-changed` after upgrading rescans once. See [MCP](docs/mcp.md#staleness). ([#43](https://github.com/puxti-labs/puxti/issues/43))
- **`puxti scan` refuses to write to a shared Postgres graph from a feature branch.** With `DATABASE_URL` set, a scan whose project checkout is on a branch other than the connectors' `base_branch` (default `main`) exits 1 before writing, instead of writing the branch into the team's graph and replacing the base branch's scan record. A detached HEAD whose commit is in `origin/<base_branch>` counts as the base branch. Outside a git repository the scan runs with a warning; when git is missing or refuses the repository, it exits 1. `--if-changed` on an up-to-date graph still skips from any branch. `--allow-branch` overrides the check, and `--dry-run` is always allowed. SQLite graphs are unaffected. See [Scanning a shared graph](docs/commands.md#scanning-a-shared-graph). ([#107](https://github.com/puxti-labs/puxti/issues/107))

### Fixed

- Column renames preserve `CREATE VIEW` target names, including quoted and schema-qualified names and `OR ALTER`, `MATERIALIZED`, `SECURE` and `RECURSIVE` views. A view named after the renamed column no longer gets renamed along with its SQL references.
- **The scanned commit and `base_moved` were read from the wrong repository when `GIT_DIR` was set.** Git sets `GIT_DIR` when it runs a hook, so `puxti scan --if-changed` from a post-merge hook, or `puxti health` and the MCP staleness fields under the same variables, read HEAD and `origin/<branch>` of the hook's repository instead of the project's. The commit could be recorded as missing, and `base_moved` could describe a repository the graph never scanned. puxti now drops the variables git lists in `git rev-parse --local-env-vars` (`GIT_DIR`, `GIT_WORK_TREE`, `GIT_INDEX_FILE`, `git -c` settings and the like) before running git, as the shared-graph branch check already partly did, so git always reads the repository holding the project directory. A project whose git directory is reached only through `GIT_DIR` now records no commit. See [Rescan only when the project changed](docs/commands.md#rescan-only-when-the-project-changed). ([#115](https://github.com/puxti-labs/puxti/issues/115))
- **`puxti impact --state` skipped datasets on a model that is new in the current build.** A pull request that added a model and a dataset reading it, or renamed a model and repointed the dataset at the new name, left the dataset, its charts and its dashboards out of the report, and the run passed silently. A model, seed or snapshot that exists only in the current build is now listed as `added` among the changed models, and the assets that read it, or sit downstream of it, are affected. ([#105](https://github.com/puxti-labs/puxti/issues/105))
- **`puxti impact --state` reported a column removed from a model's SQL as affected when the model's YAML still declared it.** The changed-models line said the column was removed, yet the specs reading it passed with exit 0, because the check behind **broken** treated a YAML-declared column missing from `catalog.json` as a possibly stale catalog. When both builds have a catalog entry for the model and the base one has the column, the current catalog losing it is now an error, so those specs and the charts and dashboards on them are broken and the command exits 1. `puxti validate`, which sees one build, still warns. See [BI specs](docs/bi-specs.md#impact-of-a-dbt-change-in-ci). ([#104](https://github.com/puxti-labs/puxti/issues/104))

## [0.22.0] — 2026-11-28

### Added

- **`puxti impact --state` lists the BI specs a dbt change breaks, before it merges.** It compares a base build (`--state DIR`, holding the production run's `manifest.json` and, ideally, `catalog.json`) with the current `target/`, and reports each dataset, chart and dashboard as **broken** (a `puxti validate` check that passes against the base and fails now: a removed model, column or dbt metric, or a type that no longer fits) or **affected** (its model changed, sits downstream of a changed model, seed or snapshot through `depends_on` in both manifests, or now resolves to a new latest version). Offline: puxti runs no dbt command, LLM call or Knowledge Graph query. Broken assets exit 1 for CI; affected assets and warnings exit 0. When a changed model's columns cannot be compared on both sides, the dataset gets a warning instead of a silent pass. The PR's `catalog.json` must come from built models; the docs show the CI recipe. `--json` prints the changed models, assets with reasons, and findings. `puxti impact ENTITY` is unchanged. See [BI specs](docs/bi-specs.md#impact-of-a-dbt-change-in-ci). ([#28](https://github.com/puxti-labs/puxti/issues/28))
- **`puxti validate` checks BI specs before they ship.** It loads the spec folder, checks references between specs, and checks every spec against the dbt project's `target/manifest.json` and, when present, `target/catalog.json`: models exist (versioned models resolve to their latest version), columns exist, `sum` and `avg` aggregate numeric columns, a grained x axis is a date or time column, and `dbt_metric` names an existing simple metric. Offline, with no LLM calls or Knowledge Graph. Each finding names the file, and the line when there is one; errors exit 1 for CI, and what cannot be checked (no catalog, an unrecorded type) is a warning. `--json` and the new MCP tool `validate_bi_specs` return the same findings. `puxti-bi-core` gains `check_references`, `field_line` and a `severity` on `SpecError`. See [BI specs](docs/bi-specs.md#validate-in-ci). ([#28](https://github.com/puxti-labs/puxti/issues/28))
- **`puxti scan` reads BI specs into the Knowledge Graph.** Configure a `bi` connector in `.puxti.yml` and its spec folder (default `bi/`) becomes `dataset.bi.*`, `chart.bi.*` and `dashboard.bi.*` entities, linked to each other and to the dbt models, columns and metrics they read. Ingestion makes no LLM calls. `puxti impact` on a dbt model or column now lists the charts and dashboards built on it, and `puxti capture` lists affected BI assets for review by hand. puxti now depends on `puxti-bi-core`. See [BI specs](docs/bi-specs.md#in-the-knowledge-graph). ([#28](https://github.com/puxti-labs/puxti/issues/28))

### Changed

- **`puxti impact` and the MCP `impact_of_change` tool follow structural dependents all the way downstream.** They used to list direct dependents only; each dependent now appears at its shortest hop distance. `consumers` still lists direct dependents. For a column, the dependents of its own model (found by ID, so a same-named model in another project is not mixed in) are always included, even when BI specs give the column edges of its own.
- **Scan no longer asks to confirm an empty set of definitions** when a connector has nothing to define. A scan with nothing to define (BI specs alone) needs no LLM configuration, and its `--dry-run` estimate is zero.

### Fixed

- **A fresh `pip install puxti` failed on every command** with `ModuleNotFoundError: No module named 'httpx'`. puxti imports `httpx` but never declared it, and the LLM SDKs that used to pull it in no longer do. `httpx` is now a direct dependency, and CI imports every module from a clean wheel install.
- **Airflow task lineage pointed upstream.** `extract >> load` was stored as `extract` depending on `load`, so `puxti impact` and `capture` on a task listed the tasks before it instead of after it. The edge now runs from `load` to `extract`, like every other dependency edge. Scan adds edges but never removes them, so a graph scanned before this fix keeps the reversed edges. Delete the Airflow lineage edges and rescan: `sqlite3 ~/.puxti/graph.db "DELETE FROM lineage_edges WHERE connector = 'airflow'"` (or the same statement in `psql` against `DATABASE_URL`), then `puxti scan`. This leaves `puxti link` edges and definitions alone; `puxti purge` would remove those too.

## [0.21.0] — 2026-11-21

### Added

- **`puxti-bi-core`, the spec schema for BI assets as code.** A new package, released with puxti under the same version, that defines datasets, charts and dashboards as YAML files (`apiVersion: puxti/v1alpha1`), loads a folder of them with errors that name the file and line, and publishes their JSON Schema. The schema is a draft and may still change. No puxti command reads specs yet; validation and impact analysis on them come next. See [BI specs](docs/bi-specs.md). ([#28](https://github.com/puxti-labs/puxti/issues/28))

## [0.20.0] — 2026-11-06

### Added

- **`puxti scan --if-changed` skips an unchanged project.** It hashes what each configured connector reads (the dbt manifest and model SQL, `schema.prisma`, SQL view files, DAG files) together with the connector's settings and the puxti version, and exits 0 without scanning when every hash matches the last completed scan. dbt's per-parse timestamps and compile output are left out, so `dbt parse` or `dbt compile` alone is not a change. With `--dry-run` it exits 3 when a rescan is needed, for use as a CI staleness check. Completed scans are recorded in a new `scan_runs` table, created automatically in existing graphs; `puxti purge` clears the rows for what it removes. See [Rescan only when the project changed](docs/commands.md#rescan-only-when-the-project-changed). ([#44](https://github.com/puxti-labs/puxti/issues/44))

### Changed

- **Column rename refuses a name the model already has.** Renaming onto a column the renamed model's SQL already outputs, or that its YAML documents, used to produce duplicate columns. The rename is now refused before the LLM call, and `puxti capture` exits with an error that says where the name was found. A downstream model with the same problem is listed as unverified and left unchanged, and everything else still propagates. A model that no longer has `order_date`, because an earlier rename PR already changed it, is not refused, so re-running capture still reaches its dependents.
- **Column rename skips a rewrite that no longer parses.** A model whose SQL parsed before the rename and does not parse after it is listed as unverified and not written.

### Fixed

- **MCP setup instructions point at the right place.** `puxti mcp serve --help` and the MCP guide told Claude Code users to edit a config file Claude Code does not read for MCP servers. They now use `claude mcp add puxti -- puxti mcp serve`, and the guide adds Cursor setup.
- **Column rename keeps `schema.yml` consistent.** A rename PR used to change only `.sql` files, so `dbt test` and model contracts broke on the old name. The column's `columns:` entry in the model's `schema.yml` is now renamed too, so its tests, description, meta and contract `data_type` move with it. The model's constraint column lists and `relationships` tests on other models that point at the renamed column are updated as well. Only the renamed names change, so comments and formatting are kept. ([#49](https://github.com/puxti-labs/puxti/issues/49))

## [0.19.0] — 2026-11-04

### Changed

- **`--dry-run` on `capture` and `redefine` shows the real diffs.** It used to stop at a cost estimate, so nothing showed what a run would change before it ran. It now prints the cost estimate, then makes the same LLM calls as a real run and prints the same diffs and manual-review list. It never writes to the Knowledge Graph and never calls GitHub, so it still needs neither `--repo` nor `GITHUB_TOKEN`. **This is a cost change:** a dry run now costs as much as a real run (one LLM call for `capture`; for `redefine`, one per hop-1/2 dependent plus one passthrough call for the entity and each upstream model). Scripts that used `--dry-run` as a free cost check will now be billed. ([#51](https://github.com/puxti-labs/puxti/issues/51))
- **Skipped entities are reported as structured records.** `PropagationResult.unverified_entities` holds `UnverifiedEntity` records (`entity_id`, `reason`, optional `detail` and `is_source`) and replaces `unverified_entity_ids` in serialized results. The old field is still accepted as input, with an `unspecified` reason, and is still available as a read-only property, but it no longer appears in serialized JSON: code that reads `unverified_entity_ids` from stored or exported results must switch to `unverified_entities`. (#60)
- **`UnverifiedEntity.is_source` marks the changed entity's own model or view.** The dbt and SQL views connectors set it, and the PR description uses it to decide where the "Do not merge" alias instructions go. When a connector leaves it unset, the PR description falls back to matching on the model name, as before.

### Fixed

- **Skipped entities carry their actual reason into `capture` warnings and PR descriptions.** Jinja references, qualified references, missing columns or files, and unverified direct dependencies are reported separately. PR text no longer guesses the cause from the entity name or prescribes an alias for unrelated cases. ([#60](https://github.com/puxti-labs/puxti/issues/60))
- **`redefine` dry-run estimate counts every LLM call.** It skipped the passthrough calls (one for the entity and one per upstream model) and counted untruncated SQL, so the figure did not match what the run sends. Both the estimate and the real calls now build their prompts in one place.
- **Closed input cancels `capture` and `redefine` prompts.** End of input at a confirmation prompt used to crash with the "unexpected error" report; it now counts as no.
- **`capture` prints the LLM's enrichment as plain text.** Brackets in the enriched description, reasoning or entity IDs were parsed as Rich markup, which could crash the command or restyle the text under review.
- **Column renames no longer touch same-named dbt models in other packages.** A rename on `model.jaffle_shop.orders` used to treat any model named `orders` as the source, and any model with `ref('orders')` as a dependent. So a namesake in another package, and that namesake's own dependents, could get rename diffs, and the PR could show the "Do not merge" alias instructions for the wrong model. When the event ID names a manifest node, only that node is the source, and dependents are read from the manifest's `depends_on`; other ID formats still match by model name.
- **Package-qualified `ref('pkg', 'model')` counts as a direct dependent.** Models that used the two-argument form were skipped as not direct dependents and got no rename diff.
- **SQL views in another schema are no longer treated as dependents of a same-named view.** Renaming a column on `view.public.orders` used to rewrite a view reading `analytics.orders`. When the source is a view, a reference must match its schema; unqualified references use `default_schema`.
- **SQL view files that also define an unaffected view are skipped.** The rename rewrites the whole file, so a file defining both `public.orders` and `analytics.orders` had the column renamed in both. Such files are now listed for manual review with the reason `shared_file`.
- **Versioned dbt sources match `ref()` by model name.** For `model.jaffle_shop.orders.v1`, the fallback used when the manifest has no `depends_on` looked for `ref('v1')`.
- **`capture` prints entity IDs, project names and the renamed column literally.** Brackets in these values were parsed as Rich markup, which could crash the command or restyle the "not found in the Knowledge Graph" note and the manual-review warning.
- **`redefine` previews diffs and confirms before opening a PR.** It used to open the PR as soon as the diffs were generated. It now prints the unified diffs, labelled as upstream passthrough or downstream semantic, and asks for an explicit `y`; blank, closed or any other input cancels, and nothing is saved. Scripts that run `redefine` must now pipe `y`, including through `correct`'s "Run it now?" handoff, which now asks twice. ([#51](https://github.com/puxti-labs/puxti/issues/51))

## [0.18.0] — 2026-10-30

### Added

- **One-time GitHub star request.** After the first successful command in an interactive terminal, the CLI prints a single dim line on stderr asking for a star on GitHub. The shown flag is stored in `~/.puxti/config.toml` under `[notices]`, so the message never repeats. Non-interactive runs (CI, pipes, coding agents) never see it and write nothing.

### Fixed

- **`capture` previews diffs and confirms PR creation.** Generated SQL changes are shown before a separate approval prompt. Only an explicit `y` allows branches and PRs to be created; blank input cancels. This addresses the PR-confirmation part of #51; `--dry-run` remains a cost estimate. `capture` now asks twice (Knowledge Graph enrichment, then PR creation), so a script that pipes a single `y` cancels before any PR is opened; pipe `y` twice instead.
- **Scan continues after an invalid semantic-edge type.** An unsupported relationship type in an LLM response is logged and skipped instead of aborting the scan. Valid proposals in the same batch are preserved and still require confirmation before being written. Addresses the invalid-type crash reported in #56; lineage and definition validation remain separate work.
- **Scan continues after a malformed semantic edge proposal.** A proposed edge whose `description` is missing, empty or not a string, whose entity IDs are not strings, or that is not an object at all is logged and skipped instead of aborting the scan, the same way as an invalid relationship type. A null `edges` value counts as no edges. A batch response that is not an object with an `edges` list is logged and skipped, so edges from the other batches still reach confirmation; a truncated one counts toward the "re-run scan" warning. Accepted descriptions are stored without surrounding whitespace.

## [0.17.0] — 2026-10-23

### Added

- **`puxti scan` imports MetricFlow metrics.** Metrics defined in a dbt project never became entities, so an agent asking about one through the MCP tools got "not found" even after a scan. Scan now reads them from `manifest.json` as metric entities with the ID `metric.<project>.<name>`, with lineage from each metric to the model behind its semantic model and from derived and ratio metrics to their input metrics. Each definition comes from the metric's YAML (description plus what it computes) with no LLM call, after one confirmation. A re-scan writes a new version only when the YAML changed, and never overwrites a definition someone wrote. With `--interactive`, each metric definition is confirmed, edited or skipped on its own. A metric from `puxti define` with the same ID becomes bound in place; one under `metric.proposed.*` is offered for binding by name, preferring a dbt metric over a model with the same name. `puxti define` now refuses an ID that already belongs to a bound entity instead of demoting it to proposed. ([#70](https://github.com/puxti-labs/puxti/issues/70))

- **`search_entities` MCP tool.** The other MCP tools take an exact `entity_id`, and nothing let an agent find one, so it guessed the format and got "not found". `search_entities(query, type=None, limit=20)` matches every word of the query case-insensitively against entity names and IDs ("average order" finds `average_order_value`), optionally filtered by entity type, and returns each hit's ID, name, type, project, status and the first line of its current definition, plus a `truncated` flag when more entities matched than the limit. Exact name and ID matches rank first. The `puxti-analytics` skill written by `puxti mcp init` now tells the agent to search before it calls the other tools. ([#71](https://github.com/puxti-labs/puxti/issues/71))

### Fixed

- **MCP "not found" no longer tells the agent to run `puxti scan` on a populated graph.** When the graph has entities, the error says the ID is unknown and points at `search_entities`; only an empty graph still points at `puxti scan`.
- **Latest definitions keep their stored timestamp.** `get_latest_definition` and `get_all_entities_with_definitions` did not read `created_at` on either backend, so the value fell back to the current time. The MCP `describe_entity` tool, and the provenance footer the `puxti-analytics` skill builds from it, reported every definition as written at the moment of the call. `definition_history` was not affected.

## [0.16.0] — 2026-10-19

### Changed

- **Default model is now `claude-sonnet-5-5`.** It replaces `claude-sonnet-4-6` when `LLM_MODEL` is not set. Cost estimates use its pricing ($2 input, $10 output per million tokens). Responses that lead with a thinking block are read correctly, and the scanner's definition call allows 2048 output tokens so thinking cannot exhaust the limit. Set `LLM_MODEL=claude-sonnet-4-6` to keep the previous model. (#64)

### Fixed

- **Column rename skips string literals and SQL comments, handles `[bracket]` quoting and case.** The SQL text rename no longer rewrites matches inside `'...'` literals or `--` and `/* */` comments. `[old_name]` is renamed like backtick and double-quoted identifiers, all of which match exactly (case-sensitive). Bare references still match case-insensitively but keep their case style (`ORDER_DATE` becomes `RECORDED_DATE`). A new name that is not a plain SQL identifier raises `ValueError` instead of being written into the file. (#46)
- **`puxti capture` no longer opens an empty PR when every affected model is unverified.** A connector that returned no diffs but a non-empty unverified list still reached the PR step, which created a branch with no commits. Such results are now treated as a manual-review outcome: the unverified models are listed, no branch or PR is created, and the command exits 0. When only some connectors have diffs, PRs are opened for those connectors alone. (#59)
- **Column rename no longer writes half-renamed models.** A model or view that mixes bare and qualified (`alias.col`) references to the renamed column used to get only the bare ones rewritten, leaving broken SQL with no warning. Downstream dbt models with only qualified references were skipped silently. Both cases are now reported as unverified and no diff is written for them. Any dot before the name counts as a qualifier, including `{{ ref(...) }}.col` and `(o).col`; relation names such as `from raw.col` and dots inside quoted names do not. (#47)

## [0.15.0] — 2026-10-11

### Added

- **Claude on Bedrock via Mantle's Anthropic endpoint.** `LLM_PROVIDER=bedrock-anthropic` points the native Anthropic backend at `https://bedrock-mantle.us-east-1.api.aws/anthropic` (other regions via `LLM_BASE_URL`) and authenticates with `LLM_API_KEY` as a bearer token. Claude users on Bedrock get the Anthropic Messages API instead of the OpenAI-compatible adapter. The endpoint's `count_tokens` support is not confirmed: when it answers 404/405/501, `--dry-run` falls back to an approximate count and `puxti health` checks the key with a one-token completion. `ANTHROPIC_API_KEY` is never sent to this endpoint. The existing `bedrock` provider is unchanged.

### Changed

- Minimum `anthropic` SDK is now 1.0.0. Earlier versions send `ANTHROPIC_API_KEY` alongside a bearer token and lack `messages.count_tokens`.

## [0.14.0] — 2026-10-03

### Added

- **Postgres storage backend.** The Knowledge Graph can now be stored in Postgres instead of the default local SQLite file. Install the extra (`pip install 'puxti[postgres]'`) and set `DATABASE_URL` to a Postgres DSN; puxti creates its tables on first connect. Both backends sit behind one `GraphStore` interface and store identical data, so every command and the MCP server work the same against either. SQLite remains the default — nothing changes for existing users, and `asyncpg` is only needed when the Postgres backend is selected. `puxti health` verifies the Postgres connection (not just the config) and reports which backend is active.

## [0.13.0] — 2026-09-19

### Added

- **`puxti define` and `puxti bind`** — author a metric's meaning before a model implements it. `puxti define` records a *proposed* metric in the Knowledge Graph with no LLM call, no dbt manifest, and no PR; the definition is intent, not code. `puxti scan` offers to bind a proposed metric to a scanned model with a matching name (you confirm; it never binds silently), and `puxti bind` binds one explicitly. A proposed metric is never reported as a fact by the MCP tools or the agent skill until it is bound: `describe_entity` returns `"bound": false`, and `puxti describe` lists proposed metrics in their own "Proposed (unbound)" section.
- **`puxti graph`** — render the Knowledge Graph as a self-contained, interactive HTML page (`puxti graph -o kg.html`, add `--open` to launch it). A dependency-free, force-directed view of entities and their lineage and semantic relationships; click a node for its definition, relationships, and definition history. No server and no external dependencies. Proposed metrics are shown with a distinct style.
- **Continuous integration.** A GitHub Actions workflow runs the test suite on Python 3.12 and 3.13 and lints `src/` with ruff on every pull request and push to `main`. The pre-existing `src/` lint findings were cleaned up and the lint step is now a required gate.

### Changed

- `puxti describe` shows a proposed metric's status on `--entity`, and the overview groups proposed metrics into their own flagged "Proposed (unbound)" section.

### Fixed

- `get_definition_history` now returns each definition's stored `created_at` instead of the current time, so the MCP `definition_history` tool and the graph's history timeline report real timestamps.

## [0.12.0] — 2026-09-01

### Added

- **`puxti mcp init`** — writes an agent skill (`.claude/skills/puxti-analytics/SKILL.md`) that teaches an agent *when* to use the MCP tools: check each entity's current definition and `definition_history` before trusting a model, honor the latest definition (flag a model whose SQL lags its definition as unreliable rather than reporting its number as fact), and end every metric answer with a provenance footer (definition version, author, date). `--print` emits the same markdown to stdout to paste into Cursor rules, `CLAUDE.md`, or any other agent; `--force` overwrites an existing file. This is puxti's small-scale version of the "skills" layer from Anthropic's self-service analytics work — the tools give an agent access to the graph, this tells it how to answer truthfully.

### Changed

- The MCP `describe_entity` tool now returns `created_at` in the `definition` block, so an agent can cite a definition's freshness for the provenance footer from a single call.

### Fixed

- **`puxti mcp serve` on a fresh install.** The server was written against the mcp v1 `FastMCP` API while the lockfile had advanced to mcp 2.x, so a clean `pip install puxti` broke `mcp serve` with `ModuleNotFoundError: No module named 'mcp.server.fastmcp'`. Migrated the server to the mcp 2.x `MCPServer` API and pinned `mcp>=2.1.1`. Tool behavior is unchanged.

## [0.11.0] — 2026-07-17

### Added

- **Prisma connector** (`connectors.prisma` in `.puxti.yml`). Parses `schema.prisma` directly — no Node toolchain — turning models into table entities (`table.prisma.<Model>`), scalar/enum fields into columns, `@relation` foreign keys into lineage, and `///` doc comments into starter descriptions. `puxti capture` patches `schema.prisma` for column renames: `@map`-ed fields get the map string updated, unmapped fields get the identifier renamed including `references: [...]` lists in related models. Every Prisma diff description states that a `prisma migrate dev` + `prisma generate` is still required — the file edit alone does not change the database.
- **SQL views connector** (`connectors.sql_views` in `.puxti.yml`). Reads a directory of `CREATE VIEW` .sql files via sqlglot (configurable `dialect`), turning views into entities (`view.<schema>.<name>`), projections into columns, and FROM/JOIN references into lineage. `puxti capture` renames columns in affected views under the same single-hop safety rule the dbt connector uses; views it cannot verify are flagged for manual review instead of blind-patched.
- **Cross-connector reference resolution** (`core/resolution.py`). Producer connectors stay isolated; a view referencing `public.users` emits a `sqlref.` placeholder edge, and `puxti scan` resolves it against every configured producer's entities by database-level name (Prisma `@@map` names, dbt model/source names, view names). Ambiguous names are never resolved; unmatched references are kept dangling and reported.
- **Connector registry** (`connectors/registry.py`). The CLI builds producer connectors from `.puxti.yml` through one seam; `scan` now scans every configured producer, `health` checks Prisma/SQL-views configs, `capture` propagates through all producers and opens one PR per connector repo (`repo`/`repo_subdir`/`base_branch` per connector). New dependency: `sqlglot`.
- `CONTRIBUTING.md` — dev setup, test/lint commands, and PR expectations.
- `puxti correct` now offers to run the printed `puxti redefine` handoff when a correction is classified as a real change, while keeping the existing copy-paste behavior unless the user explicitly confirms.

### Changed

- Engines (scanner, redefine) now depend on the `BaseConnector` interface instead of `DbtConnector` concretely; file-location logic moved into the connector (`find_model_path`), removing the engines' access to private manifest internals. No behavior change — groundwork for non-dbt producer connectors. The entity ID grammar is now documented as puxti's own, connector-neutral scheme.
- The scanner decides which entities get LLM definitions by "connector exposes source text for it" (`get_model_sql_map`) instead of the hardcoded dbt `model` type — behavior-identical for dbt, and what lets Prisma models and SQL views get definitions.

---

## [0.10.0] — 2026-07-14

### Added

- **Provider-agnostic BYOK.** `puxti` now works with any LLM provider that speaks the OpenAI-compatible wire format, selected via `LLM_PROVIDER` + `LLM_MODEL` + `LLM_API_KEY`: OpenAI, Mistral, GLM/Zhipu, DeepSeek, Groq, OpenRouter, Gemini, AWS Bedrock (Mantle), local Ollama, or any custom endpoint (`LLM_BASE_URL`, e.g. vLLM). Anthropic remains the default and needs no new configuration.
- `--dry-run` cost estimates are provider-aware: exact token counts on Anthropic, clearly-labeled approximate counts elsewhere; dollar costs appear only when pricing is known (built-in for the default model, or via `LLM_INPUT_COST_PER_MTOK` / `LLM_OUTPUT_COST_PER_MTOK`) — never a fabricated number.
- `puxti health` validates the configured provider (free auth check per provider) and reports incomplete provider config with an actionable message; `puxti config` shows the provider, model, and masked key.

### Changed

- All LLM access now goes through an internal provider backend (`puxti.llm.LLMBackend`); engines no longer touch the Anthropic SDK directly. No behavior change — groundwork for provider-agnostic BYOK. Auth and billing errors are normalized (`LLMAuthError` / `LLMBillingError`), so scan and capture now get the same actionable credit-balance message redefine already had.

---

## [0.9.0] — 2026-07-13

### Changed

- **Confirmation prompts now require an explicit answer — blank input never accepts.** Previously scan's "Confirm?" / "Confirm all definitions?" / "Confirm all edges?" treated Enter as yes, and correct's edge re-assessment applied the LLM suggestion on blank or unrecognized input. Blank now skips/cancels (scan) or keeps the edge unchanged (correct); only `y` confirms. Prompts that already required an explicit `y` or a typed `yes` are unchanged.

- **`cli.py` split into a `puxti/cli/` package** — one module per command, `_app.py` for the Typer apps, `_shared.py` for the console/runner helpers. No behavior change: the `puxti.cli:app` entry point and all `--help` output are byte-identical. `tests/test_cli.py` split into `tests/cli/` to mirror the layout.

- **`puxti scan` runs LLM calls in parallel.** Definition generation (auto mode), semantic-edge batches, and `--dry-run` token counting now run with bounded concurrency (default 4, tunable via the `LLM_CONCURRENCY` env var). Interactive mode stays sequential — each call is gated on user confirmation. The first API error cancels in-flight calls and propagates; no silent partial results.
- Scan progress is now a live counter ("Generating definitions... 12/48") instead of a static spinner.

### Fixed

- `.env.example` no longer opens with a Neo4j block referencing `docker-compose.yml` — both were removed in 0.7.0.

---

## [0.8.1] — 2026-07-13

### Fixed

- **`puxti link` edges are now discoverable by `puxti capture`.** Link previously stored entities under random UUIDs, so the FEEDS edge could never be found by `get_feeds_producers()` and the documented scan → link → capture cross-system flow silently did nothing. Entities are now keyed by their canonical string ID, and link reuses entities that scan already registered instead of duplicating them.
- **Airflow PR file paths.** Capture no longer applies the dbt `repo_subdir` prefix to Airflow diffs, and Airflow diff paths are now rebased onto the airflow repo root (`<repo_subdir>/<dags_dir>/<file>`), so the PR updates `dags/my_dag.py` instead of creating a new file at the repo root.
- **`puxti redefine` no longer swallows API errors.** An invalid API key, exhausted credits, or a rate limit used to surface as "No diffs generated"; API errors now propagate with an actionable message, and only unparseable LLM responses are skipped (with a logged warning).
- The "Update available" notice is printed to stderr so it can no longer corrupt `puxti impact --json` output consumed by pipes.
- Concurrent writes to `~/.puxti/config.toml` (update check vs telemetry threads) are now serialized and atomic, preventing a clobbered install ID or opt-in setting.
- `capture --dry-run` now builds the same prompt as the real run (including the known-entity-ID list), and `scan --dry-run` counts partial edge batches, so both cost estimates match what is actually billed.
- `DBT_PROJECT_DIR` no longer defaults to `./dbt`, so a missing configuration produces the intended "not configured" error instead of "manifest not found at dbt/target/manifest.json".
- GitHub branch lookup uses the exact-match `git/ref/heads/{branch}` endpoint; the previous prefix-matching endpoint could crash when another branch shared the base branch's name as a prefix.
- `puxti purge --project` now also removes change events and correction events referencing the purged entities, matching `--all`.

### Changed

- LLM model ID and pricing are centralized in `puxti.llm` (previously duplicated across five modules).

---

## [0.8.0] — 2026-05-24

_Backfilled: this release shipped without a changelog entry._

### Added

- **`puxti impact`** — query what depends on an entity and what breaks, straight from the Knowledge Graph, with `--json` output for pipelines.
- **MCP server** (`puxti mcp serve`, stdio transport) exposing four read-only tools to MCP-compatible agents: `impact_of_change`, `consumers`, `definition_history`, `describe_entity`.
- **Opt-in anonymous telemetry** (`puxti telemetry on|off|show`) — command name, version, duration, and exit status only; disabled by default. See `TELEMETRY.md`.

### Changed

- Internal docs excluded from the sdist.

---

## [0.7.0] — 2026-05-10

### Changed

- **Knowledge Graph backend replaced: Neo4j → SQLite.** The graph now lives in a local file at `~/.puxti/graph.db`. No Docker, no Neo4j, no external services required.
- `neo4j` dependency removed; `aiosqlite` added.
- `NEO4J_URI`, `NEO4J_USERNAME`, `NEO4J_PASSWORD` environment variables removed — no longer needed.
- `puxti health` now shows the graph file path and whether it has been initialised.
- `puxti config` now shows the graph file path instead of Neo4j connection details.
- `docker-compose.yml` removed from the repository.
- README updated: removed Docker requirement, Neo4j setup section, and Neo4j env vars.

### Removed

- `puxti.graph` package (`WorkspaceGraph`, `GraphDriver`) — internal multi-tenant API-era code, not part of the public interface.

---

## [0.6.0] — 2026-05-09

First open-source release under Apache 2.0.

### Removed

- Closed-beta backend (FastAPI service, license key validation, trial tracking, usage recording). Puxti is now fully self-contained.
- `puxti auth` command and all subcommands. No authentication required.
- Trial limits (30 days / 10 propagations / 25 captures). No limits.

### Changed

- License changed to Apache 2.0.
- README updated to reflect open-source positioning.
- `puxti config` and `puxti health` no longer reference the backend.
- Dependencies trimmed: removed fastapi, uvicorn, slowapi, sqlalchemy, asyncpg, resend, email-validator, httpx.

### Notes

- Existing design partners on closed-beta versions: upgrade to 0.6.0 to drop the license key requirement. Your workflow is otherwise unchanged.
- Telemetry: none in this release. Anonymous opt-in analytics will arrive in a future version with clear documentation.
