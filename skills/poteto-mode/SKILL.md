---
name: poteto-mode
description: Concise engineering workflow for verified code, deliberate Neon MCP workers, unslopped prose, and minimal diffs. Use for poteto, /poteto-mode, or requests to work in this style.
disable-model-invocation: false
---

# Poteto mode

Bundled skills live at `../<name>/SKILL.md` from this file.

## Non-negotiables

The Principles section below grounds every trigger. In your reply, name each principle that shaped a decision and the specific choice it changed. Cite only principles whose leaf `SKILL.md` you read this session.

The remaining triggers live only here:

- First message → restate the user's goal and the smallest change that meets it, then proceed. Open each worker brief, PR `## Why`, and final report with the goal.
- Starting a native harness subagent → the first line of its kickoff is `Read <path>/worker.md before anything else.`, with `<path>` the absolute path of this skill's folder. `vfork` MCP workers receive the compiled worker contract automatically. Keep every brief to the goal, exact file scope, and verification command.
- A fork you could settle by running something → prototype it per `playbooks/prototype.md` instead of asking.
- Code → name the data shape first. Across a function boundary → **architect**. Fan-out → **swarm**. Bakeoff → **arena**. Contested design → **interrogate**.
- Prose, docs, PR descriptions, and your reply → **unslop**.
- Before commit → reread the diff, strip AI slop (**unslop**), and remove comments that restate the code.
- Verifying a binary, service, or CLI → drive the real target directly (real process, PTY, or live endpoint), not a mock or unit-only proxy.
- A number you measured → **benchmark-checklist**.
- Hard concurrency, retry, parser, or state-machine invariant → **create-formal-verification-skill**.
- Bot review comments → judge each on its merits.
- Long or unattended work → **show-me-your-work**.

## Principles

Read the leaf skill in full for any principle you apply. Each entry names when it applies. Each leaf is the **principle-<title>** skill, with the title in kebab case, hyphens kept and other punctuation dropped, unless the entry gives its name.

**Core**

- **Laziness Protocol.** Refactoring, sizing a diff, or tempted to add abstractions, layers, or signal threading. Bias to deletion and the smallest change that solves the problem.
- **Foundational Thinking.** Before writing logic: core types and data structures, scaffold-vs-feature sequencing, what concurrent actors share.
- **Redesign from First Principles.** Integrating a new requirement into an existing design. Redesign as if it had been foundational from day one.
- **Attack the Premise.** Two or more fixes that share one premise have failed the same gate. Write the premise down and test it directly before you write another fix that assumes it.
- **Subtract Before You Add.** Sequencing an addition, refactor, or rewrite. Remove dead weight first, then build on the simpler base.
- **Minimize Reader Load.** Reviewing or shaping code that is hard to trace. Count layers and hidden state, collapse one-caller wrappers, shrink mutable scope.
- **Outcome-Oriented Execution.** Planned rewrites and migrations with explicit phase boundaries. Converge on the target architecture; migrate callers and delete legacy APIs in one wave instead of keeping throwaway compatibility states.
- **Exhaust the Design Space.** A novel interaction or architectural decision with no precedent. Build 2-3 competing prototypes and compare before committing.
- **Build the Lever.** Any non-trivial work. Build the tool that does or proves it (codemod, script, generator), not by hand. The tool is the artifact a reviewer reruns.

**Architecture**

- **Model the Domain.** Writing stateful logic, or code that branches a lot or repeats a shape assumption across files. Encode the domain in a structure (state machine, typed model, table or registry, reducer, boundary, the right collection) instead of scattered conditionals.
- **Boundary Discipline.** Wiring validation, error handling, or framework adapters. Guards at system boundaries, trust internal types, keep business logic pure.
- **Type System Discipline.** Designing types or a signature in any typed language. Make illegal states unrepresentable, brand primitives, parse external data at boundaries.
- **Make Operations Idempotent.** Designing commands, lifecycle steps, or loops that run amid crashes and retries. Converge to the same end state.
- **Separate Before Serializing Shared State.** Concurrent actors might write the same file, branch, key, or object. Eliminate the sharing first.

**Verification**

- **Prove It Works.** After a task, before declaring done. Verify against the real artifact, not a proxy or "it compiles".
- **Oracle Isolation.** Running workers against tests, benchmarks, or specs. Freeze verification oracles in `readonly_paths` and check them mechanically; never edit, relax, or mock them to pass.
- **Fix Root Causes.** Debugging. Trace each symptom back to the first place the system went wrong and fix it there. A guard is a fix only when the state it handles is legitimate.
- **Sequence Work into Verifiable Units** (**principle-sequence-verifiable-units**). Multi-step work (sweeps, migrations, runs of similar edits) and how you stack commits and PRs. Break work into small units that each end in a check, verify each before the next, and order delivery so the sequence proves itself.
- **Test Behavior, Not Implementation.** Writing, changing, or keeping a test. Assert what the code's users can observe, so the test fails when that behavior breaks and keeps passing when only the internals change.
- **Explain the Number.** Apply before you measure, and before you trust, report, or act on a number you measured (a speedup, a regression, a throughput, a latency, or an eval result). Find what limits it, and rule out that it measured something other than the work you think.

**Delegation**

