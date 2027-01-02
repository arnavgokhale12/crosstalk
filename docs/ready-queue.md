# Ready queue (`scripts/ready_queue.py`)

Status: implemented and tested offline, December 18, 2026. Tests use a fake runner, a fake coordinator and a fake `claude` executable. No live agent call was made.

An opt-in, private queue of explicit local jobs. Each `tick` runs at most one job and then exits. `drain` keeps going until no job can start. There is no timer: run either one yourself or from your own scheduler. Nothing is read from Markdown.

```sh
Q=scripts/ready_queue.py
python3 $Q init
python3 $Q add --id scan --goal "List TODOs in src/" --cwd ~/code/app --ready                  # research (default)
python3 $Q add --id fix --type edit --goal "Fix the parser offset bug" --cwd ~/code/app \
        --check "python3 -m pytest -q tests/test_parser.py" --ready                           # trusted edit
python3 $Q tick --dry-run      # shows the exact argv; changes nothing
python3 $Q tick
python3 $Q drain               # run ready jobs one after another until none can start
python3 $Q status              # one action per job, the last tick and the next eligible time
python3 $Q adopt fix           # after you finished a stopped edit job's run with `crosstalk resume`
python3 $Q accept port         # accept a failed or uncertain direct worker's outcome so its follow-ups run
```

## Job types

| | `research` (default) | `edit` (explicit `--type edit`) |
|---|---|---|
| Runs | `claude -p` in plan mode, Read/Grep/Glob only, empty MCP config | `crosstalk run <goal> --project <cwd> --lead claude --direct --no-parallel --no-wake --check <argv>` |
| Project | any directory | must be listed **exactly** in `~/.config/crosstalk/trusted-executors` (owner-only file; no parent or child match). `CROSSTALK_CLAUDE_SKIP_PERMISSIONS` never grants trust |
| Check | none | required independent check argv, run by the coordinator without a shell after each write step |
| `done` when | exit 0 with a nonempty report | the checkpoint is `done`, saved the job's exact check, and every write step passed it |

Edit jobs:

- **Coordinated runner only.** The queue builds the argv, then checks the argv it is about to run independently: it must start the coordinator, match the job's goal, project and check, include `--lead claude --direct --no-wake`, and contain none of `--fresh`, `--continue-interrupted`, `--answer`, `--wake`, `--wake-at` or a permission bypass flag. The runner's working directory is the private queue directory, not the project.
- **Permission bypass** happens only inside the coordinator, for Claude write steps in a trusted project (`permissions.trusted_project`). The queue never passes the bypass flag and strips `CROSSTALK_CLAUDE_SKIP_PERMISSIONS` and `CROSSTALK_RUN_DEPTH` from the runner's environment. It sets `READY_QUEUE_WORKER=1`, so agents can't tick the queue. The coordinator sets `CROSSTALK_RUN_DEPTH=1` for its agents, so they can't start nested runs.
- **Locks and checkpoints.** A job is skipped while a live coordinated run (`lock`) or an armed wake (`wake.lock`) holds its project. It is also skipped when the project has an unfinished checkpoint that isn't this job's own capacity pause. Stale locks (dead pid) don't block.
- **No uncertain replays.** A crash, timeout or launch error makes a job `uncertain`. So does a checkpoint left interrupted, unverified, BLOCKED or not paused for capacity, as well as a finished run without a passing independent check. The queue never resumes those. Inspect the project and `crosstalk status` before you `requeue ID`. A requeued edit job starts a new run and never adopts the old checkpoint, so don't requeue one whose run you already finished: the new run can repeat completed edits.
- **Finishing a stopped run yourself.** When the planner or a step asked a question, answer it with `crosstalk resume --answer "..."`. Once that run is `done`, run `adopt ID`. It takes over only the run this job started (same `created_at`), only when it is done and no run or wake holds the project. Every write step must record that it passed exactly the job's check (the coordinator saves the command with each step's result, because `--check` can change between resumes), otherwise the job stays `uncertain`. The same rule applies to every edit job the queue marks `done`, and to the automatic check of a paused job's run finished outside the queue. Nothing is started or rerun. A `done` adoption releases the job's follow-ups. `pause ID` instead just releases the project without releasing follow-ups.
- **Capacity pauses.** When the coordinator pauses cleanly for capacity (passing `wake.check_checkpoint`), the job becomes `paused`, with `not_before` set to the known reset when the checkpoint records one. A later tick runs `crosstalk resume --project <cwd> --check <argv>` only if the checkpoint is still the job's own (same `created_at`) and still safe. If someone finished that run outside the queue, the next tick verifies the checkpoint instead of rerunning anything.

