# ADR 0014: Run approved actions durably with a Postgres state machine, not Temporal

Status: accepted, 2026-12-12

## Context

Until now an approved Triage action was a line of text: `SIMULATED rollback_deploy ...`.
Making it real means the agent's approval leads to changes on a live service (a config
rollback, a restart, a scale-up, a page), and those changes have to survive the failures
that happen in production:

- The process executing the action dies (OOM kill, deploy, node loss) halfway through.
- A request reaches the service, the service applies it, and the answer is lost (timeout,
  reset connection). The caller can't tell "never arrived" from "done".
- A worker is paused, not dead (long GC pause, frozen VM), and wakes up after someone else
  took over its work.
- A later step fails after earlier steps changed things (a rollback that doesn't fix the
  service, so the system is now in a state no one chose).

The requirement: no change applied twice, no run lost, partial work undone, the human
approval step kept, and numbers to prove it.

## Options

| | Temporal | Postgres state machine (chosen) |
|---|---|---|
| New infrastructure | Temporal server (plus its own database in production) and a worker SDK | One Postgres (about 30 MB of RAM idle) |
| Crash recovery | Replays workflow history on another worker | Lease expires, another worker claims the run, reads the saved step results |
| Duplicate side effects | Activities are at-least-once: still need idempotency keys on the target | Same: idempotency keys on the target |
| Paused ("zombie") worker | Server rejects its late completion | Fence number on every write rejects it |
| Code rules | Workflow code must be deterministic (sandboxed, versioned with patches) | Plain async Python; the plan is data saved at approval time |
| What a reader sees | The guarantees live inside the framework | Every guarantee is a few lines of SQL and a test |
| Fits for | Many workflow types, long timers (days), signals, versioning at scale | A handful of short sagas (seconds) per incident |

The key point: **neither engine makes a side effect exactly-once**. Temporal also retries
an activity whose worker died after the call, so the target must still dedupe. What an engine
gives is durable progress and takeover; the idempotency key at the target is what stops
the duplicate. With that settled, the remaining question is cost: a second server and SDK
rules for five short sagas, versus three tables.

## Decision

Postgres-backed sagas in `pagerless_triage.execution`:

- **Plan as data.** On approval, `ActionQueue.submit` turns the proposal into a fixed list of
  steps (`plans.py`) and stores it with the run. A worker after a crash runs exactly what was
  approved. The same approval sent twice maps to the same run (`submission_key` is unique).
- **Claim with `FOR UPDATE SKIP LOCKED`.** Two workers never hold the same run, and neither
  blocks on the other.
- **Lease + fence.** A claim sets `lease_until` (database clock) and adds 1 to `fence`. The
  worker renews the lease every third of its length. Every write is
  `UPDATE ... WHERE id = ? AND fence = ?`; a worker whose fence moved gets `LeaseLostError`
  and stops. This is optimistic concurrency with the fence as the version number.
- **Idempotency key per step**, fixed at submission (`<run>:<index>:<step>`, `:undo` for its
  compensation) and sent as `Idempotency-Key`. The checkout service stores the first answer
  per key and replays it (`Idempotent-Replayed: true`); same key with a different body is a
  422; same key while the first is still running is a 409, which the worker retries.
- **Retries** with capped exponential backoff and full jitter, only for transport errors,
  5xx, 409 and 429. A 4xx that means "wrong request" fails the step at once.
- **Saga undo.** A step that fails for good marks the run `compensating` in the same
  transaction; the worker undoes finished mutations newest first. Undo arguments come from
  values saved before the change (`{"$ref": "snapshot.config_version"}`), never from a
  re-read. Steps that can't be undone (restart, end a transaction) are reported as such.
- **Verify steps** poll the service until it looks right; a rollback that doesn't make the
  service healthy is undone and the run ends `compensated` for a human to pick up.
- **Approval unchanged.** The agent still stops at `interrupt()`. Only an approved proposal
  is queued; without `--actions-dsn` it is simulated exactly as before, so Bench scores
  don't move.

## Measured

`pagerless-triage chaos` (real processes: throwaway Postgres, `pagerless-demo serve` with
each mutation slowed to 250 ms, worker subprocesses; lease 2 s). Results:
`packages/triage/results/chaos.json`, table in `packages/triage/README.md`.

| Trials (real processes) | Idempotency keys | Killed mid-run | Duplicate side effects | Wrong end state | Recovery p50 / p95 |
|---|---|---|---|---|---|
| Crash at every point of every mutating step (21: before call, after call, after saving × 7 steps) | on | 21 | **0** | **0** | 2.08 / 2.60 s |
| `kill -9` at a random moment, 5 action types (100) | on | 84 | **0** | **0** | 2.01 / 2.42 s |
| Worker frozen (`kill -STOP`), woken after takeover (20) | on | 17 | **0** | **0** | 2.04 / 2.48 s |
| `kill -9` at a random moment (50), baseline | **off** | 39 | **37** in 37 runs | 0* | 2.24 / 2.41 s |
| Crash at every point (21), baseline | **off** | 21 | **7** (every "after call" point) | 0* | 2.31 / 2.63 s |

- With keys on, **0 duplicates in 122 mid-run kills**. Every run ended `succeeded` with the
  service in the expected state. In all 17 frozen-worker trials the woken worker hit the
  fence (`lost the lease`) and wrote nothing.
- With keys off, **37 of 39** random mid-run kills applied a change twice: 9 extra pod
  restarts, 9 repeated transaction kills, 6 double pages, plus repeated config/scale/freeze
  calls. The crash-point baseline shows exactly where: only "after the call, before saving
  the result", the window no engine can close by itself.
- \*"Wrong end state" checks config, readiness and replica count. Setting an absolute value
  twice (replicas = 2, config = v1) lands in the same state, so those duplicates look
  harmless there; a second restart or a second page is real harm the state check can't see,
  which is why the effects ledger counts every applied change.
- Recovery is about one lease (2 s): the time to decide a silent worker is gone. Takeover
  p50 was 1.95 s, a bit under the lease, because the lease was last renewed up to 0.67 s
  before the kill. 212 trials took 10 minutes (lease 2 s, each mutation slowed to 250 ms).

## Consequences

- Recovery takes about one lease length (2 s in the test, 5 s by default): the time to be
  sure a silent worker is gone. A shorter lease recovers faster but renews more often and
  takes over from slow-but-alive workers more often (the fence keeps that safe).
- The checkout service keeps idempotency keys in memory. A real service stores them in its
  own database in the same transaction as the change, or a restart in between loses them.
- One worker per run at a time; runs are independent, so throughput scales with workers.
- If this grows to many workflow types, long waits (hours) or human signals inside a run,
  revisit Temporal: the plan/step/undo split maps onto workflows and activities directly.
