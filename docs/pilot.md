# How much did parallel scheduling help?

On December 16, 2026, all nine live runs passed. **Standalone Codex finished the three tasks in 54.59 seconds.** When using both agents, parallel scheduling reduced total elapsed time from 90.18 to 64.58 seconds, a 28.4% reduction. That still took 9.99 seconds longer than standalone Codex. There was no measured token saving over standalone Codex.

| Source questions | Codex alone | Serial pair | Parallel pair | Concurrent research time |
| --- | ---: | ---: | ---: | ---: |
| Limits and snapshot freshness | 28.56 s | 30.00 s | 21.33 s | 9.39 s |
| Report states and evidence | 12.97 s | 31.50 s | 21.42 s | 9.76 s |
| Wake timing and thresholds | 13.06 s | 28.68 s | 21.83 s | 8.94 s |
| **Total** | **54.59 s** | **90.18 s** | **64.58 s** | |

## Token coverage

All 21 calls across nine runs reported usage. These are provider counters summed within each mode. Codex cached input is included in its input column. Claude reports cache writes and reads separately from ordinary input. These counts do not establish cost or remaining quota.

| Mode | Provider | Input | Cached reads | Cache writes | Output |
| --- | --- | ---: | ---: | ---: | ---: |
| Single | Codex | 124,027 | 104,982 | — | 566 |
| Serial | Codex | 180,957 | 108,031 | — | 1,298 |
| Serial | Claude | 12 | 124,583 | 68,303 | 1,577 |
| Parallel | Codex | 181,399 | 96,206 | — | 1,168 |
| Parallel | Claude | 14 | 156,971 | 68,924 | 1,781 |

## Method and decision

The [runner](../tests/pilot.py) cloned revision `0c4bcb4` for each trial and rotated execution order across three rounds. Codex alone answered both questions in a single call. Each pair used Codex to plan two independent reads, then Codex and Claude answered one question each. The timer covered planning through completion, excluding clone setup and scoring. The overlap column measures concurrent research separately. All six plans matched the requested split. No serial calls overlapped.

Every run returned the four expected numbers and left a clean checkout. There were no failed runs, retries, repeated steps, handoffs, or human interventions. See [sanitized results](pilot-results.jsonl) and the [original runner](https://github.com/arnavgokhale12/crosstalk/blob/1e070d5/tests/pilot.py).

Use one CLI for short lookups by default. If a task already requires two agents, run independent reads concurrently. Each cell represents one observation. Cache state, provider latency and the first standalone run could change the ranking. The experiment did not test edits, long tasks, or standalone Claude. Repeat with larger tasks before changing automatic routing.

## Reproduce

From a clean checkout with both CLIs authenticated, run the offline check first. The second command uses live provider quota. Save output outside the checkout.

```sh
python3 tests/pilot.py
python3 tests/pilot.py --live --rev 0c4bcb4 --call-timeout 240 > ../crosstalk-pilot.jsonl
```
