"""Local Qwen activity in the viewers. Mock Ollama on loopback and temporary folders; no model, no provider."""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_local_scout as mock_ollama
from test_local_auto import NOTE, TASK, AutoBase
from crosstalk import autolocal, compact, feed, local, qwen, scout, tui, web

HTML = (Path(__file__).resolve().parents[1] / 'src/crosstalk/index.html').read_text() + (Path(__file__).resolve().parents[1] / 'src/crosstalk/app.js').read_text()   # the page and its script
NOW = 1_800_000_000.0


def vis(s):
    return tui.ANSI.sub('', s)


def width(s):
    return sum(tui._cw(c) for c in vis(s))


def rec(state='running', caller='scout', who='claude', started=NOW - 12, took=2.0, **kw):
    r = dict(id=os.urandom(8).hex(), pid=os.getpid(), caller=caller, who=who, started=started, limit=120,
             state=state, finished=None if state == 'running' else started + took, reason=None)
    return dict(r, **kw)


def data(*calls, now=NOW, **busy):
    st = {a: dict(last=now - 600, active=False, limited=False, since=None, doing=None, tasks=[])
          for a in ('you', 'codex', 'claude')}
    for who in busy:
        st[who] = dict(st[who], active=True, tasks=[dict(since=now - 60, doing='Edit: a.py', kind='turn')])
    st['qwen'] = qwen.status(list(calls), now)
    return dict(now=now, events=qwen.events(list(calls)), status=st, codex_context_tokens=None)


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for p in (patch.dict(os.environ, {'XDG_CACHE_HOME': tmp.name, 'CROSSTALK_REDUCED_MOTION': ''}),
                  patch.object(feed, 'CODEX_HOME', Path(tmp.name)), patch.object(feed, 'CLAUDE_HOME', Path(tmp.name))):
            p.start()
            self.addCleanup(p.stop)
        self.file = Path(tmp.name) / 'crosstalk' / qwen.FILE


