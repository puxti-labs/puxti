# Puxti — Architecture

This document describes how Puxti works internally. It's aimed at contributors,
integrators, and curious users who want to understand the design before reading
the code.

For installation and usage, see the [README](../README.md) and the guides in this folder. For codebase
conventions, see [AGENTS.md](../AGENTS.md).

---

## Table of contents

1. [Guiding principles](#1-guiding-principles)
2. [System overview](#2-system-overview)
3. [The knowledge graph](#3-the-knowledge-graph)
4. [Data model](#4-data-model)
5. [Command flows](#5-command-flows)
6. [The connector layer](#6-the-connector-layer)
7. [LLM usage](#7-llm-usage)
8. [Trust and safety](#8-trust-and-safety)
9. [Tech stack](#9-tech-stack)
10. [Design choices and trade-offs](#10-design-choices-and-trade-offs)

---

## 1. Guiding principles

These constrain every design decision. If a proposal violates one, it gets
revisited.

**Read-first, write-on-confirm.** Puxti never modifies a user's data stack
without explicit human confirmation. All generated changes are delivered as
reviewable PRs. The system observes and proposes; the human decides.

**Semantic capture is in the critical path.** Every propagation flow passes
through a step where the user describes what a change means. This is not
optional. It's the mechanism by which the knowledge layer is built up over
time.

**Connectors are modular and isolated.** No connector knows about another
connector. The orchestration layer is the only thing that understands the full
graph. This keeps integrations testable and replaceable.

**The knowledge layer compounds.** Every change enriches Puxti's understanding
of the org's data semantics. Design decisions are evaluated against whether
they support or undermine this compounding property.

**Trust is earned incrementally.** Read access first, write access only when a
feature requires it. Never ask for more permissions than the current operation
needs.

---

## 2. System overview

Puxti is a Python CLI with an MCP server. It reads from a dbt project and,
optionally, Airflow DAGs, a Prisma schema, plain SQL view files, BI specs and
exported dlt schemas,
populates a knowledge graph, and generates GitHub PRs in response to declared changes.
There is no backend, no hosted service, no account.

```
┌────────────────────────────────────────────────────────────┐
│                     CLI  ·  MCP server                     │
│   scan · capture · redefine · link · correct · describe   │
└──────────────────────────┬─────────────────────────────────┘
                           │
                           ▼
┌────────────────────────────────────────────────────────────┐
│                       Puxti core                           │
│                                                            │
│   ┌──────────┐   ┌──────────────┐   ┌────────────────┐    │
│   │  Scanner │   │   Capture &  │   │  Propagation   │    │
│   │          │──▶│    Redefine  │──▶│    Engine      │    │
│   └──────────┘   └──────────────┘   └────────┬───────┘    │
│                                              │             │
│   ┌──────────────────────────────────────────▼─────────┐  │
│   │             Knowledge Graph                        │  │
│   │  (entities · definitions · lineage · semantics)    │  │
│   └────────────────────────────────────────────────────┘  │
└──────────────────────────┬─────────────────────────────────┘
                           │
                           ▼
┌────────────────────────────────────────────────────────────┐
│                   Connector layer                          │
│                                                            │
│   dbt        Airflow     Prisma     SQL views    GitHub    │
│ (manifest) (DAG parse) (schema)  (CREATE VIEW) (PRs)       │
└────────────────────────────────────────────────────────────┘
```

The core modules are stateless processors. All persistent state lives in the
knowledge graph.

---

## 3. The knowledge graph

The knowledge graph is the persistent state of Puxti. It stores:

- **Entities** — dbt models, sources, columns and metrics, Airflow DAGs and
  tasks, Prisma tables, SQL views, BI datasets, charts and dashboards, dlt tables
  and columns
- **Definitions** — semantic descriptions of each entity, versioned over time
- **Structural lineage** — directed graph of code-level dependencies
- **Semantic edges** — conceptual relationships between entities (derived_from,
  filtered_from, etc.) that may not be visible from code alone
- **Change history** — every captured change, with timestamps and authorship

The graph has two distinct layers that are not conflated:

**Structural lineage** is what entity depends on which. It's populated by
connectors reading the actual stack — the dbt manifest, Airflow DAGs.
Deterministic, mechanical, connector-specific.

**The semantic graph** is what each entity *means* and how concepts relate
across the full stack regardless of which connector owns them. It's populated
by semantic capture — built from user descriptions accumulated over every
change.

The semantic graph is first-class, not an annotation on top of structural
lineage. This is what allows Puxti to handle chained semantic dependencies.
A worked example:

> `sales → revenue → marketing cost ratio → board dashboard`

A structural lineage tool sees that `revenue` references `sales`. The semantic
graph knows that *revenue is calculated from sales excluding refunds*, so
redefining *sales* to include trial conversions makes *revenue* wrong, the
*ratio* misleading, and the board dashboard untrustworthy — even when nothing
in the dbt graph technically broke.

The semantic graph is queryable independently of connectors. The propagation
engine queries it to understand meaning before dispatching to connectors for
the structural changes.

The graph is stored through a single `GraphStore` interface
(`core/graph.py`) with two interchangeable backends: SQLite (the default — a
local file at `~/.puxti/graph.db`, no services to run) and Postgres
(`core/graph_postgres.py`, opt-in via `DATABASE_URL` for shared or server
deployments). The schema and stored data are identical across both; the
`KnowledgeGraph()` factory selects the backend at runtime.

---

## 4. Data model

High-level entity model. Implementation lives in `src/puxti/models.py`.

```
Entity
  id, name, type (table | column | model | view | dag | task | dashboard | metric)
  source_connector
  project              ← dbt project name, Airflow DAG, etc.
  status (proposed | bound)   ← proposed = defined with `define`, not yet bound
  metadata
  created_at, updated_at

Definition
  id, entity_id
  description (semantic text)
  version, created_at
  created_by (parsed | llm_inferred | user_confirmed | user_created)
  change_event_id (the change that produced this definition)

Edge (lineage)
  from_entity_id, to_entity_id
  type (depends_on | transforms | references | feeds)
  connector

SemanticEdge
  from_entity_id, to_entity_id
  type (derived_from, …)
  description (why the relationship exists)
  created_by, created_at

ChangeEvent
  id, type (structural | semantic | surface)
  source_entity_id
  change (before/after JSON)
  semantic_context (text)
  declared_by
  status (detected | captured | propagated | closed)
  detected_at

CorrectionEvent
  id, entity_id
  old_definition_id, new_definition_id
  edges_kept, edges_updated, edges_removed
  classified_as (correction | real_change)
  change_event_id (set for a real change)
  created_at
```

Propagation returns `PropagationResult` records (one per connector with
changes): the `FileDiff`s to open as a PR, plus the `UnverifiedEntity` records
for anything skipped, each with an `UnverifiedReason`.

---

## 5. Command flows

### 5.1 `scan` — populate the knowledge graph

```
puxti scan --dbt-project-dir <path> [--interactive] [--dry-run]
      │
      ▼
For each configured producer (dbt, prisma, sql_views, bi, dlt):
Read its sources (dbt manifest, schema.prisma, CREATE VIEW files, BI specs,
exported dlt schemas)
      │
      ▼
Extract entities (models, columns, sources, tables, views)
Extract structural lineage edges
Resolve cross-connector table references (see 6.4)
      │
      ▼
LLM infers starter definitions from
source text + upstream context + any descriptions
      │
      ▼
User confirms (--interactive: one at a time)
        or reviews and confirms in batch (default)
      │
      ▼
Write entities + definitions to knowledge graph
      │
      ▼
LLM proposes semantic edges (derived_from, etc.)
      │
      ▼
User confirms semantic edges as a group
      │
      ▼
Write semantic edges to knowledge graph
```

`scan` is safe to re-run. Each connector's lineage is replaced in one
transaction: edges it wrote for entities it owns are dropped when the files no
longer contain them. dbt node IDs name their project, so a missing node is
cleaned up only when it is the project's own, not an installed package's; every
other connector counts as one project per graph. Links to a connector this scan
did not read stay while the reference behind them is unresolved. It upserts entities and definitions, so new models
and columns are added and existing ones updated.

### 5.2 `capture` — propagate a structural change

For column renames and other deterministic schema changes.

```
puxti capture --entity <id> --before <old> --after <new>
              --description <semantic context>
      │
      ▼
Refuse if the renamed model already has <new>
(before any LLM call)
      │
      ▼
LLM enriches the description against existing
knowledge graph context for the entity
      │
      ▼
User confirms → write the enriched definition,
semantic edges and change event to the KG
      │
      ▼
dbt: rewrite the source model and its direct
dependents, plus the schema.yml entries and
relationships tests that name <old>
(a rewrite that no longer parses, or a dependent
that already has <new>, is flagged unverified)
      │
      ▼
Every other configured connector generates its own
diffs: Airflow docstring annotations, schema.prisma
renames, SQL view renames
      │
      ▼
Show diffs and unverified entities; user confirms
      │
      ▼
Open PRs (one per affected repo, linked by change ID)
```

`--dry-run` stops after the diffs are shown and skips both writes: the
enrichment is never saved and GitHub is never called.

### 5.3 `redefine` — propagate a semantic change

For meaning shifts that don't change the schema. The hard case.

```
puxti redefine --entity <id> --description <new meaning>
      │
      ▼
LLM enriches description against existing context
      │
      ▼
Traverse the semantic graph for affected downstream entities
(falls back to structural lineage if semantic graph is sparse)
      │
      ▼
Walk structural ancestors upstream to identify
passthrough chain — every model between the
ingestion boundary and the redefined entity
needs to surface the new attribute
      │
      ▼
Generate diffs with depth-aware confidence:
  Hop 1: PUXTI [high confidence] — direct dependent
  Hop 2: PUXTI [verify carefully]  — 2-hop inference
  Hop 3+: PUXTI [manual review]    — annotation only
      │
      ▼
Open a single PR with both upstream passthrough
and downstream semantic diffs, ordered for safe deployment
```

The PR is **deployable in order**: upstream passthrough first so new attributes
exist before downstream models reference them. Each diff that depends on
upstream changes carries an `⚠️ UPSTREAM DEPENDENCY` note.

### 5.4 `correct` — fix an inaccurate definition

This handles the case where Puxti's representation of an entity is wrong —
either because the LLM inferred it incorrectly during scan, or because the
user wants to refine it.

This is **distinct from `redefine`**. Conflating them would either generate
unnecessary PRs (if a real correction were treated as a change) or silently
miss propagation work (if a real change were treated as a correction).

```
puxti correct --entity <id>
      │
      ▼
Show current definition + all edges involving the entity
      │
      ▼
User provides corrected definition
      │
      ▼
LLM re-evaluates each edge against the new definition
      │
      ▼
Per edge, user decides: keep / update description / remove
      │
      ▼
Classification prompt:
  "Is this a correction (KG was wrong)
   or a real change (business meaning shifted)?"
      │
      ├── Correction → write new definition version + edges,
      │                no PRs generated
      │
      └── Real change → hand off to redefine flow with the
                        new definition pre-filled
```

Atomic writes: a new definition version and all edge changes write together
or not at all. Versioned, not overwritten — the previous definition is
preserved in history.

Corrections on scan-inferred definitions are logged separately. Patterns in
those logs are how we identify where auto-scan is weakest.

### 5.5 `link` — declare a cross-system edge

When a data producer outside dbt feeds a dbt source, declaring the link tells
Puxti to trace semantic changes across the system boundary.

```
puxti link --from task.airflow.<dag>.<task>
           --to source.<project>.<table>
           --description <what flows and what it means>
      │
      ▼
Write FEEDS edge to knowledge graph
```

Subsequent `capture` and `redefine` calls then surface the upstream task as
context in generated PRs.

---

## 6. The connector layer

Each connector is an isolated module implementing a standard interface. The
core never calls connector internals directly — only through the interface.

### 6.1 Base interface

```python
from abc import ABC, abstractmethod

class BaseConnector(ABC):
    name: str = ""   # as used in .puxti.yml and Entity.source_connector

    @abstractmethod
    async def health_check(self) -> bool:
        """Verify connection and required permissions."""

    @abstractmethod
    async def extract_entities(self) -> list[Entity]:
        """Read all entities owned by this connector."""

    @abstractmethod
    async def extract_lineage(self) -> list[Edge]:
        """Read the dependency graph for entities in this connector."""

    @abstractmethod
    async def generate_changes(
        self, event: SemanticChangeEvent
    ) -> tuple[list[FileDiff], list[UnverifiedEntity]]:
        """Return the file diffs for a change, plus the entities that were
        possibly affected but skipped, each with a reason.
        Must NOT write anything — returns diffs only."""
```

The full interface, with optional hooks such as `get_model_sql_map`, is in
`src/puxti/connectors/base.py`.

### 6.2 Connectors

| Connector | Read (schema + lineage) | Write (generate diff) |
|---|---|---|
| `dbt` | yes — parses manifest.json | yes — produces SQL and schema.yml diffs |
| `airflow` | yes — parses DAG files | yes — produces docstring annotations |
| `prisma` | yes — parses schema.prisma (no Node toolchain) | yes — schema.prisma rename diffs (migration still required, PRs say so) |
| `sql_views` | yes — parses CREATE VIEW .sql files via sqlglot | yes — produces SQL rename diffs |
| `bi` | yes — parses BI spec YAML (datasets, charts, dashboards) via `puxti-bi-core` | no — affected specs are listed for review by hand |
| `dlt` | yes — parses exported schema YAML/JSON (no dlt install) | no — dlt generates its schemas; models reading a changed table are listed for review by hand |
| `github` | yes — repo metadata | yes — opens PRs |

Connectors that read a live BI tool or another orchestrator (Superset,
Looker, Mode, Dagster) are not part of the OSS package today. Contributions
welcome — see [CONTRIBUTING.md](../CONTRIBUTING.md).

### 6.3 Configuration

Each connector is configured via a `.puxti.yml` at the workspace root:

```yaml
version: 1

connectors:
  dbt:
    project_dir: ./dbt
    repo: your-org/your-dbt-repo
    base_branch: main
    repo_subdir: analytics              # optional: project's path inside the repo

  airflow:
    project_dir: ./airflow
    repo: your-org/your-airflow-repo
    dags_dir: dags/
    base_branch: main

  prisma:
    project_dir: ./app
    repo: your-org/your-app-repo
    schema_path: prisma/schema.prisma   # default

  sql_views:
    project_dir: ./app
    repo: your-org/your-app-repo
    views_dir: db/views
    dialect: postgres                   # any sqlglot dialect
    default_schema: public              # schema for unqualified names

  dlt:
    project_dir: ./ingestion
    schemas_dir: schemas/export         # default: schemas
    dataset_name: raw_shop              # links dlt tables to dbt sources
```

Workspace discovery walks up from the current directory, git-style, until
either a `.puxti.yml` is found or filesystem root is reached. CLI flags
override `.puxti.yml` values, which override environment variables.

The CLI builds producer connectors through `connectors/registry.py` — adding
a producer means adding its class there, not touching each command.

### 6.4 Cross-connector reference resolution

Connectors are isolated: a SQL view that reads `public.users` cannot know that
the Prisma connector owns that table. Instead of guessing, the views connector
emits lineage edges with a `sqlref.<name>` placeholder target. At scan time,
`core/resolution.py` builds an index of database-level names from every
configured producer's entities (Prisma `@@map` names, dbt model/source names,
view names — schema-qualified and bare) and rewrites the placeholders it can
match. Ambiguous names (two owners) are never resolved, and unmatched
placeholders are kept and reported — a visible dangling edge beats a silently
wrong one.

dlt tables are matched separately, in `core/ingestion.py`: after every connector
is scanned, each dbt source gets an edge to the dlt table with the same dataset
and table name. Names are compared as they appear in the schema file, ignoring
case, since dlt has already normalized them. Sources in two databases that match
one table are not linked. A `sqlref.<dataset>.<table>`
placeholder nothing else claims resolves to that dbt source, or to the dlt table
when there is not exactly one. `capture` on a dlt table or column follows these edges
and skips the connectors' own propagation, which finds models by name and would
pick up an unrelated model named like the dlt table.

### 6.5 BI specs and `puxti-bi-core`

BI datasets, charts and dashboards can live in git as YAML specs (see
[BI specs](bi-specs.md)). The work is split across two packages, released
together from this repository as uv workspace members:

| Package | Owns | Depends on |
|---|---|---|
| `puxti` | The `bi` connector, `puxti validate`, `puxti impact --state`, the MCP `validate_bi_specs` tool | `puxti-bi-core` |
| `puxti-bi-core` (`packages/puxti-bi-core`) | The spec schema (`puxti/v1alpha1`, published as JSON Schema), the folder loader with file and line errors, checks between specs | No Puxti package |

Dependencies run one way: `puxti-bi-core` knows nothing about dbt or the
Knowledge Graph, and puxti resolves the dbt names a spec refers to. The plan
and apply loop for deploying specs will also live in `puxti-bi-core`, and
compiling for each BI tool in a library of its own (`puxti-bi-superset`
first). Neither exists yet.

Specs reach puxti in two ways:

- **Through the Knowledge Graph.** `connectors/bi_specs.py` turns each spec
  into an entity (`dataset.bi.<name>` and so on) with edges to the dbt models,
  columns and metrics it reads, emitted as `sqlref.` placeholders and resolved
  as in 6.4. `puxti impact` and `capture` then reach BI assets like any other
  dependent. The connector never writes specs.
- **Offline, from dbt artifacts.** `core/bi_validate.py` checks specs against
  `target/manifest.json` and `target/catalog.json`, and `core/bi_impact.py`
  compares two such builds (`--state` and the current `target/`). Both read the
  artifacts through `core/dbt_artifacts.py`, run no dbt command and no LLM
  call, and need no graph, so they fit a CI job with only the repository
  checked out.

---

## 7. LLM usage

Puxti uses an LLM for semantic reasoning: Anthropic's Claude API by default,
or any provider the user brings (see [Configuration](configuration.md#llm-providers-byok)).
LLM calls are never in the read path — only in semantic capture, propagation
reasoning, scan-time inference and `correct`. `impact`, `describe` and the MCP
tools make none.

### 7.1 Where LLMs are used

| Task | Notes |
|---|---|
| Semantic capture enrichment | Structures user input into a clean definition |
| Scan — definition inference | Infers starter definitions from SQL + context |
| Scan — semantic edge proposal | Proposes derived_from edges between models |
| Propagation reasoning | Reasons about non-deterministic semantic changes |
| `correct` — edge re-assessment | Reviews affected edges when a definition changes |

### 7.2 Where LLMs are not used

- dbt model parsing (uses dbt's own manifest)
- Lineage extraction and impact analysis (deterministic graph traversal)
- Column rename diffs (deterministic text and YAML edits, checked with sqlglot)
- PR descriptions (templated)
- MetricFlow metric definitions (read straight from the YAML)

### 7.3 Prompt design principles

- Always provide the affected entity's knowledge graph context before asking
  for reasoning
- Keep user-facing prompts under three sentences — Puxti is a productivity
  tool, not a chat interface
- LLM outputs that become code changes are validated against connector
  schemas before being included in a PR
- Never include credentials or raw data — only metadata and definitions

### 7.4 Confidence model for SQL generation

For semantic changes, the LLM attempts to generate SQL diffs for affected
downstream models. Confidence is determined by traversal depth — deeper chains
compound uncertainty at each hop.

| Traversal depth | LLM action | PR annotation |
|-----------------|-----------|---------------|
| Hop 1 | Generate SQL diff | `PUXTI [high confidence] — verify reasoning` |
| Hop 2 | Generate SQL diff | `PUXTI [verify carefully] — 2-hop inference` |
| Hop 3+ | Annotation only | `PUXTI [manual review required]` |

Why depth drives confidence: the human expert's mental map of metric
dependencies is itself a graph — the same structure Puxti models explicitly.
Shallow graphs (1–2 hops, e.g. a marketing data mart) have simple additive or
filtered logic the LLM can reason about reliably. Deep graphs (3+ hops, e.g.
insurance P&L, balance sheets, regulatory capital ratios) compound uncertainty
at each step. A wrong inference at hop 2 silently corrupts everything
downstream.

The graph depth makes the risk visible. Engineers see *why* something needs
manual review, not just that it does.

There's a more honest framing of the same point: Puxti's effective propagation
depth depends on the quality of the SQL it's reading. Well-structured dbt
projects with clear lineage support reliable propagation deeper into the
graph; tangled projects get conservative behavior. The system is honest about
which side it's on for a given query.

### 7.5 Handling large SQL files

Real-world data stacks contain SQL files that can run to hundreds or
thousands of lines — deeply chained CTEs, complex window functions,
multi-stage aggregations. Sending a full large SQL file to an LLM risks
hitting token limits and producing a truncated, invalid response.

**What Puxti does today.** `scan` and `redefine` cap each model's SQL at
15,000 characters before it goes into a prompt, and mark the cut with
`-- [truncated at 15000 chars]` so the LLM knows the text is incomplete. In
`redefine`, a response that comes back as invalid JSON (for example, cut off at
the output limit) is logged and that model is skipped, never half-applied. Column renames
make no LLM call, so file size does not affect them.

The strategies below are the intended direction, in order of preference. None
is implemented yet.

**Selective extraction via SQL AST (preferred).** Since Puxti always knows
*what changed* (a specific column, table, or concept), a SQL parser
(`sqlglot`) extracts only clauses referencing the changed entity — JOIN
conditions, SELECT expressions, WHERE predicates, CTE references. The LLM
receives the relevant 10–20 lines, not the full file. Changes are applied
back to the original via a targeted patch. Surgical, dialect-aware, keeps
context small.

**CTE-aware chunking (fallback).** When selective extraction isn't precise
enough, the SQL is split on CTE boundaries — natural, well-defined seams.
Each CTE is processed independently with summaries of preceding CTEs as
context. Results are reassembled in order. Works well for pipelines
structured as linear CTE chains.

**Two-pass: locate then rewrite.** First pass: send the full SQL and ask
the LLM to identify which lines or expressions reference the changed entity
(response is line numbers and short excerpts). Second pass: send only those
excerpts for the actual rewrite. Avoids needing a SQL parser, at the cost of
one additional LLM call.

`sqlglot` is the preferred parsing library — it handles BigQuery, Snowflake,
and Databricks dialects natively.

---

## 8. Trust and safety

Trust is the hardest thing to earn in a tool that touches production data
infrastructure. Every design decision is evaluated against this model.

### 8.1 Permission levels

| Level | What Puxti can do | When it applies |
|---|---|---|
| Read-only | Extract schema, lineage, definitions. No writes anywhere. | Onboarding, initial scan |
| Propose | Read + open PRs in VCS. Cannot merge. | Default operating mode |
| Auto-apply | Propose + merge PRs that pass all checks. | Not available |

Auto-apply is intentionally not available and may never be a default. It might
be introduced later for specific low-risk change types (e.g. documentation-only
updates).

### 8.2 What Puxti never does

- Modifies warehouse schemas directly (no `ALTER TABLE`, no `DROP COLUMN`)
- Pushes to main or production branches
- Merges its own PRs
- Stores raw warehouse data — only metadata, schemas, and definitions
- Sends raw data to LLM providers — only schemas, model SQL, and definitions
  go to the LLM provider the user configured, with the user's own key

### 8.3 What leaves your environment

The only outbound traffic from Puxti is to:

- The LLM provider you configured, with your key. Sends model SQL and
  metadata (model names, column names, descriptions). No raw warehouse data.
  With `ollama` or a self-hosted `custom` endpoint, this stays on your
  infrastructure.
- Your own GitHub API endpoint, with your token. Reads repo state and opens
  PRs.
- Your Knowledge Graph store: a local SQLite file by default, or the Postgres
  database `DATABASE_URL` points at.
- Anonymous usage telemetry, only if you opt in with `puxti telemetry on`:
  command name, duration, exit status and a random install ID. Off by default.
  See [TELEMETRY.md](../TELEMETRY.md).

Nothing else goes to a Puxti-controlled backend, because there isn't one.

### 8.4 Change history

The Knowledge Graph keeps a record of what changed and why:

- **Definitions are versioned, never overwritten.** Each version records who
  wrote it (`user`, `llm`, `scan`, `correct`) and the change event that
  produced it. `puxti graph` and the MCP `definition_history` tool show the
  history; `describe` shows the current version and its author.
- **Change events** record each `capture` and `redefine`: the entity, the
  before/after change and the semantic context.
- **Correction events** record each `correct`: the old and new definition and
  which edges were kept, updated or removed.
- **Scan runs** record each completed `scan`: per connector, where its inputs
  live and a hash of their contents, with its parts (file hash, settings hash,
  puxti version) kept apart, and the git commit and branch the inputs were read
  from (`core/git_state.py`; null outside git or with uncommitted inputs).
  `scan --if-changed` compares against the latest one, and so do the MCP tools
  (`stale`, `scanned_at`, `scanned_commit`, `base_moved`) and `health`, through
  `core/staleness.py`.

Each generated PR carries the change ID, so a PR traces back to its change
event. There is no separate log of PRs opened or merged; GitHub holds that.
`puxti purge` deletes these records along with the entities they refer to.

---

## 9. Tech stack

| Layer | Choice |
|---|---|
| Language | Python 3.12+ |
| Package manager | `uv` |
| CLI framework | Typer |
| Settings/validation | Pydantic |
| Graph store | SQLite (default) or Postgres (opt-in via `DATABASE_URL`) |
| LLM provider | Anthropic Claude by default; OpenAI-compatible providers via BYOK |
| SQL parsing | `sqlglot` (SQL views, rename safety checks) |
| dbt parsing | dbt's own manifest; PyYAML for schema.yml edits |
| Agent interface | MCP server (`mcp` SDK, stdio transport) |
| Testing | pytest |
| Lint/format | Ruff |

Decisions about the stack are made in service of OSS adoption. Anything that
adds install friction (Docker, server processes, account creation) is treated
as a tax to be reduced.

---

## 10. Design choices and trade-offs

A few decisions worth flagging because the alternatives are reasonable and
might come up.

**Why a relational store for a graph?** Lineage is fundamentally a graph
problem — multi-hop traversals over chained dependencies, cross-tool
propagation paths, and impact analysis. A dedicated graph database models
these directly but adds install friction (a server, usually Docker), which is
a real adoption tax for OSS users. Puxti instead keeps the graph in a plain
relational store and expresses the traversals as recursive SQL (`WITH
RECURSIVE`). That runs with zero setup on the default SQLite file, and scales
to a shared Postgres when a team needs it — both behind the same `GraphStore`
interface, so the query logic is written once.

**Why CLI-first rather than a web UI?** The CLI lives in the workflow
engineers already use. A web UI requires a separate interaction model and
typically a hosted backend, both of which are additional adoption taxes. The
OSS package stays CLI-only: `puxti graph` writes a static, read-only HTML view
of the graph, and coding agents reach it through the MCP server.

**Why generate proposals for non-deterministic changes rather than just
flagging them?** A proposal with transparent reasoning is useful — the human
can see where the reasoning broke down and correct it, and that correction
feeds back into the semantic graph. A flag without a proposal is a data
catalog: it observes but doesn't act. That's explicitly not the product.

The PR is the safety net. Wrong proposals in reviewable PRs are starting
points, not liabilities. Users don't expect a perfect automated answer; they
expect something that moves the work forward and that they can validate.

**Why one PR per affected repo, linked by change ID, rather than atomic
cross-repo transactions?** Cross-repo atomic transactions are fragile and
hard to roll back. Independent PRs sharing a `change_id` give reviewers in
each repo full context — "this PR is part of change X which also touches
dbt and Airflow" — without coupling the PRs to each other's success. The
change ID is the traceability primitive: it names the PR branch, appears in
every PR description, and matches the change event in the Knowledge Graph.

**Why force agreement on definition conflicts rather than picking one?**
When two teams define the same entity differently, silently picking one
definition would undermine the entire semantic layer. Surfacing the conflict
explicitly — both definitions side by side, like a merge conflict in
GitHub — and blocking propagation until both owners agree is the intended
design. It is not implemented yet: today each entity has one current
definition, every change to it is versioned, and the agent skill from
`puxti mcp init` tells agents to surface conflicting definitions instead of
picking one.

**Why not auto-apply?** Auto-applying changes to production data
infrastructure breaks the trust model. The first auto-applied wrong change
ends the relationship. Puxti is designed around human review, and PRs are
the safety net that makes the rest of the architecture viable.