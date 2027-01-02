# Configuration

How to point puxti at your projects, your LLM provider and your storage.

Copy the example env file and fill in your credentials:

```bash
cp .env.example .env
```

| Variable | Description |
|---|---|
| `ANTHROPIC_API_KEY` | Your Anthropic API key — get one at [console.anthropic.com](https://console.anthropic.com). Only needed with the default provider. |
| `GITHUB_TOKEN` | Personal access token with `repo` scope (Contents + Pull requests write) |
| `DBT_PROJECT_DIR` | Path to your dbt project root (the directory containing `dbt_project.yml`) |
| `DBT_PROFILES_DIR` | Path to your dbt profiles directory — usually `~/.dbt` |
| `LLM_PROVIDER` | LLM provider (optional, default `anthropic`) — see [LLM providers](#llm-providers-byok) |
| `LLM_MODEL` | Model ID (required for non-Anthropic providers; overrides the default `claude-sonnet-5-5` otherwise) |
| `LLM_API_KEY` | API key for the selected provider (falls back to `ANTHROPIC_API_KEY` for the default provider) |
| `LLM_BASE_URL` | Override the provider's base URL (custom endpoints, non-default Bedrock regions) |
| `LLM_INPUT_COST_PER_MTOK` / `LLM_OUTPUT_COST_PER_MTOK` | USD per million tokens for `--dry-run` cost estimates on models puxti doesn't know (optional) |
| `LLM_CONCURRENCY` | Max parallel LLM calls during `puxti scan` (optional, default 4) — raise only if your provider's rate-limit tier allows it |
| `DATABASE_URL` | Postgres DSN for the Knowledge Graph (optional) — see [Storage backends](#storage-backends). Unset uses the default local SQLite file. |

---

## Storage backends

Puxti's Knowledge Graph lives in a local SQLite file at `~/.puxti/graph.db` by default — no setup, nothing to run.

To store it in **Postgres** instead (for a shared or server deployment), install the extra and point `DATABASE_URL` at your database:

```bash
pip install 'puxti[postgres]'
export DATABASE_URL=postgresql://user:password@host:5432/puxti
```

Puxti creates its tables on first connect, so the database must already exist — create it (or reuse one) before running any command. Both backends store identical data, so every command (`scan`, `define`, `impact`, `describe`, …) and the MCP server work the same way against either.

A Postgres graph is treated as the team's shared reference: `puxti scan` refuses to write to it from a git branch other than the connectors' `base_branch` (default `main`). Pass `--allow-branch` to scan anyway, for example into a per-branch database. See [Scanning a shared graph](commands.md#scanning-a-shared-graph).

---

## LLM providers (BYOK)

Puxti is provider-agnostic: bring a key from any of these and set two or three env vars. Every provider below speaks the OpenAI-compatible wire format at its own endpoint; Anthropic (the default) uses its native API.

```bash
# Example: Mistral
LLM_PROVIDER=mistral
LLM_MODEL=mistral-large-latest
LLM_API_KEY=...
```

| `LLM_PROVIDER` | Endpoint | Where to get a key |
|---|---|---|
| `anthropic` *(default)* | native Anthropic API | [console.anthropic.com](https://console.anthropic.com) — or just set `ANTHROPIC_API_KEY` |
| `openai` | api.openai.com | [platform.openai.com](https://platform.openai.com) |
| `mistral` | api.mistral.ai | [console.mistral.ai](https://console.mistral.ai) |
| `glm` | open.bigmodel.cn | [bigmodel.cn](https://open.bigmodel.cn) (Zhipu / GLM) |
| `deepseek` | api.deepseek.com | [platform.deepseek.com](https://platform.deepseek.com) |
| `groq` | api.groq.com | [console.groq.com](https://console.groq.com) |
| `openrouter` | openrouter.ai | [openrouter.ai](https://openrouter.ai) — one key, many models |
| `gemini` | Gemini OpenAI-compat endpoint | [aistudio.google.com](https://aistudio.google.com) |
| `bedrock` | Bedrock Mantle (`us-east-1`; other regions via `LLM_BASE_URL`) | Bedrock API key from the AWS console |
| `bedrock-anthropic` | Claude on Bedrock Mantle, Anthropic Messages API (`us-east-1`; other regions via `LLM_BASE_URL`) | Bedrock API key from the AWS console; set `LLM_MODEL` to the Bedrock model ID |
| `ollama` | localhost:11434 — no key needed | local install from [ollama.com](https://ollama.com) |
| `custom` | anything OpenAI-compatible via `LLM_BASE_URL` (vLLM, proxies) | your infrastructure |

Notes:

- **Cost estimates** (`--dry-run`): exact token counts and dollar costs on Anthropic; approximate token counts elsewhere, with dollar costs only when you provide `LLM_INPUT_COST_PER_MTOK` / `LLM_OUTPUT_COST_PER_MTOK` — puxti never guesses a price.
- **`bedrock-anthropic` token counts**: puxti tries the exact `count_tokens` call first and falls back to an approximate count if the endpoint does not implement it. Dollar costs need `LLM_INPUT_COST_PER_MTOK` / `LLM_OUTPUT_COST_PER_MTOK`.
- **Quality**: the semantic prompts expect strict JSON output; frontier models handle this reliably, small local models may not.
- **Not covered**: Vertex AI (OAuth-based short-lived tokens, not a durable key). Claude on Bedrock works through `bedrock-anthropic` (Anthropic Messages API) or, for any model on Mantle, the OpenAI-compatible `bedrock` provider.

---

## Workspace config (`.puxti.yml`)

If your projects live in separate repos, add a `.puxti.yml` at the root of your workspace — the directory that contains the repo clones. Puxti discovers it by walking up from your current directory (git-style).

```yaml
version: 1

connectors:
  dbt:
    project_dir: ./dbt
    repo: your-org/your-dbt-repo
    base_branch: main
    # repo_subdir: analytics   # set when the project is not at the repo root

  airflow:
    project_dir: ./airflow
    repo: your-org/your-airflow-repo
    dags_dir: dags/
    base_branch: main

  # Application schema (Prisma ORM) — tables and fields become entities,
  # relations become lineage. schema_path defaults to prisma/schema.prisma.
  prisma:
    project_dir: ./app
    repo: your-org/your-app-repo
    schema_path: prisma/schema.prisma

  # Plain CREATE VIEW .sql files — views, their columns, and the tables they
  # read from become entities and lineage. dialect is any sqlglot dialect name.
  sql_views:
    project_dir: ./app
    repo: your-org/your-app-repo
    views_dir: db/views
    dialect: postgres
    default_schema: public

  # BI specs (datasets, charts, dashboards as YAML) — see docs/bi-specs.md.
  # specs_dir is relative to project_dir and defaults to bi/.
  bi:
    project_dir: ./dbt
    specs_dir: bi

  # dlt pipelines — the schemas they export become the layer above dbt sources.
  # schemas_dir is relative to project_dir and defaults to schemas/.
  dlt:
    project_dir: ./ingestion
    schemas_dir: schemas/export
    dataset_name: raw_shop          # needed to link dlt tables to dbt sources
    # include_system_tables: true   # also read _dlt_loads, _dlt_id, ...
```

Every connector accepts `project_dir`, `repo`, `base_branch` (default `main`) and `repo_subdir`. `base_branch` is the branch generated PRs target, and the branch `puxti scan` must run from to write to a shared Postgres graph. Set `repo_subdir` when the project lives in a subdirectory of its repo, so the file paths in generated PRs are relative to the repo root. For `capture`, the `--repo-subdir` flag overrides it on the dbt connector.

With this in place:
- `--repo` is no longer required for `capture`, `redefine`, or `health`
- `--dbt-project-dir` resolves from `connectors.dbt.project_dir` automatically
- `puxti health` checks GitHub write access for each connector repo
- `puxti scan` scans every configured producer (dbt, prisma, sql_views, bi, dlt) and
  links references across them — a view reading a Prisma-managed table, or a BI
  chart reading a dbt column, gets a real lineage edge
- `puxti capture` propagates column renames through every configured connector
  and opens one PR per repo

Prisma rename diffs patch `schema.prisma` only — applying them still requires
`prisma migrate dev` and `prisma generate`, and every generated PR says so.

### dlt

Set `export_schema_path` on the pipeline, run it, and commit the exported files. Puxti reads the `*.schema.yaml` and `*.schema.json` files directly inside `schemas_dir`, and nothing else: no subfolders, `.dlt/secrets.toml`, `config.toml` or pipeline state. With dlt's usual layout point `schemas_dir` at `schemas/export`, since `schemas/import` holds partial schemas.

`dataset_name` is the dataset (the warehouse schema) the pipeline loads into. dlt schema files do not record it, so without it no dlt table is linked to dbt and `puxti scan` says so. One name applies to every schema in the folder. When schemas load into different datasets, map each one:

```yaml
    dataset_name:
      shop: raw_shop
      crm: raw_crm
```

A schema missing from the mapping is not linked. A dbt source is linked to a dlt table when its `schema` equals `dataset_name` and its `identifier` (or name) equals the table name, ignoring case. `puxti scan` lists the dlt tables no source reads. A SQL view that reads `<dataset>.<table>` is linked to that dbt source, or to the dlt table itself when there is not exactly one.

Tables are `table.dlt.<schema>.<table>` and columns `table.dlt.<schema>.<table>.<column>`. A dot inside a dlt name is written `%2E`.

Run `puxti config` from anywhere inside the workspace to verify it was found:

```
.puxti.yml:  /your/workspace/.puxti.yml  found
  connectors: dbt (your-org/your-dbt-repo · ./dbt), airflow (your-org/your-airflow-repo · ./airflow)
```

Precedence: CLI flags > `.puxti.yml` > environment variables.

---

## Verify setup

```bash
puxti config   # show resolved config values and file locations
puxti health   # verify connectivity to all services
```

Expected output from `puxti health`:

```
✓ Knowledge Graph  (~/.puxti/graph.db)
✓ Knowledge Graph up to date  (scanned 2026-11-28 09:14 UTC)
    • graph describes main@abc1234
✓ Anthropic API key
✓ dbt manifest
✓ GitHub write access — your-org/your-dbt-repo (dbt)
```

When the configured connectors' files differ from the last scan, the second line is a warning instead, followed by the reason per connector: `dbt: files changed since the last scan`, `dbt: connector settings changed since the last scan`, or `dbt: scanned with puxti 0.21.0, this is puxti 0.22.0`. A scan recorded before these were kept apart shows `dbt: changed since the last scan (files, connector settings or puxti version)` until the next scan. For a local graph it says to run `puxti scan`. For a shared Postgres graph it does not suggest a scan, since a scan from a branch would write the branch into the team's graph, and a puxti version difference alone is a note, not a warning.

The `graph describes main@abc1234` line names the git commit the graph was scanned from; it is left out when no commit was recorded (no git repository, or uncommitted changes to the scanned files at scan time). For a shared graph, health also compares that commit with `origin/<branch>` as last fetched: `origin/main has moved past the graph: CI has not rescanned`, or `the graph is at origin/main: any difference is in this checkout`. When it says the base moved, the warning line no longer claims the difference is local. Only contents are compared, so a graph scanned in CI or another worktree is up to date when the files match. A stale graph does not fail `puxti health`; to fail CI on it, use `puxti scan --if-changed --dry-run`.