class Records(Base):
    def test_running_then_done_and_the_result_passes_through(self):
        seen = []

        def work():
            seen.append(feed.timeline())
            return dict(answer='SECRET-ANSWER', truncated=False)
        self.assertEqual(qwen.track('scout', 'claude', 60, work)['answer'], 'SECRET-ANSWER')
        st = seen[0]['status']['qwen']
        self.assertTrue(st['active'] and st['since'])
        self.assertEqual(seen[0]['events'][-1]['text'], 'Qwen (local) started · local scout for Claude')
        after = feed.timeline()
        self.assertFalse(after['status']['qwen']['active'])
        self.assertTrue(after['status']['qwen']['recent']['ok'])
        self.assertEqual(len(after['events']), 1)           # the same call, not a second line
        self.assertRegex(after['events'][0]['text'], r'^Qwen \(local\) answered in 0\.\ds · local scout for Claude$')
        self.assertNotIn('SECRET', self.file.read_text() + json.dumps(after))

    def test_errors_pass_through_with_only_a_reason_code(self):
        def boom(e):
            raise e
        for err, why in ((local.LocalError('timeout', 'SECRET'), 'timeout'), (OSError('SECRET'), 'error'),
                         (KeyboardInterrupt(), 'interrupted')):
            with self.assertRaises(type(err)):
                qwen.track('cascade', 'codex', 60, lambda: boom(err))
            c = qwen.calls()[-1]
            self.assertEqual((c['state'], c['reason']), ('failed', why))
            self.assertIn('continued with the normal cascade', qwen.line(c))
        self.assertNotIn('SECRET', self.file.read_text())

    def test_recording_problems_never_break_the_call(self):
        with patch.object(scout, '_atomic_write', side_effect=OSError), patch.object(os, 'open', side_effect=OSError):
            self.assertEqual(qwen.track('scout', 'you', 5, lambda: 7), 7)
        self.file.parent.mkdir(exist_ok=True)
        for raw in (b'', b'[]', b'{"calls":[1,null,{}]}', b'\xff', b'{"calls":' + b'[' * 5000, b' ' * 70_000):
            self.file.write_bytes(raw)
            self.assertEqual(qwen.calls(), [])
            self.assertFalse(feed.timeline()['status']['qwen']['active'])

    def test_parallel_calls_keep_every_record(self):
        go = threading.Barrier(8)

        def one():
            go.wait()
            qwen.track('queue', 'script', 60, lambda: time.sleep(0.05))
        ts = [threading.Thread(target=one) for _ in range(8)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual([c['state'] for c in qwen.calls()], ['done'] * 8)

    def test_a_killed_process_stops_counting_and_gets_no_invented_end(self):
        code = ('import os, signal; from crosstalk import qwen; '
                'qwen.track("queue", "script", 600, lambda: os.kill(os.getpid(), signal.SIGKILL))')
        env = dict(os.environ, PYTHONPATH=str(Path(qwen.__file__).parents[1]))
        self.assertEqual(subprocess.run([sys.executable, '-c', code], env=env).returncode, -9)
        c, = qwen.calls()
        self.assertEqual((c['state'], c['finished']), ('lost', None))
        st = qwen.status([c], time.time())
        self.assertEqual((st['active'], st['since'], st['recent']), (False, None, None))
        self.assertIn('interrupted, end time unknown · queue summary · job result unchanged', qwen.line(c))

    def test_a_reused_process_id_does_not_keep_a_call_alive(self):
        self.file.parent.mkdir()
        self.file.write_text(json.dumps(dict(calls=[rec(pid=os.getpid())])))
        self.assertEqual(qwen.calls(NOW)[0]['state'], 'running')
        self.assertEqual(qwen.calls(NOW + 120 + qwen.GRACE)[0]['state'], 'lost')

    def test_stored_text_outside_the_known_fields_is_dropped(self):
        self.file.parent.mkdir()
        bad = [rec(caller='SECRET'), rec(who='SECRET'), rec(state='SECRET'), rec(id='SECRET')]
        ok = dict(rec('failed', reason='SECRET text'), prompt='SECRET')
        self.file.write_text(json.dumps(dict(calls=bad + [ok])))
        self.assertEqual(len(qwen.calls(NOW)), 1)
        self.assertNotIn('SECRET', json.dumps(feed.timeline(now=NOW)))

    def test_history_is_bounded(self):
        for _ in range(qwen.KEEP + 5):
            qwen.track('scout', 'you', 5, lambda: None)
        self.assertEqual(len(qwen.calls()), qwen.KEEP)


class Callers(AutoBase):
    """The three real entry points, through the mock server."""

    def test_explicit_automatic_and_queue_calls_are_all_recorded(self):
        with patch.object(scout, '_requester', lambda explicit=None: explicit or 'claude'):
            self.assertEqual(self.call(TASK, '--file', 'note.txt', '--local'), 0)
            self.assertEqual(self.go(TASK, '--requester', 'codex'), 0)
        autolocal.digest(NOTE * 6)
        self.assertEqual([(c['caller'], c['who'], c['state']) for c in qwen.calls()],
                         [('scout', 'claude', 'done'), ('cascade', 'codex', 'done'), ('queue', 'script', 'done')])
        saved = (Path(os.environ['XDG_CACHE_HOME']) / 'crosstalk' / qwen.FILE).read_text()
        for private in ('omato', 'greenhouse', 'Summarize', 'note.txt'):
            self.assertNotIn(private, saved)

    def test_rejected_answer_shows_the_fallback(self):
        self.srv.replies['/api/chat'] = (200, mock_ollama.chat('It failed 99 times.'))
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.out, 'cloud answer\n')
        self.assertRegex(qwen.line(qwen.calls()[-1]), r'failed after .*s \(new-number\) · automatic scout for \w+ · '
                                                      'continued with the normal cascade')

    def test_a_second_call_is_shown_as_busy_while_the_first_runs(self):
        busy = []
        self.srv.replies['/api/chat'] = (200, lambda h: (busy.append(self.call('again', '--local')),
                                                         busy.extend(qwen.calls()), h.send_error(500)))
        self.assertEqual(self.call(TASK, '--file', 'note.txt', '--local'), local.FAILED)
        self.assertEqual(busy[0], local.UNAVAILABLE)
        self.assertEqual(sorted((c['state'], c['reason'] or '') for c in busy[1:]), [('failed', 'busy'), ('running', '')])
        self.assertEqual([c['reason'] for c in qwen.calls()], ['server-error', 'busy'])

    def test_calls_that_never_reach_the_model_are_not_shown(self):
        self.call('--local', '--check')
        self.call(TASK, '--local', '--dry-run')
        self.call(' ', '--local')
        self.assertEqual(qwen.calls(), [])


