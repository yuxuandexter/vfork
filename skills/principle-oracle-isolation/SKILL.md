---
name: principle-oracle-isolation
description: "Apply whenever a worker runs against tests, benchmarks, or specs. Keep verification oracles immutable and mechanically checked; never edit, relax, skip, or mock them to pass."
disable-model-invocation: false
---

# Oracle Isolation

An agent optimizing code must never own the ruler that grades it. Freeze tests, benchmarks, evaluation data, and specs behind `readonly_paths` and check their content hashes mechanically after every run.

- Never relax assertions, skip failing tests, loosen tolerances, or mock out the real check to turn red into green.
- If a frozen check fails, report `ISSUES` with the exact failing command and output. Fix the system under test, not the oracle.
- If the oracle itself has a real bug, surface it to the coordinator as a separate, human-reviewed change.
