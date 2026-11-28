# vfork (v0.118)

`pstack` skills + a 5-tool MCP server + minimal human task-card board (`vfork-board`) routing subagents to isolated git worktrees on GCP Vertex AI (`gemini-4-neon` / `gemini-4-hydrogen`, native `google-antigravity` harness, 1P GCP credits only).

## Install

```bash
git clone https://github.com/yuxuandexter/vfork.git && cd vfork
gcloud auth application-default login && gcloud auth application-default set-quota-project hao-ai-lab-trc
python3 -m venv .venv && .venv/bin/pip install .
./scripts/install.sh --project hao-ai-lab-trc --location global --client both --skills
```

Restart Antigravity App or Claude Code. Verify wiring anytime with `./scripts/install.sh --status`.

Launch the minimalist human monitoring board anytime (aggregates all clients/repos via `$VFORK_HOME/jobs.db`, default `~/.cache/vfork`):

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
| `run_worker` | Run 1 isolated worker (`readonly` or `worktree`, dynamic `effort`), return `~800`-token report |
| `run_batch` | Fan out up to 12+ isolated workers in parallel (`max_concurrency=12`, per-worker `model` & `effort`) |
| `job_status` | Poll async `job_id` from local SQLite (0 LLM tokens), or `cancel=true` to abort |
| `job_collect` | Fetch terminal report for an async `job_id` (`wait=true` supported) |
| `apply_worktree` | `patch` (inspect diff), `cherry_pick` (transactional merge gate with optional `verify_cmd`/`readonly_paths` rollback), or `cleanup` |

## Daily commands

`/poteto-mode <task>` · `/arena <design>` · `/swarm <slices>` · `/interrogate <diff>` · `/how <question>`

## Operating notes (from the first live use)

- **Restart running clients after install.** A Claude Code session loads MCP servers when it starts; a session that was already running does not pick up `vfork` (skills do hot-reload). `--client both` also writes Antigravity's `~/.gemini/config/mcp_config.json`, which every Antigravity/agy run reads; use `--client claude` to leave it alone.
- **Budgets.** `max_total_tokens` counts the full context of every model call, cached tokens included (often ~100k/call on read-heavy `xhigh` runs). Defaults are 10M total tokens, 400 model calls (always kept at least 50 above the tool-call cap, so the tool budget, not the model-call cap, decides when a worker reports), a hard cap of 250 tool calls and context compaction at 160k tokens. Budgets govern the number of steps, never reasoning effort: hard work keeps `xhigh`.
- **Size, progress and stagnation (0.114).** `size` S / M / L gives a soft budget of 40 / 80 / 150 tool calls (default M, from the run lengths of finished workers). Past it, the budget is extended silently by half, up to twice, while the worker's checkpoint shows new progress; otherwise the worker is asked to report. A checkpoint without new progress asks the worker to change approach; a second in a row marks the run `stuck` (not resumable without new directives). A command that fails or times out twice is flagged so the worker stops retrying it. Budget news reaches the worker only as the `record_progress` reply: a refused call reads as "stop" to the model. `timeout_seconds` defaults to a generous ceiling by effort (high 45 min, xhigh 60 min), and a smaller value is raised to that ceiling (0.116: on 11-28, half the workers given 20-30 min were cut off); a larger value is kept; near it (15%, 90 s to 30%) the worker is told to report. A worker that still stops at a limit before answering gets one salvage call (tools off) that writes the report from its work log; such a report is at most `ISSUES`, and its card says `Budget hit`; if salvage fails the run is `BLOCKED` with the stop reason. Shell commands are capped at 120 s, so long simulations, GPU jobs and builds belong outside vfork. Check `stop_reason` in the report or in `worker.log`.
- **Checkpoints and continuation.** Every worker has a `record_progress(done, findings, next_steps)` tool and must keep it current: the harness refuses the next tool call when the checkpoint is older than `checkpoint_every_seconds` (300) or `checkpoint_every_calls` (15) until it records progress; the checkpoint lives in `<VFORK_HOME>/artifacts/<job>/progress.md`. A run that stops early (time limit, budget, or wrapped up near a limit) is reported from that checkpoint plus the partial work log and marked `resumable`. Pass `continue_from=<job_id>` to start a fresh worker that continues it: it gets the original brief, the checkpoint and report, any new directives in `brief`, and in worktree mode the prior branch as its base. A task gets at most 3 attempts, and a continuation whose prior checkpoint did not move is refused: split the task instead. vfork never continues on its own; the orchestrating session decides.
- **The report stands alone (0.116).** The worker prompt requires every finding from the checkpoints to appear in the final report, in the format the brief asks for; a length limit shortens wording, never drops a finding. (A/B on 7 real tasks: one run kept a blocking finding only in its checkpoint.)
- **Stop one worker, check the premise (0.118).** `job_status(job_id="<batch>-w2", cancel=true)` stops that worker alone (running or still queued); the rest of the batch finishes and the stopped worker reports `BLOCKED` / `CANCELLED`. Label the fix rounds of one task `<label>`, `<label>-r2`, `<label>-r3`: once two rounds of a task have not passed in this session, the next round's brief ends with a note asking the worker to write down and test the premise those rounds shared before patching again (pstack: two fixes sharing a premise failed the same check → attack the premise), and the call returns that note (`note` / `notes`). On 11-28 one task went through 8 fix rounds without such a check.
- **Seen and resolved (0.115).** A finished job counts as seen by the orchestrating session when a synchronous `run_worker` / `run_batch` returns it, or when `job_collect` / `job_status` reads it. `job_status(job_id, resolve="<one line>")` closes a failed, stopped or stuck job the session has dealt with (re-dispatched, moved to tmux, accepted); a batch id closes its workers. Monitoring boards use these to show the user only problems nobody has handled.
- **Running cap.** At most `$VFORK_MAX_RUNNING` (default 12) workers run at once per Claude Code session, across all batches and calls; the rest wait as `queued`. When a session's `vfork-mcp` starts, it marks that session's leftover active jobs `failed` (orphaned by the previous server).
- **CPU use.** Workers run their shell commands on the host. Set `VFORK_CPUS` (e.g. `0-31`) and `VFORK_NICE` (e.g. `10`) in the MCP server's `env` to keep workers and everything they start off the cores a measurement uses.
- **Where state lives.** `$VFORK_HOME` (default `~/.cache/vfork`) holds `jobs.db`, per-job artifacts (`brief.txt` and `spec.json` from the start, `events.jsonl`, `worker.log`) and worktrees. The database is SQLite in WAL mode: on a network home directory, keep every `vfork` user of one database on one host, or point `VFORK_HOME` at local disk.
- **Readonly is not a sandbox.** `mode="readonly"` removes the file-edit tools, but shell commands can still write. `vfork` compares `git status` before and after and reports new changes in `readonly_changes` (verdict at most `ISSUES`); a path that was already dirty is not re-reported.
- **Landing.** Worker commits and cherry-picks use the repository's configured author (fallback `vfork <vfork@local>`). `apply_worktree(action="cherry_pick", expected_branch="...")` refuses to land when `repo_path` is on another branch; land only on idle branches, never on a tree a running job imports from.
- **Board sessions.** Jobs record the Claude Code session that ran them (`$VFORK_SESSION_ID` overrides). Name the tabs in `<VFORK_HOME>/sessions.json`: `{"sessions": [{"id": "<session id>", "label": "...", "repos": ["/path/prefix"]}]}`; `repos` attributes jobs without a session id. Running cards show tool calls so far against the budget.