class Terminal(Base):
    def foot(self, *calls, cols=100, rows=30, now=NOW, record=None, **busy):
        return [l for l in tui.footer(data(*calls, now=now, **busy), cols, rows, now, record) if l]

    def test_running_call_has_the_same_timer_word_and_gleam_as_claude(self):
        rows = self.foot(rec(), claude=True)
        self.assertEqual([type(r) for r in rows], [tui.Live, tui.Live])
        self.assertIn('Claude turn 1m 00s', vis(rows[0]))
        self.assertIn(f'Qwen (local) 12s {tui.activity_verb("qwen", NOW)}… · local scout for Claude', vis(rows[1]))
        self.assertNotEqual(tui.activity_verb('qwen', NOW), tui.activity_verb('qwen', NOW + tui.VERB_EVERY))
        frames = {rows[1].at(NOW + k / 9) for k in range(27)}
        self.assertGreater(len(frames), 5)
        self.assertEqual(len({vis(f) for f in frames}), 1)      # only the light moves
        self.assertIn('38;2;168;110;255m', rows[1])

    def test_reduced_motion(self):
        with patch.dict(os.environ, {'CROSSTALK_REDUCED_MOTION': '1'}):
            row, = self.foot(rec())
        self.assertNotIsInstance(row, tui.Live)
        self.assertNotIn('…', row)

    def test_short_calls_stay_visible_after_they_finish(self):
        call = rec('done', started=NOW - 3, took=0.4)
        row, = self.foot(call)
        self.assertEqual(vis(row), '✓ Qwen (local) answered in 0.4s · local scout for Claude')
        self.assertNotIsInstance(row, tui.Live)
        self.assertEqual(self.foot(call, now=NOW + 200), [])
        failed, = self.foot(rec('failed', caller='cascade', reason='timeout', took=8))
        self.assertIn('× Qwen (local) failed after 8.0s (timeout) · automatic scout for Claude', vis(failed))

    def test_concurrent_calls_each_get_a_timer(self):
        self.assertEqual(len(self.foot(rec(), rec(caller='queue', who='script'), rec('done'))), 2)

    def test_automatic_route_is_not_listed_twice(self):
        stamp = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(NOW - 12))
        record = dict(state='running', provider='local', started=stamp, finished=None)
        self.assertEqual(len(self.foot(rec(caller='cascade'), record=record)), 1)
        self.assertEqual(len(self.foot(rec('failed', caller='cascade'), record=dict(record, provider='routing'))), 2)

    def test_header_and_every_width(self):
        self.assertIn('● Qwen (local)', vis(tui.agents_line(data(rec()), NOW)))
        self.assertIn('○ Qwen (local)', vis(tui.agents_line(data(), NOW)))
        calls = [rec(), rec('failed', caller='cascade', reason='timeout'), rec('done', caller='queue', who='script')]
        for tok in (None, 123_456, 150_000, 180_000):
            for cols in range(1, 141):
                d = dict(data(*calls, codex=True, claude=True), codex_context_tokens=tok)
                vs = dict(show_work=True, only_hand=False, scroll=0, compact=True, scout_next=NOW + 9)
                scr = tui.compose(d, cols, 24, vs, tui.Body(), NOW, snap={}, lead='codex')
                self.assertTrue(all(width(l) <= cols for l in scr), cols)
                if cols >= 50:
                    self.assertIn('● Qwen', vis(scr[0]))
                if tok and cols >= 80:
                    self.assertRegex(vis(scr[0]), 'Antigravity' if tok < tui.CONTEXT_HEAVY else 'Antigravity|Agy')
                    self.assertIn(f'input {round(tok / 1000)}k', vis(scr[0]))
                if cols >= 24:
                    self.assertTrue(any('Qwen (local) 12s' in vis(l) for l in scr), cols)

    def test_no_quota_row_is_invented(self):
        self.assertFalse(any('Qwen' in vis(r) for r in tui.quota_rows({}, NOW, 100)))

    def test_log_line_in_both_modes_and_redraw_on_change(self):
        d = data(rec('failed', caller='queue', who='script', reason='busy', took=0.1))
        line = 'Qwen (local) failed after 0.1s (busy) · queue summary · job result unchanged'
        self.assertTrue(any('✗ ' + line in vis(l) for l in tui.build_lines(d, 120, False, False, True)))
        self.assertTrue(any(line in vis(l) for l in tui.build_lines(d, 120, False, False, False)))
        self.assertEqual(tui.build_lines(d, 120, False, True, True), [])
        other = dict(d, events=[dict(d['events'][0], text=d['events'][0]['text'].replace('busy', 'slow'))])
        self.assertNotEqual(tui.content_key(d), tui.content_key(other))

    def test_refresh_updates_only_the_local_model(self):
        d = data()
        qwen.track('scout', 'you', 5, lambda: qwen.refresh(d, time.time()))
        self.assertTrue(d['status']['qwen']['active'])
        demo = dict(status={'you': {}})
        qwen.refresh(demo, NOW)
        qwen.refresh(None, NOW)
        self.assertEqual(demo, dict(status={'you': {}}))

    def test_violet_is_legible_and_not_the_script_color(self):
        def contrast(a, b):
            def lum(c):
                c = [v / 255 for v in c]
                c = [v / 12.92 if v <= .03928 else ((v + .055) / 1.055) ** 2.4 for v in c]
                return .2126 * c[0] + .7152 * c[1] + .0722 * c[2]
            hi, lo = sorted((lum(a), lum(b)), reverse=True)
            return (hi + .05) / (lo + .05)

        def rgb(h):
            return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))
        for bg in ((0, 0, 0), (30, 30, 30)):
            self.assertGreaterEqual(contrast(tui.RGB['qwen'], bg), 4.5)
        self.assertGreaterEqual(contrast(rgb(re.search(r'--qwen:(#\w{6})', HTML)[1]), (255, 255, 255)), 4.5)
        self.assertGreaterEqual(contrast(rgb('#c4b5fd'), rgb('#15232b')), 4.5)
        self.assertGreater(sum(abs(a - b) for a, b in zip(tui.RGB['qwen'], tui.RGB['script'])), 80)


