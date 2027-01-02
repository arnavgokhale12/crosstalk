"""Bounded streaming reads in feed: partial records, mid-file starts, memory, cache pruning.
Synthetic logs in temp dirs only; no real session content, no network."""
import json
import shutil
import os
import sys
import tempfile
import threading
import tracemalloc
import unittest
import unittest.mock
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import feed  # noqa: E402

T0 = 1_800_000_000.0


def iso(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')


def cl_user(t, text):
    return json.dumps({'type': 'user', 'timestamp': iso(t), 'message': {'content': text}},
                      separators=(',', ':'), ensure_ascii=False) + '\n'


def cl_result(t, n):
    return json.dumps({'type': 'user', 'timestamp': iso(t), 'message': {'content': [
        {'type': 'tool_result', 'content': 'x' * n}]}}, separators=(',', ':')) + '\n'


def cl_asst(t, texts):
    return json.dumps({'type': 'assistant', 'timestamp': iso(t), 'message': {'role': 'assistant', 'content': [
        {'type': 'text', 'text': x} for x in texts]}}, separators=(',', ':')) + '\n'


def cx_line(t, text, width):
    """A Codex user message padded with spaces to exactly `width` bytes (newline included)."""
    s = json.dumps({'timestamp': iso(t), 'type': 'response_item', 'payload': {
        'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}})
    assert len(s) < width
    return s + ' ' * (width - 1 - len(s)) + '\n'


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ct-stream-'))
        self.addCleanup(shutil.rmtree, self.dir, True)
        feed._codex_state.clear()
        feed._claude_state.clear()
        feed._merged.clear()

    def tearDown(self):
        feed._codex_state.clear()
        feed._claude_state.clear()
        feed._merged.clear()

    def texts(self, events):
        return [e['text'] for e in events]


class ClaudeStreaming(Base):
    def test_partial_final_record_is_kept_for_next_read(self):
        p = self.dir / 's.jsonl'
        whole = cl_user(T0, 'first')
        second = cl_user(T0 + 1, 'second')
        p.write_text(whole + second[:20])
        self.assertEqual(self.texts(feed.claude_events(str(p))), ['first'])
        self.assertEqual(feed._claude_state[str(p)]['offset'], len(whole.encode()))
        with open(p, 'a') as f:
            f.write(second[20:])
        self.assertEqual(self.texts(feed.claude_events(str(p))), ['first', 'second'])
        self.assertEqual(self.texts(feed.claude_events(str(p))), ['first', 'second'])   # no duplicates

    def test_line_separator_inside_text_does_not_split_record(self):
        p = self.dir / 's.jsonl'
        p.write_text(cl_user(T0, 'a b\x0bc'), encoding='utf-8')
        self.assertEqual(self.texts(feed.claude_events(str(p))), ['a b\x0bc'])

    def test_cold_read_memory_is_bounded(self):
        p = self.dir / 'big.jsonl'
        with open(p, 'w') as f:
            for i in range(4000):                     # ~20 MB of tool results, which produce no events
                f.write(cl_result(T0 + i, 5000))
            f.write(cl_user(T0 + 5000, 'last'))
        tracemalloc.start()
        try:
            ev = feed.claude_events(str(p))
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(self.texts(ev), ['last'])
        self.assertLess(peak, 3_000_000, f'peak {peak} bytes for a {p.stat().st_size} byte file')


class CodexStreaming(Base):
    def rollout(self, width, old=8200, recent=('r1', 'r2')):
        p = self.dir / 'rollout-x.jsonl'
        with open(p, 'w') as f:
            for i in range(old):                      # > 8 MB older than the cutoff
                f.write(cx_line(T0 - 90_000 + i, f'old{i}', width))
            for i, t in enumerate(recent):
                f.write(cx_line(T0 + i, t, width))
        return str(p)

    def test_mid_line_start_skips_only_the_cut_line(self):
        p = self.rollout(999)                         # 8_000_000 is not a multiple: start lands mid-line
        size = os.path.getsize(p)
        self.assertNotEqual((size - 8_000_000) % 999, 0)
        ev, _ = feed.codex_events(p, T0 - 10)
        texts = self.texts(ev)
        self.assertEqual(texts[-2:], ['r1', 'r2'])
        self.assertTrue(texts[0].startswith('old'))
        self.assertTrue(all(t.startswith('old') or t in ('r1', 'r2') for t in texts))
        first = (size - 8_000_000) // 999 + 1         # first whole line after the cut
        self.assertEqual(texts[0], f'old{first}')

    def test_line_aligned_start_keeps_the_first_line(self):
        p = self.rollout(1000)                        # start lands exactly on a line boundary
        size = os.path.getsize(p)
        ev, _ = feed.codex_events(p, T0 - 10)
        self.assertEqual(self.texts(ev)[0], f'old{(size - 8_000_000) // 1000}')

    def test_append_and_partial_tail(self):
        p = self.rollout(500, old=10)
        ev, _ = feed.codex_events(p, T0 - 10)
        self.assertEqual(self.texts(ev)[-2:], ['r1', 'r2'])
        tail = cx_line(T0 + 5, 'r3', 500)
        with open(p, 'a') as f:
            f.write(tail[:100])
        self.assertEqual(self.texts(feed.codex_events(p, T0 - 10)[0])[-1], 'r2')
        with open(p, 'a') as f:
            f.write(tail[100:])
        self.assertEqual(self.texts(feed.codex_events(p, T0 - 10)[0])[-3:], ['r1', 'r2', 'r3'])


class CodexSkipFilter(Base):
    def test_ignored_bulky_records_are_skipped_but_messages_kept(self):
        p = self.dir / 'rollout-s.jsonl'
        rec = lambda typ, **kw: json.dumps(dict(timestamp=iso(T0), ordinal=1, type=typ, **kw)) + '\n'
        quoted = 'see "type":"compacted" and "payload":{"type":"reasoning"}'
        long = 'é' * 2_500_000                        # spans several read pieces, multibyte
        msg = lambda text: rec('response_item', payload={'type': 'message', 'role': 'user',
                                                         'content': [{'type': 'input_text', 'text': text}]})
        p.write_text(rec('compacted', payload={'message': 'x' * 3_000_000})
                     + rec('response_item', payload={'type': 'function_call_output', 'output': 'x' * 300_000})
                     + rec('response_item', payload={'type': 'reasoning', 'summary': []})
                     + msg(quoted) + msg(long), encoding='utf-8')
        self.assertEqual(self.texts(feed.codex_events(str(p), T0 - 10)[0]), [quoted, long[:feed.MAX_TEXT] + ' …'])
        tail = msg('done')
        with open(p, 'a') as f:                       # a big skipped record still being written
            f.write(rec('compacted', payload={'message': 'y' * 2_000_000})[:1_500_000])
        self.assertEqual(len(feed.codex_events(str(p), T0 - 10)[0]), 2)
        with open(p, 'a') as f:
            f.write(rec('compacted', payload={'message': 'y' * 2_000_000})[1_500_000:] + tail)
        self.assertEqual(self.texts(feed.codex_events(str(p), T0 - 10)[0])[-1], 'done')


class Sessions(Base):
    def setUp(self):
        super().setUp()
        self.saved = feed.CODEX_HOME, feed.CLAUDE_HOME
        feed.CODEX_HOME, feed.CLAUDE_HOME = self.dir / 'codex', self.dir / 'claude'
        (self.dir / 'claude/projects/p').mkdir(parents=True)

    def tearDown(self):
        feed.CODEX_HOME, feed.CLAUDE_HOME = self.saved
        super().tearDown()

    def session(self, name, t):
        p = self.dir / f'claude/projects/p/{name}.jsonl'
        p.write_text(cl_user(t, name))
        os.utime(p, (t, t))
        return str(p)


class Timeline(Sessions):
    def test_stale_sessions_are_pruned_and_reread_when_they_return(self):
        fresh, old = self.session('fresh', T0), self.session('old', T0 - 100)
        feed.timeline(hours=1, now=T0 + 10)
        self.assertEqual(set(feed._claude_state), {fresh, old})
        os.utime(old, (T0 - 7200, T0 - 7200))
        feed.timeline(hours=1, now=T0 + 10)
        self.assertEqual(set(feed._claude_state), {fresh})
        with open(old, 'a') as f:
            f.write(cl_user(T0 + 5, 'back'))
        os.utime(old, (T0 + 5, T0 + 5))
        texts = self.texts(feed.timeline(hours=1, now=T0 + 10)['events'])
        self.assertEqual(texts, ['old', 'fresh', 'back'])

    def test_concurrent_timelines_do_not_duplicate_events(self):
        p = self.session('s', T0)
        feed.timeline(hours=1, now=T0 + 10)
        with open(p, 'a') as f:
            for i in range(2000):
                f.write(cl_user(T0 + 1 + i * 0.001, f'm{i}'))
        os.utime(p, (T0 + 3, T0 + 3))
        out = []
        threads = [threading.Thread(target=lambda: out.append(feed.timeline(hours=1, now=T0 + 10)))
                   for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(feed._claude_state[p]['events']), 2001)
        self.assertTrue(all(len(d['events']) == 2001 for d in out))


class Refresh(Sessions):
    """Review P10: bounded Claude records, trimmed caches, and an unchanged refresh doing no work."""

    def count(self, name):
        real, calls = getattr(feed, name), []

        def wrapped(*a, **k):
            calls.append(a)
            return real(*a, **k)
        patcher = unittest.mock.patch.object(feed, name, wrapped)
        patcher.start()
        self.addCleanup(patcher.stop)
        return calls

    def test_an_unchanged_refresh_reads_no_log_bytes_and_reuses_the_merge(self):
        p = self.session('s', T0)
        first = feed.timeline(hours=1, now=T0 + 10)
        reads, merges = self.count('_lines_from'), self.count('_merge')
        again = feed.timeline(hours=1, now=T0 + 20)
        self.assertEqual((reads, merges), ([], []))
        self.assertEqual(first['events'], again['events'])
        with open(p, 'a') as f:
            f.write(cl_user(T0 + 15, 'more'))
        os.utime(p, (T0 + 15, T0 + 15))
        self.assertEqual(self.texts(feed.timeline(hours=1, now=T0 + 20)['events']), ['s', 'more'])
        self.assertEqual((len(reads), len(merges)), (1, 1))

    def test_old_events_are_trimmed_and_a_wider_window_rereads_them(self):
        p = self.session('s', T0)
        with open(p, 'a') as f:
            f.write(cl_user(T0 + 3000, 'late'))
        os.utime(p, (T0 + 3000, T0 + 3000))
        self.assertEqual(self.texts(feed.timeline(hours=1, now=T0 + 3010)['events']), ['s', 'late'])
        self.assertEqual(self.texts(feed.timeline(hours=0.5, now=T0 + 3010)['events']), ['late'])
        self.assertEqual(self.texts(feed._claude_state[p]['events']), ['late'])      # the cache shrank
        self.assertEqual(self.texts(feed.timeline(hours=1, now=T0 + 3010)['events']), ['s', 'late'])

    def test_huge_claude_records_are_drained_and_counted_but_still_mark_activity(self):
        p = self.dir / 'claude/projects/p/big.jsonl'
        with open(p, 'w') as f:
            f.write(cl_user(T0, 'go'))
            f.write(cl_result(T0 + 800, 5_000_000))                # file contents: drained, counted
            f.write(cl_user(T0 + 801, 'x' * (feed.CLAUDE_RECORD + 10)))  # a pasted blob over the cap
            f.write(cl_user(T0 + 1000, 'after'))
        os.utime(p, (T0 + 1000, T0 + 1000))
        tracemalloc.start()
        try:
            d = feed.timeline(hours=1, now=T0 + 1010)
            peak = tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
        self.assertEqual(self.texts(d['events']), ['go', 'after'])
        self.assertEqual(d['skipped'], 2)
        self.assertLess(peak, 3 * feed.CLAUDE_RECORD)
        # The drained records still count as activity: the prompt at 1000 joins the turn from 0 (no
        # 900 s silence), so the timer keeps its start.
        self.assertEqual(feed._claude_state[str(p)]['turn']['since'], T0)

    def test_a_nested_tool_result_string_does_not_hide_an_assistant_reply(self):
        p = self.dir / 'claude/projects/p/nest.jsonl'
        rec = json.dumps({'type': 'assistant', 'message': {'role': 'assistant', 'stop_reason': 'end_turn',
            'content': [{'type': 'text', 'text': 'here'}, {'type': 'tool_use', 'name': 'Write', 'input': {
                'file_path': 'a.json', 'content': '{"type":"tool_result"}' + 'z' * 100_000}}]},
            'timestamp': iso(T0 + 1)}, separators=(',', ':')) + '\n'
        with open(p, 'w') as f:
            f.write(cl_user(T0, 'go') + rec)
        os.utime(p, (T0 + 1, T0 + 1))
        self.assertIn('here', self.texts(feed.timeline(hours=1, now=T0 + 10)['events']))

    def test_a_replaced_file_of_the_same_size_is_reread(self):
        p = self.session('s', T0)
        self.assertEqual(self.texts(feed.timeline(hours=1, now=T0 + 10)['events']), ['s'])
        q = p + '.new'
        with open(q, 'w') as f:
            f.write(cl_user(T0, 't'))
        os.utime(q, (T0, T0))
        os.replace(q, p)
        self.assertEqual(self.texts(feed.timeline(hours=1, now=T0 + 10)['events']), ['t'])

    def test_a_reread_with_equal_offset_and_count_refreshes_the_merge(self):
        p = self.session('s', T0)
        with open(p, 'a') as f:
            f.write(cl_user(T0 + 3000, 'old'))
        os.utime(p, (T0 + 3000, T0 + 3000))
        feed.timeline(hours=0.5, now=T0 + 3010)
        with open(p, 'r+') as f:                                     # same length, new words, same inode
            data = f.read().replace('"old"', '"new"')
            f.seek(0)
            f.write(data)
        os.utime(p, (T0 + 3000, T0 + 3000))
        feed.timeline(hours=1, now=T0 + 3010)                        # wider: rereads the whole file
        self.assertEqual(self.texts(feed.timeline(hours=0.5, now=T0 + 3010)['events']), ['new'])

    def test_rev_changes_when_the_merge_is_rebuilt(self):
        p = self.session('s', T0)
        r1 = feed.timeline(hours=1, now=T0 + 10)['rev']
        self.assertEqual(feed.timeline(hours=1, now=T0 + 20)['rev'], r1)
        q = p + '.new'
        with open(q, 'w') as f:
            f.write(cl_user(T0, 't'))
        os.utime(q, (T0, T0))
        os.replace(q, p)
        self.assertNotEqual(feed.timeline(hours=1, now=T0 + 20)['rev'], r1)

    def test_a_record_finished_while_draining_is_read_next_time(self):
        p = self.session('s', T0)
        feed.timeline(hours=1, now=T0 + 10)
        with open(p, 'a') as f:
            f.write(cl_user(T0 + 1, 'half')[:-5])
        os.utime(p, (T0 + 1, T0 + 1))
        rest = cl_user(T0 + 1, 'half')[-5:]
        real_open = open

        class Racing:                                   # the writer finishes just as EOF is seen
            def __init__(self, f):
                self.f = f

            def readline(self, n=-1):
                b = self.f.readline(n)
                if not b and rest:
                    with real_open(p, 'a') as w:
                        w.write(rest)
                    rest_done.append(1)
                return b

            def __getattr__(self, name):
                return getattr(self.f, name)

            def __enter__(self):
                return self

            def __exit__(self, *a):
                self.f.close()
        rest_done = []

        def racing_open(path, *a, **k):
            f = real_open(path, *a, **k)
            return Racing(f) if not rest_done and str(path) == p else f
        with unittest.mock.patch('builtins.open', racing_open):
            feed.timeline(hours=1, now=T0 + 10)
        self.assertEqual(rest_done, [1])
        os.utime(p, (T0 + 1, T0 + 1))
        self.assertEqual(self.texts(feed.timeline(hours=1, now=T0 + 10)['events']), ['s', 'half'])

    def test_a_huge_record_with_its_timestamp_in_the_middle_still_marks_activity(self):
        p = self.dir / 'claude/projects/p/mid.jsonl'
        big = ('{"type":"user","message":{"role":"user","content":[{"type":"tool_result","content":"'
               + 'a' * 1_200_000 + '"}]},"timestamp":"' + iso(T0 + 800) + '","toolUseResult":{"stdout":"'
               + 'b' * 1_200_000 + '\\"timestamp\\":\\"' + iso(T0 + 10) + '\\""}}\n')
        with open(p, 'w') as f:
            f.write(cl_user(T0, 'go') + big + cl_user(T0 + 1000, 'after'))
        os.utime(p, (T0 + 1000, T0 + 1000))
        d = feed.timeline(hours=1, now=T0 + 1010)
        self.assertEqual(d['skipped'], 1)
        self.assertEqual(feed._claude_state[str(p)]['turn']['since'], T0)

    def test_catching_up_trims_to_the_current_window(self):
        p = self.session('s', T0)
        feed.timeline(hours=1, now=T0 + 10)
        with open(p, 'a') as f:                                  # two days of backlog while hidden
            f.write(''.join(cl_user(T0 + 100 + i, 'old') for i in range(20_000)))
            f.write(cl_user(T0 + 2 * 86_400, 'new'))
        os.utime(p, (T0 + 2 * 86_400, T0 + 2 * 86_400))
        seen, real = [], feed._trim

        def spy(st, cutoff, key):
            seen.append(len(st['events']))
            return real(st, cutoff, key)
        with unittest.mock.patch.object(feed, '_trim', spy):
            self.assertEqual(self.texts(feed.timeline(hours=1, now=T0 + 2 * 86_400 + 10)['events']), ['new'])
        self.assertLessEqual(max(seen), 4096 + 1)

    def codex_rollout(self, lines):
        d = self.dir / 'codex/sessions/2027/01/15'
        d.mkdir(parents=True, exist_ok=True)
        p = d / 'rollout-c.jsonl'
        with open(p, 'a') as f:
            f.write(''.join(lines))
        return str(p)

    def cx(self, t, text):
        return json.dumps({'timestamp': iso(t), 'type': 'response_item', 'payload': {
            'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}}) + '\n'

    def test_codex_catching_up_trims_to_the_current_window(self):
        p = self.codex_rollout([self.cx(T0, 'first')])
        os.utime(p, (T0, T0))
        feed.timeline(hours=1, now=T0 + 10)
        self.codex_rollout([self.cx(T0 + 100 + i, 'old') for i in range(20_000)] + [self.cx(T0 + 2 * 86_400, 'new')])
        os.utime(p, (T0 + 2 * 86_400, T0 + 2 * 86_400))
        seen, real = [], feed._trim

        def spy(st, cutoff, key):
            seen.append(len(st['events']))
            return real(st, cutoff, key)
        with unittest.mock.patch.object(feed, '_trim', spy):
            self.assertEqual(self.texts(feed.timeline(hours=1, now=T0 + 2 * 86_400 + 10)['events']), ['new'])
        self.assertLessEqual(max(seen), 4096 + 1)

    def test_an_unchanged_codex_rollout_is_not_reread(self):
        p = self.codex_rollout([self.cx(T0, 'first')])
        with open(p, 'a') as f:
            f.write(self.cx(T0 + 1, 'partial')[:-10])                  # still being written
        os.utime(p, (T0 + 1, T0 + 1))
        self.assertEqual(self.texts(feed.timeline(hours=1, now=T0 + 10)['events']), ['first'])
        reads, merges = self.count('_lines_from'), self.count('_merge')
        feed.timeline(hours=1, now=T0 + 20)
        self.assertEqual((reads, merges), ([], []))

    def test_callers_get_copies(self):
        self.session('s', T0)
        d = feed.timeline(hours=1, now=T0 + 10)
        d['events'][0]['text'] = '\x1b[31mevil'
        self.assertEqual(self.texts(feed.timeline(hours=1, now=T0 + 10)['events']), ['s'])

    def test_starter_attribution_does_not_change_the_cached_events(self):
        p = self.dir / 'claude/projects/p/h.jsonl'
        with open(p, 'w') as f:
            f.write(json.dumps({'type': 'queue-operation', 'operation': 'enqueue', 'content': 'task',
                                'timestamp': iso(T0)}) + '\n')
        os.utime(p, (T0, T0))
        feed.timeline(hours=1, now=T0 + 10)
        self.assertEqual([e['frm'] for e in feed._claude_state[str(p)]['events']], ['script'])
        self.assertTrue(all(e.get('headless') for e in feed._claude_state[str(p)]['events']))

    def test_the_unrestricted_reader_is_not_truncated_by_a_narrow_window(self):
        p = self.session('s', T0)
        with open(p, 'a') as f:
            f.write(cl_user(T0 + 3000, 'late'))
        os.utime(p, (T0 + 3000, T0 + 3000))
        feed.timeline(hours=0.5, now=T0 + 3010)
        self.assertEqual(self.texts(feed.claude_events(p)), ['s', 'late'])

    def test_a_long_replay_keeps_only_the_window(self):
        p = self.dir / 'claude/projects/p/long.jsonl'
        with open(p, 'w') as f:
            f.write(''.join(cl_user(T0 + i * 0.001, 'old') for i in range(20_000)))
            f.write(''.join(cl_asst(T0 + 1 + i * 0.001, ['t'] * 400) for i in range(40)))   # many events a record
            f.write(cl_user(T0 + 5000, 'new'))
        os.utime(p, (T0 + 5000, T0 + 5000))
        seen = []
        real = feed._trim

        def spy(st, cutoff, key):
            seen.append(len(st['events']))
            return real(st, cutoff, key)
        with unittest.mock.patch.object(feed, '_trim', spy):
            self.assertEqual(self.texts(feed.timeline(hours=0.5, now=T0 + 5010)['events']), ['new'])
        self.assertLessEqual(max(seen), 4096 + 400)

    def test_an_unchanged_partial_record_is_not_reread(self):
        p = self.session('s', T0)
        with open(p, 'a') as f:
            f.write('{"type":"user","message":{"content":"' + 'p' * 100_000)   # still being written
        os.utime(p, (T0, T0))
        feed.timeline(hours=1, now=T0 + 10)
        reads = self.count('_lines_from')
        feed.timeline(hours=1, now=T0 + 20)
        self.assertEqual(reads, [])
        with open(p, 'a') as f:
            f.write('"},' + '"timestamp":"' + iso(T0 + 1) + '"}\n')
        os.utime(p, (T0 + 1, T0 + 1))
        self.assertEqual(len(feed.timeline(hours=1, now=T0 + 20)['events']), 2)


if __name__ == '__main__':
    unittest.main()
