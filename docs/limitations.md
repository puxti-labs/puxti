# Known limitations

## Re-scanning after dbt project changes

`puxti scan` is safe to re-run at any time — it upserts entities and definitions, so new models and columns will be added and existing ones updated. Nothing re-scans for you, but the MCP tools (`stale`) and `puxti health` say when the graph no longer matches your files, and `puxti scan --if-changed` re-scans only then. Run it again whenever you add models, rename columns in your dbt layer, or change descriptions in yml files.

A re-scan replaces each connector's lineage, so a dependency that is gone from the files is gone from `puxti impact` and `puxti capture` too. That includes the edges of a model, view or other entity you deleted or renamed. The entity itself and its definitions stay, and `puxti describe` still shows it; `puxti purge` removes them, with the rest of the project.

Old lineage is kept where puxti cannot tell that it is gone:

- A connector that finds nothing at all keeps what it had, since a wrong path looks the same as an empty project. `puxti scan` warns when that happens.
- A connector that is not part of the scan (removed from `.puxti.yml`, or dbt without `--dbt-project-dir`) keeps its lineage. A SQL view or BI spec with a reference that no longer resolves keeps its links to that connector too, and to one that found nothing.
- Models of an installed dbt package have the same ID in every project that installs it, so removing a package, or a model from it, keeps their lineage.

`puxti purge` clears all of these. In the other direction, a file that fails to parse (a DAG or a SQL view with a syntax error) is logged and loses its lineage until it is fixed and scanned again.

## Staleness with several repositories in one graph

Staleness compares each connector with the last scan of its project. Only dbt names a project per repository. Prisma, SQL views and Airflow record no project, BI specs always record `bi`, and dlt always records `dlt`, so two repositories that configure the same one of these connectors and share a graph (the default `~/.puxti/graph.db`, or one Postgres database) count as one project: scanning one makes the other read as stale, and `scan --if-changed` rescans it. Their entities already share one namespace in the graph, so this is how the graph sees them too. Scanning one also removes the other's lineage for that connector, because its entities are missing from the files just scanned. Give each repository its own graph (a separate `DATABASE_URL`) to keep them apart.

A scan recorded by an earlier puxti version kept no separate settings hash or version, so a difference there reads as stale with the combined reason `changed since the last scan (files, connector settings or puxti version)` until the next scan.

## The scanned commit

A scan records the commit HEAD points at, and only when the scanned inputs match it. For dbt that is the whole project folder, since the manifest in `target/` is usually ignored by git. puxti does not check that `target/manifest.json` was built from that commit: a manifest left over from another branch is recorded under the current commit. Run `dbt parse` (or your build) before `puxti scan` in CI.

The scan reads HEAD before and after it fingerprints the inputs, and records no commit when HEAD moved in between. A checkout that leaves and returns to the same commit and branch during that time (another process switching branches twice within seconds) is not detected, and the scan records that commit for inputs read from the other branch. The fingerprint still describes the files the scan read, so the next `scan --if-changed` rescans.

`base_moved` reads `origin/<branch>` as last fetched in the checkout where the MCP server or `puxti health` runs; puxti never fetches. Only a remote named `origin` is compared.

## Column renames and Jinja

The rename is a text replacement and never edits Jinja (`{{ }}`, `{% %}`, `{# #}`). If the old column name appears inside a Jinja expression, for example a macro argument such as `dbt_utils.generate_surrogate_key(['order_date'])`, Puxti skips that model and lists it as unverified in the PR so you can update it by hand.

## Column renames and qualified references

Qualified references such as `o.order_date` or `{{ ref('orders') }}.order_date` are never rewritten, because the text alone does not say which table the qualifier points to. Any model or view with a qualified reference to the renamed column is skipped entirely and listed as unverified, so the PR never carries a half-renamed model. Relation names such as `from raw.order_date` do not count as column references.

`CREATE VIEW` target names also stay unchanged when a column has the same name, including quoted and schema-qualified view names. The column references in the view's query still follow the rename. This does not add general SQL scope analysis for table names, aliases or CTEs.

The SQL views connector renames a column across the whole `.sql` file. A file that also defines a view the change does not affect is skipped and listed as unverified, because the rewrite would rename the column in that view too. Keep one view per file to get automatic renames.

## Reviewing skipped changes

