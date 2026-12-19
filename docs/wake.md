# Wake: resume a paused run later

`crosstalk wake` is a local timer. It waits on the OS clock, then runs `crosstalk resume` **once per
target** for one project. `crosstalk run` arms it **by default** after a pause for capacity with a
known reset; `--no-wake` turns that off for the run. While it waits it makes no model calls, reads
nothing remote, polls no tokens and installs no service. It is not an AI and does not decide anything.

## Ways to arm it

```sh
# 1. Default: if the run pauses for capacity with a known reset, it saves the checkpoint and arms a wake
crosstalk run "add retry to the uploader"
crosstalk run "add retry to the uploader" --no-wake     # never arm automatically

# 2. Schedule a goal for later, from scratch: saves a planning checkpoint, starts no agent now
crosstalk run "refactor the parser" --wake-at 23:30
crosstalk run "refactor the parser" --wake-at "2026-12-18 07:05"

# 3. Arm by hand for a run that is already paused
crosstalk wake                       # inferred from local quota data (5h and weekly)
crosstalk wake --at 23:30 --background
crosstalk wake --in 2h

# Look before you leap: nothing is written, nothing is armed
crosstalk run "refactor the parser" --wake-at 23:30 --dry-run
crosstalk run "add retry" --dry-run
crosstalk wake --dry-run

# Inspect or stop
crosstalk wake status
crosstalk wake cancel
```

The viewer headers show a verified wake as `wakes <time>`; see [Next retry](../README.md#next-retry).

The default also covers **starting** while both CLIs are out of capacity. With `--no-wake` the run
refuses. Otherwise the goal is saved as a planning checkpoint, no agent is called, and the wake is
armed for the earliest known reset (+2 min). When the wake fires, planning starts and the lead is
chosen then, from the capacity at that moment (no transfer call is needed, since nobody has led yet).

Run-armed wakes and `--wake-at` use a **background** wake (a detached local process; see `wake status`).
`--wake-at` returns 0 when armed. A run that paused (including with a wake armed) returns 2.

## When it fires, and when it refuses

When it is time, the wake checks everything again and fires only if all of these hold:

- the checkpoint is still paused **for capacity** (quota, no usable CLI, nothing can run), or is
  an unplanned goal scheduled with `--wake-at`;
- no step is `running` or `interrupted` (partial edits need you and `--continue-interrupted`;
  the wake never passes it);
- the run is not BLOCKED on a question (the wake never answers), not finished, not paused for a
  failed review, missing ACK, transfer limit or other error;
- the checkpoint file is byte-for-byte what it was when the wake was armed. A different goal
  (`--fresh`), a manual resume or any other change makes it refuse;
- local quota data does not still show **both** CLIs out;
- the machine did not sleep past the target by more than `--expire` hours (default 12).

It marks itself `fired` before calling resume, so a target never fires twice and a failed resume
is never retried.

### Re-arming after a safe re-pause (run-armed wakes only)

If the resumed run pauses **again for capacity**, the same wake process (which still holds the
project's wake lock, so no second timer or run can start) arms the next target itself, only when
all of these hold:

- the job was armed by `crosstalk run` (a manual `crosstalk wake` never re-arms) and the run did
  not use `--no-wake`;
- resume exited 2 (paused). Completed runs, errors (any other exit) and exceptions never re-arm;
- the checkpoint passes every eligibility check above again: no BLOCKED question, no interrupted or
  unverified write, no failed or unclear check, no failed review or missing ACK;
- no CLI has capacity now and a **known** reset lies strictly after the target that just fired
  (+2 min). Unknown or stale data is never a reset;
- no cancel was requested, and fewer than 2 re-arms have happened for this job.

Separately, a run arms at most 3 wakes of its own (`crosstalk status` shows `armed n/3`), and never
while another wake for the project is alive. A manual `crosstalk resume` while a wake waits changes
the checkpoint, so that wake refuses at fire time; the run does not arm a second timer next to it.
Arm again with `crosstalk wake` once it has ended.

## Capacity rules it shares with `crosstalk run`

- Percentages are the minimum of the 5-hour and weekly windows. Weekly limits count.
- Readings older than 10 minutes are **stale**, which means unknown. Unknown is never treated as
  a reset and never as healthy or low.
- A window at 10% left or less (the protect line), or a confirmed limit error, is out until its
  reset, even if the reading is old. A confirmed limit with no known reset counts as "out, reset
  unknown": the wake will not guess a time. Pass `--at`/`--wake-at` instead.
- Run policy: below 40% the lead conserves and delegates execution; a healthy secondary with more
  known capacity also takes small steps. At 15% or less the lead warns and hands over (exact ACK)
  only to a CLI with at least 40% known headroom. At 10% or less it is protected: no planning,
  review or execution call. A lead that handed over for capacity is kept in reserve until it is
  known healthy (> 15%, fresh) or its recorded reset passes. The secondary works until depleted.
  Lead changes are capped at 2 per run.

## Limits

- Local only. It needs the machine awake (or it catches up on wake, within `--expire`) and the
  usage data the viewer already reads. It cannot see quota you used elsewhere after arming.
- The job file is durable, the timer process is not: it is a detached process, not a system
  service, so a reboot or logout ends it. `crosstalk wake status` then shows it as not running;
  arm again.
- A run arms only when a reset time is known for at least one CLI. If both resets are unknown
  (no data, stale data, missing weekly window, confirmed limit without reset) it says
  `wake not armed` and leaves the checkpoint paused for you.
- If local data shows a CLI with capacity now (for example, the lead keeps its 40% reserve while
  the secondary is out), the inferred wake refuses. Use `crosstalk wake --at HH:MM` to schedule anyway.
- One wake per project. A second one is refused while the first is alive.
- Metadata lives next to the run checkpoint, outside the repository, private (0600):
  `wake.json`, `wake.lock`, `wake.cancel`, `wake.log`. The background process argv holds no goal,
  path or secret.
- Refused inside a coordinated run (`CROSSTALK_RUN_DEPTH`) or inside another wake job.