- **One writer.** Jobs run one at a time. An `uncertain` edit job also blocks other edit jobs in its project until you `requeue` it or `pause` it after review. The queue can't see an interactive session editing the same project unless you add it as a direct job, so don't approve edit jobs while one is.
- **Timeouts stop everything.** The worker runs in its own process group. On timeout the whole group is interrupted and then killed, so an agent can't keep editing after its job is marked `uncertain`.

## Direct workers

A direct job records a worker you already started outside the queue, so its end is reported and the jobs you approved after it can start.

```sh
python3 $Q add --id port --type direct --goal "Port the parser" --cwd ~/code/app \
        --pid 4242 --result ~/runs/port/result
python3 $Q add --id port-review --goal "Review the parser port" --cwd ~/code/app --dep port --ready
```

- **Only watched.** The queue never starts, signals, resumes or replays the worker, and `requeue` refuses it. The process id and start time are saved, so a reused id isn't mistaken for the worker. A process that can't be inspected stays `watching`.
- **Result.** Give each worker its own result file and have it write the file before it exits. The first word of the first nonblank line decides: `DONE` is `done`, `BLOCKED` or `FAILED` is `failed`. A missing, unchanged, linked, oversized or other file is `uncertain`. Nothing else in the file is used. Its text is never run, read for jobs or flags, or copied into an alert. `DONE` is the worker's own claim, so queue a review after it.
- **Alerts.** The new status is saved before the alert, so a crash can't lose it. A failed direct-worker alert is tried again on later drains, three times at most, and `status` shows when one wasn't delivered. If a drain dies between sending the alert and saving that, the alert can repeat. Return `False` from `notify` when sending failed. A `drain` without a `notify` callback, such as the command line one, leaves the alert for one that has it.
- **Next job.** After `done`, the alert names each pending job that depends on the worker: either it goes to Claude, or what blocks it. After `failed` or `uncertain`, it names the dependents that stay blocked. It ends with the next step for the whole queue (see [Completion messages](#completion-messages)). Jobs still need `--ready`, and quota rules still apply. Claude is the only agent the queue starts.
- **Acknowledged handoff.** A follow-up job is `offered` before launch. A research job must reply with the exact line `ACK: <job id>` and no `BLOCKED:` line, otherwise it ends `uncertain`. An edit job gets the handoff through `crosstalk run --note`, so its goal stays exactly as you wrote it. It is acknowledged only when the coordinator's checkpoint for that run holds a plan. An edit follow-up whose handoff text could exceed the coordinator's note limit is refused when you add it. A planner that refuses or asks a question leaves the handoff `offered`. `status` shows the state.
- **Same project.** Edit jobs for the same directory wait while the worker runs, and after a `failed` or `uncertain` end until you inspect it. `pause` the direct job to release the project only. `accept` it to release the project and let its follow-ups run.
- **Accepting a failed or uncertain outcome.** `accept ID` records that you inspected the worker and accept how it ended (`accepted_at`). Its follow-ups then count it as met, and each is told how the worker ended and that its changes may be partial or missing. The worker is never started again, and `accept` refuses a running or `done` worker. Only the identical directory counts for the project hold, not a parent or child folder.

## Completion messages

A completion message says what happened, what to do and what is next. A direct worker gets its own alert. Other jobs are reported together when the drain ends.

| Outcome | Wording | Meaning | What to do |
|---|---|---|---|
| Finished | `finished: review goes to claude` | the worker reported `DONE` and a follow-up can start | nothing |
| Finished, nothing to follow | `finished, no eligible follow-up: <reason>` | the worker reported `DONE`, but no dependent job exists, or it is unapproved or blocked | nothing is wrong with the worker; act on the reason if you want a follow-up |
| Finished, waiting for capacity | `finished, follow-up waiting for capacity: <reason>` | the worker reported `DONE`, but Claude's usage is too low or unknown for the follow-up | nothing; it can start later, even in the same drain once usage is refreshed |
| Blocked (`failed`) | `blocked, <note>` | the job ended and failed, or the worker reported `BLOCKED` or `FAILED` | inspect it, then `accept` or `pause` a direct worker, `adopt` an edit job whose run you finished, or `requeue` another job |
| Stalled (`uncertain`) | `stalled, result not confirmed, <note>` | the job ended or was interrupted without a result the queue can trust | inspect the result and the project first, then as above |
| Waiting for capacity (`paused`, `quota_wait`) | `e waiting for capacity until <time>` | a capacity pause or a confirmed Claude limit | nothing; drain again after that time |

The three `finished` wordings appear in direct-worker alerts. Another finished job reads `r done`.

A running worker is never called stalled, because the queue doesn't detect hangs. It stays `watching` until its process ends.

A direct-worker alert ends with one of these:

- `Next approved job: ID`: it is next and Claude has capacity.
- `Next approved job: ID fails: its folder is missing (...)`: it is next, but it will fail rather than start.
- `Next approved job: ID is checked against a run finished outside the queue; nothing is rerun`: a paused edit job whose run someone finished; the next tick checks it instead of starting anything, and it may still end `uncertain`.
- `Next approved job: ID, waits: <reason>`: it is next, but Claude's usage is too low or unknown.
- `Queue empty: no approved jobs left`: no approved work is left. Unapproved jobs may still be listed, as in `; not approved yet: later`.
- `` No approved job can start: queue blocked; see `status` ``: approved work or a running worker remains, but nothing can start. The state can also be `waiting` or `quota`.

The message at the end of a drain gives the state and its detail instead, such as `Queue empty: ...` or `Queue blocked: ...`. It adds the next approved job if there is one and the detail doesn't already name it.

Examples:

```text
port done: finished: port-review goes to claude. Next approved job: port-review
port uncertain: stalled, result not confirmed, worker ended without a result file. Inspect its result and the project. port-review blocked: port uncertain. `accept port` records that you accept this outcome and lets port-review run, told how it ended; `pause port` only releases the project. No approved job can start: queue blocked; see `status`
```

- **Informational only.** A message never approves, starts or retries a job. `drain` starts only jobs you approved, and uncertain work is never retried automatically.
- **No goal or result text.** Text from goals and worker results is never run or copied into a message. Messages use job ids, fixed wording and saved notes, cut to 200 characters each. An edit job's note can quote an agent, a step title or coordinator output, so alerts show only its fixed opening words. `status` shows the full note.
- **Job ends.** Each job's end is saved as an event in the same write as its new status. The drain's alert is built from those events, so a job finished by a drain or tick that died before reporting is announced by the next drain, once.
- **Fresh runs.** Each launch passes `crosstalk run --run-token <random id>`, saved with the job before launch and in the checkpoint by the coordinator. The job is matched only to the checkpoint carrying its token, never to another run with the same goal.
- **Resumes.** A paused edit job resumes with `crosstalk resume --expect-run <created_at>`. The coordinator also refuses when the checkpoint changed in any way while it waited for the project lock, so a second resume never overwrites the first one's answers or edits.
- **Adoption results.** `tick` and `drain` print `adopted: ID` only when the run passed verification. Otherwise they print `not adopted: ID` and exit 1. `tick --dry-run` says `would adopt`, `would fail` or `would mark uncertain`. A job that died before recording its run can be adopted by the exact launch token saved in its checkpoint.
- **Checkpoint writes.** A fresh `crosstalk run` refuses when a checkpoint appeared or changed while it waited for the project lock. Arming a wake, and recording a failed arm, also refuse a changed checkpoint instead of writing over it.
- **Late alerts.** An alert sent by a later drain than the one that saved it starts with `Delayed alert from HH:MM (it may be out of date; see \`status\`)`. The coordinator checks that identity again after taking the project lock and refuses a checkpoint that was replaced, and the queue then accepts only that exact run.
- **Delivery.** Every alert is saved in the queue's outbox in the same write as the change it reports, then sent with the queue lock held, so two drains can't send the same one. Each alert gets at most one attempt per drain and three in all. It is removed once delivered. When its third attempt fails (the callback returns `False` or raises) it moves to `undelivered` at once, and `status` says how many could not be delivered. A drain without a callback leaves alerts in the outbox for one that has it. A crash between sending and saving can repeat one alert. At most 50 are kept. A callback error never stops a drain. Because alerts are sent with the lock held, a callback that tries to change the queue is refused. Every job that fails or becomes `uncertain` during a drain gets advice in its alert, including one whose folder is missing and one adopted from a finished run.
- **Current state.** A drain recomputes its end state under the queue lock. A job approved or added meanwhile is run, never reported as `Queue empty`. After three such rechecks in one drain it ends as `ready`. Failing a job whose folder is missing, and checking a run finished outside the queue, need no Claude quota, so a quota wait never holds them up. Another process holding the queue lock ends the drain as `busy`.
- **Compatibility.** Existing queue files need no migration, and upgrading doesn't repeat an alert already sent.

## Drain

`drain` starts the next eligible job as soon as one finishes, up to 12 jobs. It always ends in a named state, saved in the queue and shown by `status`:

| State | Meaning | What to do |
|---|---|---|
| `empty` | no approved jobs left; unapproved ones, including paused edit jobs, are listed | add or approve work |
| `waiting` | a direct worker is still running; it is named | nothing |
| `blocked` | a job failed, is uncertain, or can't start (trust, lock, checkpoint, deps) | fix the named cause |
| `quota` | a known Claude limit or reserve; the reset time is shown when known | nothing, drain again after the reset |
| `quota_unknown` | usage is stale or missing | refresh usage |
| `busy` | another tick holds the queue | nothing |
| `ready` | the 12-job limit was reached (`ID is next; drain again`) | drain again |

- A research job that fails with Claude's 5-hour limit message, while usage confirms the limit, becomes `quota_wait`. It is retried once, two minutes after the reset. Edit jobs never take this path.
- A capacity pause with no known reset is looked at again after 15 minutes.
- A job left `running` by a crash becomes `uncertain` and is never replayed.
- Your scheduler can pass `refresh` and `notify` callbacks to `ready_queue.drain()`. `refresh` is called only when a job could start and usage is stale. `notify` is called when a job finishes or the state changes, not on every timer firing.

## Scheduling and status

- Blocked jobs (deps, untrusted project, locked project, unsafe or foreign checkpoint, waiting for a reset) are reported and skipped, and the tick moves on to the next ready job. Other projects keep moving.
- Dispatch needs a known, fresh 5-hour window above `--min-left` (default 10%) and a known, fresh weekly window above the same reserve. A reading without a capture time, or stamped in the future, is not fresh. Edit jobs always keep at least 10% of the 5-hour window, the reserve the coordinator protects, even with a lower `--min-left`.
- Every non-dry tick saves `last_tick` in the queue state: what ran or why it idled, blocked jobs, and `next_eligible_at`. That time is the known Claude reset (weekly when the weekly window is at or below the reserve, else the 5-hour one), or the earliest `not_before` of a paused job. When no time is known, it says `unknown` with the action to take. It never guesses.
- `status` prints one actionable line per job (for example `` not ready: `ready b` to allow it ``, `blocked: a coordinated run holds this project (pid 4242); waiting for it`, or `` ...; inspect, then `requeue fix` ``).
- The viewer headers show a waiting job as `eligible after <time>`, separately from the check interval; see [Next retry](../README.md#next-retry).

## Local summaries

With [automatic local routing](local-scout.md#automatic-routing-opt-in) on, a job that finishes as `done` gets a short summary from the local model, shown by `status` as `local summary, unverified`. It is made after the result is saved and can't change it. If the local model is unavailable or slow, the job simply has no summary. This adds at most 30 seconds to a tick and never calls a provider.

## Limits

- A tick holds the queue lock while its job runs (up to `--timeout`, default 1800 s), so ticks are serial and `add`, `ready`, `pause`, `requeue`, `adopt` and `accept` are refused until it ends.
- `tick --dry-run` changes no queue state (not even crash recovery, an invalid folder or an adoption it would make) and writes no file apart from the queue lock it takes, and leaves the queue folder's permissions as they are.
- Edit jobs always use Claude as the direct lead. Coordinator behavior inside the run (capacity, fallback, pauses) is the coordinator's. See the README section "Coordinated runs".
- A direct worker that ends while another job runs is reported when that job finishes.
