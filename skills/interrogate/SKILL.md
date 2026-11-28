---
name: interrogate
description: "Use for 'interrogate', 'adversarial review', 'multi-model review', 'challenge this', 'stress test this code', 'find blind spots', or 'tear this apart'. Adversaries try to break a change or design via vfork, and only findings proven by a run survive."
disable-model-invocation: false
---

# Interrogate

Adversaries try to break a change or a design. A finding survives only when a run proves it. Report the findings. Do not apply fixes.

## Frame

The scope is what the user names. Otherwise it is the branch diff from its merge base with the base branch, through the working tree. Restate the intent in your own words from the user's message, the commits, and the PR description. Ask the user only when the intent is unclear.

## Fan out

Launch 2-3 isolated adversaries in one **`run_batch`** call with `mode="worktree"`: default `gemini-4-neon` (`effort="xhigh"`) seats plus an optional 1P diversity seat on `gemini-4-argon` or `gemini-4-carbon` (100% 1P Vertex AI credits; never 3P Claude on Vertex billing). Ensure each worktree starts from the exact target state (including any uncommitted changes in scope). Give each adversary the scope, the restated intent, and this brief:

> Break this change. Prove each finding with a run against the real code, such as a failing test, a repro script, or command output that shows the wrong behavior. For a design or plan, run a prototype or probe the current tree. Keep repros in your own worktree. Report each finding with a title, the exact command, the output it printed, and the output the intent requires. Leave out anything you did not run. That covers style, naming, structure, and risks that need a future change to matter. No findings is a valid result.

## Verify

Collect all adversary reports via **`job_collect`**. Verify each claimed finding by rerunning its exact command against the real tree (locally or via a clean `run_worker` with `mode="worktree"`). Keep a finding only when the output reproduces the failure and the failure breaks the intent (**principle-prove-it-works**). Drop the rest. Merge findings that share a root cause.

Clean up adversary worktrees with **`apply_worktree(action="cleanup")`**. Skip Arena Phases C, D, and E: adversaries find different failures, so the verdict keeps every verified finding, not one adversary's list.

## Output

- **Intent**: the restatement.
- **Findings**: for each verified finding, the command, its output, how it breaks the intent, and the adversaries that found it. Say "no verified findings" when none survive.
- **Dropped**: for each adversary, the count of dropped findings and why.
