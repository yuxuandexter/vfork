### Prototype

**You own the design decision, not the code. The prototype is a throwaway instrument. The real build follows Feature.**

The one playbook where the Laziness Protocol's "smallest change" and the verification bar invert. Speed over polish, code quality does not matter, no planning. The rigor is in picking the right design cheaply. Propose variations the user did not ask for, throw an approach away and try another.

1. Scope the decision the prototype exists to make: which architecture, which data layout, or for an empirical fork which behavior, timing, or approach. No decision means no prototype. Route to Feature.
2. Gather references when the design space is open. Summarize prior art and tradeoffs so the direction is clear before building. Skip when the direction is set.
3. Build throwaway code in an isolated scratch directory or isolated worktrees (`run_batch` with `model="gemini-4-neon"`, `mode="worktree"` for 2-3 competing directions), separate from production source. Use the smallest script or harness that exercises the question. No production abstractions, no premature polish.
4. When comparing alternatives, put them behind one uniform driver or switcher so each variant runs under identical conditions (**principle-exhaust-the-design-space**).
5. Verify on the real target surface. Observe the thing you are deciding by logging timing, printing real outputs, or inspecting live behavior. The observation is the test here, not an assertion.
6. Present alternatives, tradeoffs, and a recommendation. The output is the decision plus the throwaway artifact, not shippable code. Clean up throwaway worktrees via `apply_worktree(action="cleanup")`, then hand the chosen direction to **Feature** (or **architect** for the shape) for the real build.

**Reply:** the variants explored, the evidence (observed output or timing), tradeoffs, your recommendation, and the scratch path. Say plainly that the prototype is throwaway.
