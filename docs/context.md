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

## Coordinator behavior
- `crosstalk run` starts a **fresh process for every call** (`orchestrate.build_argv`): `claude -p ...` or `codex exec ... -`, with the prompt on stdin. It never passes `--resume`, `--continue` or `codex exec resume`. So context does not build up across coordinated steps inside one provider session.
- With `--structured`, a validated provider session id is saved in the private checkpoint (`record_session`) for traceability only. Nothing reuses it to continue a session.
- Each step's context comes from the goal, the step text, earlier step summaries and the agent's own file reads. The badge mostly flags **interactive** Codex sessions, which do accumulate context. A coordinated `codex exec` step shows up only if its own rollout grows large.

## Bounded handoff for coordinated calls
Every coordinated call is already a fresh process, so the prompt is the only context Crosstalk carries from one call to the next. No extra restart is needed. `orchestrate.prompt_meta` keeps the variable part of that prompt within a budget of 12,000 characters. Set `CROSSTALK_HANDOFF_CHARS` to change it (minimum 3,000).

| Part | Treatment |
|---|---|
| role, rules, project, goal, current step, instructions, check line | fixed: never trimmed to fit the budget, not counted |
| user note, then the answer to a BLOCKED question | counted, first claim; both always fit |
| review notes, or handoff evidence for a resume or lead transfer | counted, next claim |
| dependency reports | counted, next claim |
| plan so far (lead roles only) | counted, last claim |

The goal and step instructions are never shortened. A goal over 16,000 characters or an answer over 1,000 is refused before anything starts, and a plan with step instructions over 6,000 characters pauses the run. Reports and summaries keep their own limits.

- **Within budget:** the prompt is exactly what it was before the budget existed.
- **Over budget:** within each part, short items stay whole and long ones share the remaining space. A shortened item ends in `…`. An item that would be cut below 200 characters is left out. The prompt ends with a note giving both counts, the note itself fits in the budget, and the run log records the trim. Section order doesn't change.

### Call records
Before each call, including planning, lead transfers, returns and retries, the checkpoint saves a record in `calls` (the last 64 are kept):

`step`, `kind`, `agent`, `role`, `at`, `prompt_chars`, `handoff_chars`, `budget`, `trimmed`, `omitted`, `input_tokens`, `token_source`

Prompt text is never stored. A record means the call was about to start, so a crash can leave one for a call that never ran. `crosstalk status` shows the latest six. Older checkpoints without `calls` still load.

`input_tokens` is `null` unless the provider reports it in `--structured` output:

- **Claude:** `input_tokens` plus the cache creation and cache read counts from the result object.
- **Codex:** the sum of `input_tokens` over `turn.completed` events.

If any of those counts is invalid, or the output can't be parsed, the value stays `null`. The number covers the whole call, which may include many model requests. It is usage, not context size, so the 135k and 170k badge thresholds are not applied to it.

## Follow-up (not done)
1. Track Claude's input size too. Its session JSONL has per-turn `usage`. Treat cache reads separately, and keep the value unknown when absent.
2. "Rotate" is advice for the person running the session: write HANDOFF.md, then start a new session. Crosstalk does not rotate anything automatically. Any automation would need explicit opt-in.
3. Check the token readings and the budget in a live run. They have only been tested offline with fake CLIs.
4. Reconsider the thresholds and the 12,000-character default after real use. They are fixed constants, not tied to any model's context limit.
