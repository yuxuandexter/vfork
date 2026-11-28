---
name: how
description: "Use for 'how does X work', code walkthroughs before changing something, and placement / ownership / layering questions ('where should this live', 'which package owns this', 'is this the right layer'). Explains subsystem architecture, runtime flow, onboarding mental models. Use why for motivation."
disable-model-invocation: false
---

# How

Explore the codebase to answer "how does X work?" questions.

If the scope is ambiguous, state your interpretation and explore. The user can redirect.

## 1. Explain

Spawn one read-only worker via `vfork` **`run_worker`** with `model="gemini-4-hydrogen"`, `mode="readonly"` (raise to `effort="high"` for deep subsystems; fall back to your host's read-only subagent if `vfork` MCP is unavailable). Give it the user's question, target repo path, and this brief:

> You are writing an architectural explanation for a senior engineer. Explore the codebase and write an explanation that a senior engineer unfamiliar with this area could read and walk away with a solid mental model. Cite exact `file:line` anchors. They should understand the architecture well enough to start working in it confidently. You have read-only access to the codebase.

## 2. Present

Present the worker's output. Light edits for clarity or context from the conversation are fine. Do not substantially rewrite it.
