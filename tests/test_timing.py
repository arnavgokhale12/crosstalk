"""Current-turn timing in feed.timeline. Synthetic logs only; no real session content."""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import feed  # noqa: E402

T0 = 1_800_000_000.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')


# --- Codex rollout lines -------------------------------------------------------------------------
def cx(t, typ, **payload):
    return {'timestamp': iso(t), 'type': typ, 'payload': payload}


def started(t, tid, root=None):
    return cx(t, 'event_msg', type='task_started', turn_id=tid, root_turn_id=root or tid, started_at=int(t))


def complete(t, tid):
    return cx(t, 'event_msg', type='task_complete', turn_id=tid, started_at=0, completed_at=int(t))


def aborted(t, tid):
    return cx(t, 'event_msg', type='turn_aborted', turn_id=tid, reason='interrupted')


def cx_user(t, text):
    return cx(t, 'response_item', type='message', role='user', content=[{'type': 'input_text', 'text': text}])


def cx_cmd(t, cmd):
    return cx(t, 'response_item', type='function_call', name='exec_command', arguments=json.dumps({'cmd': cmd}))


def cx_say(t, text):
    return cx(t, 'response_item', type='message', role='assistant', content=[{'type': 'output_text', 'text': text}])


# --- Claude session lines ------------------------------------------------------------------------
def cl_user(t, content, **kw):
    return dict({'type': 'user', 'timestamp': iso(t), 'message': {'role': 'user', 'content': content}}, **kw)


def cl_tool_result(t):
    return cl_user(t, [{'type': 'tool_result', 'tool_use_id': 'x', 'content': 'ok'}])


def cl_tool(t, name, desc):
    return {'type': 'assistant', 'timestamp': iso(t),
            'message': {'role': 'assistant', 'stop_reason': 'tool_use',
                        'content': [{'type': 'tool_use', 'name': name, 'input': {'description': desc}}]}}


def cl_end(t, reason='end_turn'):
    return {'type': 'assistant', 'timestamp': iso(t),
            'message': {'role': 'assistant', 'stop_reason': reason, 'content': [{'type': 'text', 'text': 'done'}]}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        feed.CODEX_HOME, feed.CLAUDE_HOME = root / 'codex', root / 'claude'
        feed._codex_state.clear()
        feed._claude_state.clear()
        (feed.CODEX_HOME / 'sessions/2027/01/15').mkdir(parents=True)
        (feed.CLAUDE_HOME / 'projects/p').mkdir(parents=True)

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, path, records, mtime):
        with open(path, 'a') as f:
            for r in records:
                f.write(json.dumps(r, separators=(',', ':')) + '\n')   # compact, like the real logs
        os.utime(path, (mtime, mtime))
        return path

    def codex(self, records, name='a', mtime=None):
        p = feed.CODEX_HOME / f'sessions/2027/01/15/rollout-{name}.jsonl'
        if not p.exists():
            records = [cx(T0 - 3600, 'session_meta', id=name)] + records
        return self.write(p, records, mtime)

    def claude(self, records, name='s1', mtime=None):
        return self.write(feed.CLAUDE_HOME / f'projects/p/{name}.jsonl', records, mtime)

    def status(self, now, who):
        return feed.timeline(hours=2, now=now)['status'][who]


