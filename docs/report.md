# `crosstalk report`

```
crosstalk report [--project DIR] [--json]
```

This gives a private, read-only summary of the latest coordinated run for a project. It reads only the
`crosstalk run` checkpoint (the same one `crosstalk status` uses). It starts no agent, makes no
model or network call and writes nothing.

Exit codes: `0` report printed, `1` no checkpoint for this project, `2` checkpoint malformed or its
location unavailable. With `--json`, errors come back as `{"report_version": 1, "error": ..., "message": ...}`.

## What it shows

- Outcome, lead, owner, mode, acknowledged transfers, agents blocked by quota.
- Steps by kind and state, plus attempts, quota fallbacks and reworks. A total appears only when every
  step recorded the value. Otherwise it is `unknown` (`null` in JSON).
- Verification compared with claims for write steps: independent check passed or failed,
  agent-reported pass only, and claims the check contradicted.
- Files changed (see below), elapsed time between the first and last checkpoint writes, the blocker
  and the next safe action.

## Files changed

Write steps are counted from each step's `touched` record. Only the number of paths is shown, never
their names.

| Checkpoint evidence for a write step            | JSON `files_changed` | text            |
|-------------------------------------------------|----------------------|-----------------|
| `touched` with `paths`, `more: 0`, no `unknown`  | exact count (may be 0) | `files N`     |
| `touched` with overflow (`more > 0`) or `unknown: true` | `null`, `files_changed_at_least` = listed paths | `files >= N` or `files unknown` |
| no `touched` field                               | `null`               | `files unknown` |

A missing `touched` means **not recorded**. Earlier checkpoints (M2 and before) lack the field, and
current runs leave it out when nothing changed. The two cases look the same, so the report never
treats a missing record as 0. A known zero comes only from an explicit record with an empty list.

- `files_changed_total` is exact only when every write step has a known count. Otherwise it is `null`.
- `files_changed_at_least` is the sum of the known lower bounds. Text shows it only as
  `files changed at least N (exact count unknown)` when N > 0, and otherwise `files changed unknown`.
- `files_changed_evidence` = `{recorded, missing, read_steps_excluded}` shows the coverage. Each step
  also has `files_changed_known` (`true`/`false` for write steps, `null` for read steps).
- Read steps take no file snapshot. They are left out of file totals, not counted as 0. With no write
  steps, the total is 0.

## Limits

- Nothing is estimated. Provider tokens, cost, per-call durations and savings compared with a single CLI
  are not recorded, so they are listed under `not recorded` rather than inferred.
- Free text is never printed: goal, step titles, summaries, BLOCKED questions, pause reasons,
  decisions, check commands and changed file names. Pause reasons are mapped to fixed categories.
- Path counts are capped at 20 distinct paths per step. The overflow counter can count a path twice
  across attempts.
- Elapsed time is wall-clock time between checkpoint writes, not agent working time.
- Only the current run is summarized. Archived runs are counted, not read.
