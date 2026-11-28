---
name: show-me-your-work
description: "Keep a reviewable decision trail for long-running or unattended work: a TSV log with one row per decision (what, why, evidence, result). Local by default; commit it when a reviewer needs the trail to trust the result. Use for /show-me-your-work, autonomous or multi-phase runs, or work a human reviews after stepping away."
disable-model-invocation: false
---

# Show me your work

Keep one canonical log.

## The format

A single TSV file, one row per decision. Cells stay single-line. Evidence is a pointer, not prose.

Copy `references/decision-log-template.tsv` (the header row) to start a clean log. Columns:

- **ts.** ISO8601 timestamp.
- **phase.** The phase or workstream.
- **decision.** What was chosen or done, one line.
- **why.** The reason in plain words. If a principle drove it, say it plainly, not as a jargon tag.
- **evidence.** A link or path that proves it: commit SHA, PR number, `file:line`, or an artifact, trace, or log path. Never a paragraph.
- **result.** The outcome or predicate state: `tests green`, `reverted`, `oracle-blocked`, `INCONCLUSIVE`, `open`.

An example, plain-spoken so a reviewer reads it at a glance.

```
ts	phase	decision	why	evidence	result
2026-05-24T09:02:00Z	frame	counted the work first, about 100 components and roughly 75 hours	wanted to know the size before starting a long run	commit 3a9f1c2	found 5 things to sort out before starting
2026-05-24T09:40:00Z	harness	froze benchmark script in readonly_paths before optimizing	so workers cannot relax assertions to game the metric	scripts/bench.py, sha256	baseline 41 ms p50, gate green
2026-05-24T11:15:00Z	round-1	promoted arm-2 fused reduction over arm-1	cut p50 from 41 ms to 33 ms across 7 interleaved runs	commit 7c21e0a, arm-2 log	tests green, -19.5% p50
2026-05-24T12:30:00Z	round-2	rejected arm-3 after oracle hash mismatch	worker edited bench threshold instead of code	worktree discarded	oracle-blocked, kept commit 7c21e0a
```

## Logging a row

Write each entry the way you would tell a teammate what you did. Plain words, concrete actions, no AI speak or abstract jargon (**unslop** applies to log text too).

Use the helper `scripts/log.sh <logfile> <phase> <decision> <why> <evidence> <result>`. It stamps `ts`, writes the header on first use, strips stray tabs/newlines, and prefixes any cell starting with `=`, `+`, `-`, or `@` with a single quote.

Log decision points and checkpoints, not every action: a fork chosen, a unit completed with its verification result, a pivot or revert with its trigger, a blocker surfaced, a gate fixed. For loop or `run_batch` runs, one row per iteration or worker. Skip the trivial and self-evident.

A run is one agent conversation, including its later turns and any summary of it. A pickup, a replacement agent, or a new chat starts a new run. When a run adds to a log that already has rows, its first row has phase `start`, and so does its first row after another run's `start` row. A `start` row names the `ts` range of the rows before it that this run did not write, and its evidence names this run. Use phase `start` for nothing else.

## Where it lives

By default the log is a working artifact, not committed. Keep it at `decisions.tsv` in the work dir, or `.audit/<task-slug>.tsv` when several efforts run at once, and leave it out of git.

Commit it only when the work is ambitious enough that a reviewer needs the trail to trust the result.

## Rules

- Append-only. A wrong call gets a new row that supersedes it. Never edit or delete history.
- Prefer evidence produced by committed scripts over hand-made one-offs (**principle-encode-lessons-in-structure**).

## Audit the log against the transcript

At the end of the run, before handing back, check the log told the truth. Read only this run's transcript from the active workspace's session directory: in Antigravity, `<appDataDir>/brain/<conversation-id>/.system_generated/logs/transcript.jsonl`; in Claude Code, `~/.claude/projects/<slug>/` (the workspace path with every non-alphanumeric character turned into `-`). Do not glob across unrelated projects. Walk this run's rows against what actually happened:

- Check that every row maps to a real decision or action.
- Check that each row's evidence resolves and shows what the row claims.
- A fork, pivot, or abandoned approach that shaped the work but is not logged is a gap. Add it.

Correct the log, not the story. The audit never edits or removes a row, even an invented one. When a row records neither a real decision nor a real action, or its claim or evidence is wrong, add a row that supersedes it with what actually happened and a pointer that resolves.

## Independent review of the trail

Before handing back, spawn a read-only reviewer via `vfork` **`run_worker`** (`mode="readonly"`, `effort="xhigh"`) on an alternate 1P model (`gemini-4-argon` or `gemini-4-carbon`, or `gemini-4-neon` if workers used `gemini-4-hydrogen`; never 3P Claude on Vertex billing). Self-review is not a substitute. The reviewer reads the audit trail and the run's transcript, then flags what the user should pay attention to:

- Decisions logged with weak or absent evidence.
- Verification steps skipped or claimed without proof in the transcript.
- Choices that look risky in hindsight (premature, scope-creeping, papering over a symptom).
- Gaps the user would otherwise miss on a casual skim.

Every reply for a run that produced a trail ends with an "Attention" section. Lead with the reviewer's model on its own line (`reviewed by <model>`), then list each flag pointing to specific rows or moments. "No flags" is a valid value. The model name is not.

## Reviewing the trail

Read top to bottom, follow the evidence pointers, spot-check. GitHub renders a committed TSV as a table. `column -s$'\t' -t decisions.tsv` renders it in a terminal.

## Composing this skill

Other skills route their audit trail here instead of inventing one. Reference it by name and let it own the format. Do not restate the columns.
