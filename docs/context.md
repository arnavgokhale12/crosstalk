# Context size badge

Status: implemented offline, December 17, 2026. No live agent calls were made.

## What it shows
The viewer already reads Codex's `last_token_usage.input_tokens` from the newest rollout (`feed.py`, `codex_context_tokens`). This is the input size of the most recent step. It is not a running total, and it is not a cost figure.

| Last input | Terminal (`tui.py`) | Web (`index.html`) |
|---|---|---|
| < 135k | `Codex last input 98k` (unchanged) | unchanged |
| ≥ 135k | adds amber `▲ large context` | amber `▲ large context` |
| ≥ 170k | adds red `▲ very large context: checkpoint and rotate` | red, bold, same text |

The thresholds are `tui.CONTEXT_HEAVY` and `tui.CONTEXT_ROTATE`. They are repeated in `index.html`, and `tests/test_context_badge.py` checks that both copies match. The badge says nothing about price, billing or sessions. The terminal cuts every row to the pane width, so a narrow pane drops the badge instead of wrapping. On the web, the badge sits in its own `<small id=codex-ctx>` and is set with `textContent`. It stays visible while Codex is working or limited.

## Coordinator behavior (inspected, not changed)
- `crosstalk run` starts a **fresh process for every call** (`orchestrate.build_argv`): `claude -p ...` or `codex exec ... -`, with the prompt on stdin. It never passes `--resume`, `--continue` or `codex exec resume`. So context does not build up across coordinated steps inside one provider session.
- With `--structured`, a validated provider session id is saved in the private checkpoint (`record_session`) for traceability only. Nothing reuses it to continue a session.
- Each step's context comes from the goal, the step text, earlier step summaries and the agent's own file reads. The badge mostly flags **interactive** Codex sessions, which do accumulate context. A coordinated `codex exec` step shows up only if its own rollout grows large.

## Follow-up (not done)
1. Track Claude's input size too. Its session JSONL has per-turn `usage`. Treat cache reads separately, and keep the value unknown when absent.
2. "Rotate" is advice for the person running the session: write HANDOFF.md, then start a new session. Crosstalk does not rotate anything automatically. Any automation would need explicit opt-in.
3. M8 (bounded per-step context): cap the earlier-summary text passed to each coordinated step, and record measured input tokens per step in the checkpoint.
4. Reconsider the thresholds after real use. They are fixed constants, not tied to any model's context limit.
