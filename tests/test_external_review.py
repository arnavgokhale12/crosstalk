"""Regression tests for the Dec 18 2026 external code review (P1 viewer XSS, P2 terminal escapes,
P3/P4 wake child, P7 CI)."""
import json
import re
import shutil
import subprocess
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from crosstalk import web

SRC = Path(__file__).resolve().parents[1] / 'src' / 'crosstalk'
HTML = (SRC / 'index.html').read_text()
JS = (SRC / 'app.js').read_text()


class ViewerXSS(unittest.TestCase):
    """P1: escaped attributes, no inline script, and a CSP that forbids inline script."""

    def test_no_inline_script(self):
        self.assertEqual(re.findall(r'<script(?![^>]*\bsrc=)[^>]*>', HTML), [])
        self.assertIn('<script src=/app.js></script>', HTML)
        self.assertNotRegex(HTML, r'\son[a-z]+=')                 # no inline event handlers either

    def test_esc_escapes_quotes(self):
        m = re.search(r'^const esc=.*$', JS, re.M)
        self.assertIsNotNone(m)
        node = shutil.which('node')
        if not node:
            for c in ('&quot;', '&#39;', '&lt;', '&gt;', '&amp;'):
                self.assertIn(c, m[0])
            return
        out = subprocess.run([node, '-e', m[0] + ';process.stdout.write(esc(`"x" onmouseover=\'a\' <b>&`))'],
                             capture_output=True, text=True, timeout=30).stdout
        self.assertEqual(out, '&quot;x&quot; onmouseover=&#39;a&#39; &lt;b&gt;&amp;')

    def test_served_with_csp(self):
        srv = ThreadingHTTPServer(('127.0.0.1', 0), web.make_handler(HTML.encode(), 12, script=JS.encode()))
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)
        base = f'http://127.0.0.1:{srv.server_address[1]}'
        with urllib.request.urlopen(base + '/') as r:
            csp = r.headers['Content-Security-Policy']
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("'unsafe-inline'", csp.split('script-src')[1].split(';')[0])
        self.assertIn("default-src 'none'", csp)
        self.assertIn("frame-ancestors 'none'", csp)
        with urllib.request.urlopen(base + '/app.js') as r:
            self.assertTrue(r.headers['Content-Type'].startswith('text/javascript'))
            self.assertEqual(r.read().decode(), JS)

    def test_script_ships_with_the_package(self):
        from importlib.resources import files
        self.assertTrue(files('crosstalk').joinpath('app.js').is_file())



class TerminalEscapes(unittest.TestCase):
    """P2: escape sequences and control bytes from logs or agents never reach a terminal."""

    NASTY = ('ok\x1b[2J\x1b[H\x1b]0;pwned\x07\x1b]52;c;ZXZpbA==\x1b\\\x1bPq#0\x1b\\\x9b31m'
             '\x9d8;;http://x\x9c\x07\x08\x00done\n\tnext')

    def test_strip_controls(self):
        from crosstalk.safetext import strip_controls
        self.assertEqual(strip_controls(self.NASTY), 'okdone\n\tnext')
        self.assertEqual(strip_controls('plain — ünïcode ✓'), 'plain — ünïcode ✓')
        self.assertEqual(strip_controls(None), '')

    def test_coordinator_clip_and_decisions(self):
        from crosstalk import orchestrate as o
        self.assertNotIn('\x1b', o.clip(self.NASTY))
        said = []
        c = o.Coordinator.__new__(o.Coordinator)
        c.out = said.append
        st = {'decisions': []}
        c.decide(st, 'agent said ' + self.NASTY)
        self.assertFalse(any(ch in st['decisions'][0] + said[0] for ch in '\x1b\x9b\x9d\x07\x00'))

    def test_feed_events_are_clean(self):
        from crosstalk import feed
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as home:
            proj = Path(home) / 'claude' / 'projects' / 'p'
            proj.mkdir(parents=True)
            import time
            now = time.time()
            (proj / 's.jsonl').write_text(json.dumps({
                'type': 'user', 'sessionId': 's', 'timestamp': time.strftime('%Y-%m-%dT%H:%M:%S.000Z', time.gmtime(now)),
                'message': {'role': 'user', 'content': 'hello ' + self.NASTY}}, separators=(',', ':')) + '\n')
            with mock.patch.object(feed, 'CLAUDE_HOME', Path(home) / 'claude', create=True), \
                    mock.patch.object(feed, 'CODEX_HOME', Path(home) / 'codex'):
                feed._claude_state.clear() if hasattr(feed, '_claude_state') else None
                d = feed.timeline(hours=1, now=now + 1)
        texts = [e['text'] for e in d['events']]
        self.assertTrue(texts and any('hello' in t for t in texts), texts)
        self.assertTrue(all('\x1b' not in t and '\x9b' not in t for t in texts), texts)


