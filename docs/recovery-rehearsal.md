# Recovery rehearsal

This is the M2 acceptance plan. Record each attempt separately, including failures. A scheduled wake with local stand-ins has already been exercised. The December 16 results below used real provider calls with simulated quota readings.

## Setup

Use a disposable Git worktree at a recorded revision. Start clean. Use synthetic files with no private data. Use the CLI binary overrides only in this test environment. First run with two fake providers. Then use real CLIs with a controlled local interruption, subject to available capacity. A simulated limit on a real call establishes handoff behavior only. Distinguish that result from an observed provider outage.

The real task is to add one regression test for stale capacity labels in a new test file. No production edits, commits, pushes, deployments or merges. Confirm the reviewer can see a passing test and the exact diff. If the agents cannot be limited to the agreed scope, stop.

## Test order

1. Record both usage windows and observation times. Run a dry run with Codex preferred. Save the expected owner of each step.
2. In a controlled run, finish one independent read. Before the next write, simulate a provider limit. Require one replacement, a recorded reason, and exactly one copy of the change. If leadership transfers, require the new lead to acknowledge it. Check the earlier read has not run twice.
3. Repeat with Claude preferred. Verify an independent check is recorded before success.
4. In separate offline runs inject a partial write, then an unrelated file edit. Both cases must pause. Verify Git shows the original change intact and no replacement writer. Never continue an interrupted edit without inspection.
5. Exhaust both stand-ins. Arm a short one-time wake, confirm zero calls before the target and exactly one resume after it. Change the checkpoint in a separate run and confirm the timer refuses to resume. Test cancellation separately.
6. Ask a blocking question on one branch of the plan. Verify another ready step finishes. Provide the answer and check that only dependent work receives it and finished work stays complete.

## Evidence to keep

Keep full artifacts in a private temporary directory. Summarize results with one row per scenario. Include the revision, provider mode, direction, timestamps, call count, files changed, check exit code, repeated steps, interventions and outcome. Avoid recording raw transcripts or identifiers in the repository.

| Scenario | Provider mode | Expected result | Observed result |
| --- | --- | --- | --- |
| Codex to Claude | Real CLIs, controlled interruption | One replacement, completed read retained | Assisted pass. Claude could not run its check. The coordinator paused and a user-selected independent check passed on resume without another agent call. |
| Claude to Codex | Real CLIs, controlled interruption | Same, opposite direction | Unattended pass. The independent check ran one test and exited 0. |
| Partial or unrelated write | Stand-ins | Both pause without a retry | Passed offline. Both preserved the edit. |
| Both out, changed checkpoint, cancellation | Stand-ins | One safe resume, two refusals or cancellations | Passed offline. Zero early calls and one resume. |
| Blocking question | Stand-ins | Independent step finishes before the answer | Passed offline. Only the blocked branch received the answer. |

Before removing the worktree, review the diff and preserve the evidence. Never force-remove a worktree with edits. A skipped direction remains open.


## December 16 evidence

The two runs used separate disposable worktrees of 8fe2ef5 and the installed M1 coordinator. Each used a fixed plan and three successful CLI calls (research, transfer acknowledgment, execution). The harness changed only the first agent's simulated five-hour capacity after research. Both runs carried a unique marker from the read into the dependent test and each changed only `tests/test_handoff_live.py`. Neither wrote to the main worktree. Neither used a real provider outage. The new file evidence fields were separately exercised offline.

The Codex-to-Claude harness initially exited 1 because the coordinator correctly refused to accept an unclear verification report. After inspecting the test, the reviewer used `crosstalk resume --check "python3 -m unittest discover -s tests -p test_handoff_live.py"`. The check exited 0. Count that as one intervention. The reverse run required zero interventions. Fully unattended operation in both directions remains open.

See [the opt-in live driver](../tests/live_recovery.py) and [offline scenarios](../tests/test_recovery.py). Never include private run logs in the report.
