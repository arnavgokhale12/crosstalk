# Handoff checkpoint

- Codex reviewed the integration. Claude implemented the scheduler, usage tracking, timer and terminal warning.
- 210 offline tests passed using simulated agent processes. The installed CLI also passed a dry run and a detached timer check covering cancellation and a one-time resume with local stand-ins.
- No live two-provider handoff was exercised. A real run consumes provider capacity and depends on local CLI permissions.
- The viewer was restarted once after verification. No restart or scheduled work remains pending.

## Product review with Claude · 2026-12-16

Codex led the review. Claude challenged starting with a successful demo. We agreed to test interrupted work before comparing costs. These are planned changes, based on code review only.

1. Verify completion and classify failures. Reproduce a lead reporting failed tests in a nonempty VERIFIED field, an unrelated HTTP 429, and explicit provider limits on both zero and nonzero exits. Show agent-reported results separately from checks Crosstalk runs. Only run checks explicitly chosen by the user in a trusted project. Record the command and exit status. A failed required check must prevent completion.
2. Prove safe recovery in a disposable worktree. Inject a limit before and after edits, and simulate an unrelated edit. Retry only when safe. Pause on uncertain changes without assigning blame. Preserve completed steps, files touched, checks and next action. Exercise a real two-CLI handoff on a tests-only task with no automatic merge.
3. Compare matched tasks against a single CLI. Track success, elapsed time, available per-provider token counts, repeated work and human interventions. Keep missing usage unknown.

Next owner proposed for implementation is Claude. Codex reviews the failure cases. No run or timer was started during this meeting.

## M1 passed offline · December 16, 2026

- Claude implemented verification and provider limit detection. Codex reviewed the completion paths and installed the two changed modules locally. No viewer restart.
- 233 tests passed on Python 3.11 using offline fixtures. The installed CLI dry run showed the selected check and did not start agents. No Python 3.9 or live two-provider validation.
- Next milestone in [ROADMAP.md](ROADMAP.md) is [M2 recovery](docs/recovery-rehearsal.md). Begin with controlled interruptions in a disposable worktree. No active timer or unattended run was created.

## M2 live checkpoint · December 16
Codex to Claude under a simulated quota drop transferred once. The marker crossed correctly. Only tests/test_handoff_live.py was created in the disposable worktree. Claude could not run the check and reported unclear. Crosstalk paused correctly. After inspection, resume --check ran the independent check, exit 0, without a second write. Assisted recovery. Reverse direction underway. Claude owns remaining implementation.

## M2 result and M3 queue · December 16

- Both live directions carried a marker through exactly one acknowledged transfer, with a simulated quota drop and no duplicate edits. Claude to Codex passed unattended. Codex to Claude required resume with an independent check. See docs/recovery-rehearsal.md. The installed coordinator now includes M2 file evidence. All 242 offline tests passed before M3.
- M3 report code is present in the source tree only. Both rehearsal checkpoints rendered. Older checkpoints without file evidence incorrectly showed zero changes. Claude reached a genuine limit before final verification.
- A one-time local wake was armed and confirmed for 03:55 Central December 16 to finish report verification with Claude only. Check crosstalk wake status and crosstalk status before any duplicate work. Check output and test results before installing the report. The comparison pilot is pending. No public changes.

## December 16 · Preferred lead recovery and M3 report verification

- Codex reviewed and installed the local update. Claude implemented and tested it. New coordinated runs with an explicit lead can return at a safe checkpoint after acknowledgment. Both directions passed offline tests and installed dry runs. A real reset and return remains unobserved. The viewer restarted once and only observes. See README for --wake and --no-return.
- Two of three overnight jobs finished unattended. The report job paused for tool permissions. After inspection, report test fixes and isolation of fake CLI paths, Claude finished the existing checkpoint. All 315 tests passed and the coordinator independently verified exit 0. Both older rehearsal reports show unknown for missing file evidence.
- Next work is the M3 matched comparison. Preserve failures and distinguish fallback transfers from returns when counting handoffs. No token savings claim yet. No new timer, push or deployment.

## M3 pilot complete · December 16
All nine runs passed, with complete usage data. See [results](docs/pilot.md). Single-agent lookup was fastest overall. Parallel scheduling saved 28.4% against the serial pair. Keep short lookups with one provider. The live data predates the stricter harness failure checks. Offline self-check passed after those changes.

## Antigravity scout · December 16
Installed the standalone scout locally and verified the terminal status after one reload. A live scout read docs/pilot.md and identified the correct fastest mode and time. The offline suite passed 319 tests with temporary directory and child process cleanup warnings. Both flagged processes had exited on inspection. No fallback or automatic routing for this role. Next review the failure and cleanup paths before broader field trials.

## Primary reserve checkpoint
Codex reached 4% at 18:04 Central. Claude owns the Antigravity header and usage reader. Codex added opt-in scout cascade, docs, continuation rules and regression cases. Verification continued in the same session after the reset.

## Scout priority and continuity
The installed terminal shows Antigravity in the agent list and its weekly quota on a fifth row. A live cascade read the public pilot through Antigravity. The secondary and primary paths passed offline tests. All 333 tests passed including independent progress while blocked. Reloaded the viewer once. The continuation rule covers approved work. New independent jobs outside a coordinated run still need dispatch. Standalone scout remains Antigravity-only unless --cascade is specified.

## Scout timer
The terminal now pins an active scout alongside Codex and Claude and retains the finished duration for two minutes. A live CSS review showed Antigravity running at six seconds and done in 21 seconds. All 353 offline tests passed. The installed viewer was reloaded once. Separate interactive Antigravity sessions remain outside the timer. The roadmap records the proposed shared queue and phone view.

## Visible handoffs and quota reserve
Codex at 5%, Claude confirmed exhausted. Antigravity handles checks via tracked workspace scout. Installed both-way terminal history, unavailable 5h label and active footer sheen. Pending compact header with one row per agent, no duplicate status, then verify, reload and push feature branch. Portfolio mobile checks and tsc passed locally. No deployment.

## Compact header and capacity policy
The terminal groups both windows per agent, labels the last Codex input, and rotates active timer words. CLI tests isolate real quota state. The 40/10/5 policy applies to coordinated work and wake checks. Worker prompts skip unrelated steps. Original logs remain unchanged.
Pending work includes a durable prompt inbox with guarded drain after a confirmed reset, fallback lead support, terminal prompt entry and paired phone access. The viewer cannot currently resume arbitrary CLI chats. Keep the portfolio local.