class WakeChild(unittest.TestCase):
    """P3/P4: the detached wake child runs outside the project and without the bypass opt-in."""

    def test_spawn_child_cwd_and_env(self):
        from crosstalk import wake
        from unittest import mock
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            run = Path(d) / 'run'
            run.mkdir()
            p = {'job': run / 'job.json', 'log': run / 'log'}
            seen = {}

            class P:
                pid = 4242

            def popen(argv, **kw):
                seen.update(kw, argv=argv)
                return P()
            with mock.patch.dict(os.environ, CROSSTALK_CLAUDE_SKIP_PERMISSIONS='1'), \
                    mock.patch.object(wake.subprocess, 'Popen', popen):
                wake.spawn_child(Path(d) / 'project', p)
            wake._detached.clear()
        self.assertEqual(seen['cwd'], str(run))
        self.assertNotIn('CROSSTALK_CLAUDE_SKIP_PERMISSIONS', seen['env'])

    def test_env_alone_never_enables_bypass(self):
        from crosstalk import orchestrate as o, permissions
        from unittest import mock
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as home, mock.patch.dict(os.environ, HOME=home,
                                                                  CROSSTALK_CLAUDE_SKIP_PERMISSIONS='1'):
            self.assertFalse(o.claude_skip_permissions(project=home))
            self.assertFalse(permissions.skip_claude_permissions(home))


class CoordinatorImportPath(unittest.TestCase):
    """P3: the queue's coordinator never imports a `crosstalk` package planted in the project folder."""

    def test_planted_package_is_not_imported(self):
        import os
        import sys
        import tempfile
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
        import ready_queue as rq
        with tempfile.TemporaryDirectory() as d:
            bad = Path(d) / 'crosstalk'
            bad.mkdir()
            marker = Path(d) / 'ran'
            (bad / '__init__.py').write_text(f'open({str(marker)!r}, "w").close()\nraise SystemExit(99)\n')
            env = dict(os.environ, PYTHONPATH=str(SRC.parent))
            r = subprocess.run([sys.executable, '-c', rq.COORD_CODE, '--help'], cwd=d, env=env,
                               capture_output=True, text=True, timeout=60)
            self.assertFalse(marker.exists(), r.stderr)
            self.assertEqual(r.returncode, 0, r.stderr)


class ContinuousIntegration(unittest.TestCase):
    """P7: CI runs the suite on the supported Pythons and both operating systems, both ways."""

    def test_workflow(self):
        wf = (SRC.parents[1] / '.github' / 'workflows' / 'ci.yml').read_text()
        for v in ('"3.9"', '"3.11"', '"3.13"', 'ubuntu-latest', 'macos-latest',
                  'unittest discover -s tests', 'READY_QUEUE_WORKER=1 CROSSTALK_RUN_DEPTH=1'):
            self.assertIn(v, wf)



class SecondPass(unittest.TestCase):
    """Codex review of the P1-P7 batch: remaining escape paths and the wake child's state folder."""

    NASTY = TerminalEscapes.NASTY

    def test_status_output_is_clean(self):
        from crosstalk import orchestrate as o
        import os
        import tempfile
        from unittest import mock
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/state'):
            proj = Path(d) / 'p'
            proj.mkdir()
            c = o.Coordinator.__new__(o.Coordinator)
            c.project = proj.resolve()
            st = c.new_state('g' + self.NASTY, 'claude', 'claude', True, False)
            st.update(status='paused', pause_reason='r' + self.NASTY, decisions=['d' + self.NASTY],
                      steps=[dict(id=1, title='t' + self.NASTY, state='done', deps=[], kind='write', size='small')])
            o.save_state(st)
            lines = []
            o.status(str(proj), out=lines.append, snap_fn=lambda: {})
        self.assertTrue(lines)
        self.assertFalse(any(ch in ''.join(lines) for ch in '\x1b\x9b\x9d\x07\x00'), lines)

    def test_windows_notes_drop_c1(self):
        from crosstalk import windows
        self.assertFalse(any(ch in windows.clean('a\x9b31mb\x9d8;;x\x9cc') for ch in '\x9b\x9d\x9c'))

    def test_wake_child_state_dir_is_absolute(self):
        from crosstalk import wake
        from unittest import mock
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            run = Path(d) / 'run'
            run.mkdir()
            seen = {}

            class P:
                pid = 1

            with mock.patch.dict(os.environ, CROSSTALK_STATE_DIR='rel/state'), \
                    mock.patch.object(wake.subprocess, 'Popen', lambda argv, **kw: seen.update(kw) or P()):
                wake.spawn_child(Path(d), {'job': run / 'job.json', 'log': run / 'log'})
            wake._detached.clear()
        self.assertTrue(os.path.isabs(seen['env']['CROSSTALK_STATE_DIR']))
        self.assertEqual(seen['env']['CROSSTALK_STATE_DIR'], str(Path('rel/state').resolve()))

    def test_wake_child_state_dir_matches_the_parent_through_symlinks(self):
        from crosstalk import orchestrate as o, wake
        from unittest import mock
        import os
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            real = Path(d) / 'deep' / 'real'
            real.mkdir(parents=True)
            (Path(d) / 'link').symlink_to(real)
            tricky = str(Path(d) / 'link' / '..' / 'state')          # `..` after a symlink
            run = Path(d) / 'run'
            run.mkdir()
            seen = {}

            class P:
                pid = 1
            with mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=tricky, XDG_STATE_HOME=tricky), \
                    mock.patch.object(wake.subprocess, 'Popen', lambda argv, **kw: seen.update(kw) or P()):
                parent = o.state_root().resolve()
                want_xdg = str(Path(tricky).resolve())
                wake.spawn_child(Path(d), {'job': run / 'job.json', 'log': run / 'log'})
            wake._detached.clear()
        self.assertEqual(seen['env']['CROSSTALK_STATE_DIR'], str(parent))
        self.assertEqual(seen['env']['CROSSTALK_STATE_DIR'], str(Path(d).resolve() / 'deep' / 'state'))
        self.assertEqual(seen['env']['XDG_STATE_HOME'], want_xdg)


if __name__ == '__main__':
    unittest.main()
