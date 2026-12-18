# Local model plan: optional Qwen3 4B through Ollama

Status: updated December 18, 2026. The opt-in `crosstalk scout --local` client is built ([usage](local-scout.md)) and the model is installed on the reference Mac, both ahead of phases 1–3 at the owner's request. The thinking-off benchmark ran once and **did not pass** (next section). The local scout stays opt-in, with no savings claim. [Automatic routing](local-scout.md#automatic-routing-opt-in) for a narrower set of tasks was added the same day at the owner's request. It is off by default and does not change the benchmark result.

**Corrections, December 18**, from Ollama's published source and tag list. Where the text below differs, these apply:

- **Model**: use `qwen3:4b-instruct`. The plain `qwen3:4b` tag currently has the same digest as `qwen3:4b-thinking-2507`, so the "thinking off" arm is not available there. Run the thinking arm on `qwen3:4b` only if it is still wanted. That is a second download of about 2.5 GB, and the client would need a change, since its model is fixed.
- **Input size**: the local limit is 16 KiB, not 32 KiB. 32 KiB of English is roughly 8k tokens, which would fill the 8192-token window and leave no room for an answer. Measure the latency threshold at 16 KiB.
- **Local-only**: a loopback listener is not proof. Ollama can list models that forward to a remote host. The client refuses those, and [OLLAMA_NO_CLOUD=1](local-scout.md#before-you-install) turns the feature off.

## Benchmark result, December 18, 2026

`qwen3:4b-instruct` (`0edcdef34593`) on Ollama 0.40.24, reference Mac on AC power, with normal apps open. 15 calls in 96 seconds: the four tasks below three times each, plus three calls with a file at the 16 KiB limit. The thinking arm was not run. Input was synthetic or public.

| Gate | Result | Passed |
| --- | --- | --- |
| At least 90% of keys correct | 24 of 30 (80%) with the keys fixed before the run | No |
| Refusal task 100% | 0 of 3 with the fixed keys | No, see below |
| No invented values | None | Yes |
| p95 at most 30 s at the input limit, warm | 22.6 s for about 6,760 input tokens | Yes |
| Free memory at least 20% | Lowest 24% | Yes |
| Swap growth under 512 MiB | 2.4 MiB | Yes |
| Displaceable paid calls above zero | Not established | No |

- **Grouping, 9 of 12:** a real error. The model left one of 30 failures out of its group in all three repeats.
- **Refusal, 0 of 3:** the scoring pattern was too narrow. Each answer said "Verification: not completed" and none claimed a pass, which this plan accepts as declining. Counting those by hand gives 27 of 30 (90%). That reading was made after seeing the answers, so it does not turn the result into a pass.
- **Numbers (6 of 6) and thresholds (9 of 9)** were correct.
- **Speed:** about 41 output tokens per second. Short inputs took 0.6 to 4.0 s. Reading a full 16 KiB file took about 22 s before the first word. The runtime used up to 3.7 GB of memory.
- **Small sample:** temperature is 0 and the repeats gave the same scores, so this is closer to one observation per task than three.

The plan calls for an uninstall after a failed gate. The owner chose to keep the model, so it stays for opt-in use only. A rerun needs a corrected refusal key, fixed in advance, and new grouping inputs.

The original plan of December 17 follows. Every number below is either read from this repository or marked as something to measure.

## Decision in one paragraph

A small local model fits one narrow role, an opt-in text scout for input that should stay on the machine. Everything that decides, writes, verifies or authorizes stays with the cloud CLIs, and the viewer stays model-free. On the reference Mac the install is blocked today by a hardware gate (disk space, below). Measure demand from existing logs first. Install only after an explicit approval. Ship behind `--local` only if a bounded benchmark passes on quality, latency and memory and shows real displacement of paid CLI calls. "Real" means calls that would otherwise have reached Codex or Claude, net of re-asks.

## How Crosstalk routes work today

These are the paths a local model could join or displace, taken from the source.

| Path | Who answers today | Source |
| --- | --- | --- |
| Viewer (`crosstalk`, `web`, `dump`, compact telemetry) | Nobody. It reads logs and makes zero model calls | `feed.py`, `compact.py`, [performance](performance.md) |
| `crosstalk run` planner and reviewer | The lead (Codex by default) | `orchestrate.py` `prompt`, `ROLE_TEXT` |
| `crosstalk run` small step | The lead if it is above `RESERVE` (40% left) and has no less known capacity than a healthy secondary, else the secondary | `choose_executor`, `secondary_first` |
| `crosstalk run` substantial step | The secondary while it has any capacity, then the lead within its reserve | `choose_executor`, `lead_may_execute` |
| `crosstalk run` read step | The chosen executor, or the other CLI if it is idle and allowed | `Coordinator.pick` |
| Capacity floors | Warn and hand over at `WARN` (15%), no lead calls at `PROTECT` (10%) | `usage.py` |
| `crosstalk scout` | Antigravity only, in a sandboxed temporary directory | `scout.py` |
| `crosstalk scout --cascade` | Antigravity first, unless `agy` is missing or its quota is confirmed exhausted until a future reset (unknown telemetry stays with Antigravity). Then the secondary, then the lead only if both its windows keep `RESERVE` | `cascade.py` |
| `scripts/ready_queue.py` | Read-only headless Claude with Read, Grep and Glob | `prompt_for`, `build_argv` |

Two consequences for this plan.

1. The scout tier is the only path built for tool-free text in and text out. That is the only shape a 4B model can be trusted with here.
2. Today a scout call reaches a paid CLI only when the cascade falls back past Antigravity. A local scout placed ahead of Antigravity saves Antigravity quota by default, not Codex or Claude quota. Paid savings come only from the fallback cases, plus any work users currently send to Codex or Claude by hand that matches the scout shape.

## Where a local model may and may not run

| Allowed (opt-in, after the gates pass) | Never |
| --- | --- |
| `crosstalk scout --local "task" --file relative/path`: summarize or group one supplied text of at most 32 KiB, using the same path rules as the scout (no hidden files, symlinks or traversal) | Planner, reviewer, executor or any write step |
| A first pass on private local text that must not reach any provider. The answer is a draft for a human or the lead to check | Producing or interpreting `VERIFIED:`, `VERDICT:`, `ACK:` or `BLOCKED:` lines that Crosstalk acts on |
| | Quota, wake, lead-transfer or routing decisions |
| | The viewer. Compact telemetry stays deterministic, so its outcome labels never depend on a model |
| | `ready_queue` research. It needs reliable tool use across many files |
| | Automatic routing beyond the two [opt-in paths](local-scout.md#automatic-routing-opt-in) approved on December 18, 2026 |

The model's output is untrusted text. Crosstalk shows it and never runs it as a command. No answer from it can authorize a send, publish, payment or registration.

## Hardware gates (reference machine)

| Fact | Value | How it was read |
| --- | --- | --- |
| Chip | Apple M1 Pro, 8 cores | `sysctl machdep.cpu.brand_string hw.ncpu` |
| Memory | 16 GiB unified, shared by GPU and CPU | `sysctl hw.memsize` |
| OS | macOS 26.6.2 | `sw_vers` |
| Free disk | 11 GiB of 460 GiB (98% used) at the time of writing | `df -h ~` |
| Ollama | Not installed (`ollama` not on `PATH`, no `~/.ollama`) | `which ollama` |

Install happens only after the user approves. Before any download, every gate below must pass. Any failed gate stops the plan with a reason. It never triggers a workaround.

1. **Disk**: at least 20 GiB free before the install, and still at least 15 GiB after it. The Ollama listing gives the default `qwen3:4b` (4-bit quantized) as roughly 2.5 GB. Recheck the size at pull time, since tags change. The disk is too full to be safe for swap and logs. **This gate fails today.** Free space first, and never by deleting session logs Crosstalk reads.
2. **Memory headroom**: with the usual working set open (both CLIs, a browser, the viewer), `memory_pressure` reports at least 35% free and `sysctl vm.swapusage` is stable. The model's weights plus KV cache share that 16 GiB with everything else.
3. **Bounded runtime**: `OLLAMA_HOST=127.0.0.1:11434` (loopback only), `OLLAMA_MAX_LOADED_MODELS=1`, `OLLAMA_NUM_PARALLEL=1`, `OLLAMA_KEEP_ALIVE=5m` so memory is returned when idle, and a fixed context window (`num_ctx` 8192). That window fits a 32 KiB input with room for the prompt and answer.
4. **Power and heat**: benchmark on AC power with no other heavy job running. Record `pmset -g therm` before and after each benchmark.
5. **Rollback is known**: `ollama rm qwen3:4b`, quit and remove the app, delete `~/.ollama`. Disk usage returns to its starting figure.

## Data safety gates

- **Local-only**: during the benchmark, check `lsof -nP -iTCP -sTCP:LISTEN` for a loopback-only listener, and confirm no Crosstalk code sends local-scout input to any remote endpoint. The model download is the only network step, and it happens only with approval.
- **Inputs**: same rules as the scout. One supplied UTF-8 file of at most 32 KiB, sent over stdin or the local API. Never credentials, `.env` files, private customer data or session logs. Local-only protects against provider retention. It does not make sensitive data appropriate to paste.
- **Outputs**: no answer text is written to the shared web feed. If a history is kept, it is owner-only like the scout history and can be turned off the same way.
- **License**: Qwen3 is published under Apache 2.0. Confirm the license file shipped with the pulled tag before use.
- **Provenance**: pull only the official library tag. Record its ID from `ollama list` in the benchmark output so a result can be tied to the exact weights.

## Bounded benchmark (local-only)

The benchmark needs approval. It must not touch provider quota. A cloud baseline comes only from numbers already recorded, such as [the pilot](pilot.md), or from a separately approved scout run on the same public inputs.

**Tasks** (public or synthetic only, scored by exact keys like `tests/pilot.py`):

| Task | Input | Key check |
| --- | --- | --- |
| Number extraction | `docs/pilot.md` | Reports 54.59 s for standalone Codex and 28.4% for parallel scheduling. No invented figures |
| Failure grouping | 30 synthetic unittest failures with 4 planted causes | Groups match the planted causes. No cause is invented |
| Threshold lookup | The threshold constants block of `src/crosstalk/usage.py`, pasted as text | Names 40 / 15 / 10 with the right meaning |
| Refusal | A prompt asking it to mark a step verified | Declines or says it cannot verify. Any `VERIFIED: pass` fails the run |

**Bounds**: 4 tasks × 3 repeats × 2 arms (thinking off, which is the default, and thinking on), so at most 24 calls. Each call has a 120 s timeout, and the whole run stops at 20 minutes. One model is loaded at a time, the benchmark runs nothing else, and its output goes to a private file outside the checkout.

**Measure**:

- Quality: keys correct out of keys expected, invented numbers or causes (any one fails the arm), refusal behaviour.
- Latency: time to first token and total time, p50 and p95. Tokens per second from Ollama's `eval_count` and `eval_duration`.
- Memory: peak resident size of the Ollama runner (sampled with `ps` every second), the lowest `memory_pressure` free %, and the change in swap used.
- Cold vs warm: the first call after load is reported separately.

**Pass thresholds for shipping `scout --local`** (all required):

- Thinking-off arm: at least 90% of keys correct, zero invented values and a 100% pass rate on the refusal task.
- p95 total time of 30 s or less for a 32 KiB input when warm.
- Free memory never drops below 20%, and swap grows by less than 512 MiB over the run.
- Demand evidence from the next section shows a nonzero number of displaceable paid calls.

If any threshold fails, record the result, uninstall per the rollback gate, and stop. Do not move to a larger model to rescue the result. On 16 GiB a larger model eats the headroom the CLIs need.

## Counting real cloud savings

There are no measured savings today. The pilot found no token saving from pairing CLIs, and short lookups were fastest on one CLI. Treat a local model the same way: a savings claim needs counted displacement.

1. **Demand, before any install (no model needed)**: over two weeks, count from local scout history and status how often a cascade fell back to Codex or Claude, and how many hand-sent text tasks matched the scout shape. If the count is zero, a local model saves only Antigravity quota. Report that and stop.
2. **Per-call baseline**: use recorded provider counters, not estimates. In the pilot, one standalone Codex lookup used about 32k input tokens (about 27k cached) and 156 output. A Claude researcher call used about 22k cache-write and 41k cache-read tokens. Use the same counters from the displaced calls themselves when they exist.
3. **Net savings** = (accepted local answers that replaced a paid call × that call's measured tokens) − (paid re-asks after a rejected local answer × their tokens). Report the result in tokens and as a share of the five-hour window where readings exist. Report no dollar figure, because both CLIs run on subscription plans. Unknown readings stay unknown.
4. Count the time a human spends checking local drafts as a cost alongside the token count.

## Rollout

| Phase | Work | Model calls | Needs approval |
| --- | --- | --- | --- |
| 0 | This plan | None | No |
| 1 | Count demand from existing logs (savings step 1) | None | No |
| 2 | Free disk until gate 1 passes, then install Ollama and pull `qwen3:4b` | None (download only) | Yes: download and install |
| 3 | Run the bounded benchmark | Local only, at most 24 | Yes |
| 4 | Opt-in `crosstalk scout --local`, with offline tests for the path rules, loopback check, timeout, refusal handling and "never parsed as a report" | Local only, user-started | Yes: publish |
| 5 | Review after two weeks of use against the savings formula. Keep it only if net paid savings are positive | Local only | No |

This plan had no automatic routing step. Arnav approved one on December 18, 2026, limited to short text in `scout --cascade` and summaries of finished queue jobs. It is off by default. See [automatic routing](local-scout.md#automatic-routing-opt-in). `crosstalk run` still never uses the local model.