class Browser(Base):
    def test_feed_carries_status_and_compact_line(self):
        qwen.track('scout', 'claude', 5, lambda: None)
        d = feed.timeline()
        e, = compact.annotate(d['events'])
        self.assertEqual((e['c']['who'], e['c']['state'], e['c']['icon']), ('qwen', 'ok', '✓'))
        self.assertEqual(json.loads(json.dumps(d))['status']['qwen']['recent']['doing'], 'local scout for Claude')

    def test_page_lists_qwen_and_mirrors_the_words(self):
        self.assertIn('id=w-qwen', HTML)
        self.assertIn("qwen:'Qwen (local)'", HTML)
        self.assertEqual(tuple(re.search(r"const VERBS='([^']+)'", HTML)[1].split()), tui.VERBS)

    @unittest.skipUnless(shutil.which('node'), 'node not installed')
    def test_page_picks_the_same_word_as_the_terminal(self):
        js = re.search(r"const VERBS=.*?\nfunction verb.*?\n", HTML, re.S)[0]
        js += "for(const w of ['codex','claude','qwen'])for(const t of [0,14,15,1e9,1797625941.5])console.log(verb(w,t));"
        out = subprocess.run(['node', '-e', js], capture_output=True, text=True, timeout=20).stdout.split()
        self.assertEqual(out, [tui.activity_verb(w, t) for w in ('codex', 'claude', 'qwen')
                               for t in (0, 14, 15, 1e9, 1797625941.5)])


if __name__ == '__main__':
    unittest.main()
