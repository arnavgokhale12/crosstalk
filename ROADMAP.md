# Crosstalk roadmap

**Goal** — Give a task to two CLIs, leave the desk, and come back to a result you can verify or a clear explanation of what needs you.

**Baseline, December 16, 2026** — At `8fe2ef5`, 210 offline tests passed. Crosstalk already schedules independent work, limits writes to one at a time, saves checkpoints and can set a one-time wake timer. A detached timer completed a sample job with stand-in agents. At that revision a live transfer had yet to be verified. The [memory benchmark](docs/performance.md) measures the viewer. We have no measured token savings for coordinated work.

## Delivery order

| Milestone | Status | Deliverable | Release decision |
| --- | --- | --- | --- |
| M1 · Trust the result | Passed offline | Verification evidence and quota classification | Every critical failure case below passes offline |
| M2 · Resume safely | Passed with one intervention | A handoff that preserves progress after interruption | Both directions work in a disposable checkout without duplicate edits |
| M3 · Measure the tradeoff | Pilot complete | A local per-run report and a matched comparison | Publish results with failures and missing data included |
| M3.5 · Ship a change through review | Proposed alongside M3 | Ticket, branch, pull request, automated checks and QA evidence | One real ticket reaches main with passing checks and an auditable review |
| M4 · Structured events and session IDs | Slice built (offline, opt-in `--structured`) | Provider JSON output, validated session IDs per step in the checkpoint | Follow-up by session ID and token counts pass offline plus one disposable-checkout rehearsal |
| M5 · Direct `@agent` inbox and ACK | Planned after M4 | Messages delivered once at task boundaries, exact ACK | No duplicate delivery, pending items visible |
| M6 · Three-agent quota routing and wake | Planned after M5 and M8 | Antigravity as a routed secondary, wake across three resets | Boundary tests per provider, one fallback per step |
| M7 · Isolated worktrees | Planned, independent | One worktree per write step, reviewed merge | Conflicts pause, nothing deleted that Crosstalk didn't create |
| M8 · Scoped memory and token accounting | Planned after M4 | Bounded per-step context, measured token counts | Unknown stays unknown, no private material in prompts |
| M9 · Authenticated mobile | Planned after M5 | Paired status and answers, no shell | Expiry, revocation and replay rejected |
| M10 · Adoption and benchmarks | Planned last | Matched benchmarks and the field trial (formerly M5) | Keep workflows that preserve acceptance and cut time or interventions |
| Attention view (formerly M4) | Planned, uses M4 events | A terminal summary and a morning report | A user can identify the result, blocker and next safe action without reading logs |

The [implementation guide](docs/implementation.md) gives dependencies, acceptance tests, guardrails and rollout for M4–M10, and separates what is built from what is planned. Claude owns implementation and first-pass tests. Codex reviews behavior and records evidence. Either can take over with an acknowledged handoff when capacity changes. Update this table and [the checkpoint](HANDOFF.md) together after each milestone. A passing offline suite alone cannot close M2.

## M1 · Trust the result

**December 16 result** — 233 offline tests passed on Python 3.11, including 23 new [verification cases](tests/test_verification.py). The installed CLI previewed the selected check without starting either agent. See [verification and provider limits](docs/verification.md) for the exact behavior. Live provider testing belongs to M2.

Check both lead-written and delegated edits. Show the difference between an agent's report and a check run by Crosstalk. Only the user selects a verification command. A failed required check blocks dependent work.

| Reproduce | Required outcome |
| --- | --- |
| Agent says tests failed, provides no result, or gives an ambiguous answer | Never mark the edit complete |
| Agent claims success and the selected check exits nonzero, times out or cannot start | Show the failure and preserve the work for inspection |
| Operator fixes the issue and resumes | Recheck the existing edit without replaying it |
| A successful check follows a delegated edit | Preserve evidence and still require the lead's review |
| A provider reports its limit with exit 0 or a nonzero exit | Recognize the limit, distinguish the affected window when known |
| A project test prints HTTP 429 or mentions a rate limit | Keep the original failure, leave provider capacity unchanged |
| Any file changed before the interruption, including an unrelated edit | Pause without blaming an agent or retrying the write |

## M2 · Resume safely

[December 16 rehearsal results](docs/recovery-rehearsal.md) show one assisted and one unattended recovery. Repeat the assisted direction after addressing verification permissions. Preserve a small handoff with the goal, completed steps, files touched, checks, unresolved questions and next action. Verify the incoming agent has enough evidence to continue without repeating finished work. Include a case where both windows are exhausted. Keep the timer idle until a known reset and ensure it fires once. Leave ambiguous edits for inspection.

