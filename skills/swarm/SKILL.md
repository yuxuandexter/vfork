---
name: swarm
description: "Fan out N parallel workers via vfork run_batch, drain them, and return one consolidated report. Use for /swarm, 'swarm this', or parallel coverage, races, gauntlets, and exploration."
disable-model-invocation: false
---

# Swarm

## Start

Open a todolist with one entry per phase before launching anything.

1. Frame
2. Fan out
3. Aggregate
4. Report

## Phase A: Frame

1. State the done predicate and the artifact or report the swarm must return.
2. Choose the shape: partition into disjoint slices, race N workers on identical briefs, or mix both. For a race or mixed shape, declare `first pass`, `rank all`, or `best-of` before spawning.
3. Choose the model and mode per role (see the Subagents section of **poteto-mode**):
   - Read-only sweeps, audits, verification, or routine edits → `model="gemini-4-hydrogen"`, `mode="readonly"` (or `mode="worktree"` for writes).
   - Non-trivial code or analysis slices → `model="gemini-4-neon"`, `effort="high"`, `mode="worktree"`.
   - For a 1P model race, name each arm's model up front (`gemini-4-neon`, `gemini-4-hydrogen`, `gemini-4-argon`, `gemini-4-carbon`; never 3P Claude on Vertex billing).
4. Give every writing worker its own isolated worktree (`mode="worktree"`), per **principle-separate-before-serializing-shared-state**, and pass `readonly_paths` for any frozen checks (**principle-oracle-isolation**). When workers verify or measure commits, each brief names the exact SHAs and measurement method (sample count, unit, order); each worker records both in its result.

## Phase B: Fan out

Launch all N workers in one **`run_batch`** call with `max_concurrency=4` (or sized to the workload). Use `async_run=true` for long batches and poll via **`job_status`** (zero LLM tokens) until terminal.

Every brief stands alone. Include the goal, exact file scope or slice, verification command (`verify_cmd`), and what to report. Reports use `PASS`, `ISSUES`, or `BLOCKED` with command evidence. A worker that proves a defect reports `ISSUES` and lists every defect it can prove, not only the first.

If a worker drops out, proceed with N-1 and note it.

## Phase C: Aggregate

Fetch terminal summaries with **`job_collect`**. Drop any result missing the required SHAs or measurement method and respawn that single worker once via `run_worker`. After a second miss, record a gap; a gap never counts as a pass. For coverage, every required slice needs a result. For a race, apply the selection rule declared in Phase A.

For code-producing slices, inspect diffs with `apply_worktree(action="patch")`, land accepted branches via **`apply_worktree(action="cherry_pick")`**, and run `apply_worktree(action="cleanup")` when done. Never paste raw worker logs into the main thread (**principle-guard-the-context-window**).

## Phase D: Report

Return one consolidated in-chat report with a result table, issue one-liners, gaps or dropouts, and the race rule when used.
