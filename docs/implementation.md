# Implementation guide: M4–M10

This document covers the reviewed workflow plan after M1–M3.5 (see [ROADMAP](../ROADMAP.md)). **Current** marks behavior that has been built and tested. **Planned** marks work that is designed but not yet built. Each milestone stays opt-in until its acceptance tests pass offline and a disposable-checkout rehearsal succeeds.

## Shared guardrails (every milestone)

- Agents receive no bypass or trust flags, and Crosstalk never changes their credentials or network settings. Crosstalk doesn't delegate recursively (`CROSSTALK_RUN_DEPTH`). Each project has one writer.
- Write steps require verification. A configured independent check can resolve unclear agent evidence. It only verifies what the check covers.
- Private checkpoints (0600, outside the repo) can contain goals, step summaries and validated session IDs. The structured adapter discards raw provider events.
- Unknown event types are ignored. A malformed ID cannot be used for a future session. A failed turn cannot pass on the strength of an output file alone.
- Sending, publishing, paying and registering always need explicit user approval. A reset time alone never confirms capacity.
- Each feature ships behind a flag. Defaults and existing checkpoints behave as before. Exception, by explicit request (December 17): automatic wake is now the default for `crosstalk run` (`--no-wake` opts out); the Python `Coordinator.start` API still defaults to no wake.

## Dependencies

```
M4 events+session IDs ──► M5 inbox+ACK ──► M6 3-agent routing/wake ──► M10 adoption
        │                      └──────────► M9 authenticated mobile ─┘
        └──► M8 scoped memory + tokens ───► M6, M10
M7 isolated worktrees (independent; needed before M6 allows >1 writer)
```

## Capacity policy and automatic wake (current, December 17)

Applies to coordinated `crosstalk run` jobs only. Interactive CLI sessions, the viewer and the standalone scout are unaffected. Constants live in `usage.py`.

- **Conserve at 40%.** Below 40% left the lead does not take execution while a secondary can.
- **Secondary first.** For non-`--direct` runs, a small step goes to the secondary when it is healthy (> 15%) and both CLIs have fresh known readings with the secondary higher. Ties or unknown readings on either side keep the old rule. A busy secondary never pulls a weaker or below-reserve lead into parallel read-only work. `--lead` still picks the lead.
- **Hand over at 15%.** The lead warns and transfers, with an exact `ACK: lead`, only to a CLI with at least 40% known headroom. Otherwise it stays lead.
- **Protect at 10%.** No planning, review or execution call goes to a lead at or below 10%. It hands over to any healthy CLI or the run pauses for capacity.
- **Former lead in reserve.** A lead that handed over at low, critical, exhausted or unknown capacity is marked `retired` in the checkpoint. It is not used as executor, reviewer, fallback or lead until fresh data shows it above 15% or its recorded reset passes. Stale data keeps it retired. This applies only to an agent that led and handed over in this run. A low CLI that never led is still a secondary until depleted.
- **Bounded swapping.** At most 2 lead transfers and 2 automatic returns per run. The retired rule stops an immediate swap back.
- **Wake by default.** After a pause for capacity, `crosstalk run` arms a background wake for the earliest known reset + 2 minutes (at most 3 per run, never while another wake for the project is alive). At fire time the wake rechecks the checkpoint hash, eligibility and local capacity. If the resumed run exits 2 for capacity again, the same process re-arms for a strictly later known reset, at most twice per job. It never re-arms for manual `crosstalk wake` jobs, `--no-wake` runs, BLOCKED questions, interrupted or unverified writes, failed or unclear checks, errors, cancelled jobs, or when a CLI has capacity now. `--wake-at` keeps its explicit schedule.

**Limits.** The timer is a detached process, not a service: reboot or logout ends it. A manual resume while a wake waits makes that wake refuse at fire time and the run does not arm a second timer next to it. An in-flight call can still hit a provider limit. The policy relies on local usage readings; quota spent elsewhere after a reading is invisible until the next one. No live provider run has exercised these rules.

**Acceptance (offline, `tests/test_capacity_wake.py`):** secondary-first boundaries (tie, unknown, low secondary, `--direct`), a whole run spending the secondary first, parallel reads without the weaker lead, no planning or review at 9%, a retired former lead not executing, retirement lifting only on known health or reset, swaps capped at the transfer limit, CLI default and `--no-wake`, the per-run arm limit, and re-arm with a fake clock (later targets only, re-arm limit, manual and `--no-wake` jobs, unsafe re-pauses, capacity now, cancel, and a recheck at the re-armed target). Threshold tests in the existing suites moved to 15/10.

## M4 · Structured provider events and durable session IDs

