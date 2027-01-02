# Viewer performance and capacity

The terminal and localhost viewers read local session files. Opening either viewer makes zero model calls. A coordinated run starts CLI processes that use their own plans and quotas.

## Measurements

A local comparison using real session logs on one Mac gave these results.

| Measurement | Result |
| --- | ---: |
| Original peak resident memory | 1,079 MiB |
| Streaming reader peak resident memory | 85 MiB |
| Reduction in peak memory | 92% |
| Average time for a warm timeline refresh | ~2.7 ms |
| Additional session log bytes read on an unchanged warm refresh | 0 |

The memory figure measures the benchmark process at its peak. It does not measure the combined memory of a terminal, two agents and their tools. Log size, record types, machine and cache state affect the result. The byte counter is for session log reads and can undercount cold reads. Directory scans and metadata checks still occur. No token savings were measured.

### Merged timeline cache (January 2027)

The synthetic benchmark (`tests/bench_local.py --synthetic --calls 30`, one Mac, two runs each, made back to back on 2 January 2027 with nothing else running) compared the reader before and after the cache. Numbers are medians over the calls, averaged over the two runs.

| Measurement | Before | After |
| --- | ---: | ---: |
| Warm refresh, nothing changed | 162 ms | 13.1 ms |
| Append a Claude record and a Codex record, then refresh | 162 ms | 164 ms |
| Peak resident memory | 105 MiB | 131 MiB |

An unchanged refresh now reuses the merged, cleaned events instead of rebuilding them, at the cost of keeping that copy in memory. The merge is rebuilt when a session gains, loses or rereads events (an append of a whole record, a trim at the window's edge, a replaced file); an append that is still only part of a record changes no events until it is finished (its newer file time can still show a stale turn as live again). An append of whole records therefore costs about what it did. Tests check that an unchanged refresh reads no Codex or Claude session-log bytes (including when a record is still being written at the end of a file) and does not rebuild the merge. The Qwen activity file is still read on each refresh. Timings vary between days on the same machine; compare runs made together.

## How it works

- The reader tracks each file offset and waits for a complete line before advancing. It skips large records the timeline does not use and drops old session caches. A file replaced under the same name (a new inode) is read again as if new: a Claude session from the start, a Codex rollout from the usual replay point near the window's start.
- A Claude record over 2 MB (a pasted file, an image, a huge tool result) is drained in pieces, never held whole, and counted as skipped. It makes no event and changes no turn, but its time (its first timestamp key, found wherever it sits in the record) still counts as activity, so a long turn is not mistaken for a stale one. If that record was the one ending a turn, the turn shows as running until it goes stale.
- Cached events older than the window are dropped, also while a long history or a backlog after a pause is being replayed (whenever the cached list doubles), so a long-running viewer stays bounded; a later, wider window, or a reader that asks for the whole session, reads the file again. Events stamped in the future are kept and shown.
- The browser viewer stops polling while its tab is hidden and refreshes when it is shown again.
- The terminal caches wrapped content and repaints changed rows. A resize triggers a full repaint.
- Usage bars report remaining capacity. Codex provides quota information in session records. Claude Code can provide it through a status line hook. A background job may consume capacity without updating the interactive hook. Check the age of the reading before planning a long job.

## Reproduce locally

Run from the repository root with Python 3.9 or newer.

```sh
python3 tests/bench_local.py --target repo --calls 30 --synthetic --json
python3 tests/bench_local.py --target repo --calls 30 --json
```

The first command uses synthetic fixtures. The second reads local session logs. Run the same workload against both revisions for a comparison. Keep private logs out of public issue reports.
