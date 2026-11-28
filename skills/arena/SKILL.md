---
name: arena
description: "Spawn N parallel candidates at the same task via vfork, cross-judge them, pick a base, and graft the strongest parts of the losers into it. Use for /arena, 'arena this', 'throw it in the arena', or when one attempt at a non-trivial artifact would lock in the wrong shape."
disable-model-invocation: false
---

# Arena

Open a todolist with one entry per phase (Frame, Fan out, Cross-judge, Pick, Graft, Verify) before launching anything.

## Phase A: Frame

Every candidate gets the same prompt, so the prompt is the contract.

1. State the artifact each candidate is producing.
2. Derive the rubric: 3-6 concrete, gradeable criteria for what success looks like on *this* task. The rubric is the picker's tool in Phase D; candidates only see the task contract.
3. Choose the candidate seats (default 3 via `vfork`): two `gemini-4-neon` (`effort="xhigh"`) arms plus one optional 1P diversity seat on `gemini-4-argon` or `gemini-4-carbon` (100% 1P Vertex AI credits). Never route seats to 3P Claude models on a Vertex AI billing account. Add seats for distinct design directions, or repeat `gemini-4-neon` when the task is generation-bound.
4. Isolate every candidate in its own git worktree (`mode="worktree"`), per **principle-separate-before-serializing-shared-state**. Pass `readonly_paths` for any frozen tests or specs (**principle-oracle-isolation**).

## Phase B: Fan out

Launch all N candidates in one **`run_batch`** call with `mode="worktree"`, giving every worker the identical brief, shared grounding file paths, optional `verify_cmd`, and instructions to return the artifact plus a short tradeoffs note naming rejected alternatives. For long runs, set `async_run=true` and poll with `job_status` (zero LLM tokens).

If a candidate drops out or hits `BLOCKED`, proceed with N-1 and note the dropout.

## Phase C: Cross-judge

After Phase B completes, collect candidate reports via `job_collect` and fetch each candidate's diff via `apply_worktree(action="patch")`. Spawn one read-only judge via **`run_worker`** with `mode="readonly"`, `effort="xhigh"`, on an alternate 1P model (`gemini-4-argon` or `gemini-4-carbon`, or `gemini-4-neon` if all seats differed). Never use a 3P Claude seat on Vertex billing. Pass the rubric and each candidate labeled neutrally by branch or index; the judge scores every candidate criterion by criterion and recommends a base.

## Phase D: Pick a base

Read every candidate end to end before picking. Score each against the rubric criterion by criterion, not on holistic feel, and compare with the Phase C cross-judge. Agreement confirms the pick; disagreement signals bias or an ambiguous rubric, so read both rationales before deciding.

Pick the base a future maintainer can extend most easily without breaking invariants. When two feel tied, prefer the cleaner boundary or smaller API, per **principle-laziness-protocol**.

## Phase E: Graft

Walk each losing candidate once more for what is worth porting into the base, usually one or two ideas per candidate. Fold each graft in cleanly per **principle-redesign-from-first-principles** so the result holds one coherent mental model. Do not paste mechanically.

If candidates converge on one shape, note the consensus and ship it without grafting. If they wildly diverge, Phase A was under-specified; reframe and re-run rather than averaging divergence.

Land the chosen base cleanly with **`apply_worktree(action="cherry_pick")`** (then fold in grafts from the losing branches' `action="patch"` diffs) and clean up all candidate worktrees with `apply_worktree(action="cleanup")`.

## Phase F: Verify

Verify the synthesized artifact against the real target and frozen checks, per **principle-prove-it-works** and **principle-oracle-isolation**. If verification catches a defect the arena missed, either Phase A missed a constraint (reframe and re-run) or a candidate caught it and you missed the graft (return to Phase E). Do not paper over it.

## Outputs

One synthesized artifact, plus a short synthesis note naming the base and why, the cross-judge verdict, each graft and its source candidate, what was rejected and why, any convergence or dropouts, and the verification result.
