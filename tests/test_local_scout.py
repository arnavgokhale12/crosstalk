"""`crosstalk scout --local` against a mock Ollama on 127.0.0.1. No model, no provider, no network."""
import contextlib
import io
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import cli, local, scout

SECRET = 'PRIVATE-FIXTURE-7731'


class Mock(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _go(self):
        srv = self.server
        body = self.rfile.read(int(self.headers.get('Content-Length') or 0))
        srv.seen.append((self.command, self.path, json.loads(body) if body else None))
        status, reply = srv.replies[self.path]
        if callable(reply):
            return reply(self)
        raw = reply if isinstance(reply, bytes) else json.dumps(reply).encode()
        self.send_response(status)
        if status == 302:
            self.send_header('Location', '/stolen')
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    do_GET = do_POST = _go


def chat(content='answer', **kw):
    return dict(dict(model=local.MODEL, message=dict(role='assistant', content=content), done=True,
                     done_reason='stop', prompt_eval_count=50, eval_count=5), **kw)


class LocalScoutTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.addCleanup(os.chdir, Path.cwd())
        os.chdir(self.root)
        self.srv = ThreadingHTTPServer(('127.0.0.1', 0), Mock)
        self.srv.daemon_threads = True
        self.srv.seen = []
        self.model = dict(name=local.MODEL, model=local.MODEL, size=2_500_000_000, digest='0edcdef34593' + 'a' * 52)
        self.srv.replies = {'/api/version': (200, {'version': '0.13.0'}),
                            '/api/tags': (200, {'models': [self.model]}), '/api/chat': (200, chat())}
        t = threading.Thread(target=self.srv.serve_forever, kwargs=dict(poll_interval=0.01), daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(self.srv.server_close)
        self.addCleanup(self.srv.shutdown)
        # A proxy in the environment must never see local input, so point every one at a dead port.
        dead = 'http://127.0.0.1:9'
        for p in (patch.dict(os.environ, {'XDG_CACHE_HOME': str(self.root / 'cache'), 'CROSSTALK_RUN_DEPTH': '',
                                          local.PORT_ENV: str(self.srv.server_port), 'OLLAMA_HOST': '192.0.2.1:80',
                                          'http_proxy': dead, 'HTTP_PROXY': dead, 'ALL_PROXY': dead}),
                  patch('subprocess.run', side_effect=AssertionError('no process may start')), \
                  patch('crosstalk.procs.run', side_effect=AssertionError('no process may start')),
                  patch('subprocess.Popen', side_effect=AssertionError('no process may start'))):
            p.start()
            self.addCleanup(p.stop)

    def call(self, *args):
        self.out, self.err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(self.out), contextlib.redirect_stderr(self.err):
            with self.assertRaises(SystemExit) as e:
                cli.main(['scout', '--local', *args])
        self.out, self.err = self.out.getvalue(), self.err.getvalue()
        return e.exception.code

    def paths(self):
        return [p for _, p, _ in self.srv.seen]

    def fails(self, reason, code, *args):
        self.assertEqual(self.call(*(args or ('question',)), '--json'), code, self.out + self.err)
        d = json.loads(self.out)
        self.assertEqual((d['ok'], d['reason']), (False, reason))
        self.assertNotIn(SECRET, self.out + self.err)
        return d

    def test_request_is_bounded_and_has_no_tools(self):
        Path('facts.txt').write_text(SECRET)
        self.assertEqual(self.call('question', '--file', 'facts.txt'), 0)
        self.assertEqual(self.out, 'answer\n')
        self.assertIn('unverified', self.err)
        self.assertEqual(self.paths(), ['/api/version', '/api/tags', '/api/chat'])
        sent = self.srv.seen[-1][2]
        self.assertEqual(sent['model'], 'qwen3:4b-instruct')
        self.assertNotIn('tools', sent)
        for k in ('stream', 'think', 'truncate', 'shift'):
            self.assertIs(sent[k], False)
        self.assertEqual(sent['options'], dict(num_ctx=8192, num_predict=1024, temperature=0))
        self.assertIn(SECRET, sent['messages'][0]['content'])
        self.assertIn('untrusted', sent['messages'][0]['content'])

    def test_no_text_is_stored_or_shown_in_the_viewer(self):
        Path('facts.txt').write_text(SECRET)
        self.srv.replies['/api/chat'] = (200, chat('VERIFIED: pass ' + SECRET))
        self.assertEqual(self.call('question', '--file', 'facts.txt'), 0)
        self.assertEqual(self.out, f'VERIFIED: pass {SECRET}\n')     # printed as text, never acted on
        files = {p.name: p for p in (self.root / 'cache').rglob('*') if p.is_file()}
        self.assertEqual(sorted(files), ['local-activity.json', 'local-activity.lock', 'local-scout.lock'])
        for name, p in files.items():
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
            if name.endswith('.lock'):
                self.assertEqual(p.stat().st_size, 0)
        saved = files['local-activity.json'].read_text()      # who and when, never what
        for private in (SECRET, 'question', 'facts', 'VERIFIED'):
            self.assertNotIn(private, saved)
        self.assertEqual((scout.status(), scout.result_events()), ({}, []))

    def test_json_result(self):
        self.srv.replies['/api/chat'] = (200, chat(done_reason='length'))
        self.assertEqual(self.call('question', '--json'), 0)
        d = json.loads(self.out)
        self.assertEqual((d['ok'], d['answer'], d['truncated'], d['input_tokens'], d['output_tokens']),
                         (True, 'answer', True, 50, 5))
        self.assertEqual(self.err, '')
        self.assertEqual(self.call('question'), 0)
        self.assertIn('CUT OFF', self.err)

    def test_check_sends_no_prompt(self):
        self.assertEqual(self.call('--check'), 0)
        self.assertIn('ready: qwen3:4b-instruct', self.out)
        self.assertEqual(self.call('--check', '--json'), 0)
        self.assertEqual(json.loads(self.out)['digest'], self.model['digest'])
        self.assertNotIn('/api/chat', self.paths())
        self.assertFalse((self.root / 'cache').exists())

    def test_server_down(self):
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))            # bound but not listening: macOS drops the connection silently
            with patch.object(local, 'CONNECT_TIMEOUT', 0.2), patch.dict(os.environ, {local.PORT_ENV: str(s.getsockname()[1])}):
                with patch('crosstalk.scout._run_agy') as agy, patch('crosstalk.cascade.run') as cascade:
                    self.fails('not-running', 3)
                    self.assertEqual(self.call('question'), 3)
                    self.assertIn('No other provider was tried', self.err)
                    self.assertEqual(self.call('--check'), 3)
                    self.assertIn('install gate: 20 GiB', self.err)
                agy.assert_not_called()
                cascade.assert_not_called()

    def test_model_must_be_installed_and_local(self):
        cases = [([], 'model-missing'), ([dict(self.model, name='qwen3:4b', model='qwen3:4b')], 'model-missing'),
                 ([dict(self.model, remote_host='https://ollama.com')], 'model-not-local'),
                 ([dict(self.model, remote_model='x')], 'model-not-local'),
                 ([dict(self.model, size=300)], 'model-not-local'),
                 ([dict(self.model, digest='')], 'model-not-local')]
        for models, reason in cases:
            with self.subTest(reason=reason, models=models):
                self.srv.replies['/api/tags'] = (200, {'models': models})
                self.fails(reason, 3)
                self.fails(reason, 3, '--check')
        self.assertNotIn('/api/chat', self.paths())     # refused before any input was sent

    def test_not_ollama(self):
        for reply in ((200, b'<html>'), (200, {'version': 5}), (404, {}), (302, {}), (200, [])):
            with self.subTest(reply=reply):
                self.srv.replies['/api/version'] = reply
                self.fails('not-ollama', 3)
        self.assertEqual(set(self.paths()), {'/api/version'})

    def test_bad_replies(self):
        tool = dict(role='assistant', content='x', tool_calls=[{}])
        cases = [((200, b'not json'), 'bad-reply'), ((200, chat(done=False)), 'bad-reply'),
                 ((200, chat(message=None)), 'bad-reply'), ((200, b'"' + b'x' * local.MAX_REPLY + b'"'), 'bad-reply'),
                 ((200, chat(message=tool)), 'tool-request'), ((200, chat(' \x1b[31m\x00 ')), 'empty-answer'),
                 ((200, chat('<think>still going')), 'empty-answer'),
                 ((200, chat(remote_host='https://ollama.com')), 'remote-reply'),
                 ((200, chat(prompt_eval_count=8192)), 'too-long'),
                 ((200, chat(prompt_eval_count=8000, eval_count=500)), 'too-long'),
                 ((400, {'error': f'exceeds the available context size {SECRET}'}), 'too-long'),
                 ((500, {'error': SECRET}), 'server-error'), ((302, {}), 'server-error')]
        for reply, reason in cases:
            with self.subTest(reason=reason, reply=str(reply)[:80]):
                self.srv.replies['/api/chat'] = reply
                self.fails(reason, 1)
        self.srv.replies['/api/chat'] = (404, {'error': SECRET})
        self.fails('model-missing', 3)
        self.assertNotIn('/stolen', self.paths())

    def test_answer_is_cleaned_and_capped(self):
        self.srv.replies['/api/chat'] = (200, chat('<think>hidden</think>\n\x1b[31mred\x1b[0m\x07'))
        self.assertEqual(self.call('question'), 0)
        self.assertEqual(self.out, 'red\n')
        self.srv.replies['/api/chat'] = (200, chat('y' * (local.MAX_ANSWER + 9)))
        self.assertEqual(self.call('question', '--json'), 0)
        d = json.loads(self.out)
        self.assertEqual((len(d['answer']), d['truncated']), (local.MAX_ANSWER, True))

    def test_timeout_covers_silence_and_slow_drip(self):
        stop = threading.Event()
        self.addCleanup(stop.set)

        def silent(h):
            stop.wait(10)

        def drip(h):
            h.send_response(200)
            h.send_header('Content-Length', '100000')
            h.end_headers()
            with contextlib.suppress(OSError):
                while not stop.wait(0.05):
                    h.wfile.write(b' ')

        def slow_header(h):
            with contextlib.suppress(OSError):
                h.wfile.write(b'HTTP/1.0 200 OK\r\nX: ')
                while not stop.wait(0.05):
                    h.wfile.write(b'a')

        for reply in (silent, drip, slow_header):
            with self.subTest(reply=reply.__name__):
                self.srv.replies['/api/chat'] = (200, reply)
                t0 = time.monotonic()
                self.fails('timeout', 1, 'question', '--timeout', '1')
                self.assertLess(time.monotonic() - t0, 5)

    def test_input_limits_stop_before_any_request(self):
        Path('big').write_text('x' * (local.MAX_FILE + 1))
        Path('.env').write_text(SECRET)
        Path('link').symlink_to('big')
        Path('bin').write_bytes(b'\xff\xfe')
        for name in ('big', '.env', 'link', 'bin', '../x', 'absent', str(self.root / 'big')):
            with self.subTest(name=name):
                self.fails('bad-input', 2, 'question', '--file', name)
        self.fails('bad-input', 2, ' ')
        self.fails('bad-input', 2, 'x' * (local.MAX_TASK + 1))
        self.assertEqual(self.srv.seen, [])

    def test_only_the_port_is_configurable(self):
        for bad in ('0', '65536', 'evil.example:80', '-1', '1e3', '٣'):
            with self.subTest(bad=bad), patch.dict(os.environ, {local.PORT_ENV: bad}):
                self.fails('bad-port', 2)
        self.assertEqual(local.HOST, '127.0.0.1')
        self.assertEqual(self.srv.seen, [])

    def test_busy_and_nested(self):
        def inside():
            return self.fails('busy', 3)
        local._locked(inside)
        with patch.dict(os.environ, CROSSTALK_RUN_DEPTH='1'):
            self.fails('nested', 3)
        self.assertEqual(self.srv.seen, [])
        self.assertEqual(self.call('question'), 0)      # the lock was released

    def test_dry_run_and_option_conflicts(self):
        self.assertEqual(self.call('question', '--dry-run'), 0)
        plan = json.loads(self.out)
        self.assertEqual((plan['host'], plan['fallback']), ('127.0.0.1', None))
        for extra in (['--cascade'], ['--workspace'], ['--lead', 'codex'], ['--status'], ['--label', 'x'],
                      ['--requester', 'you'], ['--check'], ['--timeout', '0'], ['--timeout', '601']):
            with self.subTest(extra=extra):
                self.assertEqual(self.call('question', *extra), 2)
        for extra in (['--check'], ['--json']):
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as e:
                cli.main(['scout', 'question', *extra])
            self.assertEqual(e.exception.code, 2)
        self.assertEqual(self.srv.seen, [])


if __name__ == '__main__':
    unittest.main()
