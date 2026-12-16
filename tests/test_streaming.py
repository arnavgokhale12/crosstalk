"""Bounded streaming reads in feed: partial records, mid-file starts, memory, cache pruning.
Synthetic logs in temp dirs only; no real session content, no network."""
import json
import os
import sys
import tempfile
import threading
import tracemalloc
import unittest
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


def cx_line(t, text, width):
    """A Codex user message padded with spaces to exactly `width` bytes (newline included)."""
    s = json.dumps({'timestamp': iso(t), 'type': 'response_item', 'payload': {
        'type': 'message', 'role': 'user', 'content': [{'type': 'input_text', 'text': text}]}})
    assert len(s) < width
    return s + ' ' * (width - 1 - len(s)) + '\n'


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix='ct-stream-'))
        feed._codex_state.clear()
        feed._claude_state.clear()

    def tearDown(self):
        feed._codex_state.clear()
        feed._claude_state.clear()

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


class Timeline(Base):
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


if __name__ == '__main__':
    unittest.main()
