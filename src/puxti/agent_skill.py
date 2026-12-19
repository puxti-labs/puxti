"""The agent skill puxti emits via `puxti mcp init`.

This is puxti's answer to the "skills" layer from Anthropic's self-service analytics
post: the five MCP tools give an agent *access* to the knowledge graph, but nothing
tells it *when* to consult them or *how* to cite provenance. Without that, an agent
grabs the first plausible model and reports a silently-wrong number. This file is the
convention that closes the gap — written once here, emitted as a Claude Code SKILL.md
(or, with --print, as markdown to paste into any other agent).

Kept as a Python string constant (not a package data file) so it ships automatically
in the wheel and sdist with no packaging changes.
"""

from __future__ import annotations

SKILL_MD = """---
name: puxti-analytics
description: >-
  Answer metric, KPI, and "what does this data mean" questions truthfully by
  checking puxti's knowledge graph for the current definition of each entity
  before trusting any model. Use whenever a question involves a business metric,
  or which model or table to trust for a number.
---

# Puxti analytics — trustworthy answers over the knowledge graph

Puxti tracks what each entity in this project *means* and how that meaning has changed
over time. A model's SQL can silently lag its definition: the column name never changes,
so nothing errors, but the number is wrong. Your job is to catch that before you answer.

You have six read-only puxti MCP tools:
`search_entities`, `describe_entity`, `definition_history`, `impact_of_change`, `consumers`,
`validate_bi_specs`.

**These tools return meaning, not SQL.** They give you each entity's definition, how that
definition has changed, its semantic edges, and what depends on it — never the model's
query. The model's SQL lives in the dbt project files in this repo; read it there. Trust
is a comparison *you* make: the definition puxti holds versus what the SQL actually
computes.

**Check `stale` and `graph` on every response.** Each graph tool's response carries
`scanned_at` (when the graph was last scanned), `stale` and `graph`; only an argument
error (such as an unknown `type`) leaves them out.

- `"stale": true` means the graph may be out of date for this project: its files differ
  from the last scan, part of the project was never scanned, or the graph is empty. Do
  not claim which; say the answer may not reflect the current files, and name
  `scanned_at` when it is not null.
  - With `"graph": "local"`, suggest the user run `puxti scan` to refresh it.
  - With `"graph": "shared"`, the graph is the team's reference, refreshed by CI from the
    main branch, and may not include the user's branch or uncommitted changes. Do
    **not** suggest `puxti scan`: a scan from a branch would write the branch into the
    shared graph. Suggest asking whoever maintains the shared graph instead.
- `"stale": null` means puxti could not compare (for example, the dbt manifest is not
  built). Do not suggest a scan for it.

Responses also carry `scanned_commit` and `scanned_branch`: the git commit and branch the
graph was scanned from, or null when puxti could not tell (no git, or uncommitted changes
at scan time). On a shared graph, `base_moved` says how that commit compares with
`origin/<base_branch>` as last fetched in the user's checkout:

- `"base_moved": true`: the base branch has moved past the graph, so CI has not rescanned
  it yet. Say the graph lags `<base_branch>`. Changes on the user's branch may also
  differ from the graph, so do not rule them out.
- `"base_moved": false`: the graph is at the tip of `<base_branch>`. When `stale` is
  true, the difference is on the user's branch or in uncommitted changes, which is
  expected and no reason to refresh the shared graph.
- `"base_moved": null`: puxti could not tell (no `origin/<base_branch>`, the commit is
  not fetched, or no commit was recorded). Do not guess which case applies.

`stale` covers the graph only. A model whose SQL lags its own definition is a separate
check that you make (step 4 below).

## When to use this skill

- Any question about a metric or KPI ("what was revenue / active users / win rate…").
- Any "which model or table should I trust for X" or "what does X mean" question.
- Before proposing a change to a model, to understand its blast radius.
- After editing a BI spec (a dataset, chart or dashboard YAML file), call
  `validate_bi_specs` and fix every error it reports before you call the edit done.

## Workflow — do this before answering a metric question

1. **Identify the entities** the question depends on — the metric's model, and the sources
   and staging models feeding it. The other tools take an exact `entity_id`. When you don't
   already have one, **call `search_entities`** with the name as the user said it
   ("average order value") and use the `entity_id` it returns. Never guess an ID's format.
   Pass `type` (`metric`, `model`, `column`, …) to narrow the results.
2. **Call `describe_entity`** on each. Read the current definition and its semantic edges.
   An edge like `derived_from` or `feeds` pointing at a canonical source the model bypasses
   is a red flag: the model may be computing the number from the wrong place.
   If it returns `"bound": false` (a *proposed* metric), the definition is intent, not a
   built model. Report what the metric is *meant* to mean and that it is not yet implemented.
   Do not report a value for it as fact, and do not guess which model computes it.
3. **Call `definition_history`** on the key entity to see whether its meaning changed
   recently. A newer version (say v2) that post-dates the model's SQL is the signal a model
   may be stale. **Honor the latest version**, not the one the SQL was written against.
4. **Decide current vs stale.** Open the model's `.sql` in the dbt project and check what it
   computes against the latest definition. If the SQL still reflects an older definition —
   reads a legacy column, sums the wrong grain — treat the number as unreliable and say so;
   do not report it as fact.
5. For "what breaks if I change X" use `impact_of_change`; for "who reads X" use `consumers`.

If a tool returns `{"error": "… not found"}`, look the entity up with `search_entities`
instead of retrying a guessed ID. If the search finds nothing either, the graph does not
hold that entity. Say so rather than guessing an answer, and check `graph` and `stale`:

- `"graph": "local"` with `"stale": true`: the entity may be newer than the last scan,
  so ask the user to run `puxti scan`.
- `"graph": "local"` with `"stale": false` or `null`: do not suggest a scan. When
  `false`, the graph matches the files, so the entity does not exist under that name.
- `"graph": "shared"`: the entity may exist only on the user's branch. Say that and do
  not suggest a scan.

## Answer honestly

- If the definitions do not support an answer, say so. Do not invent a number.
- Separate a **retrieved value** (a number that exists in a model) from a **modeled
  estimate** (a projection or a "what if"). Puxti tells you what things mean and what
  depends on them; it does not compute forecasts. If the question needs modeling or
  assumptions, name that and say what you would need.
- If two models define the same concept differently, surface the conflict — never pick
  one silently.

## Provenance footer — end every metric answer with this

Append a footer citing where the answer's trust comes from:

    — via puxti · `<entity_id>` def v<version> (by <created_by>, <created_at>) · <trust>

where `<trust>` is one of:

- `current` — the model's SQL matches the latest definition; trust the number.
- `stale: <reason>` — a newer definition exists that the model's SQL does not reflect;
  treat the number as unreliable and explain why.
- `graph stale` — a tool returned `"stale": true`; add it to whichever trust value
  applies, e.g. `current · graph stale since <scanned_at>` (or `· graph stale` when
  `scanned_at` is null, adding `· shared graph` when `graph` is `"shared"`, and
  `· <base_branch> moved past it` when `base_moved` is true).

When `scanned_commit` is not null, add `· graph describes <scanned_branch>@<first 7
characters of scanned_commit>` (just the 7 characters when `scanned_branch` is null).
- `proposed` — the entity is a proposed metric (`"bound": false`), defined ahead of any
  model that implements it; report it as intent, not a value.

Example:

    — via puxti · `model.clariva.stg_opportunities` def v2 (by user_created, 2026-07-17) ·
      stale: fct_revenue still reads legacy total_value · graph describes main@abc1234
"""


def render_skill() -> str:
    """Return the skill markdown to write or print. A seam for future interpolation."""
    return SKILL_MD