**Current (slice built):** `crosstalk run --structured` (opt-in, kept on resume via the checkpoint).
- Claude runs `-p --output-format json`. Only `result` is parsed as the reply. `session_id` is kept when valid. `is_error` fails the call, and limit notices in it still trigger quota handling.
- Codex runs `exec --json -o <tmp>`. The `-o` final message is the only reply. `thread.started.thread_id` is kept when valid. `error` and `turn.failed` messages feed limit detection. A `turn.failed` event fails the call even with exit 0 and a passing `-o` message. A bare `error` event is reported but does not fail the call by itself, since it may be a retried transient. Agent messages in the event stream are ignored.
- Valid IDs (`[A-Za-z0-9][A-Za-z0-9_-]{7,127}`) are stored per step and kind (`sessions.execute|review|rework|research`, run-level `plan`) in the private checkpoint and shown by `crosstalk status`.
- Malformed Claude JSON fails the call, so the step is not completed and the run pauses. Malformed or conflicting Codex events keep the `-o` answer but store no ID, and the reason goes to the decision log.
- When a retry of the same step and kind yields no valid ID, the earlier attempt's ID is removed and the decision log records it. A superseded session is never offered for follow-up.

**Planned:** use stored IDs for an explicit follow-up turn (`claude --resume`, `codex exec resume`) only on user request. Record provider token totals as counts only (feeds M8). Add a viewer reading of structured events.

**Acceptance (offline, `tests/test_structured.py`):** `turn.failed` with exit 0 and a passing `-o` message does not complete, stale IDs cleared after a malformed retry, both providers' IDs captured, IDs shown in status, no raw events in the checkpoint, defaults unchanged, an intermediate "VERIFIED" ignored, malformed and `is_error` cases pause, quota via JSON falls back once, resume keeps the mode and does not replay, and legacy checkpoints stay in text mode.

## M5 · Direct `@agent` inbox and ACK

**Planned.** A file-backed inbox per project (private and append-only), with `crosstalk send @claude "…"`. A message is delivered once, at a task boundary. The receiver must reply with an exact `ACK: <msg-id>`, otherwise the message stays pending. Messages never execute shell or start agents.
**Acceptance:** duplicate delivery suppressed, an unacknowledged message is visible in status, a message to a busy agent waits, a recursion attempt is refused.

## M6 · Three-agent quota routing and wake

**Planned.** Add Antigravity as a routable secondary for eligible read-only text steps, using the existing 40/15/10% policy and both windows. Wake considers all three resets. Unknown data stays unknown.
**Acceptance:** routing is correct at the policy boundaries for each provider, there is no fallback chain longer than one per step, wake fires once, and an out-of-scope job is skipped.

## M7 · Isolated worktrees

**Planned.** Opt-in `--worktree`: each write step runs in its own `git worktree` on a scratch branch, and the lead reviews the diff before a fast-forward merge into the user's tree. This allows parallel writers.
**Acceptance:** a conflict pauses the run without merging, an interrupted step leaves its worktree for inspection, and cleanup only removes worktrees that Crosstalk created.

## M8 · Scoped memory and token accounting

**Planned.** Per-project bounded notes (decisions and verified facts with their source step). Workers receive only the notes their step's scope allows. Measured provider token counts are kept per step. Missing counts stay unknown and are never estimated from percentages.
**Acceptance:** prompt size is bounded, private material is excluded, and reports separate measured counts from unknown ones.

## M9 · Authenticated mobile

**Planned.** A paired device (with expiring, revocable token) can read status and answer pending `BLOCKED` and inbox items. The local viewer stays bound to loopback. There is no shell and no raw logs.
**Acceptance:** rejection when the token is expired, revoked or replayed, duplicate answers stay idempotent, and no free-text command path exists.

## M10 · Adoption and benchmarks

**Planned.** Absorbs the former field trial. Run matched single-CLI, serial and parallel tasks on fresh checkouts, keeping failures in the denominator.
**Metrics:** wall time, acceptance rate, interventions, retries, duplicate steps, measured tokens per agent (with a count of runs that have data), and time to first useful result.

## Rollout

1. Merge behind the flag, run the offline suite, and keep the default unchanged.
2. Rehearse in a disposable checkout with real CLIs (user-run, not CI).
3. Document the feature in the README and note limits.
4. Consider a default only after M10 data shows no loss in acceptance.

## Verification false positives to guard against

- An agent's progress message or event stream says "VERIFIED: pass" while the final answer is missing → not complete (tested for Codex).
- A tool exits 0 but `is_error: true` → failure.
- A project test prints "429" or "rate limit" → not a provider limit.
- A check passes but files changed during it → reported, origin unknown.
- A new commit after QA → old evidence is stale.
- A full offline suite passing doesn't prove live provider behavior.

## Safe independent tasks (no dependencies, offline)

- M4: a viewer badge for structured runs, and the count of stored IDs in `crosstalk report`.
- M5: inbox file format and parser with unit tests (no delivery).
- M7: a worktree path planner and cleanup-ownership checks (pure functions).
- M8: a token-count schema in the report, with "unknown" when missing.
- M9: token issue, expiry and revocation logic with no network listener.
