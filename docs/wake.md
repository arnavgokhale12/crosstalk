# Wake: resume a paused run later, once

`crosstalk wake` is an opt-in local timer. It waits on the OS clock, then runs
`crosstalk resume` **once** for one project. While it waits it makes no model calls, reads
nothing remote, polls no tokens and installs no service. It is not an AI and does not decide anything.

## Ways to arm it

```sh
# 1. Let the run arm it: if the run pauses for capacity, save the checkpoint and arm one wake
crosstalk run "add retry to the uploader" --wake

# 2. Schedule a goal for later, from scratch: saves a planning checkpoint, starts no agent now
crosstalk run "refactor the parser" --wake-at 23:30
crosstalk run "refactor the parser" --wake-at "2026-12-18 07:05"

# 3. Arm by hand for a run that is already paused
crosstalk wake                       # inferred from local quota data (5h and weekly)
crosstalk wake --at 23:30 --background
crosstalk wake --in 2h

# Look before you leap: nothing is written, nothing is armed
crosstalk run "refactor the parser" --wake-at 23:30 --dry-run
crosstalk run "add retry" --wake --dry-run
crosstalk wake --dry-run

# Inspect or stop
crosstalk wake status
crosstalk wake cancel
```

`--wake` also covers **starting** while both CLIs are out of capacity. Without `--wake` the run
refuses. With it, the goal is saved as a planning checkpoint, no agent is called, and the wake is
armed for the earliest known reset (+2 min). When the wake fires, planning starts and the lead is
chosen then, from the capacity at that moment (no transfer call is needed, since nobody has led yet).

`--wake` and `--wake-at` arm a **background** wake (a detached local process; see `wake status`).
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

It marks itself `fired` before calling resume, so it never fires twice and never retries.
If the resumed run pauses again, nothing re-arms it: a wake job does not arm another wake, and
`--wake` arms **at most once per run**. Arm again yourself if you want another attempt.

## Capacity rules it shares with `crosstalk run`

- Percentages are the minimum of the 5-hour and weekly windows. Weekly limits count.
- Readings older than 10 minutes are **stale**, which means unknown. Unknown is never treated as
  a reset and never as healthy or low.
- A window at 2% left or less, or a confirmed limit error, is out until its reset, even if the
  reading is old. A confirmed limit with no known reset counts as "out, reset unknown": the wake
  will not guess a time. Pass `--at`/`--wake-at` instead.
- Run policy: the lead conserves (keeps a 25% reserve before executing, stays lead down to 5%,
  hands over at 5% or less only to a CLI with known headroom, and its last 2% is protected). The
  secondary does substantial work until it is depleted. Reviews and lead transfers use only
  healthy capacity. Warnings appear at 5% and 2%.

## Limits

- Local only. It needs the machine awake (or it catches up on wake, within `--expire`) and the
  usage data the viewer already reads. It cannot see quota you used elsewhere after arming.
- `--wake` arms only when a reset time is known for at least one CLI. If both resets are unknown
  (no data, stale data, missing weekly window, confirmed limit without reset) it says
  `wake not armed` and leaves the checkpoint paused for you.
- If local data shows a CLI with capacity now (for example, the lead keeps its 25% reserve while
  the secondary is out), the inferred wake refuses. Use `crosstalk wake --at HH:MM` to schedule anyway.
- One wake per project. A second one is refused while the first is alive.
- Metadata lives next to the run checkpoint, outside the repository, private (0600):
  `wake.json`, `wake.lock`, `wake.cancel`, `wake.log`. The background process argv holds no goal,
  path or secret.
- Refused inside a coordinated run (`CROSSTALK_RUN_DEPTH`) or inside another wake job.