class CodexTiming(Base):
    def test_turn_time_comes_from_task_started_not_rolling_activity(self):
        # Steady activity for 17 minutes across many turns; the current turn began 60s ago.
        recs = []
        for i in range(16):
            t = T0 + i * 60
            recs += [started(t, f't{i}'), cx_cmd(t + 5, 'make'), complete(t + 50, f't{i}')]
        recs += [started(T0 + 960, 'cur'), cx_user(T0 + 961, 'next'), cx_cmd(T0 + 990, 'pytest -q')]
        self.codex(recs, mtime=T0 + 1000)
        s = self.status(T0 + 1020, 'codex')
        self.assertEqual(s['tasks'], [{'since': T0 + 960, 'doing': 'pytest -q', 'kind': 'turn'}])
        self.assertEqual((s['since'], s['doing']), (T0 + 960, 'pytest -q'))
        self.assertTrue(s['active'])

    def test_completion_and_abort_stop_immediately(self):
        p = self.codex([started(T0, 't1'), cx_cmd(T0 + 1, 'ls')], mtime=T0 + 2)
        self.assertEqual(len(self.status(T0 + 3, 'codex')['tasks']), 1)
        self.codex([complete(T0 + 4, 't1')], mtime=T0 + 4)
        s = self.status(T0 + 5, 'codex')
        self.assertEqual((s['tasks'], s['since'], s['doing']), ([], None, None))
        self.codex([started(T0 + 10, 't2'), aborted(T0 + 12, 't2')], mtime=T0 + 12)
        self.assertEqual(self.status(T0 + 13, 'codex')['tasks'], [])
        self.assertTrue(p.exists())

    def test_incremental_reads_only_parse_appended_lines(self):
        p = self.codex([started(T0, 't1')], mtime=T0)
        self.status(T0 + 1, 'codex')
        off = feed._codex_state[str(p)]['offset']
        self.assertEqual(off, p.stat().st_size)
        with open(p, 'a') as f:                          # half-written line is not consumed yet
            f.write(json.dumps(complete(T0 + 2, 't1'))[:20])
        os.utime(p, (T0 + 2, T0 + 2))
        self.assertEqual(len(self.status(T0 + 3, 'codex')['tasks']), 1)
        self.assertEqual(feed._codex_state[str(p)]['offset'], off)
        with open(p, 'a') as f:
            f.write(json.dumps(complete(T0 + 2, 't1'))[20:] + '\n')
        os.utime(p, (T0 + 3, T0 + 3))
        self.assertEqual(self.status(T0 + 4, 'codex')['tasks'], [])

    def test_delegated_turn_from_claude_marker(self):
        self.codex([started(T0, 't1'), cx_user(T0 + 1, '[from Claude] review this')], mtime=T0 + 2)
        self.assertEqual(self.status(T0 + 3, 'codex')['tasks'][0]['kind'], 'delegated')

    def test_parallel_sessions_newest_first(self):
        self.codex([started(T0, 'a1'), cx_cmd(T0 + 1, 'one')], name='a', mtime=T0 + 30)
        self.codex([started(T0 + 20, 'b1'), cx_cmd(T0 + 21, 'two')], name='b', mtime=T0 + 30)
        tasks = self.status(T0 + 40, 'codex')['tasks']
        self.assertEqual([(t['since'], t['doing']) for t in tasks], [(T0 + 20, 'two'), (T0, 'one')])

    def test_restart_without_completion_drops_old_turn(self):
        self.codex([started(T0, 'old'), started(T0 + 100, 'new')], mtime=T0 + 101)
        self.assertEqual([t['since'] for t in self.status(T0 + 110, 'codex')['tasks']], [T0 + 100])

    def test_stale_file_shows_no_timer(self):
        self.codex([started(T0, 't1')], mtime=T0)
        s = self.status(T0 + feed.STALE_AFTER + 1, 'codex')
        self.assertEqual((s['tasks'], s['since']), ([], None))

    def test_activity_without_known_start_has_no_timer(self):
        self.codex([cx_cmd(T0, 'ls'), cx_say(T0 + 1, 'hi')], mtime=T0 + 1)
        s = self.status(T0 + 2, 'codex')
        self.assertTrue(s['active'])
        self.assertEqual((s['tasks'], s['since'], s['doing']), ([], None, None))


