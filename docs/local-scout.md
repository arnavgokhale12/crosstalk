# Local scout (opt-in)

`crosstalk scout --local` sends one short text task to a Qwen3 4B model running in [Ollama](https://ollama.com) on this machine. It never falls back to Antigravity, Claude or Codex. Use it for a first pass on text you don't want to send to a provider.

**Status:** runs against a real model, but **did not pass its quality benchmark** on December 18, 2026 ([results](local-model-plan.md#benchmark-result-december-18-2026)). In that run it dropped one of 30 items from a grouping task, every time, without saying so. Treat each answer as a draft and check lists for missing items. Crosstalk never installs Ollama or downloads a model.

```sh
crosstalk scout --local --check                                  # is it ready? sends no prompt
crosstalk scout --local "Summarize this in two sentences" --file notes.txt
crosstalk scout --local "Group these errors" --file errors.txt --json   # for scripts
crosstalk scout --local "Group these errors" --file errors.txt --dry-run
```

The answer goes to stdout. A note on stderr says it is an unverified draft. Check it against the source before using it.

## What stays private

- The client connects to `127.0.0.1` only. `CROSSTALK_LOCAL_PORT` changes the port (default 11434). The host can't be changed, and `OLLAMA_HOST` and proxy settings are ignored.
- Before sending any input, it confirms that the model is installed with local weights. It refuses a model entry that forwards to a remote host.
- Crosstalk saves neither the input nor the answer. The viewer shows that a call ran, not what it was about ([details](#in-the-viewer)). Errors never quote your text or the server's.

Three things it can't protect against:

- **The caller sees the answer.** If Claude Code or Codex runs the command, the answer enters that session and goes to its provider. For private text, run it yourself in a plain terminal.
- **The task text is a command-line argument.** It can appear in shell history and process listings. Put private material in the file.
- **It trusts whatever listens on that port.** Ollama also keeps its own logs under its own settings.

Don't use it for credentials or customer data.

## Limits

| Limit | Value |
|---|---|
| Model | `qwen3:4b-instruct`, fixed |
| Input | one task up to 2 KiB, plus one UTF-8 file up to 16 KiB under the current folder. Hidden files, symlinks and `..` are rejected |
| Context and answer | 8192 tokens in total, at most 1024 for the answer |
| Time | `--timeout` 1–600 seconds for the whole request, including loading the model (default 120) |
| At once | one local scout per user |
| Tools | none. A reply that asks for one is an error |

Input that doesn't fit is an error, not silently shortened. An answer that reaches its limit is printed and marked `CUT OFF` (`"truncated": true` in JSON).

## Exit codes and errors

| Exit | Meaning | `reason` |
|---|---|---|
| 0 | Answered, or ready with `--check` | |
| 1 | The request failed | `timeout`, `too-long`, `empty-answer`, `tool-request`, `server-error`, `bad-reply`, `remote-reply` |
| 2 | Invalid input or options | `bad-input`, `bad-port` (conflicting options print usage text instead) |
| 3 | Unavailable | `not-running`, `not-ollama`, `model-missing`, `model-not-local`, `busy`, `nested` |

With `--json`, stdout is one object: `ok`, `model`, then `answer`, `truncated`, `input_tokens`, `output_tokens`, `digest` and `seconds`, or `reason` and `error`. Token counts are `null` if Ollama doesn't report them. `remote-reply` means the input did leave this machine. `nested` means a worker inside `crosstalk run` tried to start one.

## In the viewer

The terminal, `crosstalk web` and `crosstalk dump` show every call to the model as **Qwen (local)**, in violet. That covers `--local`, automatic routing and queue summaries, because all three use the same function.

- **While it runs:** an active dot, a timer and the same changing word and moving light as Claude and Codex. `CROSSTALK_REDUCED_MOTION=1` in the terminal, or the browser's reduced-motion setting, turns the word and light off.
- **After it ends:** the result stays next to the timers for two minutes, so you can still see a call that took less than a second.
- **In the log:** one line per call with who asked, how long it took, and the reason code and fallback if it failed. For example, `Qwen (local) failed after 8.0s (timeout) · automatic scout for Claude · continued with the normal cascade`.

There is no quota row, because a local model has no quota.

Crosstalk keeps the last 60 calls in `~/.cache/crosstalk/local-activity.json`, readable only by you. Each record has the times, process ID, kind of call, requester and reason code. It never holds the task, file name, prompt or answer. If a process is killed, its call shows as `interrupted, end time unknown`. `--check`, `--dry-run` and rejected input never reach the model, so they aren't listed.

## Before you install

Check the hardware and disk gates in the [local model plan](local-model-plan.md#hardware-gates-reference-machine). `--check` shows free disk space when the server or model is missing. After installing Ollama:

1. Start it with `OLLAMA_NO_CLOUD=1` to turn off its cloud features, and `OLLAMA_MAX_LOADED_MODELS=1` and `OLLAMA_NUM_PARALLEL=1` to limit memory use.
2. Run `ollama pull qwen3:4b-instruct`. It is about 2.5 GB.
3. Confirm that it listens on loopback only: `lsof -nP -iTCP:11434 -sTCP:LISTEN`.
4. Run `crosstalk scout --local --check`.

The [benchmark result](local-model-plan.md#benchmark-result-december-18-2026) comes from one 16 GB M1 Pro. Speed and memory use will differ on other machines.

## Automatic routing (opt-in)

The model did not pass its benchmark, so this is off by default and is a choice each user makes. Grouping and verification, the two tasks that missed their keys, are never routed automatically.

When this is on, two existing paths try the local model without `--local`:

| Path | What goes to the local model | If the local model can't answer |
|---|---|---|
| `crosstalk scout --cascade` | a short summary, classification or extraction of supplied text | the normal cascade runs once, with the time that is left |
| `scripts/ready_queue.py` | the output of a job that finished as `done`, for a two-sentence summary in `status` | no summary. The text never goes to a provider |

Turn it on for your user account. The file must be readable only by you:

```sh
mkdir -p ~/.config/crosstalk && (umask 077; echo on > ~/.config/crosstalk/local-auto)
crosstalk scout --cascade --lead claude "Summarize this in two sentences" --file notes.txt
crosstalk scout --routes        # enabled or not, counts, cooldown. Runs nothing
```

Turn it off by deleting that file, or set `CROSSTALK_LOCAL_AUTO=0` for one command (`1` turns it on). `--cascade --no-local` skips it for one task. Plain `crosstalk scout` and `--workspace` still use only Antigravity.

**What counts as suitable.** Fixed rules decide. No model is asked.

- The task starts with summarize, classify, categorize, label or extract.
- The text comes from a `.txt`, `.md`, `.log`, `.csv` or extensionless file, or follows a colon or line break in the task. It is at least 40 characters and at most 8 KiB. The instruction is at most 400 characters.
- The task has no words that suggest judgement, arithmetic, code, web access or an action, such as decide, verify, total, fix, latest or send. This check is deliberately strict, so some simple tasks still go to the cascade.

**Limits.** Each task gets one local attempt of at most 30 seconds and never more than half of `--timeout`. A timeout or server fault pauses local attempts for 10 minutes. An answer is dropped if it was cut off, contains reasoning text, or has a number of two or more digits that the text doesn't. Those checks don't prove an answer is right, so treat it as a draft. In a live check on synthetic text, one extraction left out a date and still passed.

**Privacy.** A cascade can still reach Antigravity, Codex or Claude, so only give it text you can share with all three. For private text use `--local`. Queue summaries are skipped when a report looks like it holds a credential. That check is a simple pattern match. Summaries are saved in the private queue file.

**Counts.** `--routes` reports totals such as `cascade.local`, `cascade.skipped.kind` and `queue.failed.timeout`. They contain no task or answer text. `cascade.local` counts tasks answered without calling a provider. Most of those would have used Antigravity, so it isn't a measure of saved Codex or Claude quota.

## What it never does

`crosstalk run` never uses the local model. A local answer can't verify a step, approve anything or change a job's result or routing, even if it contains a line such as `VERIFIED: pass`.