`puxti capture` lists each skipped entity with the connector's reason. The same
reason appears in the generated PR: for example, a Jinja reference, a qualified
column reference, a missing column, a dependency that cannot be verified as
a direct reference to the source, a dependent that already has the new name,
a rewrite that no longer parses, or a BI spec that needs editing by hand. Airflow and Prisma also report missing source
files, unavailable task docstrings, or missing schema models as applicable.
Review these entities manually before merging; generated diffs do not resolve
the skipped cases. A connector with no diffs opens no PR, but its skipped
entities still appear in the CLI.

Connector integrations should return `UnverifiedEntity` records (with `entity_id`, `reason`,
and optional `detail` and `is_source` keyword arguments) from `generate_changes` and consume
`PropagationResult.unverified_entities`. `reason` is an `UnverifiedReason` enum;
`detail` is optional. `is_source` is `True` for the entity that owns the changed
column (the source model or view), `False` for a dependent, and `None` (the
default) when the connector does not say. The dbt and SQL views connectors set
it; Airflow and Prisma leave it unset. The PR description shows the alias
instructions for a source entity with a qualified reference, and falls back to
matching on the model name when `is_source` is `None`. Legacy ID-only connector results and the
`unverified_entity_ids` constructor argument are accepted with an `unspecified`
reason. The read-only `unverified_entity_ids` property remains available; newly
serialized results use `unverified_entities` to retain reasons and details.

## Column renames and schema.yml

The rename updates the YAML that dbt validates: the column's entry in the model's `schema.yml` (found through the manifest's `patch_path`), the model's constraint column lists, and `relationships` tests (`field:`) that point at a renamed model. Edits change only the renamed names, so comments and formatting stay as you wrote them. Other mentions of the column in YAML are not rewritten, such as model-level tests that name it through `column_name:`, arguments of package tests (`dbt_utils.unique_combination_of_columns`), semantic model `dimensions` and `measures`, column entries under a versioned model's `versions:`, free-text descriptions and `docs` blocks. Review those in the PR.

The parse check renders Jinja approximately (both branches of an `{% if %}` are kept), so it flags a model only when its SQL parsed before the rename and does not after.

The new-name check ignores case, as unquoted SQL identifiers do, so a rename that only changes case (`order_date` → `ORDER_DATE`) is refused.

## Column renames reach direct dependents only

`capture` rewrites the source model and the models that `ref()` it directly. Deeper models are listed as unverified, since without column lineage puxti cannot tell where their copy of the column comes from. Merge the first PR, then run `capture` again on the intermediate model's column to reach the next level. See [Commands](commands.md#renames-reach-direct-dependents-only).

## The `correct` → `redefine` handoff

When you classify a correction as a "real change", Puxti prints the `redefine` command to run next and asks whether to run it immediately. Press Enter or anything other than `y` to keep the copy-paste workflow.

## Proposed metrics are inert until reconciled

A metric created with `puxti define` is a definition with no backing model. It holds no value and has no structural dependents until it is bound. `puxti scan` only auto-suggests a bind when a scanned model, view or dbt metric has the exact same name. A dbt metric wins over a model with the same name (jaffle-shop has both an `orders` metric and an `orders` model), and a name that two metrics or two models share is skipped; for anything else, bind it explicitly with `puxti bind`.

## Consumers are one hop

`puxti impact` and `impact_of_change` follow structural dependents all the way downstream, so a derived metric built on a simple metric built on `orders` shows up in the impact of `orders`, two hops away. `consumers` lists direct dependents only. A column rename also leaves the semantic model YAML that references the column untouched.

## BI specs are reported, not edited

A change that reaches a BI dataset, chart or dashboard lists it in `puxti capture` output for review by hand; Puxti does not rewrite specs yet. Column-level impact on BI specs needs the column declared in the dbt model's YAML, since dbt's manifest only knows those columns.

## dlt changes are reported, not propagated

`puxti capture` on a dlt table or column lists what reads it, directly or through a dbt source, for review by hand. A change to a table also lists what reads its nested tables; a change to a column does not. It opens no PR, so it needs no repo, GitHub token or dbt project. It generates no diffs and does not check whether each model uses the changed column. Lineage is per table, so `puxti impact` on a dlt column shows everything downstream of its table, nested tables included.

Puxti does not detect dlt schema changes between scans. dlt never removes a column from a schema: a renamed field shows up as a new column beside the old one, and a dropped field stays. Declare a rename with `puxti capture`.

`puxti redefine` starts from dbt entities and does not follow a dlt table to its models.
