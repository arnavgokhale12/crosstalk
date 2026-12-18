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
- Crosstalk saves neither the input nor the answer. The viewer doesn't show local scouts. Errors never quote your text or the server's.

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

## Before you install

Check the hardware and disk gates in the [local model plan](local-model-plan.md#hardware-gates-reference-machine). `--check` shows free disk space when the server or model is missing. After installing Ollama:

1. Start it with `OLLAMA_NO_CLOUD=1` to turn off its cloud features, and `OLLAMA_MAX_LOADED_MODELS=1` and `OLLAMA_NUM_PARALLEL=1` to limit memory use.
2. Run `ollama pull qwen3:4b-instruct`. It is about 2.5 GB.
3. Confirm that it listens on loopback only: `lsof -nP -iTCP:11434 -sTCP:LISTEN`.
4. Run `crosstalk scout --local --check`.

The [benchmark result](local-model-plan.md#benchmark-result-december-18-2026) comes from one 16 GB M1 Pro. Speed and memory use will differ on other machines.

## Not connected to anything else

`crosstalk run`, `--cascade`, the ready queue and the viewer never use the local model. Its answer can't verify a step, approve anything or change routing, even if it contains a line such as `VERIFIED: pass`.
