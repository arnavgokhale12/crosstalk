# crosstalk

**Watch Codex CLI and Claude Code work together, live in your terminal.**

If you run OpenAI's Codex CLI as a planner or reviewer and have it hand work to Claude Code (`claude -p ...`), the conversation between them is scattered across two log folders and two terminals. `crosstalk` merges them into one live timeline: what you tell each agent, every Codex → Claude handoff, Claude's reports back, and each command, edit and search along the way.

![Codex on the left, crosstalk on the right, in one iTerm2 window](docs/side-by-side.png)

![crosstalk in an iTerm2 pane](docs/terminal.png)

<sub>Screenshots use the built-in demo conversation (`crosstalk --demo`), not real logs.</sub>

## Install

```sh
uv tool install https://github.com/arnavgokhale12/crosstalk/archive/refs/heads/main.zip
# or
pipx install https://github.com/arnavgokhale12/crosstalk/archive/refs/heads/main.zip
```

(These download a zip, so they work even where `git` isn't set up.)

Python 3.9+, no dependencies. macOS and Linux.

## Use

```sh
crosstalk               # live view in this terminal (great in an iTerm2 split next to Codex)
crosstalk web           # the same timeline in a browser tab, served on 127.0.0.1 only
crosstalk dump          # print the last few events and exit
crosstalk --hours 3     # only the last 3 hours
crosstalk --demo        # try it with a made-up conversation, no logs needed
```

Press `h` to see only the conversation between the two agents:

![Only the Codex and Claude handoffs](docs/terminal-handoffs.png)

`crosstalk web` shows the same thing in a browser:

![crosstalk in the browser](docs/web.png)

Keys in the terminal view: `w` show or hide work steps (commands, edits, searches), `h` only the Codex ↔ Claude messages, `j`/`k` or arrows to scroll, `g` jump to latest, `q` quit.

## What it shows

| Label | Meaning |
|---|---|
| **You → Codex**, **You → Claude** | what you typed into either tool |
| **Codex → You**, **Claude → You** | their replies |
| **Codex → Claude** (handoff) | a headless Claude Code session that started within 3 minutes of Codex running `claude -p` |
| **Claude → Codex** (handoff) | Claude's messages inside that session, which Codex reads back |
| **Claude → Codex** (typed) | a message sent into Codex that starts with `[from Claude]`, e.g. from a script that lets Claude ask Codex a question (change the marker with `CROSSTALK_FROM_CLAUDE`) |
| **Script → Claude** | a headless Claude session no Codex call explains (a cron job, another script) |
| ▸ steps | each tool call, one line: commands, file edits, searches |
| ■ limit | Codex reported a usage limit |

The header shows who is active right now and how many input tokens Codex sends on each step. A large number means a long-running Codex conversation is re-reading its whole history every step, which is the usual reason Codex runs out of its limit before Claude does. Starting a fresh Codex chat (`/new`) resets it.

## How it works

Both tools already keep local logs. `crosstalk` only reads them:

- Codex CLI: `~/.codex/sessions/YYYY/MM/DD/rollout-*.jsonl` (respects `CODEX_HOME`)
- Claude Code: `~/.claude/projects/<project>/<session>.jsonl` (respects `CLAUDE_CONFIG_DIR`)

It never writes to them, never calls either agent and sends nothing over the network. `crosstalk web` listens on `127.0.0.1` only. Your logs contain your conversations, so don't screenshot or share the view without checking what's in it.

The log formats are internal to each tool and can change between releases. If a new version stops showing something, open an issue with the tool version.

## License

MIT
