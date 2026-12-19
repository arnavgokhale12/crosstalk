# Verification and provider limits (`crosstalk run`)

Applies to `crosstalk run` and `crosstalk resume` only. The viewer is unchanged.

## When a write step completes

Every write step needs a `VERIFIED:` line with a structured outcome from whoever executed it. This includes the lead's own steps, delegated steps and reworks:

```
VERIFIED: pass - python3 -m pytest -q, 42 passed
VERIFIED: fail - 2 tests failed
VERIFIED: unclear - no tests cover this
```

| Reported value | Outcome | What happens |
|---|---|---|
| starts with `pass`, `passed` or `ok`, and mentions no failure (`0 failures` is fine) | pass | goes on to the check (if any), then to review (delegated) or done (lead) |
| starts with `fail` | fail | pauses, not complete |
| explicit unclear verification, or a pass that adds that something was not run (`pass - 61 tests; full suite not run`), with no mention of a failure, error or partial work | unclear | run the configured check once on current files, otherwise pause |
| anything else, e.g. legacy `tests pass`, `pass, but 2 failed`, `skipped` | unclear | pauses, not complete |
| no `VERIFIED:` line | missing | pauses, not complete |

The parser doesn't interpret sentences: `pass - shows a message when /x failed` still pauses, because it mentions a failure. Executors are told to put caveats and descriptions of error-handling tests above the report lines.

If no files changed, the step goes back to `pending` (or `rework`). If files changed, it becomes `unverified` and the changes stay in place. A plain `crosstalk resume` then refuses to rerun the agent. To continue, use `--check "<command>"` to verify the kept changes independently, or `--continue-interrupted` to let the executor finish with an "inspect first, do not redo" note. Dependent steps do not start until the step is done.

## `--check "ARGV"` (optional, chosen by you)

```
crosstalk run "goal" --check "python3 -m pytest -q" [--check-timeout 600]
crosstalk resume --check "python3 -m pytest -q"      # set or replace it for the remaining write steps
```

- The string is split with `shlex` and run with `shell=False` in the project directory. No stdin. It gets `CROSSTALK_RUN_DEPTH=1`, so it cannot start a nested run. `;`, `|` and `$VAR` are passed through as literal arguments.
- Only your flag sets it. Agent text never becomes a command. Executors are told which check will run.
- It runs after a write step reports `VERIFIED: pass` or lacks verification evidence as described above, before review or completion. It never runs on `--dry-run`, which only prints "would run your check (not now)".
- It counts as a writer. No agent write overlaps it, and it waits for any write in progress. Read-only work may continue.
- Timeout defaults to 600 s, accepted range is >0 to 3600 s. On timeout its whole process group is killed.
- Outcomes:
  - exit 0: pass. The evidence becomes `independent`.
  - nonzero exit: `failed (exit N)`.
  - timeout: `timed out`.
  - command not found: `could not start`.
  - any other OS error: `could not run`.

  Anything except a pass marks the step `unverified`, pauses the run and blocks dependent work. Changes are kept.
- Evidence goes in the private checkpoint (0600, outside the repo). It records status, exit code, duration, time, and whether project files changed during the check (origin unknown). The command's stdout and stderr are discarded and never stored or printed. Run the check yourself to see its output. The command line itself is stored and shown, so don't put secrets in it.
- After you fix the cause, `crosstalk resume` re-runs only the check. Completed edits and agent calls are not repeated.
- Interrupting with Ctrl-C kills a running check. The step goes back to `check`.

`crosstalk status` shows the check line (`none: ... agent-reported verification only` without one), plus one line per step:

```
verification: agent-reported only: pass
verification: independent check pass, exit 0, 1.2s; agent reported pass
```

## Scheduled wake

`crosstalk wake` fires a plain `crosstalk resume`, never with `--check` or `--continue-interrupted`. It refuses checkpoints with an `unverified` or `checking` step, with a pause reason about verification or a required check, or with a check not set through `--check`. A check you set at `run`/`--wake-at` time is part of the checkpoint the wake hashed when it was armed. If the checkpoint changes after that, the wake is refused.

## Provider limit detection (both exit 0 and nonzero)

A reply counts as a provider limit only when a line *starts with* a notice in the CLIs' own wording. A leading `ERROR:`, `■` or similar is allowed. Recognized notices:

- `Claude AI usage limit reached|<epoch>`. The epoch becomes the block's reset time if it falls within 8 days.
- `5-hour limit reached ∙ resets 3pm`
- `You've hit your limit · resets 10:50pm (America/Chicago)`
- `You've hit your usage limit. … try again in 2 hours`
- `Quota exceeded…`, `insufficient_quota`, `Credit balance is too low`
- `exceeded retry limit, last status: 429 Too Many Requests`
- `API Error: 429 {… "rate_limit_error" …}`

Where the CLIs look:

- exit 0: only a short reply (≤ 600 chars) with no report lines (`SUMMARY`, `VERIFIED`, `VERDICT`, `ACK`, `BLOCKED`, `NEXT`, a JSON plan), plus the end of stderr. Such a reply is not treated as a success.
- nonzero exit: only the last 6 non-empty lines of stderr and of stdout.

A bare `429`, `rate limit` or `quota` inside test output, a failing assertion or the agent's own prose is not a limit. It is handled as an ordinary error (`exit N`), with no fallback and no block. A limit hit before any file changed falls back to the other CLI once. A limit hit after files changed pauses without retrying. The message names neither side: `project files changed during step N (origin unknown); not retrying blindly`.

## Tests

`tests/test_verification.py` (23 tests) adds the following. The existing `tests/test_orchestrate.py` and `tests/test_wake.py` cover the rest. Everything runs offline with fake CLIs and a local check script: `python3 -m unittest discover -s tests`.

- outcome parsing
- `--check` parsing
- limit wording, positive and negative
- lead, delegated and rework false completion
- check pass, fail, timeout and missing command
- no shell interpretation
- dry run
- no write overlapping the check
- recheck on resume
- wake refusal
- neutral wording for file changes
