# vfork (v0.110)

`pstack` skills + a 5-tool MCP server + minimal human task-card board (`vfork-board`) routing subagents to isolated git worktrees on GCP Vertex AI (`gemini-4-neon` / `gemini-4-hydrogen`, native `google-antigravity` harness, 1P GCP credits only).

## Install

```bash
git clone https://github.com/yuxuandexter/vfork.git && cd vfork
gcloud auth application-default login && gcloud auth application-default set-quota-project hao-ai-lab-trc
python3 -m venv .venv && .venv/bin/pip install .
./scripts/install.sh --project hao-ai-lab-trc --location global --client both --skills
```

Restart Antigravity App or Claude Code. Verify wiring anytime with `./scripts/install.sh --status`.

Launch the minimalist human monitoring board anytime (aggregates all clients/repos via `~/.cache/vfork/jobs.db`):

```bash
.venv/bin/vfork-board --open   # http://127.0.0.1:4109
```

## Handover to an Executing Agent (Copy-Paste)

Send this block to any running agent (or paste into a project's `AGENTS.md` / `CLAUDE.md`) to switch all subagents to `vfork`:

```text
Use the `vfork` MCP server for all subagent work instead of built-in subagents, following `skills/poteto-mode/SKILL.md`:
- Default workers to `gemini-4-neon` (or `gemini-4-hydrogen` for fast read-only scouts) and dynamically set `effort`: `"xhigh"` for hard design/root-cause/red-team/complex code, `"high"` for standard coding/verification, `"medium"` for simple reads.
- Fan out up to 12 disjoint workers concurrently via `run_batch(max_concurrency=12)` (1–3 workers for tightly coupled edits; up to 12 for independent slices, audits, `/swarm`, `/arena`, `/interrogate`).
- Always freeze tests/benchmarks/specs in `readonly_paths`. Review diffs with `apply_worktree(action="patch")` before `cherry_pick` and `cleanup`.
- 1P Gemini models only (`gemini-4-neon`, `gemini-4-hydrogen`, `gemini-4-argon`, `gemini-4-carbon`). Never route to 3P Claude on Vertex billing.
```

## Tools (`vfork-mcp`)

| Tool | What it does |
| :--- | :--- |
| `run_worker` | Run 1 isolated worker (`readonly` or `worktree`, dynamic `effort`), return `<800`-token report |
| `run_batch` | Fan out up to 12+ isolated workers in parallel (`max_concurrency=12`, per-worker `model` & `effort`) |
| `job_status` | Poll async `job_id` from local SQLite (0 LLM tokens), or `cancel=true` to abort |
| `job_collect` | Fetch terminal report for an async `job_id` (`wait=true` supported) |
| `apply_worktree` | `patch` (inspect diff), `cherry_pick` (transactional merge gate with optional `verify_cmd`/`readonly_paths` rollback), or `cleanup` |

## Daily commands

`/poteto-mode <task>` · `/arena <design>` · `/swarm <slices>` · `/interrogate <diff>` · `/how <question>`
