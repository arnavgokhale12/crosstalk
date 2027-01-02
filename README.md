# crosstalk

**Follow Codex CLI, Claude Code and Antigravity scouts in one local terminal timeline.**

Run `crosstalk` to see each agent’s current turn, delegated work and remaining usage. The viewer reads local logs and makes zero model calls. For a new coordinated job, `crosstalk run` starts CLI calls that consume their respective quotas.

- [Five-hour history and session handoffs](#five-hour-history-and-session-handoffs) · Press **u** in the terminal or select **Windows** in the browser.
- [Roadmap and acceptance checks](ROADMAP.md) · Verification, recovery and the two-week field trial.
- [Implementation guide](docs/implementation.md) · Plan for M4–M10, separating built from planned work, plus guardrails and acceptance tests.
- [Performance and memory](docs/performance.md) · In one local benchmark on one Mac, the streaming reader's peak memory was 85 MiB against 1,079 MiB for the earlier whole-file reader; an unchanged refresh reads no Codex or Claude session-log bytes (tested).
- [Nine live trials](docs/pilot.md) · Parallel scheduling took 28.4% less time than serial execution across three lookups. Standalone Codex was fastest overall.
- [Parallel work and handoffs](#coordinated-runs-opt-in) · Independent research can run alongside an edit. Each dependent step waits for its inputs.
- [Local scout](docs/local-scout.md) · Opt-in text tasks on a local Ollama model. It did not pass its quality benchmark, so treat answers as drafts.
- [Waiting for a reset](docs/wake.md) · Automatic wake for eligible capacity pauses, manual schedules and cancellation.

![Codex on the left, crosstalk on the right, in one iTerm2 window](docs/side-by-side.png)

![crosstalk in an iTerm2 pane](docs/terminal.png)

<sub>Screenshots use the built-in demo conversation (`crosstalk --demo`), not real logs.</sub>

## Install

```sh
uv tool install https://github.com/arnavgokhale12/crosstalk/archive/refs/heads/main.zip
# or
pipx install https://github.com/arnavgokhale12/crosstalk/archive/refs/heads/main.zip
```

(These download a zip, so they work even where `git` isn't set up.)

Python 3.9+, no dependencies. macOS and Linux.

Before upgrading, stop any running Crosstalk process: coordinated runs and resumes, background wakes (`crosstalk wake cancel`) and the ready queue. Project locks changed to kernel locks, and an older and a newer version running at the same moment are not supported.

## Use

```sh
crosstalk               # live view in this terminal (great in an iTerm2 split next to Codex)
crosstalk web           # Codex and Claude in a browser tab, served on 127.0.0.1 only
crosstalk dump          # print the last few events and exit (--full for original text)
crosstalk --hours 3     # only the last 3 hours
crosstalk --demo        # try it with a made-up conversation, no logs needed
crosstalk doctor        # check CLIs, quota readings, status line and checkpoint (read-only)
```

Press `h` to filter the terminal to handoffs between agents.

![Only the Codex and Claude handoffs](docs/terminal-handoffs.png)

`crosstalk web` shows the same thing in a browser:

![crosstalk in the browser](docs/web.png)

Keys in the terminal view: `w` show or hide work steps (commands, edits, searches), `h` only agent handoffs, including Antigravity, `c` compact lines or full text, `j`/`k` or arrows to scroll, `g` jump to latest, `q` quit.

### Compact telemetry (default)

The terminal, browser and `dump` start in compact mode. Each completed agent turn becomes one line with the time, the agent and the outcome. The outcome comes only from report lines the agent wrote:

```text
10:32 PM • Claude turn ended · reported pass (agent-reported, not independently checked) — fixed parser
10:34 PM • Codex turn ended · replied, no verification reported — Looks fine to me.
10:35 PM ⏸ Codex turn ended · blocked: needs a credential
10:36 PM ↻ Crosstalk restarted executor prompt → Claude · Add regression tests
10:37 PM · Claude update — Next I'm writing the tests.
```

- A reply without `VERIFIED:`, `VERDICT:` or `BLOCKED:` reads `replied, no verification reported`. Compact lines never say a turn succeeded. `VERIFIED: pass` is labelled agent-reported. A pass that mentions failures, skips or an unclear result shows as not verified. Checks run by `crosstalk run` appear in `crosstalk status`.
- Prompts from `crosstalk run` and other scripts collapse to one `→` line, which names the role and step. A prompt resuming an interrupted step, carrying a review note or answering a `BLOCKED:` question is marked `↻ restarted`. The raw recovery text, including handoff evidence and rules, is hidden until you expand the line.
- Narration within a turn (Codex `commentary`, Claude text before a tool call) appears as a `· update` line, even when addressed to the other agent.
- Calls to the [local Qwen model](docs/local-scout.md#in-the-viewer) are one violet line each: who asked, how long it took and the outcome. The prompt and answer are never shown.
- These stay in full: what you typed, handoffs between agents and their final replies, Antigravity scout results, replies accepting a lead transfer (`ACK:`) and usage-limit notices.
- For the original text, press `c` in the terminal for all lines, click a line in the browser to expand it (it stays open across refreshes), clear **Compact telemetry** to expand everything, or run `crosstalk dump --full`. The logs are never changed.

## What it shows

| Label | Meaning |
|---|---|
| **You → Codex**, **You → Claude** | what you typed into either tool |
| **Codex → You**, **Claude → You** | their replies |
| **Codex → Claude** (handoff) | a headless Claude Code session that started within 3 minutes of Codex running `claude -p` |
| **Claude → Codex** (handoff) | Claude's messages inside that session, which Codex reads back |
| **Codex ↔ Antigravity**, **Claude ↔ Antigravity** | a scout assignment and the response to its requester in the terminal |
| **Claude → Codex** (typed) | a message sent into Codex that starts with `[from Claude]`, e.g. from a script that lets Claude ask Codex a question (change the marker with `CROSSTALK_FROM_CLAUDE`) |
| **Script → Claude** | a headless Claude session no Codex call explains (a cron job, another script) |
| **Script → Codex** | a `[crosstalk run]` prompt passed to Codex, never shown as typed by you |
| ▸ steps | each tool call, one line: commands, file edits, searches |
| ■ limit | Codex reported a usage limit |

Worker prompts contain the goal, user constraints, current step and direct dependency reports. A lead handoff also includes the plan. Original checkpoints and session logs remain available.

The Codex last input count includes cached tokens. It measures the most recent step and cannot predict how many calls remain. Active timers rotate descriptive words every 15 seconds.

The terminal header shows separate five-hour and weekly readings for Codex and Claude when available. Antigravity shows the Gemini weekly allowance exposed by its CLI. Its five-hour row reads `unavailable` when the CLI supplies no reading. This leaves the weekly balance intact.

A subtle highlight moves across active turns and scouts. Finished rows stay still. Run `CROSSTALK_REDUCED_MOTION=1 crosstalk` to keep all timers static between ordinary updates. A missing window is never estimated. The context count is a per-step measurement. It cannot tell you how much subscription capacity remains. A stale percentage is the last observation. A confirmed five-hour limit sets only that window to zero until reset.

For Claude usage, configure a Claude Code status line command using the Python interpreter that has Crosstalk installed. If you already have a status line, preserve it and pass a copy of its JSON input to the hook.

```sh
python -I -m crosstalk.usage statusline
```

`-I` keeps Python from importing code from the folder the hook runs in.

The hook caches quota metadata locally. Headless jobs can consume usage without refreshing it. Set `CROSSTALK_LEAD=claude` in the viewer environment if Claude usually leads your manual sessions.

The opt-in Mac helper `scripts/refresh_claude.py --cwd <trusted project> [--force]` refreshes a missing or stale five-hour reading. It opens a new, disposable Claude session with no tools or MCP servers and sends no prompt. It types `/usage`, presses Enter once, then Escape and exits. It does not wait for output to go quiet, because the intro animation can run indefinitely. Instead, it keeps an in-memory model of the visible terminal. The idle prompt must stay on screen for 2 seconds while other rows may keep animating. A prompt that is erased, overwritten, scrolled away or cleared stops counting at once, and one not redrawn within 1 second restarts the wait. The input row must then show exactly `/usage`, drawn after typing, before Enter, and the usage screen must settle briefly before Escape. Any trust, permission, login or onboarding text stops the helper before the next key, including right before Enter and Escape. An unrecognized screen times out without input. The helper never accepts trust, so `--cwd` must already be trusted. It reports success only if the cache was written after launch. A cooldown and a lock limit it to one attempt every 15 minutes. Terminal text is never saved. Nothing runs it automatically.

- Prerequisites: macOS, a logged-in `claude` on `PATH` (or pass `--claude <absolute path>`), the status line hook above, and a `--cwd` folder you already trusted in an interactive Claude session.
- Without `--force` it skips (exit 0) when the five-hour reading is fresh or there was no recent Claude activity. It also skips during the cooldown or while another refresh holds the lock, even with `--force`. Output is one line: `ok: five-hour refreshed`, `skip: <reason>` or `fail: <reason>`.
- Failures exit 1 and send no further keys: `startup-timeout`, `no-command-echo`, `no-usage-screen`, `blocked-screen`, `exited-early`, `cache-not-refreshed` or a missing executable. Bad `--cwd` exits 2. State and the lock live next to the usage cache (`refresh-claude.json`, `refresh-claude.lock`) and record only times, the result and its own session IDs.
- Success means the five-hour cache entry is valid and was written after launch. Check that before relying on it. A manual `--force` run in a trusted project printed `ok: five-hour refreshed` on December 17 and left no child process.

### Next retry

The terminal header and the browser header show when paused or waiting work may continue: the agent, a local clock time with a countdown, the reason and the task ID. For example:

```
Next retry  Claude eligible after 4:20 PM · in 1h 05m · one research retry after the Claude reset · scan · queue checks every 3m · last 1m ago
```

Three different times can appear:

- **`wakes 4:20 PM`** is a [wake](docs/wake.md): a local timer that is running now and whose saved checkpoint is unchanged. At that time it rechecks capacity and the checkpoint, and it may still refuse.
- **`eligible after 4:20 PM`** is the earliest time the [ready queue](docs/ready-queue.md) may retry a job. Nothing is booked for that moment. The job still needs a queue check and fresh capacity. Once the time passes, the line reads `eligible now, waiting for the next queue check`. If the reset is unknown, it says `queue looks again after` or `time unknown`.
- **`queue checks every 3m`** is only how often the queue looks for work. It is not a retry time, and no next check is predicted.

| Text | Meaning |
|---|---|
| `none pending` | the saved state holds no retry |
| `queue checks off` | no enabled check schedule was found; a waiting queue job stays put until checks run again |
| `queue checks stopped` | a schedule exists, but no recent check was recorded (three intervals, at least 10 minutes) |
| `queue busy with a job` | a job is running, so the next check waits for it |
| `unknown · queue state unreadable` | the queue file could not be read, so a retry may exist |
| `! armed wake …` | a wake is recorded but its process is gone, it expired, its run changed or it could not be verified; it is not counted as a retry. Check `crosstalk wake status` |
| `retry status offline` | browser only: the page cannot reach `crosstalk web` |

With no queue and no wake records, there is no line. An agent is named only when a retry is assigned to it. Today wakes belong to Codex or Claude and queue retries to Claude, so Antigravity and Qwen normally show none. Qwen shows local activity only: it runs on your machine and has no quota.

Narrow windows drop the check interval, reason and task ID first. The terminal adds one `Also` row for the next other agent, and a short pane drops these rows. The browser lists every assigned agent.

The line reads saved local files only. It polls no provider and changes no scheduler, queue or wake. Its evidence has limits: the LaunchAgent file (`~/Library/LaunchAgents/local.crosstalk.ready-queue.plist`) shows that an interval is configured, not that `launchd` loaded it. For a wake, a live process ID that matches its lock file is the evidence that the timer is running.

## Check your setup

```sh
crosstalk doctor                  # text report for the current directory
crosstalk doctor --project DIR    # check another project
crosstalk doctor --json           # one JSON object
crosstalk doctor --probe          # also run `agy usage --json` once
```

`doctor` writes nothing. Without `--probe` it starts no process and uses no network. `--probe` queries Antigravity's quota through its CLI and never sends a prompt.

- **CLIs**: the path of `codex`, `claude` and `agy`, or `missing`. `CROSSTALK_CODEX_BIN` and `CROSSTALK_CLAUDE_BIN` are respected.
- **Quota windows**: each is `ok`, `stale` (older than 10 minutes), `expired` (its reset has passed), `exhausted`, `malformed` or `absent`, with its age and source. Antigravity reads `unknown` until you use `--probe`. Nothing is estimated.
- **Claude status line**: which user or project settings file sets it, and whether a different command keeps quota readings from being cached. Only the command name is shown, never its arguments or other settings. Doctor can't see inside a wrapper script, so it warns even if yours passes the data on. Managed settings are not checked.
- **Workflow files**: whether the run checkpoint and `HANDOFF.md` can be read. Having neither is normal. Their contents are never shown.

Exit code 0 means no problems, 1 means warnings and 2 means failures. Failures are a missing `codex` or `claude`, an unreadable or malformed checkpoint or `HANDOFF.md`, and an unusable project directory, checkpoint location or environment setting. Other problems, including a missing `agy`, are warnings. The report includes local CLI paths, so check it before sharing.

## How it works

Both tools already keep local logs. `crosstalk` only reads them:

- Codex CLI: `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` (respects `CODEX_HOME`)
- Claude Code: `~/.claude/projects/<project>/<session>.jsonl` (respects `CLAUDE_CONFIG_DIR`)

The viewer leaves those logs intact and never calls either agent. `crosstalk web` listens on `127.0.0.1` only. Your logs contain your conversations, so don't screenshot or share the view without checking what's in it.

## Antigravity scout

For a quick second opinion on a small input, use the Antigravity CLI (`agy`) directly through Crosstalk. This role skips the coordinator, planner and reviewer. It spends Antigravity quota only. A missing CLI, timeout, denied tool request or invalid answer stops the job.

```sh
crosstalk scout "Summarize the timing tradeoff in two sentences" --file docs/pilot.md
crosstalk scout "Group these non-sensitive errors by likely cause" --file sample.txt --dry-run
crosstalk scout --status
```

Supply a task and optionally one UTF-8 file of at most 32 KiB under the current directory. Hidden paths, symlinks and parent traversal are rejected. The default timeout is 120 seconds. Choose 1–600 seconds with `--timeout`. The terminal shows the most recent Crosstalk scout status on this machine. A single scout can run at a time. The dot and bottom timer track Antigravity scout jobs launched by Crosstalk. A completed or failed job stays visible for two minutes with its final duration. A fallback shows the provider that handled it. Separate interactive Antigravity chats do not change it.

For ordinary scouts, Crosstalk sends the task and optional text to Antigravity over stdin. It runs `agy` in plan mode with `--sandbox` inside a temporary directory and instructs it to avoid tools. These precautions cannot guarantee isolation. Use only data you can share with that provider. Antigravity may keep its own history. The local Crosstalk status file contains the process ID, times, state and, for cascades, the selected provider. The viewer reads it at most once per second. The interactive header also checks the Gemini weekly allowance with `agy usage --json` every five minutes. The viewer never launches a model.

### Reading scout handoffs

When a CLI runs `crosstalk scout`, the terminal shows the request and reply with their direction. A direct shell request is attributed to You. Use `--requester codex`, `--requester claude` or `--requester you` to override detection. The lead option controls fallback order separately. Use `--label "Check mobile layout"` for a short public task description.

The viewer reads a separate, owner-only local cache of the last eight scout jobs. It shows up to six hours of history and clips long answers. Treat labels and answers as visible to anyone viewing the terminal. Set `CROSSTALK_SCOUT_HISTORY=0` for both the caller and viewer to disable recording and display. The web feed stays separate.

### Acting secondary

When the usual secondary reaches a confirmed limit and Antigravity has a current positive quota, the terminal labels Antigravity as secondary. The lead can delegate sandboxed checks directly.

```sh
crosstalk scout --workspace --label "Offline checks" "Run python3 -m unittest discover -s tests and report failures"
```

This explicit mode gives Antigravity tool access in the current directory with its sandbox and auto mode. Only use it in a workspace you can share. It never cascades. Ordinary text scouts keep their isolated plan mode. Standalone `agy` sessions outside Crosstalk are not tracked. The coordinated patch executor still uses Codex and Claude.

### Prioritize the third CLI

Use `crosstalk scout --cascade --lead codex "Summarize this" --file example.txt` only for inputs you can share with all three providers. Set `--lead claude` to reverse the primary and secondary. The default primary for this command is Codex.

1. Try Antigravity first. Skip it if missing or if its weekly quota reports zero with a future reset. Unknown usage still gives it the first attempt.
2. When skipped, try the secondary while it has capacity. An unconfirmed failure stops the request.
3. Use the primary only when both recent readings show at least 40% left. A new invocation checks availability again. A failed scout request is never replayed in the same invocation.

With [automatic local routing](docs/local-scout.md#automatic-routing-opt-in) turned on, short summaries, classification and extraction try the local model before step 1. It is off by default. `--no-local` skips it for one task, and `crosstalk scout --routes` shows the counts.

The cascade handles supplied text only. It does not change routing for edits, share a terminal session, or wait to exhaust a quota before starting independent work.

### Continue without another prompt

A coordinated run dispatches ready steps until it finishes or needs help. When a step reports a blocker, independent steps can continue. Dependent work waits for an answer. Check `crosstalk status` and use `crosstalk resume --answer "…"` to resolve the blocker. An eligible capacity pause with a known reset arms a local wake automatically (`--no-wake` turns it off). The viewer cannot turn a roadmap into authorized work or restart an idle chat.

## Working with both agents

From a trusted project directory, preview the routing decision before starting a job. Neither CLI needs to be open in another window. The coordinator launches its own processes.

```sh
crosstalk run "Check the import path and update the parser tests" --dry-run
crosstalk run "Check the import path and update the parser tests" --lead codex
crosstalk status
crosstalk resume --answer "Support both file formats"
```

## Coordinated runs (opt-in)

1. **Plan.** The lead proposes up to eight steps. Each declares its size, whether it writes, and the earlier step IDs it needs. Missing dependencies default to the previous step. An invalid plan pauses.
2. **Schedule.** Each agent can take one call at a time. Independent read-only tasks may overlap each other or one writer. Only one step writes at once. Dependent steps receive earlier answers. `crosstalk status` explains waits. Use `--no-parallel` for serial calls or `--direct` to keep the work with the lead.
3. **Route.** Choose `--lead codex`, `--lead claude` or `--lead auto`. Auto compares remaining capacity using both windows, favoring Codex on a tie. The coordinator checks before dispatch. A transfer requires an exact `ACK: lead` line. Each run permits up to two fallback transfers and two returns.
4. **Conserve capacity.** Below 40% the lead delegates execution. When both readings are fresh and the healthy secondary has more left than the lead, the secondary also takes small steps, and a busy secondary never pulls a weaker lead into parallel reads. At 15% the terminal warns and the lead hands over, with an exact ACK, only to a CLI with at least 40% known headroom. At 10% the lead is protected: no planning, review or execution. A lead that handed over for capacity stays in reserve until fresh data shows it healthy or its recorded reset passes. Lead changes are capped at two per run. A secondary can keep working until its capacity hits zero. Unknown readings never count as healthy or low. `--direct` opts out of delegation. Only coordinated jobs can manage dispatch. An in-flight request can still reach a limit. The viewer cannot intercept commands typed directly into another CLI.
5. **Verify.** Research needs a summary. Edits also need a verification report. A lead reviews delegated changes in the working tree and can request one revision. Review does not automatically roll back edits.

### Structured output (opt-in)

`crosstalk run "…" --structured` runs `claude -p --output-format json` and `codex exec --json` (still with `-o` for the final message). Only the final answer is checked for `SUMMARY`/`VERIFIED`. Progress events never count. Valid provider session IDs are saved for each step in the private checkpoint and shown by `crosstalk status`. Raw events aren't stored. Malformed Claude JSON pauses the step, and malformed Codex events mean no ID is recorded. Resume keeps the mode. See the [implementation guide](docs/implementation.md#m4--structured-provider-events-and-durable-session-ids).

### Checking an edit

See [verification and provider limits](docs/verification.md) for the response format and recovery rules.

Choose a command you trust to run in the project. For example, in a Python project with a unittest suite under `tests/`, preview the plan first.

```sh
crosstalk run "Fix the parser regression" --check "python3 -m unittest discover -s tests" --dry-run
```

Remove `--dry-run` to start. After a write reports a pass, Crosstalk runs your check before accepting the step. `crosstalk status` distinguishes a result reported by an agent from the exit status of the command you selected. Without a check, a positive result is self-reported. A missing, unclear or negative report pauses the run.

If the selected check fails, inspect the changes, fix the issue and use `crosstalk resume` to recheck the existing edit. To see full output, run the check yourself. Keep secrets out of the command arguments because they appear in the private checkpoint. Use only trusted projects and commands, especially for unattended jobs.


### Returning after a usage reset

Choose a preferred lead with `--lead codex` or `--lead claude`. If the other CLI takes over, the coordinator remembers the preferred lead and checks again between steps when no work is in flight. With fresh readings it requires at least 40% left in both windows. The returning CLI must acknowledge the saved handoff before ownership changes. Use `--no-return` to stay with the replacement. Automatic selection (`--lead auto`) has no preferred lead.

If a known reset passes and readings are missing, the coordinator can send one read-only acknowledgment request per reset, at most twice per run. This uses provider capacity. A known low window prevents that probe. A failed request leaves the current lead in charge. Check `crosstalk status` for the decision and `crosstalk report` for the [run summary](docs/report.md).

The terminal viewer watches locally. After seeing a low reading, it can show that a reset passed while awaiting data or that both windows are fresh and above the 15% warning threshold. This banner does not transfer ownership or start a CLI. An interactive session still needs a user turn to resume. Save the task checkpoint before the context fills, even if usage looks healthy.

### Waking a paused run

A coordinated run that pauses for capacity with pending safe work and a known reset arms a background wake by default. At the reset plus two minutes the timer rechecks capacity and the checkpoint, then resumes once. If that run pauses again for capacity with a later known reset, the same timer re-arms itself (at most twice). It never re-arms after a question, a partial or unverified edit, an error or a changed checkpoint, and an unknown reset is never guessed. Use `--no-wake` to opt out. Use `--wake-at` to queue a specific task for a local time. The timer uses the computer’s clock and makes no model calls while waiting. It is a detached process, not a system service, so a reboot or logout ends it. Check `crosstalk wake status` to confirm that a timer was actually armed. See [wake](docs/wake.md).

```sh
crosstalk run "Review the parser and update its tests" --lead codex
crosstalk wake status
crosstalk wake cancel
```

For a separate job in a trusted project directory, pick one goal and try a dry run first.

```sh
crosstalk run "Compare saved job listings with my resume. Draft a shortlist only." --wake-at 08:00 --dry-run
```

Other useful goals include summarizing project notes, checking a local price history for unusual moves, or ranking leads from a supplied CSV. State which files to use and what to produce. A queued job runs only once. The timer does not restore an interactive chat, submit applications, send outreach or supply market data. Agents launched by a job retain their configured tool access.

### Pauses and recovery

- **Quota failure before any file changed**: that CLI is blocked for the run (until its reset when known), and the step falls back once to the other CLI. A confirmed 5-hour limit ("You've hit your 5-hour limit · resets 10:50pm (America/Chicago)") is also recorded through `usage.mark_exhausted` with that reset time, or with none if the message gives no reliable time. Weekly status is never inferred from it.
- **`BLOCKED:` from a step that changed nothing**: independent steps keep running, then the run pauses. `crosstalk resume --answer "..."` passes the answer to the blocked step. Without a blocked step, the answer goes into every prompt. Each answer is kept in order with the question it answers, so a second answer adds to the first instead of replacing it. `crosstalk run --note "..."` adds context to every prompt without changing the goal (the ready queue uses it for handoffs). A note over 8,000 characters is refused. The newest answer is never shortened. Earlier answers claim the prompt budget before the note, newest first, so the oldest are the first left out, with a notice.
- **Any other failure while calls are running**: no new work starts. The run waits for the running calls, records their results, then pauses.
- **Quota failure, timeout or crash after files changed**: the step is marked `interrupted` and the run pauses. It is never retried blindly. Inspect the tree, then run `crosstalk resume --continue-interrupted`.
- **Other errors, `BLOCKED:` after file changes, unusable plans, unclear verdicts and missing ACKs**: the run pauses with a reason and a next step.

The coordinator supplies prompts over standard input in the project directory. Codex uses its workspace sandbox. Claude uses plan mode for reading and accepts file edits during execution. Check the permissions of your local tools before unattended work.

For trusted local write jobs, Claude’s edit mode can be replaced with `--dangerously-skip-permissions`. This allows commands without confirmation, including commands outside the checkout. Only the trust file turns it on: list exact absolute project roots, one per line, in a user-owned `~/.config/crosstalk/trusted-executors` file with mode 0600. Child directories do not inherit trust. Remove a line to revoke it for future calls. Setting `CROSSTALK_CLAUDE_SKIP_PERMISSIONS=0` turns it off for one run or resume; the variable can never turn it on, and it is never passed to agents or to a background wake. Planning and review remain read-only. Keep untrusted projects off this list.

```
claude -p --permission-mode plan|acceptEdits --output-format text
codex exec --sandbox read-only|workspace-write -C <project> --color never -o <tmp> -
```

- At most one call per CLI (two in total), at most one writing step, and one run per project (lock file). Agents get `CROSSTALK_RUN_DEPTH=1` and cannot start a nested run.
- The checkpoint is stored in `${CROSSTALK_STATE_DIR:-${XDG_STATE_HOME:-~/.local/state}/crosstalk}/runs/<project>-<hash>/state.json`. Writes are atomic, the file is 0600 in a 0700 directory, and it sits outside the repo. It holds the goal, lead and owner, steps with bounded summaries and verification notes, the next action, the last 40 decisions and the sizes of the last 64 calls. It never stores transcripts. `--fresh` archives an unfinished run and starts over.
- Environment overrides: `CROSSTALK_CODEX_BIN`, `CROSSTALK_CLAUDE_BIN`, `CROSSTALK_STEP_TIMEOUT` (seconds, default 3600) and `CROSSTALK_HANDOFF_CHARS` (default 12000, minimum 3000).
- Each call is a fresh CLI process. The variable part of its prompt (user note, answer, review notes or resume evidence, dependency reports, plan) stays within `CROSSTALK_HANDOFF_CHARS` characters. The goal, current step, instructions and check line are never trimmed to fit and don't count. If anything is shortened or left out, the prompt and the run log say so.
- The checkpoint records prompt sizes for the last 64 calls, never prompt text, and `crosstalk status` shows the latest six. Input tokens appear only when the provider reports them with `--structured`; otherwise they are `unknown`. See [docs/context.md](docs/context.md).

### Ready queue (opt-in)

`scripts/ready_queue.py` runs one explicit job per `tick`, or every ready job in turn with `drain`. It supports read-only research jobs, trusted local edit jobs (`--type edit`) and watching a worker you already started yourself (`--type direct`), so its completion is reported and approved follow-up jobs start. Edit jobs always go through `crosstalk run` with your independent `--check`, respect project locks and checkpoints, never replay uncertain work, and record the next eligible time. `drain` says whether it stopped because the queue is empty, waiting for a direct worker, blocked or out of quota. See [docs/ready-queue.md](docs/ready-queue.md).

### Limits

- Role rules (read-only, no delegation) are enforced only by the CLI permission modes and the depth guard. Nothing inspects what the agents actually do.
- Quota detection uses provider message patterns and command outcomes. A generic HTTP 429 alone does not trigger a transfer. Provider wording can change.
- Partial writes are detected from file sizes and mtimes, skipping `.git`, `node_modules`, virtualenvs and caches.
- Codex refuses to run outside a git repository, and crosstalk does not override that.
- Log formats and error messages can change. Quota readings may lag while the CLIs are running.

## Files and environment

Crosstalk reads the agents' session logs and keeps its own files outside your project by default. A path override that points into the project is used as given, except that run checkpoints refuse a location inside the project and the ready queue refuses one inside the Crosstalk checkout or a job's folder. Coordinated write steps change project files, as their task asks.

The state root is `$CROSSTALK_STATE_DIR` if set (used as given, with no `crosstalk` folder added), else `${XDG_STATE_HOME:-~/.local/state}/crosstalk`. The cache dir is `${XDG_CACHE_HOME:-~/.cache}/crosstalk`. Lock files sit next to the files they protect.

| What | Where | Written by |
| --- | --- | --- |
| Run checkpoints | `<state root>/runs/<project-id>/`: `state.json`, archived `state.<time>.json`, and for a wake `wake.json` and `wake.log` | `crosstalk run`, `resume`, `wake` |
| Five-hour history and session notes | `<state root>/windows.json`: quota readings, goals, focus, handoffs and their evidence. An unreadable file is moved aside as `windows.json.bad-<time>`; the newest three are kept | terminal and browser viewers, `crosstalk windows` |
| Ready queue | `$READY_QUEUE_DIR`, else `$CROSSTALK_STATE_DIR/ready-queue`, else `${XDG_STATE_HOME:-~/.local/state}/crosstalk/ready-queue`: `queue.json` and `reports/`, which hold job output | `scripts/ready_queue.py` |
| Claude quota snapshot | `$CROSSTALK_CLAUDE_USAGE`, else `<cache dir>/claude-usage.json` | the Claude status line hook |
| Exhausted-agent markers | `$CROSSTALK_USAGE_DIR`, else the folder of the Claude snapshot: `exhausted-<agent>.json` (and `refresh-claude.json` from the optional refresh script) | coordinated runs |
| Scout and local model | `<cache dir>`: `scout.json`, `scout-history.json`, `local-activity.json`, `local-routes.json` | `crosstalk scout`, the local model |
| Trust file | `~/.config/crosstalk/trusted-executors` (owner-only, outside the project) | you |

Read only: `$CODEX_HOME` (default `~/.codex`) and `$CLAUDE_CONFIG_DIR` (default `~/.claude`) session logs.

| Variable | Default | Effect |
| --- | --- | --- |
| `CROSSTALK_STATE_DIR` | XDG state dir | the state root above |
| `READY_QUEUE_DIR` | see above | the ready queue folder |
| `CROSSTALK_CLAUDE_USAGE` | cache dir file | Claude quota snapshot path |
| `CROSSTALK_USAGE_DIR` | folder of the Claude snapshot | exhausted-agent markers |
| `CROSSTALK_USAGE_FRESH_SECS` | 600 | coordinated runs treat older quota readings as unknown, except that a confirmed exhaustion, or an old reading of 0% left with its reset still ahead, still counts as exhausted until that reset |
| `CROSSTALK_STEP_TIMEOUT` | 3600 | seconds for an ordinary agent call in a run |
| `CROSSTALK_PROBE_TIMEOUT` | 300 | seconds for the call that checks whether the preferred lead can take a run back |
| `CROSSTALK_HANDOFF_CHARS` | 12000 (at least 3000) | budget for the variable part of each step's prompt; the newest answer is never trimmed |
| `CROSSTALK_STALE_AFTER` | 900 | seconds before an open turn counts as stale in the viewer |
| `CROSSTALK_LEAD` | codex | lead the terminal viewer shows when no run is active |
| `CROSSTALK_FROM_CLAUDE` | `[from Claude]` | comma-separated prefixes that mark a Codex prompt as Claude's |
| `CROSSTALK_REDUCED_MOTION` | off | `1` turns off the TUI shimmer |
| `CROSSTALK_CLAUDE_SKIP_PERMISSIONS` | unset | `0` turns the trust file off for that command only (background wakes and queue workers do not inherit it; remove the project from the trust file to turn it off everywhere). It can never turn it on |
| `CROSSTALK_LOCAL_PORT` | 11434 | Ollama port for the local scout |
| `CROSSTALK_LOCAL_AUTO` | off | `1` lets `scout --cascade` try the local model first for short summaries, classification and extraction, and lets the ready queue summarize eligible finished job output locally; `0` turns it off even if the owner-only `~/.config/crosstalk/local-auto` says `on` |
| `CROSSTALK_SCOUT_HISTORY` | on | `0` records no new scout history; existing history stays until you delete `scout-history.json` |
| `CROSSTALK_WAKE_TICK` | 10 | seconds between wake clock checks |
| `CROSSTALK_CLAUDE_BIN`, `CROSSTALK_CODEX_BIN` | `claude`, `codex` | the binaries coordinated runs and the cascade call; the Claude one is also used by the ready queue |
| `CROSSTALK_RUN_DEPTH` | set by runs | marks a delegated agent; blocks nested runs, cascades and local model calls |

Crosstalk also sets internal markers for its own processes (`READY_QUEUE_WORKER`, `CROSSTALK_WAKE`, `CROSSTALK_WAKE_JOB`, `CROSSTALK_WAKE_LOCK_FD`). Don't set them yourself.

## Privacy and uninstall

- The viewers make no model calls. The terminal viewer runs `agy usage --json` every five minutes when `agy` is installed and keeps the result in memory. The terminal and browser viewers record quota readings in `windows.json`.
- To uninstall:
  1. In each project with an armed wake, run `crosstalk wake cancel` (add `--project DIR` from elsewhere). This stops a wake that has not fired; a run it already resumed keeps going. Before deleting state, check that `crosstalk wake status` shows no wake waiting (a waiting wake can miss its cancel if the state is deleted first), and let any running `crosstalk run` or resumed run finish, or stop it: a live run writes its checkpoint again.
  2. If you set up the ready-queue LaunchAgent at the path the viewer checks, unload it with `launchctl bootout gui/$(id -u) ~/Library/LaunchAgents/local.crosstalk.ready-queue.plist` and delete the file. If you added the Claude status line hook, remove it from your Claude Code settings.
  3. Run `uv tool uninstall crosstalk-agents` (or `pipx uninstall crosstalk-agents`).
  4. Delete `${XDG_STATE_HOME:-~/.local/state}/crosstalk`, `${XDG_CACHE_HOME:-~/.cache}/crosstalk` and `~/.config/crosstalk`. If you set `CROSSTALK_STATE_DIR`, `READY_QUEUE_DIR`, `CROSSTALK_USAGE_DIR` or `CROSSTALK_CLAUDE_USAGE`, delete only Crosstalk's files there (listed above), not the whole folder.

## License

MIT

### Five-hour history and session handoffs

Press **u** in the terminal to open the report. Use **j/k** to scroll and **u** or **Esc** to return. In `crosstalk web`, choose **Windows** or bookmark `http://127.0.0.1:8765/#windows` (substitute your port if needed). The browser is read-only.

```sh
crosstalk windows --goal "Verify the new parser" --focus "Handle offset resets"
crosstalk windows --done "Verified the parser" --handoff "Run the rollover test before merging"
crosstalk windows --json
```

Keep a viewer running to sample local usage. Each provider has its own reset time. An old observation can be the last available evidence, especially overnight. A missed reading stays unknown. A weekly reading cannot supply a five-hour value. Five hours divides into a day 4.8 times on average with continuous activity. Idle periods and different reset schedules make the actual number of windows vary.

Session summaries group work across providers. They use local checkpoints and scout records. A direct conversation outside the coordinator can use quota without producing recorded steps. Include a brief handoff for that work. Notes are private to the local account and visible to people viewing the dashboard. The summary itself makes no model calls.
