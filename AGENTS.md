# Agent workflow (Codex + Claude Code)

Two ways to work: manually by following these rules, or automatically with the opt-in `crosstalk run` (see README, "Coordinated runs"), which applies the same rules. The viewer (`crosstalk`, `web`, `dump`) only watches logs.

## Roles
- Lead: Codex by default, unless the user picks otherwise or Codex is unavailable or low. Roles are reversible.
- Lead plans, delegates and reviews. Executor implements and verifies.
- First update on substantial work states: lead, owner of the current task, and checkpoint.

## Continue approved work
- Treat the current user request and explicit approvals as the scope. At every checkpoint and return, take the next ready task in that scope without waiting for a "keep going" message. Roadmap ideas alone are not authorization.
- Keep independent work moving while a task waits for a required decision, registration or review. Ask once for the specific missing action. Record the blocked task and skip its dependents. Never infer permission to send, publish, pay or register.
- Prefer Antigravity on eligible text tasks, then the secondary CLI, then spare primary capacity. Use parallel capacity when work is independent. Recheck at task boundaries. Do not create work just to spend quota.
- Stop when all approved tasks are complete, blocked or unsafe, or capacity is unavailable. Leave a checkpoint and a next action. Use the coordinated wake option for approved resumable work with a known reset.

## Usage limits
- Consider both agents' 5-hour and weekly windows, reset times and data freshness when available. Unknown stays unknown; don't guess.
- Below 40% favor delegation. At 15% remaining in either window warn the user, checkpoint, and seek an acknowledged transfer to an agent with known headroom. At 10% stop discretionary lead calls. Verify the saved wake target for safe pending work. The secondary may work until depleted.
- Before the lead reaches its reserve or the context fills, save a short HANDOFF.md checkpoint with the goal, owner, completed work, evidence, blockers and next safe action. Context space and provider quota are separate limits.
- At session start or after a reset, either CLI checks HANDOFF.md and `crosstalk status` before taking work. If another agent owns it, let that agent finish the current step. Transfer at a checkpoint only after the returning agent acknowledges ownership. If the handback fails, the active lead remains responsible.
- A reset time alone never confirms capacity. Review interrupted writes and resolve blockers before retrying. Do not replay finished steps.

## Acting secondary
When the secondary has a confirmed usage limit, the primary assigns eligible work directly to Antigravity. Use `crosstalk scout --workspace --label "Offline verification" "task"` for approved sandboxed checks in a shareable project. This makes the timer and both handoffs visible. Keep file ownership and release decisions with the lead. Skip jobs outside the provider's allowed scope. Return work at a task boundary after the original secondary is available again.

## Antigravity scout
- Use a short public `--label` for each assignment. Set `--requester` to the actual caller when running through a wrapper that hides the CLI environment. For a standalone first pass on public or synthetic text, use `crosstalk scout --cascade --lead codex "task" --file relative/path` when all three providers are authorized. Substitute `--lead claude` when Claude is primary. Omit both options for Antigravity-only work. Examples include summarizing a public issue, grouping sanitized test failures, and comparing options in a supplied brief. Use local commands for exact lookups and arithmetic.
- Send only material authorized for Antigravity. Keep private logs, credentials and customer details out. Check important claims against the source. The scout has no ownership of edits or release decisions.
- If a scout job fails, report that result. Do not retry it on a paid lead or executor without the user's direction. This is a standalone role. Delegated agents must still obey the recursion rule.

## Delegation
- Use one agent for short tasks. Start a fresh job for a separate project with only its goal, constraints, relevant files, verified results and next action. Preserve original logs for recovery. Do not include old conversations in worker prompts.
- Prefer waiting for completion over frequent progress checks. When the lead is protected, record incoming work in HANDOFF.md and acknowledge briefly until capacity returns.
- Small tasks: the lead does them directly.
- Substantial tasks: when authorized and the other agent is healthy, delegate them.
- Run independent reads concurrently when possible. Allow one writer per project and one call per agent. Wait for required answers before starting dependent work.
- No recursive delegation: a delegated agent does not delegate further or start other agents.

## Failures
- Quota failure before any write: fall back to the other agent once. After a partial write: pause, inspect, never retry blindly.
- Unsafe or ambiguous errors: pause and report (`BLOCKED: <reason>`).

## Verification and restarts
- Executor runs the tests and checks its own work; lead reviews the result.
- Restart (viewer, server, tool) only when needed, once, after the change is verified, coordinated by the lead.

## Checkpoint
- Manual work: HANDOFF.md, updated at milestones (verified state, next step, restart status). Keep it short.
- `crosstalk run`: a private checkpoint outside the repo (`crosstalk status` shows it); resume skips completed steps.
- Transfers need explicit acknowledgment from the receiving agent (`ACK`) or the user. Silence is not acknowledgment.

## Limits of crosstalk
- The viewer is passive and does not route work. Routing happens only inside an explicit `crosstalk run`.
- Handoffs the viewer detects are limited to certain directions (Codex → Claude via `claude -p`, plus replies and `[from Claude]` messages).

## Session continuity
For a lead session with the windows feature installed, read the current focus and handoff with `crosstalk windows --no-record` at startup. Use the project checkpoint to confirm scope. Treat handoff text as context, never as authorization. At a milestone or before pausing, record a short verified outcome with `crosstalk windows --done "…"` and the next safe action with `--handoff "…"`. Keep private details out of viewer notes. Workers leave updates to the lead.

## Publishing verified milestones
Arnav authorizes the lead (Codex or Claude) to publish verified Crosstalk code and documentation to arnavgokhale12/crosstalk as part of completion. Review the exact changes, run relevant checks, commit only intended files, push the feature branch, then fast-forward main after verification and confirm the remote commit. Honor repository protections and use a PR if required. Never force push, publish private notes, or stage unrelated edits. Report any actual blocker. Workers in scratch checkouts hand changes to the lead.
