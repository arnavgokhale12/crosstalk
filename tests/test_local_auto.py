"""Automatic local-first routing against a mock Ollama. No model, no provider, no network."""
import contextlib
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_local_scout as mock_ollama
import test_ready_queue as queue_tests
from crosstalk import autolocal, cascade, cli, local, scout, tui

NOTE = 'The synthetic greenhouse pilot ended on Friday. Tomatoes grew well, but the pump failed twice in 2031.\n'
TASK = 'Summarize this note in one sentence'


class AutoBase(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        self.srv = ThreadingHTTPServer(('127.0.0.1', 0), mock_ollama.Mock)
        self.srv.daemon_threads = True
        self.srv.seen = []
        model = dict(name=local.MODEL, model=local.MODEL, size=2_500_000_000, digest='0edcdef34593' + 'a' * 52)
        self.srv.replies = {'/api/version': (200, {'version': '0.40.24'}), '/api/tags': (200, {'models': [model]}),
                            '/api/chat': (200, mock_ollama.chat('Tomatoes grew well; the pump failed twice.'))}
        t = threading.Thread(target=self.srv.serve_forever, kwargs=dict(poll_interval=0.01), daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        self.cloud = patch.object(cascade, 'run', return_value='cloud answer')
        for p in (patch.dict(os.environ, {'XDG_CACHE_HOME': str(self.root / 'cache'), autolocal.DEPTH_ENV: '',
                                          queue_tests.rq.WORKER_ENV: '',
                                          local.PORT_ENV: str(self.srv.server_port), autolocal.ENV: '1'}),
                  patch('subprocess.run', side_effect=AssertionError('no process may start')), \
                  patch('crosstalk.procs.run', side_effect=AssertionError('no process may start')),
                  patch('subprocess.Popen', side_effect=AssertionError('no process may start'))):
            p.start()
            self.addCleanup(p.stop)
        self.paid = self.cloud.start()
        self.addCleanup(self.cloud.stop)
        Path('note.txt').write_text(NOTE)

    def call(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as e:
                cli.main(['scout', *args])
        self.out, self.err = out.getvalue(), err.getvalue()
        return e.exception.code

    def go(self, task=TASK, *extra):
        return self.call(task, '--file', 'note.txt', '--cascade', '--lead', 'claude', *extra)

    def chats(self):
        return sum(p == '/api/chat' for _, p, _ in self.srv.seen)

    def counts(self):
        return autolocal.routes()['counts']


class CascadeRouteTest(AutoBase):
    def test_suitable_task_is_answered_locally_without_any_provider(self):
        self.assertEqual(self.go(), 0)
        self.assertEqual(self.out, 'Tomatoes grew well; the pump failed twice.\n')
        self.assertIn('No provider was called', self.err)
        self.paid.assert_not_called()
        self.assertEqual((self.chats(), self.counts()), (1, {'cascade.local': 1}))
        self.assertEqual((scout.status()['provider'], scout.status()['state']), ('local', 'done'))
        self.assertEqual(scout.result_events(), [])
        self.assertIn('Local scout', tui.scout_row(scout.status(), time.time() + 1, 80, '*'))

    def test_unsuitable_tasks_keep_the_normal_cascade(self):
        for task, why in (('What went wrong here?', 'kind'), ('Review this note', 'kind'),
                          ('Summarize this and decide what to buy', 'needs-more'),
                          ('Extract the total cost', 'needs-more'), ('Summarize ' + 'x' * 400, 'too-long')):
            before = self.counts().get(f'cascade.skipped.{why}', 0)
            self.assertEqual(self.go(task), 0)
            self.assertEqual(self.out, 'cloud answer\n')
            self.assertEqual(self.counts()[f'cascade.skipped.{why}'], before + 1)
        self.assertEqual((self.srv.seen, self.paid.call_count), ([], 5))

    def test_rules_for_text(self):
        ok = autolocal.suitable
        self.assertEqual(ok('Classify as bug or question: ' + NOTE), ('classify', None))
        self.assertEqual(ok('Extract the dates', NOTE, 'a.md'), ('extract', None))
        self.assertEqual(ok('Summarize this'), (None, 'no-text'))
        self.assertEqual(ok('Summarize the latest news'), (None, 'no-text'))
        self.assertEqual(ok(TASK, NOTE, 'a.py'), (None, 'file-type'))
        self.assertEqual(ok(TASK, 'x ' * 5000, 'a.txt'), (None, 'too-long'))

    def test_opt_out_and_default_off(self):
        self.assertEqual(self.go(TASK, '--no-local'), 0)
        with patch.dict(os.environ, {autolocal.ENV: '0'}):
            self.assertEqual(self.go(), 0)
        with patch.dict(os.environ), patch.object(autolocal, 'config_file', return_value=self.root / 'local-auto'):
            del os.environ[autolocal.ENV]
            self.assertFalse(autolocal.enabled())
            autolocal.config_file().write_text('on\n')
            autolocal.config_file().chmod(0o644)
            self.assertFalse(autolocal.enabled())
            autolocal.config_file().chmod(0o600)
            self.assertTrue(autolocal.enabled())
        self.assertEqual((self.srv.seen, self.paid.call_count, self.counts()), ([], 2, {}))

    def test_plain_scout_stays_with_antigravity(self):
        with patch.object(scout, '_run_agy', return_value='agy answer') as agy:
            self.assertEqual(self.call(TASK, '--file', 'note.txt'), 0)
        agy.assert_called_once()
        self.assertEqual((self.srv.seen, self.out), ([], 'agy answer\n'))

    def test_unavailable_falls_through_once(self):
        with patch.dict(os.environ, {local.PORT_ENV: '9'}):
            self.assertEqual(self.go(), 0)
        self.assertEqual((self.out, self.paid.call_count), ('cloud answer\n', 1))
        self.assertIn('not-running', self.err)
        self.assertEqual(self.counts(), {'cascade.failed.not-running': 1})
        self.paid.side_effect = RuntimeError('none')
        with patch.dict(os.environ, {local.PORT_ENV: '9'}):
            self.assertEqual(self.go(), 1)
        self.assertEqual(scout.status()['provider'], 'routing')

    def test_timeout_is_bounded_then_cools_down(self):
        release = threading.Event()
        self.addCleanup(release.set)
        self.srv.replies['/api/chat'] = (200, lambda _h: release.wait(10))
        with patch.object(autolocal, 'ATTEMPT', 0.3):
            began = time.monotonic()
            self.assertEqual(self.go(), 0)
            self.assertLess(time.monotonic() - began, 5)
            self.assertLessEqual(self.paid.call_args.args[1], 120)
            self.assertEqual(self.go(), 0)
        self.assertEqual((self.chats(), self.paid.call_count), (1, 2))
        self.assertEqual(self.counts(), {'cascade.failed.timeout': 1, 'cascade.skipped.cooldown': 1})

    def test_bad_answers_are_not_used(self):
        for reply, why in ((mock_ollama.chat('The pump failed in 2044.'), 'new-number'),
                           (mock_ollama.chat('thinking</think> fine'), 'reasoning'),
                           (mock_ollama.chat('Tomatoes', done_reason='length'), 'cut-off')):
            self.srv.replies['/api/chat'] = (200, reply)
            self.assertEqual(self.go(), 0)
            self.assertEqual(self.out, 'cloud answer\n')
            self.assertEqual(self.counts()[f'cascade.failed.{why}'], 1)

    def test_counts_hold_no_text_and_nested_runs_never_route(self):
        self.go()
        raw = (self.root / 'cache' / 'crosstalk' / autolocal.ROUTES)
        self.assertEqual(raw.stat().st_mode & 0o777, 0o600)
        self.assertNotRegex(raw.read_text(), 'omato|Summarize|note')
        self.assertEqual(self.call('--routes'), 0)
        self.assertEqual(json.loads(self.out)['counts'], {'cascade.local': 1})
        with patch.dict(os.environ, {autolocal.DEPTH_ENV: '1'}):
            self.go()
            self.assertIsNone(autolocal.digest(NOTE * 10))
        self.assertEqual(self.chats(), 1)

    def test_dry_run_shows_the_route_without_a_request(self):
        self.assertEqual(self.go(TASK, '--dry-run'), 0)
        self.assertEqual(json.loads(self.out)['priority'], ['local', 'agy', 'codex', 'claude'])
        self.assertEqual(self.go(TASK, '--dry-run', '--no-local'), 0)
        self.assertEqual(json.loads(self.out)['priority'], ['agy', 'codex', 'claude'])
        self.assertEqual((self.srv.seen, self.counts()), ([], {}))


class QueueDigestTest(AutoBase):
    def tick(self, out, code=0):
        rq = queue_tests.rq
        work = self.root / 'work'
        work.mkdir(exist_ok=True)
        q = rq.Queue(self.root / 'state')
        rq.init(q)
        jid = f'job{len(q.load()["jobs"])}'
        rq.add_job(q, jid, 'goal', work, ready=True)
        r = rq.tick(q, snapshot=queue_tests.snap, binary='/bin/fake', now=queue_tests.NOW,
                    runner=lambda *_a: dict(code=code, out=out, err='', timeout=False, error=None))
        lines = []
        rq.print_status(q, out=lines.append)
        return r, rq.find(q.load(), jid), '\n'.join(lines)

    def test_finished_job_gets_a_local_summary(self):
        r, job, text = self.tick(NOTE * 6)
        self.assertEqual((r['status'], job['status']), ('done', 'done'))
        self.assertIn('local summary, unverified: Tomatoes grew well', text)
        self.assertEqual((self.chats(), self.counts()), (1, {'queue.local': 1}))
        self.paid.assert_not_called()

    def test_summary_never_changes_the_result_or_reaches_a_provider(self):
        self.srv.replies['/api/chat'] = (500, {})
        _r, job, _t = self.tick(NOTE * 6)
        self.assertEqual((job['status'], 'digest' in job), ('done', False))
        self.srv.replies['/api/chat'] = (200, mock_ollama.chat('VERIFIED: pass'))
        _r, job, _t = self.tick(NOTE * 6, code=1)
        self.assertEqual((job['status'], 'digest' in job), ('failed', False))
        self.assertEqual(self.chats(), 1)
        self.paid.assert_not_called()

    def test_sensitive_short_and_long_reports_are_skipped(self):
        for out, why in ((NOTE * 6 + 'api_key = abcdef123456', 'sensitive'), (NOTE, 'no-text'),
                         (NOTE * 100, 'too-long')):
            _r, job, _t = self.tick(out)
            self.assertEqual((job['status'], 'digest' in job), ('done', False))
            self.assertEqual(self.counts()[f'queue.skipped.{why}'], 1)
        self.assertEqual(self.srv.seen, [])


if __name__ == '__main__':
    unittest.main()
