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

## How it works

- The reader tracks each file offset and waits for a complete line before advancing. It skips large records the timeline does not use and drops old session caches.
- The terminal caches wrapped content and repaints changed rows. A resize triggers a full repaint.
- Usage bars report remaining capacity. Codex provides quota information in session records. Claude Code can provide it through a status line hook. A background job may consume capacity without updating the interactive hook. Check the age of the reading before planning a long job.

## Reproduce locally

Run from the repository root with Python 3.9 or newer.

```sh
python3 tests/bench_local.py --target repo --calls 30 --synthetic --json
python3 tests/bench_local.py --target repo --calls 30 --json
```

The first command uses synthetic fixtures. The second reads local session logs. Run the same workload against both revisions for a comparison. Keep private logs out of public issue reports.
