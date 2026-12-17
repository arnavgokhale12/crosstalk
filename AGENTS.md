# Agent workflow (Codex + Claude Code)

Two ways to work: manually by following these rules, or automatically with the opt-in `crosstalk run` (see README, "Coordinated runs"), which applies the same rules. The viewer (`crosstalk`, `web`, `dump`) only watches logs.

## Roles
- Lead: Codex by default, unless the user picks otherwise or Codex is unavailable or low. Roles are reversible.
- Lead plans, delegates and reviews. Executor implements and verifies.
- First update on substantial work states: lead, owner of the current task, and checkpoint.

## Usage limits
- Consider both agents' 5-hour and weekly windows, reset times and data freshness when available. Unknown stays unknown; don't guess.
- At 5% remaining warn the user, checkpoint, and transfer only to an agent with known headroom. Protect the lead’s last 2%. The secondary may work until depleted.
- Before the lead reaches its reserve or the context fills, save a short HANDOFF.md checkpoint with the goal, owner, completed work, evidence, blockers and next safe action. Context space and provider quota are separate limits.
- At session start or after a reset, either CLI checks HANDOFF.md and `crosstalk status` before taking work. If another agent owns it, let that agent finish the current step. Transfer at a checkpoint only after the returning agent acknowledges ownership. If the handback fails, the active lead remains responsible.
- A reset time alone never confirms capacity. Review interrupted writes and resolve blockers before retrying. Do not replay finished steps.

## Antigravity scout
- For a standalone first pass on public or synthetic text, prefer `crosstalk scout "task" --file relative/path` when agy is available. Examples include summarizing a public issue, grouping sanitized test failures, and comparing options in a supplied brief. Use local commands for exact lookups and arithmetic.
- Send only material authorized for Antigravity. Keep private logs, credentials and customer details out. Check important claims against the source. The scout has no ownership of edits or release decisions.
- If a scout job fails, report that result. Do not retry it on a paid lead or executor without the user's direction. This is a standalone role. Delegated agents must still obey the recursion rule.

## Delegation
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