## M3 · Measure the tradeoff

December 16 · The [local report](docs/report.md) passed independent verification after an assisted recovery. Both preferred lead directions passed simulated return tests. The [matched pilot](docs/pilot.md) finished with nine passing trials. An observed live reset is still pending.

Compare a single CLI, coordinated serial execution and coordinated parallel execution on the same three tasks. Use a fresh checkout of the same revision for each run, rotate order and keep the acceptance checks identical. Start with nine runs. Treat this as a pilot.

Record wall time, outcome, provider-specific token totals when available, retries, handoffs, duplicate steps and human interventions. Keep failures in the denominator. Report the number of runs with usable token data. Missing data stays unknown. Never convert quota percentages into tokens or add overlapping task durations to estimate time saved.

## M3.5 · Ship a change through review

Pilot this on the first report bug. The goal is a traceable path from the original problem to a verified fix. Use a GitHub Projects board linked to Issues and pull requests. Keep one source of truth. The board starts with Backlog → Ready → In progress → Review → QA → Done. A blocked label flags work that needs an answer without losing its place.

1. **Ready.** Use the [ticket template](.github/ISSUE_TEMPLATE/work-item.md) to capture the user impact, reproduction, owner, milestone and acceptance criteria. Keep examples synthetic.
2. **In progress.** Create a short-lived branch from current main, such as `fix/123-unknown-file-count`. Assign one writer. Record the issue number in the branch and open a draft PR early.
3. **Review.** Use the [PR template](.github/pull_request_template.md). Link the issue with `Closes #123`. Run the offline suite in GitHub Actions with read-only permissions, no provider credentials and no live CLI calls. Require a passing check and a PR on main once the check has run successfully. Have the other agent review the diff and leave the merge decision to the maintainer. Keep formal approval requirements compatible with a solo maintainer.
4. **QA.** Verify the PR head commit against the original reproduction and a regression case. Record the commit, expected and actual behavior, and checks. Return failures to In progress. A new commit invalidates old QA evidence.
5. **Done.** Squash-merge the verified change, confirm main passes, confirm the linked ticket closed and remove the merged branch. Record how to revert the change. Review the board for stale tasks.

Start with QA as a stage on the PR. Introduce a shared `qa` branch only for releases that require testing multiple changes together. In that case promote a tested release from `qa` to `main` through a second PR and close the tickets upon release.

**Pilot ticket — Report unknown file counts accurately.** Load a legacy checkpoint with no file evidence. The text and JSON reports must distinguish an unknown count from a measured zero. Also verify a known positive count and confirm the report exposes no private paths. Link the tests and sanitized output in the PR. The example number above is illustrative.

After the manual pilot, evaluate an opt-in Crosstalk integration that reads an assigned ticket, prepares a branch and draft PR, and attaches check results. Require explicit authorization for publishing changes. Keep automatic merges out of the pilot.

## M4 · Structured events and session IDs

December 17 · Opt-in `crosstalk run --structured` captures Claude's `session_id` and `result` and Codex's `thread.started` plus its `-o` final message. It stores validated IDs for each step in the private checkpoint and shows them in `crosstalk status`. Raw events are not stored. Malformed data fails safe. A Codex `turn.failed` fails the call even with exit 0 and an `-o` message, and a malformed retry clears the earlier session ID. 18 offline cases are in [tests/test_structured.py](tests/test_structured.py). There has been no live provider run yet.

