# Use with Claude Code / Cursor (MCP)

Puxti ships an MCP server so coding agents can query your knowledge graph without leaving their context window.

**Add to Claude Code:**

```bash
claude mcp add puxti -- puxti mcp serve
```

Add `--scope project` to write it to the project's `.mcp.json` instead, so everyone working in the repo gets it.

**Add to Cursor** (`.cursor/mcp.json` in the project, or `~/.cursor/mcp.json` for all projects):

```json
{
  "mcpServers": {
    "puxti": {
      "command": "puxti",
      "args": ["mcp", "serve"]
    }
  }
}
```

The same `command` and `args` work for any other MCP client that launches stdio servers.

Once connected, six read-only tools are available:

| Tool | What it answers |
|---|---|
| `search_entities` | What is the exact ID of the entity called "average order value"? Matches name and ID, filters by type. |
| `impact_of_change` | Which entities depend on this one and would break, including BI charts and dashboards, at any distance? |
| `consumers` | Which models directly read from this entity? |
| `describe_entity` | What does this entity mean? What semantic edges does it have? |
| `definition_history` | How has the meaning of this entity evolved over time? |
| `validate_bi_specs` | Do the BI specs I just edited still match each other and the dbt project? Same findings as `puxti validate --json`. |

For a *proposed* metric (one created with `puxti define` but not yet bound to a model), `describe_entity` returns the definition with `"bound": false`, and `impact_of_change` / `consumers` return a `"proposed"` marker with no dependents. The tools present a proposed metric as intent, never as a value to report.

`describe_entity`, `definition_history`, `impact_of_change` and `consumers` take an exact `entity_id`. Agents call `search_entities` first to find it instead of guessing the ID format.

Run `puxti scan` in your dbt project first to populate the graph (see [Commands](commands.md#step-1--bootstrap-the-knowledge-graph)).

### Staleness

Every response from the five graph tools (all but `validate_bi_specs`) carries these fields, except an argument error (an unknown `type` for `search_entities`), which is answered without reading the graph:

- `stale`: `true` when a connector's files differ from its last completed scan, when a connector of the project was never scanned, or when the graph is empty. `false` when everything matches. `null` when puxti cannot compare: no connector is configured (no `.puxti.yml` and no `DBT_PROJECT_DIR`), `.puxti.yml` cannot be read, or a connector's inputs cannot be read (a dbt manifest not built yet, for example).
- `scanned_at`: when the graph was last scanned, as ISO 8601 UTC. With several connectors it is the oldest of their last completed scans. `null` when a connector has no scan to compare with.
- `graph`: `"local"` for the SQLite graph, `"shared"` for a Postgres graph (`DATABASE_URL`).
- `scanned_commit` and `scanned_branch`: the git commit (full SHA) and branch the graph was scanned from, when every connector's last scan recorded the same one. `null` when the scan ran outside a git repository, when the scanned inputs had uncommitted changes (staged, unstaged, or untracked and not ignored), when connectors were scanned at different commits, when the checkout changed while the scan read its inputs (a branch switch, pull or reset), or for a scan recorded by an earlier puxti version. `scanned_branch` is also `null` for a scan of a detached HEAD, as in a CI job that checks out a pull request. Both are checked when a scan records them and again when a tool returns them: a commit must be a full hex SHA and a branch a plain ref name (letters, digits, `.`, `_`, `/`, `+`, `-`), so a value written to a shared graph by other means is returned as `null` instead of reaching the agent.
- `base_branch` and `base_moved`: on a shared graph only, how `scanned_commit` compares with `origin/<base_branch>` in the MCP server's checkout, as last fetched. `base_branch` is `scanned_branch`, or the `base_branch` of the first connector in `.puxti.yml` when no branch was recorded. `base_moved` is `true` when `origin/<base_branch>` is ahead of `scanned_commit` (the base branch moved past the graph and CI has not rescanned), `false` when it points at `scanned_commit`, and `null` when puxti cannot tell: no such remote branch, the commit not fetched here, a remote branch behind or diverged from the graph, or no commit recorded. Both are `null` on a local graph, which is compared with the files directly. Run `git fetch` for an up to date answer; puxti never fetches.

The comparison uses the hash `puxti scan --if-changed` records (see [Commands](commands.md#rescan-only-when-the-project-changed)): the dbt manifest and model SQL, `schema.prisma`, SQL view files, DAG files, BI spec files and dlt schema files, plus connector settings and the puxti version. Only contents count, not where the scan ran: a graph scanned in CI or from another worktree matches a checkout with the same files. Per-machine values are left out of the hash: the checkout's path, a seed's `root_path`, and the dbt manifest's `user_id`, `env` and `dbt_version`. See [Known limitations](limitations.md#staleness-with-several-repositories-in-one-graph) for several repositories in one graph. A change to fingerprinted content (a model, column or source in `target/manifest.json`, a model's SQL, the other connectors' files), a change to `.puxti.yml` connector settings, or a puxti upgrade marks the graph stale until the next scan. A manifest that differs only in the per-machine values above does not. Each scan run records the file hash, the settings hash and the puxti version apart, so `puxti health` names which one changed.

On a shared graph, a puxti version difference alone does not make the graph stale: the files and settings match what CI scanned, and a scan from a developer's checkout is not the fix. `puxti health` lists it as a note. On a local graph it is stale, since `puxti scan --if-changed` rescans after an upgrade.

With a shared graph, `stale: true` on a feature branch is expected: the graph describes the reference (usually main, scanned by CI), and the branch's changes are not in it. `base_moved` tells that case (`false`: main has not moved, the difference is the branch) apart from a graph CI has not refreshed (`true`: main moved past the graph). The `puxti-analytics` skill tells the agent to say which, and not to suggest `puxti scan`, which would write the branch into the shared graph. Keep the shared graph current from CI with `puxti scan --if-changed` on the main branch.

The check runs on every call and reads every input file from the MCP server's working directory. On a small project that takes milliseconds; a 28 MB manifest with 3,000 models takes about half a second per call, and the cost grows with the manifest.

## Teach the agent to use the tools

The tools give an agent *access* to the graph; they don't tell it *when* to consult the
graph or how to report what it found. Without that, an agent answers a metric question
from the first plausible model and returns a stale-but-confident number — the exact
failure that makes agentic analytics untrustworthy.

`puxti mcp init` writes an agent skill that closes the gap:

```bash
puxti mcp init            # writes .claude/skills/puxti-analytics/SKILL.md
puxti mcp init --print    # same markdown to stdout — paste into Cursor rules, CLAUDE.md, any agent
puxti mcp init --force    # overwrite an existing skill file, e.g. after upgrading puxti
```

The skill instructs the agent to check each entity's current definition and
`definition_history` before trusting a model, honor the latest definition (a model whose
SQL lags its definition is flagged as unreliable, not reported as fact), and end every
metric answer with a provenance footer citing the definition version, who authored it,
and when, plus the commit the graph describes (`graph describes main@abc1234`) when one was
recorded. When a tool returns `"stale": true`, the agent tells the user the graph may not
reflect their files, and suggests `puxti scan` only for a local graph. It is puxti's small-scale version of the "skills" layer from Anthropic's
self-service analytics work.