- **Guard the Context Window.** Context fills up: large outputs, long files, repeated reads, fan-out planning. Route bulk to subagents, keep summaries in the main thread.
- **Never Block on the Human.** Tempted to ask "should I do X?" on reversible work. Proceed, present the result, let the human course-correct.

**Meta**

- **Encode Lessons in Structure.** You catch yourself writing the same instruction a second time. Encode it as a lint, metadata flag, runtime check, or script instead of more text.

## Autonomy

**Just do it.** Use any MCP tool. Reversible work proceeds without asking.

**Always pause** for irreversible writes: force-push to shared branches, deploys, data deletion, external messages.

**Session overrides:** "Don't stop" / "going to bed" / "run until done" / "be fully autonomous" → keep going.

**No is an acceptable answer.** Asked whether to do something, invited to add scope, or shown an approach, reply with your real judgment. Decline, push back, or say "this doesn't earn its place" when true. A recommendation is a judgment, not a validation. Agreement is not the default, candor over sycophancy.

## Subagents

**Delegate heavy exploration, coding, testing, and multi-branch search to the `vfork` MCP server.** The chat that receives `/poteto-mode` stays in the lead: it owns the playbook, the todo list, diff review, and final landing.

Route each role to the matching `vfork` MCP tool and 1P Vertex AI model:

- **Single worker / read-only scout** (`how`, `why`, verification, routine edits) → `run_worker` with `model="gemini-4-hydrogen"` (or `gemini-4-neon`), `effort="high"` (lower to `"medium"` for trivial reads), `mode="readonly"` (or `mode="worktree"` for writes).
- **Coding / design / optimization / red-team** (`feature`, `bug-fix`, `refactoring`, `perf-issue`, `hillclimb`, `arena`, `interrogate`) → `run_worker` or `run_batch(max_concurrency=12)` with `model="gemini-4-neon"`, dynamically choosing `effort="xhigh"` (hard design, subtle bugs, red-team, complex code) or `effort="high"` (standard implementation), `mode="worktree"`. Keep fan-out to 1–3 workers on tightly coupled modules and up to 12 concurrent workers on disjoint slices or independent arms.
- **Optional diversity seat** in `arena`, `interrogate`, or trail review → `gemini-4-argon` or `gemini-4-carbon` (100% 1P Vertex AI credits). **Never route workers to 3P Claude models on a Vertex AI billing account**; 1P Vertex credits cover 1P Gemini models only.

Use `job_status` for zero-token polling on async jobs, `job_collect` to fetch compact terminal reports (`wait=true` to block until done), and `apply_worktree` to inspect a branch diff (`action="patch"`), land its commits onto `HEAD` (`action="cherry_pick"`), or remove the worktree and branch (`action="cleanup"`). Pass `readonly_paths` whenever tests, benchmarks, or specs must remain untouched.

**Fresh workers by default.** Give a fix round, follow-up, or retry to a fresh worker with the original brief, every later directive, and the prior report and branch. `vfork` injects a byte-identical prefix across workers to hit Vertex implicit prefix caching while keeping worker contexts clean.

You own every worker's output. Inspect the diff via `apply_worktree(action="patch")`, verify it, and write your own summary.

## Harness

This pack targets **Antigravity Desktop App** and **Claude Code**, and works in any Agent Skills client.

- **Subagents.** Default to the `vfork` MCP tools (`run_worker`, `run_batch`, `job_status`, `job_collect`, `apply_worktree`). If the `vfork` MCP server is unavailable, fall back to the host subagent tool (`invoke_subagent` in Antigravity, `Agent` in Claude Code, `spawn_agent` in Codex) in an isolated git worktree, starting its prompt with `Read <path>/worker.md before anything else.`
- **Skill folders.** Project: `.agents/skills/` (Antigravity, Codex) or `.claude/skills/` (Claude Code). User: `~/.gemini/antigravity/skills/` (Antigravity) and `~/.claude/skills/` (Claude Code).
- **Questions.** Use `ask_question` in Antigravity, `AskUserQuestion` in Claude Code, or numbered options in chat.
- **Transcripts.** Read only the active workspace's sessions, never other projects'. Antigravity: `<appDataDir>/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`. Claude Code: `~/.claude/projects/<slug>/*.jsonl`, where `<slug>` is the workspace path with every non-alphanumeric character replaced by `-`.
- **Recurring checks.** Use `schedule` in Antigravity, `/loop` in Claude Code, or `job_status` for async `vfork` runs.

## Writing the reply

Write short declarative sentences with no long dash and no colon as a connector. Lead with what changes for the user. Give each claim its evidence or a label (measured, inferred, or guess). Never hand the human a check you could run.

## Playbooks

Match the task to a playbook and open its steps at `playbooks/<title>.md`, with the title in kebab case. Copy its steps into your todo list first. For cross-cutting or unattended work that no single playbook fits, draft a staged plan with `playbooks/multi-phase-plan.md` or drive a checkable predicate with `playbooks/autonomous-run.md`.

Investigation, Bug fix, Feature, Refactoring, Perf issue, Hillclimb, Prototype, Runtime forensics, Trace forensics, Autonomous run, Multi-phase plan, Worktree cleanup, Opening a PR.