class ClaudeTiming(Base):
    def test_turn_starts_at_prompt_and_ignores_tool_results(self):
        self.claude([cl_user(T0, 'fix it'), cl_tool(T0 + 2, 'Bash', 'run tests'), cl_tool_result(T0 + 30),
                     cl_tool(T0 + 31, 'Edit', 'patch')], mtime=T0 + 31)
        s = self.status(T0 + 40, 'claude')
        self.assertEqual(s['tasks'], [{'since': T0, 'doing': 'Edit: patch', 'kind': 'turn'}])

    def test_end_turn_interrupt_and_turn_duration_stop(self):
        for i, end in enumerate([cl_end(T0 + 5),
                                 cl_user(T0 + 5, [{'type': 'text', 'text': '[Request interrupted by user]'}]),
                                 {'type': 'system', 'subtype': 'turn_duration', 'timestamp': iso(T0 + 5)}]):
            self.claude([cl_user(T0, 'go'), cl_tool(T0 + 1, 'Bash', 'x'), end], name=f's{i}', mtime=T0 + 5)
        self.assertEqual(self.status(T0 + 6, 'claude')['tasks'], [])

    def test_sessions_are_separate(self):
        self.claude([cl_user(T0, 'a'), cl_tool(T0 + 1, 'Bash', 'a'), cl_end(T0 + 2)], name='s1', mtime=T0 + 2)
        self.claude([cl_user(T0 + 100, 'b'), cl_tool(T0 + 101, 'Read', 'b')], name='s2', mtime=T0 + 101)
        self.claude([cl_user(T0 + 50, 'c')], name='s3', mtime=T0 + 101)
        tasks = self.status(T0 + 110, 'claude')['tasks']
        self.assertEqual([t['since'] for t in tasks], [T0 + 100, T0 + 50])

    def test_meta_and_command_prompts_wait_for_an_answer(self):
        p = self.claude([cl_user(T0, '<command-name>/model</command-name>'),
                         cl_user(T0 + 1, '<local-command-stdout>ok</local-command-stdout>'),
                         cl_user(T0 + 2, 'skill text', isMeta=True)], mtime=T0 + 2)
        self.assertEqual(self.status(T0 + 3, 'claude')['tasks'], [])
        self.claude([cl_user(T0 + 10, '<command-name>/review</command-name>')], mtime=T0 + 10)
        self.assertEqual(self.status(T0 + 11, 'claude')['tasks'], [])
        self.claude([cl_tool(T0 + 12, 'Grep', 'look')], mtime=T0 + 12)
        self.assertEqual(self.status(T0 + 13, 'claude')['since'], T0 + 10)
        self.assertTrue(p.exists())

    def test_queued_prompt_mid_turn_keeps_turn_start(self):
        self.claude([cl_user(T0, 'go'), cl_tool(T0 + 5, 'Bash', 'x'), cl_user(T0 + 20, 'also this'),
                     cl_tool(T0 + 25, 'Bash', 'y')], mtime=T0 + 25)
        self.assertEqual(self.status(T0 + 30, 'claude')['since'], T0)

    def test_headless_session_started_by_codex_is_delegated(self):
        self.codex([started(T0, 't1'), cx_cmd(T0 + 1, 'claude -p "check"')], mtime=T0 + 1)
        self.claude([{'type': 'queue-operation', 'operation': 'enqueue', 'timestamp': iso(T0 + 3), 'content': 'q'},
                     cl_user(T0 + 3, 'q'), cl_tool(T0 + 4, 'Read', 'f')], mtime=T0 + 4)
        d = feed.timeline(hours=2, now=T0 + 10)['status']
        self.assertEqual(d['claude']['tasks'], [{'since': T0 + 3, 'doing': 'Read: f', 'kind': 'delegated'}])
        self.assertEqual(d['codex']['tasks'][0]['since'], T0)
        self.assertEqual(d['you']['tasks'], [])

    def test_stale_session_shows_no_timer(self):
        self.claude([cl_user(T0, 'go')], mtime=T0)
        self.assertEqual(self.status(T0 + feed.STALE_AFTER + 1, 'claude')['tasks'], [])


if __name__ == '__main__':
    unittest.main()
