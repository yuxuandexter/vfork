### Runtime forensics

**You own the diagnosis. Instrument the live process, do not theorize from source.** The deliverable is a cited diagnosis, not a fix.

1. Capture the live signal from the running process: a CPU profile (`py-spy`, `perf`, `pprof`, `node --cpu-prof`), a heap snapshot for a leak, GPU/kernel trace (`nsys`, `torch.profiler`, JAX trace), or syscall counts (`strace -c`). A real artifact, not a guess.
2. Reduce the artifact to the smoking gun: the function on the hot path, the retainer chain from the leaked object to a GC root, the loop firing without input. Delegate large artifact parsing to `run_worker` (`model="gemini-4-hydrogen"`, `mode="readonly"`) per **principle-guard-the-context-window**, and keep the reduced finding in the main thread.
3. Prove the mechanism before believing it. Inject minimal live instrumentation or run a targeted live probe to confirm the hypothesis cheaply.
4. Map the finding back to source: file, symbol, and the exact line that allocates, blocks, or schedules.
5. Throughput checkpoint stays one line: `throughput checkpoint: n/a, read-only forensics`.

**Reply:** the signal captured, the reduced finding, how you proved the mechanism, the source location, artifact paths. No fix unless asked. Hand back to Bug fix or Perf issue once the cause is known.