December 17 · Capacity policy moved to 40/15/10 with secondary-first small steps, a reserved former lead and default bounded wake with safe re-arm for coordinated runs. See [the implementation guide](docs/implementation.md#capacity-policy-and-automatic-wake-current-december-17). Offline only. See the [implementation guide](docs/implementation.md) for M5–M10.

## Attention view (formerly M4) · Show what needs attention

Use the same local report for the terminal and morning summary. Show each task's owner, dependency, latest evidence, last quota observation and wake time. Put a blocked question or failed check first. Test narrow and wide terminals, stale readings, zero capacity, and a resumed job. Opening the report must make zero model calls. Keep prompts, personal information and raw logs out of shared reports.

### Proposed continuation workflow

1. **One terminal entry point.** Start with `crosstalk`, check availability without sending a prompt and display the assigned roles. Offer setup for missing providers without blocking work that can run. Keep a passive view available. Typing a goal starts a conversation with the lead.
2. **A shared queue (now M5/M6).** Both the lead and secondary can propose bounded jobs for Antigravity. A single dispatcher checks scope, records dependencies, assigns one owner and delivers the result to the requesting agent. The requester verifies the result. No agent starts its own chain of agents. If the secondary disconnects before delivery, retain the result for the lead to review and block dependent work until review. Test that reconnecting never repeats the edit.

   Compare matched tasks with and without Antigravity. Include review time, retries and failures. Record elapsed time, acceptance rate and measured token use by agent where available. Expand delegation when it saves lead or secondary effort without lowering acceptance.
3. **Continue approved work.** Pick the next independent task at each checkpoint. Track decisions and registration steps as blocked. Resume on new capacity or a user answer without duplicating side effects. Test a lost connection, a second worker claiming the same task, duplicate answers and an interrupted write.
4. **Phone access (now M9).** Begin with a paired, authenticated mobile view for status and scoped replies to pending questions. Keep the existing local viewer bound to loopback. Never forward raw logs or interpret a reply as an arbitrary shell command. Add a messaging bridge only after testing identity, expiration, revocation and duplicate delivery.

The current release has a local viewer, per-run scheduling and explicit scout requests. This proposed workflow would connect them across runs.

## Backlog from comparable tools (January 2, 2027)

Per-turn model routers now charge for part of this problem: Fireworks Nexus ($8/month, routine turns to open models), Weave Router (flat-rate subscriptions before metered spend) and the free claude-code-router. Crosstalk coordinates whole steps between the official CLIs instead of rerouting turns. These items borrow what fits that design. None is started.

| Item | Idea taken from | What Crosstalk would do | Fits |
| --- | --- | --- | --- |
| Served-by ledger | Nexus keeps which model served each turn | Record the agent, model and window reading behind every step, and show it in `status` and the report | M4, M8 |
| Measured savings | Routers advertise savings they measure themselves | From M4 token counts, show what each run would have cost at API list prices against the flat-rate plans used. Unknown stays unknown | M8, M10 |
| Step difficulty | Nexus scores each turn | Planner rates each step. Routine steps go to the secondary, Antigravity or the opt-in local model first. Compare the rating with review outcomes before trusting it | M6 |
| Subscription-first order | Weave drains flat-rate quota first | Make the rule explicit: flat-rate plans before any metered provider, and metered use off unless the user turns it on with a spend cap | M6 |
| Open-model overflow | Nexus sends routine work to open models | When both plans are paused, optionally send eligible read-only steps to a user-supplied open-model API key under a hard spend cap, instead of waiting for the reset. Writes still wait | M6 |
| Works from any client | Nexus plugs into Cursor, VS Code and Claude Desktop | A read-only `crosstalk mcp` server with status, windows and next safe action, so an agent in another client can check capacity before starting work | Attention view |
| One-command setup | Nexus's FireConnect installer | `crosstalk setup` checks both CLIs, the status line cache and the trust file, then prints exactly what is missing. Builds on `crosstalk doctor` | Install |

Non-goal: running one provider's models inside the other's CLI or reusing a subscription sign-in through a proxy. Crosstalk keeps calling each official CLI as itself.

## Field trial (formerly M5, now part of M10)

Start with private, read-only inputs and local drafts. No automatic sends, applications, deployments or trades.

| Workload | Useful output | Measure |
| --- | --- | --- |
| Website sales | Deduplicated prospects with a specific site issue and contact source | Accepted leads, approved sends and actual replies tracked separately |
| Job search | Matched openings and tailored drafts | Drafts accepted and time spent correcting them |
| Project research | Findings with supporting sources and open questions | Claims verified on review |
| Market monitoring | Unusual moves from a supplied dataset with timestamp and baseline | Confirmed findings and false alarms |

Keep a workflow only if it preserves quality and reduces time or interventions against the single-agent comparison. Stop the trial for an unintended external action, duplicate edit or false completion. Defer more integrations until the failure is understood.

## Reusing the workflow across products

Start with an [idea test](.github/ISSUE_TEMPLATE/idea-test.md). Track the buyer, evidence, budget and next decision in a private project when relevant. Services, digital goods and physical products can use the same test without a code branch. Move to the [engineering workflow](#m35--ship-a-change-through-review) only when the experiment needs a software change. Use a common board across repositories when useful. Keep buyer identities, financial details and correspondence private.
