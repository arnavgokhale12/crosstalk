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



def _alive(pid):
    import os
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:                                  # a zombie awaiting its parent counts as gone
        import subprocess as sp
        st = sp.run(['ps', '-o', 'stat=', '-p', str(pid)], capture_output=True, text=True).stdout.strip()
        return bool(st) and not st.startswith('Z')
    except OSError:
        return True


GRANDCHILD = ("import os, subprocess, sys, time\n"
              "p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
              "open(sys.argv[1], 'w').write(str(p.pid))\n"
              "sys.stdout.write('started'); sys.stdout.flush()\n"
              "time.sleep(float(sys.argv[2]))\n")


class ProcessGroups(unittest.TestCase):
    """P5: an agent call never leaves its process tree running after a timeout, an interrupt or its exit."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def grandchild(self):
        import time
        pidf = self.dir / 'pid'
        for _ in range(100):
            if pidf.exists() and pidf.read_text():
                return int(pidf.read_text())
            time.sleep(0.05)
        self.fail('grandchild never started')

    def gone(self, pid):
        import time
        for _ in range(100):
            if not _alive(pid):
                return True
            time.sleep(0.05)
        return False

    def test_timeout_kills_the_grandchild(self):
        import sys
        from crosstalk import procs
        with self.assertRaises(subprocess.TimeoutExpired) as e:
            procs.run([sys.executable, '-c', GRANDCHILD, str(self.dir / 'pid'), '30'], input='x', timeout=1.5)
        self.assertIn('started', e.exception.stdout)
        self.assertTrue(self.gone(self.grandchild()))
        self.assertEqual(procs.live(), 0)

    def test_exit_stops_what_it_left_running(self):
        import sys
        from crosstalk import procs
        r = procs.run([sys.executable, '-c', GRANDCHILD, str(self.dir / 'pid'), '0'], timeout=30)
        self.assertEqual((r.returncode, r.stdout), (0, 'started'))
        self.assertTrue(self.gone(self.grandchild()))

    def test_kill_all_stops_a_running_call(self):
        import sys
        import threading
        from crosstalk import procs
        box = {}

        def call():
            try:
                box['r'] = procs.run([sys.executable, '-c', GRANDCHILD, str(self.dir / 'pid'), '30'], timeout=60)
            except BaseException as e:      # pragma: no cover
                box['e'] = e
        t = threading.Thread(target=call)
        t.start()
        pid = self.grandchild()
        self.addCleanup(procs.reset)
        self.assertEqual(procs.kill_all(), 1)
        t.join(10)
        self.assertFalse(t.is_alive())
        self.assertTrue(self.gone(pid))
        self.assertLess(box['r'].returncode, 0)             # killed by a signal

    def test_interrupt_in_the_caller_kills_the_group(self):
        import sys
        import signal
        import threading
        import os
        from crosstalk import procs
        old = signal.signal(signal.SIGINT, signal.default_int_handler)   # another test may have replaced it
        self.addCleanup(signal.signal, signal.SIGINT, old)
        threading.Timer(1.0, lambda: os.kill(os.getpid(), signal.SIGINT)).start()
        with self.assertRaises(KeyboardInterrupt):
            procs.run([sys.executable, '-c', GRANDCHILD, str(self.dir / 'pid'), '30'], timeout=60)
        self.assertTrue(self.gone(self.grandchild()))
        self.assertEqual(procs.live(), 0)

    def test_coordinator_interrupt_kills_agents_before_saving(self):
        from crosstalk import orchestrate as o
        from unittest import mock
        order = []
        c = o.Coordinator.__new__(o.Coordinator)
        c.out = lambda s: None
        c.save = lambda st: order.append('save')
        c.workers = []
        st = dict(steps=[dict(id=1, state='running', kind='write')], decisions=[], status='running')
        c.take_answer = lambda st, answer: None
        with mock.patch.object(o.procs, 'kill_all', lambda: order.append('kill')), \
                mock.patch.object(o, 'normalize', lambda st: None), \
                mock.patch.object(o.Coordinator, 'prepare', side_effect=KeyboardInterrupt):
            rc = c.loop(st, cont=False)
        self.assertEqual(rc, 130)
        self.assertEqual(order, ['kill', 'save'])              # agents stopped before the checkpoint says so
        self.assertEqual(st['steps'][0]['state'], 'interrupted')


class OutputDecoding(unittest.TestCase):
    """P12: a stray byte never crashes a finished call; huge output is bounded; temp files always go."""

    def test_invalid_utf8_is_replaced(self):
        import sys
        from crosstalk import procs
        r = procs.run([sys.executable, '-c', 'import sys; sys.stdout.buffer.write(b"ok \\xff\\xfe end")'],
                      timeout=30)
        self.assertEqual(r.stdout, 'ok \ufffd\ufffd end')

    def test_output_is_bounded(self):
        import sys
        from crosstalk import procs
        r = procs.run([sys.executable, '-c', 'import sys; sys.stdout.write("a" * 1000 + "b" * 100000 + "z" * 3000)'],
                      timeout=30, limit=4000)
        self.assertTrue(r.stdout.startswith('a' * 1000))
        self.assertTrue(r.stdout.endswith('z' * 3000))
        self.assertIn('output cut', r.stdout)
        self.assertLess(len(r.stdout), 4200)

    def test_codex_outfile_removed_on_any_error(self):
        import tempfile
        from crosstalk import orchestrate as o
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            rdir, proj = Path(d) / 'run', Path(d) / 'p'
            rdir.mkdir()
            proj.mkdir()
            with mock.patch.object(o.procs, 'run', side_effect=RuntimeError('boom')):
                with self.assertRaises(RuntimeError):
                    o.call('codex', '/bin/codex', 'researcher', 'prompt', str(proj), rdir)
            self.assertEqual(list(rdir.glob('.codex-last.*')), [])

    def test_codex_outfile_with_invalid_utf8(self):
        import tempfile
        from crosstalk import orchestrate as o
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            rdir, proj = Path(d) / 'run', Path(d) / 'p'
            rdir.mkdir()
            proj.mkdir()

            def fake(argv, **kw):
                Path(argv[argv.index('-o') + 1]).write_bytes(b'final \xff answer')
                return subprocess.CompletedProcess(argv, 0, '', '')
            with mock.patch.object(o.procs, 'run', fake):
                r = o.call('codex', '/bin/codex', 'researcher', 'prompt', str(proj), rdir)
            self.assertIn('final \ufffd answer', r['out'])
            self.assertEqual(list(rdir.glob('.codex-last.*')), [])



class TermSignal(unittest.TestCase):
    """P5: SIGTERM to `crosstalk run` kills the agent's whole tree and saves the run as interrupted."""

    def test_sigterm_during_an_agent_call(self):
        import os
        import signal
        import sys
        import tempfile
        import textwrap
        import time
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            proj, bin_ = d / 'proj', d / 'bin'
            proj.mkdir()
            bin_.mkdir()
            pidf = d / 'grandchild'
            for name in ('claude', 'codex'):
                f = bin_ / name
                f.write_text(textwrap.dedent(f"""\
                    #!{sys.executable}
                    import subprocess, sys, time
                    if '--version' in sys.argv:
                        print('1.0'); sys.exit(0)
                    sys.stdin.read()
                    p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])
                    open({str(pidf)!r}, 'w').write(str(p.pid))
                    time.sleep(120)
                    """))
                f.chmod(0o755)
            env = dict(os.environ, PATH=f'{bin_}{os.pathsep}{os.environ["PATH"]}', CROSSTALK_STATE_DIR=str(d / 'st'),
                       PYTHONPATH=str(SRC.parent), HOME=str(d), XDG_CACHE_HOME=str(d / 'cache'))
            for k in ('CROSSTALK_RUN_DEPTH', 'READY_QUEUE_WORKER', 'CROSSTALK_CLAUDE_SKIP_PERMISSIONS'):
                env.pop(k, None)
            p = subprocess.Popen([sys.executable, '-c', 'import sys; from crosstalk import orchestrate as o; '
                                  'sys.exit(o.main(sys.argv[1:]))', 'run', 'goal', '--project', str(proj),
                                  '--lead', 'claude', '--direct', '--no-wake'],
                                 env=env, cwd=str(d), stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
            for _ in range(300):
                if pidf.exists() and pidf.read_text() or p.poll() is not None:
                    break
                time.sleep(0.05)
            if p.poll() is not None:
                self.skipTest('coordinator did not reach an agent call here: ' + p.stdout.read()[-400:])
            gc = int(pidf.read_text())
            p.send_signal(signal.SIGTERM)
            out, _ = p.communicate(timeout=30)
            self.assertEqual(p.returncode, 130, out)
            for _ in range(100):
                if not _alive(gc):
                    break
                time.sleep(0.05)
            self.assertFalse(_alive(gc), 'the agent\'s child outlived the run')
            from crosstalk import orchestrate as o
            from unittest import mock
            with mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=str(d / 'st')):
                st = o.load_state(proj)
            self.assertEqual((st['status'], st['pause_reason']), ('paused', 'interrupted by user'))



class SecondReviewP5(unittest.TestCase):
    """Codex review of P5/P12: stop flag, every exit path, detached pipes, cut events, UTF-8 boundary."""

    def test_no_start_after_stop(self):
        import sys
        from crosstalk import procs
        self.addCleanup(procs.reset)
        procs.kill_all()
        with self.assertRaises(procs.Stopped):
            procs.run([sys.executable, '-c', 'pass'], timeout=10)
        procs.reset()
        self.assertEqual(procs.run([sys.executable, '-c', 'pass'], timeout=10).returncode, 0)

    def test_check_is_refused_after_stop(self):
        import sys
        from crosstalk import orchestrate as o, procs
        self.addCleanup(procs.reset)
        procs.kill_all()
        r = o.run_check(dict(argv=[sys.executable, '-c', 'pass'], timeout=10), '.')
        self.assertEqual((r['status'], r.get('err')), ('error', 'stopped'))

    def test_detached_descendant_holding_the_pipe(self):
        import sys
        import time
        from crosstalk import procs
        code = ("import subprocess, sys; subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(20)'], "
                "start_new_session=True); print('reply', flush=True)")
        t0 = time.monotonic()
        r = procs.run([sys.executable, '-c', code], timeout=30)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(r.stdout.strip(), 'reply')
        self.assertTrue(r.output_incomplete)
        self.assertIn('may be incomplete', r.stderr)

    def test_short_reply_before_exit_is_read(self):
        import sys
        from crosstalk import procs
        r = procs.run([sys.executable, '-c', 'import sys, time; print("hi", flush=True); time.sleep(0.5)'],
                      timeout=10)
        self.assertEqual((r.stdout, r.output_incomplete), ('hi\n', False))

    def test_large_stdin(self):
        import sys
        from crosstalk import procs
        data = 'x' * 3_000_000
        r = procs.run([sys.executable, '-c', 'import sys; print(len(sys.stdin.read()))'], input=data, timeout=60)
        self.assertEqual(r.stdout.strip(), str(len(data)))

    def test_utf8_across_the_head_boundary(self):
        from crosstalk import procs
        b = procs._Bounded(8)                           # head holds 2 bytes
        b.add('aé'.encode())                           # é's bytes straddle the head/tail split
        self.assertEqual(b.text(), 'aé')

    def test_cut_codex_events_fail_closed(self):
        import tempfile
        from crosstalk import orchestrate as o
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            rdir, proj = Path(d) / 'run', Path(d) / 'p'
            rdir.mkdir()
            proj.mkdir()

            def fake(argv, **kw):
                Path(argv[argv.index('-o') + 1]).write_text('looks fine')
                r = subprocess.CompletedProcess(argv, 0, '{"type":"thread.started","thread_id":"t"}\n', '')
                r.output_cut, r.output_incomplete = True, False
                return r
            with mock.patch.object(o.procs, 'run', fake):
                r = o.call('codex', '/bin/codex', 'executor', 'p', str(proj), rdir, structured=True)
        self.assertFalse(r['ok'])
        self.assertIn('events incomplete', r.get('err', '') + r.get('structured', ''))

    def test_any_loop_failure_stops_agents(self):
        from crosstalk import orchestrate as o
        from unittest import mock
        order = []
        c = o.Coordinator.__new__(o.Coordinator)
        c.out = lambda s: None
        c.save = lambda st: order.append('save')
        c.workers = []
        c.take_answer = lambda st, answer: None
        st = dict(steps=[dict(id=1, state='running', kind='write')], decisions=[], status='running')
        with mock.patch.object(o.procs, 'kill_all', lambda: order.append('kill')), \
                mock.patch.object(o, 'normalize', lambda st: None), \
                mock.patch.object(o.Coordinator, 'prepare', side_effect=OSError('disk full')):
            with self.assertRaises(OSError):
                c.loop(st, cont=False)
        self.assertEqual(order, ['kill'])

    def test_unstarted_worker_does_not_block_the_save(self):
        import threading
        from crosstalk import orchestrate as o
        from unittest import mock
        c = o.Coordinator.__new__(o.Coordinator)
        c.workers = [threading.Thread(target=lambda: None)]      # appended, never started
        with mock.patch.object(o.procs, 'kill_all', lambda: 0):
            c.stop_all()

    def test_scout_handles_sigterm(self):
        import inspect
        from crosstalk import scout
        self.assertIn('procs.term_as_interrupt()', inspect.getsource(scout._main))



class ThirdReviewP5(unittest.TestCase):
    """Codex second review of P5: closed pipes, check leftovers, read errors, signals during start."""

    def test_closed_pipes_still_time_out(self):
        import sys
        import time
        from crosstalk import procs
        code = "import os, time; os.close(1); os.close(2); time.sleep(30)"
        t0 = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired):
            procs.run([sys.executable, '-c', code], timeout=1.5)
        self.assertLess(time.monotonic() - t0, 10)
        self.assertEqual(procs.live(), 0)

    def test_background_writer_after_closing_pipes_is_killed(self):
        import sys
        import tempfile
        import time
        from crosstalk import procs
        with tempfile.TemporaryDirectory() as d:
            pidf = Path(d) / 'pid'
            code = ("import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
                    " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); open(%r, 'w').write(str(p.pid))" % str(pidf))
            procs.run([sys.executable, '-c', code], timeout=30)
            pid = int(pidf.read_text())
            for _ in range(100):
                if not _alive(pid):
                    break
                time.sleep(0.05)
            self.assertFalse(_alive(pid))

    def test_finished_check_leaves_nothing_running(self):
        import sys
        import tempfile
        import time
        from crosstalk import orchestrate as o
        with tempfile.TemporaryDirectory() as d:
            pidf = Path(d) / 'pid'
            code = ("import subprocess, sys; p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])"
                    "; open(%r, 'w').write(str(p.pid))" % str(pidf))
            r = o.run_check(dict(argv=[sys.executable, '-c', code], timeout=30), d)
            self.assertEqual(r['status'], 'pass')
            pid = int(pidf.read_text())
            for _ in range(100):
                if not _alive(pid):
                    break
                time.sleep(0.05)
            self.assertFalse(_alive(pid))

    def test_read_error_marks_output_incomplete(self):
        import sys
        from unittest import mock
        from crosstalk import procs
        real = procs.os.read
        calls = {'n': 0}

        def flaky(fd, n):
            if n == procs.CHUNK:                       # only the agent's output, not subprocess's own pipe
                calls['n'] += 1
                if calls['n'] == 1:
                    raise OSError(5, 'EIO')
            return real(fd, n)
        with mock.patch.object(procs.os, 'read', flaky):
            r = procs.run([sys.executable, '-c', 'print("x")'], timeout=10)
        self.assertTrue(r.output_incomplete)

    def test_interrupt_during_start_is_delivered_after_registration(self):
        import signal
        import sys
        from unittest import mock
        from crosstalk import procs
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real = subprocess.Popen
        seen = {}

        def popen(*a, **kw):
            p = real(*a, **kw)
            import os
            os.kill(os.getpid(), signal.SIGINT)        # lands while the child is being started
            seen['p'] = p
            return p
        with mock.patch.object(procs.subprocess, 'Popen', popen):
            with self.assertRaises(KeyboardInterrupt):
                procs.run([sys.executable, '-c', 'import time; time.sleep(30)'], timeout=60)
        p = seen['p']
        self.assertIsNotNone(p.poll() if p.poll() is not None else p.wait(timeout=10))
        self.assertEqual(procs.live(), 0)



class FourthReviewP5(unittest.TestCase):
    """Codex third review of P5: stop signal the queue sends, terminal hangup, incomplete plain replies."""

    def partial(self, argv, out, cut=False, incomplete=True):
        r = subprocess.CompletedProcess(argv, 0, out, '')
        r.output_cut, r.output_incomplete = cut, incomplete
        return r

    def test_queue_stops_with_sigterm_first(self):
        import sys
        sys.path.insert(0, str(SRC.parents[1] / 'scripts'))
        import ready_queue as rq
        import signal
        from unittest import mock
        sent = []

        class P:
            pid = 99999999

            def wait(self, timeout=None):
                return 0
        with mock.patch.object(rq.os, 'killpg', lambda pid, sig: sent.append(sig)):
            rq.stop_group(P(), grace=0)
        self.assertEqual(sent, [signal.SIGTERM, signal.SIGKILL])

    def test_sighup_takes_the_interrupt_path_unless_ignored(self):
        import signal
        from crosstalk import procs
        old = {s: signal.getsignal(s) for s in (signal.SIGHUP, signal.SIGTERM)}
        self.addCleanup(lambda: [signal.signal(s, h) for s, h in old.items()])
        signal.signal(signal.SIGHUP, signal.SIG_DFL)
        procs.term_as_interrupt()
        self.assertIs(signal.getsignal(signal.SIGHUP), procs._on_term)
        signal.signal(signal.SIGHUP, signal.SIG_IGN)          # nohup: respected
        procs.term_as_interrupt()
        self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        with self.assertRaises(KeyboardInterrupt):
            procs._on_term(signal.SIGHUP, None)

    def test_incomplete_plain_claude_reply_is_not_trusted(self):
        import tempfile
        from crosstalk import orchestrate as o
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(o.procs, 'run', lambda argv, **kw: self.partial(
                    argv, 'SUMMARY: done\nVERIFIED: pass - tests ok\n')):
                r = o.call('claude', '/bin/claude', 'executor', 'p', d, Path(d))
        self.assertFalse(r['ok'])
        self.assertIn('reply incomplete', r['err'])

    def test_codex_plain_reply_from_its_file_is_kept(self):
        import tempfile
        from crosstalk import orchestrate as o
        from unittest import mock
        with tempfile.TemporaryDirectory() as d:
            def fake(argv, **kw):
                Path(argv[argv.index('-o') + 1]).write_text('final answer')
                return self.partial(argv, 'noise')
            with mock.patch.object(o.procs, 'run', fake):
                r = o.call('codex', '/bin/codex', 'researcher', 'p', d, Path(d))
        self.assertTrue(r['ok'], r)
        self.assertEqual(r['out'], 'final answer')

    def test_cascade_and_scout_refuse_incomplete_replies(self):
        from crosstalk import cascade, scout
        from unittest import mock
        with mock.patch.object(cascade.procs, 'run', lambda argv, **kw: self.partial(argv, 'answer')):
            with self.assertRaises(RuntimeError):
                cascade._run_text('claude', '/bin/claude', 'prompt', 30)
        with mock.patch.object(scout.shutil, 'which', lambda n: '/bin/agy'), \
                mock.patch.object(scout.procs, 'run', lambda argv, **kw: self.partial(argv, 'answer')):
            with self.assertRaises(RuntimeError):
                scout._workspace('task', 30)



class FifthReviewP5(unittest.TestCase):
    """Codex fourth review of P5: SIGHUP during start, a second interrupt during shutdown, bare CR."""

    def test_sighup_during_start_is_held(self):
        import os
        import signal
        import sys
        from unittest import mock
        from crosstalk import procs
        old = signal.getsignal(signal.SIGHUP)
        self.addCleanup(signal.signal, signal.SIGHUP, old)
        signal.signal(signal.SIGHUP, procs._on_term)
        real, seen = subprocess.Popen, {}

        def popen(*a, **kw):
            seen['p'] = p = real(*a, **kw)
            os.kill(os.getpid(), signal.SIGHUP)
            return p
        with mock.patch.object(procs.subprocess, 'Popen', popen):
            with self.assertRaises(KeyboardInterrupt):
                procs.run([sys.executable, '-c', 'import time; time.sleep(30)'], timeout=60)
        self.assertIsNotNone(seen['p'].wait(timeout=10))
        self.assertEqual(procs.live(), 0)

    def test_second_interrupt_does_not_cut_the_shutdown_short(self):
        import os
        import signal
        from crosstalk import orchestrate as o
        from unittest import mock
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        killed = []

        def kill_all():
            os.kill(os.getpid(), signal.SIGINT)          # a second Ctrl-C while stopping
            killed.append('all')
            return 0
        c = o.Coordinator.__new__(o.Coordinator)
        c.workers = []
        with mock.patch.object(o.procs, 'kill_all', kill_all):
            c.stop_all()                                # no KeyboardInterrupt escapes
        self.assertEqual(killed, ['all'])

    def test_bare_carriage_return_is_a_line_break(self):
        import sys
        from crosstalk import procs
        r = procs.run([sys.executable, '-c',
                       'import sys; sys.stdout.write("SUMMARY: done\\rBLOCKED: unsafe\\r\\nVERIFIED: pass\\n")'],
                      timeout=10)
        self.assertEqual(r.stdout, 'SUMMARY: done\nBLOCKED: unsafe\nVERIFIED: pass\n')



class SixthReviewP5(unittest.TestCase):
    """Codex fifth review of P5: a flood of stderr never discards a complete reply."""

    def test_stderr_flood_keeps_the_reply(self):
        import sys
        from crosstalk import procs
        r = procs.run([sys.executable, '-c', 'import sys; sys.stderr.write("e" * 20000); print("reply")'],
                      timeout=30, limit=4000)
        self.assertEqual(r.stdout, 'reply\n')
        self.assertEqual((r.output_cut, r.stderr_cut, r.output_incomplete), (False, True, False))

    def test_stdout_flood_is_still_flagged(self):
        import sys
        from crosstalk import procs
        r = procs.run([sys.executable, '-c', 'print("o" * 20000)'], timeout=30, limit=4000)
        self.assertTrue(r.output_cut)



class UsageCacheTick(unittest.TestCase):
    """CI on Ubuntu: two writes of the Claude usage file within one mtime tick and of the same size."""

    def test_rewrite_with_same_mtime_and_size_is_seen(self):
        import os
        import tempfile
        import time
        from crosstalk import usage
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / 'claude-usage.json'
            t = time.time()

            def write(pct):
                f.write_text(json.dumps({'version': 2, 'captured_at': t, **{
                    k: dict(used_percentage=pct, resets_at=t + 7200, captured_at=t) for k in ('five_hour', 'seven_day')}}))
                os.utime(f, ns=(int(t * 1e9), int(t * 1e9)))    # same timestamp both times
            from unittest import mock
            with mock.patch.object(usage.time, 'time', lambda: t):   # no pause on a slow runner can matter
                write(10)
                first = usage.claude_windows(now=t, path=f)
                write(90)                                         # same size: 10 -> 90
                second = usage.claude_windows(now=t, path=f)
        self.assertNotEqual(first, second)



class WakeArmTargetsItsOwnCheckpoint(unittest.TestCase):
    """Follow-up: a checkpoint replaced between arm_wake's save and wake.arm is never the timer's target."""

    def test_replaced_checkpoint_is_refused(self):
        import hashlib
        import os
        import tempfile
        from unittest import mock
        from crosstalk import orchestrate as o, wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            os.environ.pop(o.DEPTH_ENV, None)             # as a standalone run arms it (worker mode sets it)
            proj = Path(d) / 'p'
            proj.mkdir()
            c = o.Coordinator.__new__(o.Coordinator)
            c.project = proj.resolve()
            st = c.new_state('g', 'claude', 'claude', True, False, wake=True)
            st.update(status='paused', pause_reason='claude limit reached', next='wait for capacity')
            o.save_state(st)
            path = o.run_dir(proj) / 'state.json'
            sha = hashlib.sha256(path.read_bytes()).hexdigest()
            other = dict(st, goal='someone else\'s run', created_at=st['created_at'] + 5)
            o.save_state(other)                              # replaced after the lock was released
            with self.assertRaises(wake.Refused) as e:
                wake.arm(str(proj), in_='1m', background=True, out=lambda s: None, expect_sha=sha,
                         spawn=lambda *a: self.fail('armed for a replaced checkpoint'))
            self.assertIn('changed after this run saved it', str(e.exception))

    def coordinator_with_paused_run(self, d):
        import os
        from crosstalk import orchestrate as o
        proj = Path(d) / 'p'
        proj.mkdir()
        c = o.Coordinator(str(proj), out=lambda s: None)
        st = c.new_state('g', 'claude', 'claude', True, False, wake=True)
        st.update(status='paused', pause_reason='claude limit reached', next='wait for capacity')
        o.save_state(st)
        return c, proj, o.load_state(proj)

    def test_sha_is_taken_before_the_lock_is_released(self):
        import hashlib
        import os
        import tempfile
        from unittest import mock
        from crosstalk import orchestrate as o, wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            os.environ.pop(o.DEPTH_ENV, None)
            os.environ.pop(wake.WAKE_ENV, None)
            c, proj, st = self.coordinator_with_paused_run(d)
            path = o.run_dir(proj) / 'state.json'
            seen, real_exit = {}, o.Lock.__exit__

            def exit_then_replace(lock, *exc):
                r = real_exit(lock, *exc)
                if 'saved' not in seen:
                    seen['saved'] = hashlib.sha256(path.read_bytes()).hexdigest()
                    o.save_state(dict(o.load_state(proj), goal='replacement'))   # right after the release
                return r
            with mock.patch.object(o.Lock, '__exit__', exit_then_replace), \
                    mock.patch.object(wake, 'check_checkpoint', lambda p: (None, 'x')), \
                    mock.patch.object(wake, 'arm', lambda project, **kw: seen.update(expect=kw.get('expect_sha')) or 0):
                c.wake_fn = None
                c.arm_wake(st)
            self.assertEqual(seen['expect'], seen['saved'])      # hashed what it saved, not the replacement

    def test_unreadable_checkpoint_does_not_leave_the_wake_armed(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import orchestrate as o, wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            os.environ.pop(o.DEPTH_ENV, None)
            os.environ.pop(wake.WAKE_ENV, None)
            c, proj, st = self.coordinator_with_paused_run(d)
            real_read = Path.read_bytes

            def read_bytes(self_path):
                if self_path.name == 'state.json':
                    raise OSError(5, 'EIO')
                return real_read(self_path)
            with mock.patch.object(wake, 'check_checkpoint', lambda p: (None, 'x')), \
                    mock.patch.object(Path, 'read_bytes', read_bytes):
                c.wake_fn = lambda *a: self.fail('armed without a fingerprint')
                self.assertFalse(c.arm_wake(st))
            saved = o.load_state(proj)
            self.assertEqual((saved['wake_armed'], saved.get('wakes', 0)), (False, 0))

    def test_fired_resume_refuses_a_replaced_checkpoint(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import orchestrate as o, wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            os.environ.pop(o.DEPTH_ENV, None)
            c, proj, st = self.coordinator_with_paused_run(d)
            with self.assertRaises(o.Refused) as e:
                c.resume(expect_sha='0' * 64)
            self.assertIn('changed since the wake checked it', str(e.exception))
            self.assertEqual(o.load_state(proj)['status'], 'paused')
            calls = []
            sha = 'a' * 64
            wake.write_json(wake.paths(proj)['job'], {'checkpoint_sha': sha})
            with mock.patch.object(o, 'main', lambda argv: calls.append(argv) or 0):
                wake.default_fire(proj)
                self.assertEqual(calls[0][-2:], ['--expect-sha', sha])
                for bad in ({}, {'checkpoint_sha': None}, {'checkpoint_sha': 'abc'}):
                    wake.write_json(wake.paths(proj)['job'], bad)
                    self.assertEqual(wake.default_fire(proj), 1)      # never resume without the fingerprint
                wake.paths(proj)['job'].unlink()
                self.assertEqual(wake.default_fire(proj), 1)
            self.assertEqual(len(calls), 1)



class KernelLocks(unittest.TestCase):
    """P6: locks the kernel keeps honest (flock on a lock file that stays on disk)."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = self.dir / 'lock'

    def holder_process(self, extra=''):
        import sys
        code = ("import sys, time; sys.path.insert(0, %r); from crosstalk import locks; "
                "l = locks.FileLock(%r).acquire(); print('held', flush=True); %s time.sleep(60)"
                % (str(SRC.parent), str(self.path), extra))
        p = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.assertEqual(p.stdout.readline().strip(), 'held')
        return p

    def test_crashed_holder_never_blocks(self):
        from crosstalk import locks
        p = self.holder_process()
        self.assertEqual(locks.holder(self.path), p.pid)
        with self.assertRaises(locks.Busy) as e:
            locks.FileLock(self.path).acquire()
        self.assertEqual(e.exception.pid, p.pid)
        p.kill()
        p.wait()                                         # SIGKILL: no cleanup ran, the file still names it
        self.assertIsNone(locks.holder(self.path))
        with locks.FileLock(self.path):
            self.assertEqual(locks.holder(self.path), __import__('os').getpid())

    def test_live_pid_in_the_file_is_not_a_holder(self):
        import os
        from crosstalk import locks
        self.path.write_text(json.dumps({'pid': os.getpid()}))       # e.g. a reused pid after a reboot
        self.assertIsNone(locks.holder(self.path))
        locks.FileLock(self.path).acquire().release()

    def test_only_one_of_many_takers_wins(self):
        import threading
        from crosstalk import locks
        won, lost, go = [], [], threading.Event()

        def take():
            go.wait()
            try:
                won.append(locks.FileLock(self.path).acquire())
            except locks.Busy:
                lost.append(1)
        ts = [threading.Thread(target=take) for _ in range(12)]
        for t in ts:
            t.start()
        go.set()
        for t in ts:
            t.join(10)
        self.assertEqual((len(won), len(lost)), (1, 11))
        won[0].release()

    def test_release_is_only_for_the_owner(self):
        from crosstalk import locks
        p = self.holder_process()
        other = locks.FileLock(self.path)
        other.release()                                  # never acquired: must not unlock or remove anything
        self.assertEqual(locks.holder(self.path), p.pid)

    def test_run_lock_survives_a_crash(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import orchestrate as o
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            proj = Path(d) / 'p'
            proj.mkdir()
            lock = o.Lock(str(proj))
            self.path = lock.path
            o._private_dir(self.path.parent)
            p = self.holder_process()
            with self.assertRaises(o.Refused) as e:
                o.Lock(str(proj)).__enter__()
            self.assertIn(f'pid {p.pid}', str(e.exception))
            p.kill()
            p.wait()
            with o.Lock(str(proj)):
                pass

    def test_wake_lock_is_handed_to_a_real_child(self):
        import os
        import sys
        from crosstalk import locks, wake
        lock = wake.WakeLock(self.path).acquire()
        code = ("import os, sys, time; sys.path.insert(0, %r); from crosstalk import wake; "
                "l = wake.adopt(%r); print('adopted', flush=True); time.sleep(60)" % (str(SRC.parent), str(self.path)))
        env = dict(os.environ, **{wake.LOCK_FD_ENV: str(lock.fd)})
        p = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True, env=env,
                             pass_fds=(lock.fd,))
        self.addCleanup(lambda: (p.kill(), p.wait()))
        lock.handoff(p.pid)                              # the parent's copy is closed, never unlocked
        self.assertEqual(p.stdout.readline().strip(), 'adopted')
        self.assertEqual(locks.holder(self.path), p.pid)
        with self.assertRaises(wake.Refused):
            wake.WakeLock(self.path).acquire()
        p.kill()
        p.wait()
        self.assertIsNone(locks.holder(self.path))

    def test_child_without_the_lock_refuses(self):
        import os
        from crosstalk import wake
        self.path.write_text('{}')
        fd = os.open(str(self.dir / 'other'), os.O_CREAT | os.O_RDWR, 0o600)
        self.addCleanup(os.close, fd)
        with self.assertRaises(wake.Refused):
            wake.adopt(self.path, fd)                    # not the lock file
        with self.assertRaises(wake.Refused):
            wake.adopt(self.path, None)


class ScoutPidReuse(unittest.TestCase):
    """P6: a scout record whose pid now belongs to a newer process is not 'already running'."""

    def test_reused_pid(self):
        import os
        from crosstalk import scout
        from unittest import mock
        now = __import__('time').time()
        with mock.patch('crosstalk.locks.started_at', lambda pid: now):
            self.assertFalse(scout._ours(os.getpid(), '2020-01-01T00:00:00Z'))
            self.assertTrue(scout._ours(os.getpid(), '2999-01-01T00:00:00Z'))
        with mock.patch('crosstalk.locks.started_at', lambda pid: None):
            self.assertTrue(scout._ours(os.getpid(), '2020-01-01T00:00:00Z'))     # unknown: as before
        self.assertFalse(scout._ours(999999999, '2999-01-01T00:00:00Z'))

    def test_started_at_reads_this_process(self):
        import os
        import time
        from crosstalk import locks
        t = locks.started_at(os.getpid())
        self.assertIsNotNone(t)
        self.assertLessEqual(t, time.time() + 1)
        self.assertIsNone(locks.started_at(999999999))



class KernelLocksReview(unittest.TestCase):
    """Codex review of P6: older-version holders, an interrupted handoff, a child without the lock."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = self.dir / 'lock'

    def sleeper(self):
        import sys
        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        return p

    def test_older_version_holder_is_respected(self):
        from crosstalk import locks
        old = self.sleeper()
        self.path.write_text(json.dumps({'pid': old.pid, 'at': __import__('time').time()}))   # an older crosstalk's way
        self.assertEqual(locks.holder(self.path), old.pid)
        with self.assertRaises(locks.Busy) as e:
            locks.FileLock(self.path).acquire()
        self.assertEqual(e.exception.pid, old.pid)
        self.assertEqual(json.loads(self.path.read_text())['pid'], old.pid)   # its file is left as it was
        old.kill()
        old.wait()
        self.assertIsNone(locks.holder(self.path))
        locks.FileLock(self.path).acquire().release()

    def test_our_own_file_with_a_live_pid_is_not_a_holder(self):
        import os
        from crosstalk import locks
        p = self.sleeper()
        self.path.write_text(json.dumps({'pid': p.pid, 'at': 1, 'flock': 1}))   # written by this version
        self.assertIsNone(locks.holder(self.path))
        with locks.FileLock(self.path):
            self.assertEqual(locks.holder(self.path), os.getpid())

    def test_interrupted_handoff_never_unlocks_the_child(self):
        import os
        import sys
        from crosstalk import locks, wake
        lock = wake.WakeLock(self.path).acquire()
        lock.lock.share()
        code = ("import sys, time; sys.path.insert(0, %r); from crosstalk import wake; "
                "l = wake.adopt(%r); print('adopted', flush=True); time.sleep(60)" % (str(SRC.parent), str(self.path)))
        p = subprocess.Popen([sys.executable, '-c', code], stdout=subprocess.PIPE, text=True,
                             env=dict(os.environ, **{wake.LOCK_FD_ENV: str(lock.fd)}), pass_fds=(lock.fd,))
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.assertEqual(p.stdout.readline().strip(), 'adopted')
        lock.release()                               # the arm's `finally` after an interrupt, before handoff
        self.assertIsNotNone(locks.holder(self.path))
        with self.assertRaises(wake.Refused):
            wake.WakeLock(self.path).acquire()

    def test_child_without_the_lock_leaves_the_job_alone(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            os.environ.pop('CROSSTALK_RUN_DEPTH', None)
            proj = Path(d) / 'p'
            proj.mkdir()
            p = wake.paths(proj)
            p['dir'].mkdir(parents=True)
            job = dict(id='j1', project=str(proj.resolve()), status='waiting', pid=1)
            wake.write_json(p['job'], job)
            p['cancel'].touch()
            with mock.patch.dict(os.environ, {wake.JOB_ENV: str(p['job']), wake.LOCK_FD_ENV: '987'}), \
                    mock.patch.object(wake.signal, 'signal', lambda *a: None):
                self.assertEqual(wake.child_main(), 1)
            self.assertEqual(wake.read_json(p['job'])['status'], 'waiting')
            self.assertTrue(p['cancel'].exists())



class LegacyLocksReview(unittest.TestCase):
    """Codex second review of P6: legacy holders mid-write, replaced files, reused legacy pids."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.path = self.dir / 'lock'

    def test_empty_file_being_written_by_an_older_version_is_held(self):
        import os
        import time
        from crosstalk import locks
        self.path.write_text('')                         # created, pid not written yet
        self.assertEqual(locks.holder(self.path), 0)
        with self.assertRaises(locks.Busy):
            locks.FileLock(self.path).acquire()
        old = time.time() - 60
        os.utime(self.path, (old, old))                  # left empty long ago: a crash, not a holder
        self.assertIsNone(locks.holder(self.path))
        locks.FileLock(self.path).acquire().release()

    def test_released_file_is_never_mistaken_for_a_legacy_holder(self):
        from crosstalk import locks
        locks.FileLock(self.path).acquire().release()
        self.assertTrue(json.loads(self.path.read_text())['flock'])
        self.assertIsNone(locks.holder(self.path))
        locks.FileLock(self.path).acquire().release()    # at once, not after LEGACY_WRITE_SECS

    def test_reused_legacy_pid_does_not_block(self):
        import sys
        import time
        from unittest import mock
        from crosstalk import locks
        p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
        self.addCleanup(lambda: (p.kill(), p.wait()))
        self.path.write_text(json.dumps({'pid': p.pid, 'at': time.time() - 3600}))   # dead holder, pid reused
        with mock.patch.object(locks, 'started_at', lambda pid: time.time()):
            self.assertIsNone(locks.holder(self.path))
            locks.FileLock(self.path).acquire().release()
        self.path.write_text(json.dumps({'pid': p.pid, 'at': time.time() + 3600}))   # started before: a holder
        self.assertEqual(locks.holder(self.path), p.pid)

    def test_file_replaced_during_acquire_is_not_the_one_locked(self):
        import os
        from unittest import mock
        from crosstalk import locks
        self.path.write_text('{"flock": 1}')
        real, state = locks.fcntl.flock, {'n': 0}

        def flock(fd, op):
            r = real(fd, op)
            if op & locks.fcntl.LOCK_EX and state['n'] == 0:
                state['n'] = 1
                self.path.unlink()                       # an older holder removes its file meanwhile
                self.path.write_text('{"flock": 1}')
            return r
        with mock.patch.object(locks.fcntl, 'flock', flock):
            lock = locks.FileLock(self.path).acquire()
        self.addCleanup(lock.release)
        self.assertEqual(os.fstat(lock.fd).st_ino, os.stat(str(self.path)).st_ino)
        self.assertEqual(locks.holder(self.path), os.getpid())



class RunLogic(unittest.TestCase):
    """P13: a finished run never spends a transfer or pauses; a provisional lead stays provisional until chosen;
    a quota failure during a transfer is recorded."""

    def setUp(self):
        import test_orchestrate as to
        self.to = to
        self.base = to.Base('run')
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)

    def test_finished_run_skips_the_lead_check(self):
        from unittest import mock
        from crosstalk import orchestrate as o
        c = self.base.coord()
        c.inflight, c.results, c.halt = {}, None, None
        st = dict(steps=[dict(id=1, state='done')], lead='codex', preferred='codex', transfers=0, decisions=[])
        with mock.patch.object(o.Coordinator, 'ensure_lead', side_effect=AssertionError('lead check after the end')), \
                mock.patch.object(o.Coordinator, 'dispatch', side_effect=AssertionError('dispatch after the end')):
            c.run_dag(st)

    def test_provisional_lead_survives_a_capacity_pause(self):
        from unittest import mock
        from crosstalk import orchestrate as o
        c = self.base.coord()
        st = c.new_state('goal', 'codex', 'codex', True, False)
        st.update(provisional_lead=True, status='paused')
        o.save_state(st)
        with mock.patch.object(o, 'choose_lead', lambda pref, H, current=None: (None, 'both CLIs are out')):
            self.assertEqual(c.loop(st, cont=False), 2)
        self.assertTrue(o.load_state(self.base.project).get('provisional_lead'))

    def test_quota_failure_during_transfer_is_recorded(self):
        from unittest import mock
        from crosstalk import orchestrate as o
        c = self.base.coord()
        st = c.new_state('goal', 'codex', 'codex', False, False)
        blocked = []
        quota = dict(ok=False, code=1, out='', err='usage limit reached', quota=True, limit='usage limit reached',
                     timeout=False)
        with mock.patch.object(o.Coordinator, 'agent_call', lambda self, *a, **k: quota), \
                mock.patch.object(o.Coordinator, 'block', lambda self, st, agent, r=None: blocked.append(agent)):
            with self.assertRaises(o.Paused):
                c.transfer(st, 'claude', 'codex is low')
        self.assertEqual(blocked, ['claude'])
        self.assertEqual(st['transfers'], 0)



class ReviewContinuity(unittest.TestCase):
    """P14: an interrupted rework keeps its review notes; delegated work is reviewed even after its executor
    became the lead."""

    def setUp(self):
        import test_orchestrate as to
        self.base = to.Base('run')
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)

    def step(self, **kv):
        d = dict(id=1, title='t', kind='write', deps=[], state='pending', owner='claude', summary='did it',
                 verified='pass: 3 passed', attempts=1, fallbacks=0, reworks=0, wait='', force=None)
        d.update(kv)
        return d

    def launched(self, st):
        from unittest import mock
        from crosstalk import orchestrate as o
        c = self.base.coord()
        c.inflight, c.max_inflight = {}, 2
        seen = []
        ok = dict(status='ok', left=80, note='', path='x')
        with mock.patch.object(o.Coordinator, 'healths', lambda self, st, snap=None: {'codex': dict(ok),
                                                                                      'claude': dict(ok)}), \
                mock.patch.object(o.Coordinator, 'launch',
                                  lambda self, st, kind, s, agent, H, why: (seen.append((kind, agent, why)),
                                                                            s.update(state='reviewing'))):
            c.dispatch(st)
        return seen

    def test_interrupted_rework_resumes_as_rework(self):
        c = self.base.coord()
        st = dict(steps=[self.step(state='interrupted', run_kind='rework', notes='handle empty input', reworks=1)],
                  decisions=[])
        c.prepare(st, cont=True)
        self.assertEqual(st['steps'][0]['state'], 'rework')
        self.assertTrue(st['steps'][0]['resume_note'])
        plain = dict(steps=[self.step(state='running', run_kind='execute')], decisions=[])
        c.prepare(plain, cont=True)
        self.assertEqual(plain['steps'][0]['state'], 'pending')

    def test_rework_prompt_keeps_notes_after_interruption(self):
        from unittest import mock
        from crosstalk import orchestrate as o
        c = self.base.coord()
        c.inflight = {}
        s = self.step(state='rework', notes='handle empty input', resume_note=True)
        st = dict(steps=[s], decisions=[], lead='codex', goal='g')
        seen = {}

        class Stop(Exception):
            pass

        def meta(role, st, s, extra):
            seen['extra'] = extra
            raise Stop
        with mock.patch.object(o, 'prompt_meta', meta), mock.patch.object(o, 'file_state', lambda p: {}):
            with self.assertRaises(Stop):
                c.launch(st, 'rework', s, 'claude', {}, 'rework by claude')
        self.assertIn('Review notes to address: handle empty input', seen['extra'])
        self.assertIn('interrupted', seen['extra'])
        self.assertEqual(s['run_kind'], 'rework')

    def test_review_by_the_other_cli_when_the_executor_now_leads(self):
        st = dict(steps=[self.step(state='review', owner='claude')], lead='claude', decisions=[])
        seen = self.launched(st)
        self.assertEqual([(k, a) for k, a, _ in seen], [('review', 'codex')])
        self.assertNotEqual(st['steps'][0]['state'], 'done')

    def test_review_by_the_lead_as_before(self):
        st = dict(steps=[self.step(state='review', owner='claude')], lead='codex', decisions=[])
        self.assertEqual([(k, a) for k, a, _ in self.launched(st)], [('review', 'codex')])


class VerificationEvidence(unittest.TestCase):
    """P15: a reported failure never becomes checkable; weak 'pass' lines are unclear; BLOCKED: none is no block."""

    def test_failure_with_denied_is_not_checkable(self):
        from crosstalk import orchestrate as o
        self.assertFalse(o.checkable_unclear('fail - 2 tests failed; permission denied for pytest'))
        self.assertFalse(o.checkable_unclear('partial: permission denied'))
        self.assertTrue(o.checkable_unclear('unclear: permission denied for pytest'))
        self.assertTrue(o.checkable_unclear('not run: permission denied'))

    def test_weak_passes_are_unclear(self):
        from crosstalk import orchestrate as o
        for v in ('pass - cannot run the suite here', "pass, but can't execute tests", 'pass: no tests were run',
                  'ok (n/a)', 'passed: untested on linux', 'pass - nothing was run'):
            self.assertEqual(o.verify_outcome(v), 'unclear', v)
        self.assertEqual(o.verify_outcome('pass: 42 passed, 0 failed'), 'pass')
        self.assertEqual(o.verify_outcome('passed: canary checks green'), 'pass')     # a word, not "can't"

    def test_blocked_none_is_not_a_block(self):
        from crosstalk import compact
        from crosstalk.safetext import blocker
        for v in ('none', 'None.', 'N/A', 'n/a', 'no', 'nothing', '**none**', 'no blockers'):
            self.assertEqual(blocker(v), '', v)
        self.assertEqual(blocker('need the API key'), 'need the API key')
        self.assertEqual(compact.outcome('SUMMARY: done\nVERIFIED: pass: 3 passed\nBLOCKED: none')[0],
                         'reported-pass')
        self.assertEqual(compact.outcome('BLOCKED: need a key')[0], 'blocked')

    def test_coordinator_ignores_blocked_none(self):
        import test_orchestrate as to
        b = to.Base('run')
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.update(**{'claude:executor': [{'out': 'SUMMARY: done\nVERIFIED: pass: 1 passed\nBLOCKED: none'}]})
        self.assertEqual(b.coord().start('goal'), 0, b.lines)



class ReviewContinuityReview(unittest.TestCase):
    """Codex review of P14/P15: the review need is fixed at hand-out; a blocked rework keeps its notes;
    BLOCKED and n/a are read narrowly."""

    def setUp(self):
        import test_orchestrate as to
        self.base = to.Base('run')
        self.base.setUp()
        self.addCleanup(self.base.doCleanups)

    def launch(self, st, s, kind, agent):
        from unittest import mock
        from crosstalk import orchestrate as o
        c = self.base.coord()
        c.inflight = {}

        class Stop(Exception):
            pass

        def meta(*a):
            raise Stop
        with mock.patch.object(o, 'prompt_meta', meta), mock.patch.object(o, 'file_state', lambda p: {}):
            with self.assertRaises(Stop):
                c.launch(st, kind, s, agent, {}, 'why')
        return c

    def test_delegated_work_is_reviewed_after_its_executor_becomes_lead(self):
        s = dict(id=1, title='t', kind='write', deps=[], state='pending', attempts=0, wait='')
        st = dict(steps=[s], decisions=[], lead='codex', goal='g')
        c = self.launch(st, s, 'execute', 'claude')
        self.assertTrue(s['needs_review'])
        st['lead'] = 'claude'                            # handover while the write or its check ran
        c.complete_write(st, s, 'claude')
        self.assertEqual(s['state'], 'review')

    def test_rework_by_the_new_lead_is_reviewed(self):
        s = dict(id=1, title='t', kind='write', deps=[], state='rework', attempts=1, wait='', owner='claude',
                 notes='n', needs_review=True)
        st = dict(steps=[s], decisions=[], lead='claude', goal='g')
        c = self.launch(st, s, 'rework', 'claude')
        c.complete_write(st, s, 'claude')
        self.assertEqual(s['state'], 'review')

    def test_interrupted_delegated_write_finished_by_its_executor_as_lead_is_reviewed(self):
        s = dict(id=1, title='t', kind='write', deps=[], state='pending', attempts=1, wait='', owner='claude',
                 needs_review=True, resume_note=True)
        st = dict(steps=[s], decisions=[], lead='claude', goal='g')
        c = self.launch(st, s, 'execute', 'claude')
        self.assertTrue(s['needs_review'])
        c.complete_write(st, s, 'claude')
        self.assertEqual(s['state'], 'review')

    def test_the_leads_own_work_is_not_reviewed(self):
        s = dict(id=1, title='t', kind='write', deps=[], state='pending', attempts=0, wait='')
        st = dict(steps=[s], decisions=[], lead='codex', goal='g')
        c = self.launch(st, s, 'execute', 'codex')
        c.complete_write(st, s, 'codex')
        self.assertEqual(s['state'], 'done')

    def test_older_checkpoint_without_the_flag(self):
        c = self.base.coord()
        s = dict(id=1, state='running')
        c.complete_write(dict(lead='codex'), s, 'claude')
        self.assertEqual(s['state'], 'review')

    def test_blocked_rework_answered_stays_a_rework(self):
        c = self.base.coord()
        s = dict(id=1, state='blocked', blocked='which file?', run_kind='rework', notes='handle empty input')
        plain = dict(id=2, state='blocked', blocked='which db?', run_kind='execute')
        st = dict(steps=[s, plain], decisions=[])
        c.save = lambda st: None
        c.take_answer(st, 'src/x.py')
        self.assertEqual((s['state'], s['notes']), ('rework', 'handle empty input'))
        self.assertEqual(plain['state'], 'pending')

    def test_blocked_is_ignored_only_when_it_says_nothing(self):
        from crosstalk.safetext import blocker
        for v in ('⚠️', '???', '🚫', 'need input!', '...', '-', '**', '()'):
            self.assertEqual(blocker(v), v, v)
        for v in ('`none`', '(none)', '— none —', '"n/a"', ''):
            self.assertEqual(blocker(v), '', v)

    def test_coordinator_reads_the_raw_blocked_value(self):
        from crosstalk import orchestrate as o
        self.assertEqual(o.blocked_tag('SUMMARY: s\nBLOCKED: **'), '**')
        self.assertEqual(o.blocked_tag('BLOCKED: **none**'), '')
        self.assertEqual(o.blocked_tag('**BLOCKED:** need the key'), 'need the key')
        self.assertEqual(o.blocked_tag('SUMMARY: nothing blocked'), '')
        self.assertEqual(o.blocked_tag('SUMMARY: done\nVERIFIED: pass: 3 passed\nBLOCKED:\n  Waiting for approval'),
                         'Waiting for approval')
        for text in ('BLOCKED: x\nBLOCKED: need a key', 'BLOCKED: none\nBLOCKED: need a key'):
            self.assertEqual(o.blocked_tag(text), o.tag(text, 'BLOCKED'), text)

    def test_n_a_in_a_path_is_not_missing_evidence(self):
        from crosstalk import compact
        from crosstalk import orchestrate as o
        self.assertEqual(o.verify_outcome('pass: tests/n/a.py passed (3 passed)'), 'pass')
        self.assertEqual(o.verify_outcome('pass: n/a'), 'unclear')
        self.assertEqual(o.verify_outcome('pass - tests n/a.'), 'unclear')
        self.assertEqual(compact.outcome('SUMMARY: s\nVERIFIED: pass - tests n/a.')[0], 'unclear')
        self.assertEqual(compact.outcome('SUMMARY: s\nVERIFIED: pass - nothing was run')[0], 'unclear')
        self.assertEqual(compact.outcome('SUMMARY: s\nVERIFIED: pass: tests/n/a.py passed')[0], 'reported-pass')



class QuotaFreshness(unittest.TestCase):
    """P16: missing or future capture times are not fresh; the Claude cache keeps the higher reading of a window;
    the handoff advice and doctor use the same lines runs use."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_future_event_never_outranks_a_real_one(self):
        import time
        from unittest import mock
        from crosstalk import usage
        now = time.time()
        real = dict(pct=40.0, resets_at=now + 3600, seen_at=now - 60)
        future = dict(pct=5.0, resets_at=now + 3600, seen_at=now + 86400)
        with mock.patch.object(usage, '_codex_file_state',            # older file: only a future event
                               side_effect=[({}, {'five_hour': future}), ({'five_hour': real}, {})]), \
                mock.patch.object(usage.glob, 'glob', lambda p: ['a', 'b']), \
                mock.patch.object(usage.os.path, 'getmtime', lambda f: 0), \
                mock.patch.object(usage.os.path, 'exists', lambda f: True):
            self.assertEqual(usage.codex_windows(now)['five_hour']['pct'], 40.0)

    def test_idle_session_never_lowers_the_cached_reading(self):
        import time
        from crosstalk import usage
        now, path = time.time(), self.dir / 'claude-usage.json'
        usage.save_claude({'five_hour': dict(pct=60.0, resets_at=now + 3600)}, path=path, now=now)
        usage.save_claude({'five_hour': dict(pct=20.0, resets_at=now + 3650)}, path=path, now=now + 5)  # older news
        self.assertEqual(json.loads(path.read_text())['five_hour']['used_percentage'], 60.0)
        usage.save_claude({'five_hour': dict(pct=70.0, resets_at=now + 3600)}, path=path, now=now + 9)
        self.assertEqual(json.loads(path.read_text())['five_hour']['used_percentage'], 70.0)
        usage.save_claude({'five_hour': dict(pct=3.0, resets_at=now + 5 * 3600)}, path=path, now=now + 20)
        self.assertEqual(json.loads(path.read_text())['five_hour']['used_percentage'], 70.0)   # old window still runs
        usage.save_claude({'five_hour': dict(pct=3.0, resets_at=now + 5 * 3600)}, path=path, now=now + 3601)
        self.assertEqual(json.loads(path.read_text())['five_hour']['used_percentage'], 3.0)    # after its reset: new
        usage.save_claude({'five_hour': dict(pct=100.0, resets_at=now + 5 * 3600)}, path=path, now=now + 3602)
        usage.save_claude({'five_hour': dict(pct=10.0, resets_at=now + 3 * 3600)}, path=path, now=now + 3603)  # delayed
        self.assertEqual(json.loads(path.read_text())['five_hour']['used_percentage'], 100.0)
        usage.save_claude({'five_hour': dict(pct=100.0, resets_at=now + 3600 + 600)}, path=path, now=now + 3604)
        saved = json.loads(path.read_text())['five_hour']                  # equal, another reset: nothing moves
        self.assertEqual((saved['used_percentage'], saved['resets_at'], saved['captured_at']),
                         (100.0, now + 5 * 3600, now + 3602))
        usage.save_claude({'five_hour': dict(pct=100.0, resets_at=now + 5 * 3600 + 30)}, path=path, now=now + 3700)
        saved = json.loads(path.read_text())['five_hour']                  # 30 s apart: still another reset
        self.assertEqual((saved['resets_at'], saved['captured_at']), (now + 5 * 3600, now + 3602))
        usage.save_claude({'five_hour': dict(pct=100.0, resets_at=now + 5 * 3600 - 1)}, path=path, now=now + 3750)
        saved = json.loads(path.read_text())['five_hour']                  # even 1 s apart: untouched
        self.assertEqual((saved['resets_at'], saved['captured_at']), (now + 5 * 3600, now + 3602))
        usage.save_claude({'five_hour': dict(pct=100.0, resets_at=now + 5 * 3600)}, path=path, now=now + 3800)
        saved = json.loads(path.read_text())['five_hour']                  # the same reading again: fresher
        self.assertEqual((saved['resets_at'], saved['captured_at']), (now + 5 * 3600, now + 3800))

    def test_concurrent_saves_keep_the_highest(self):
        import threading
        import time
        from crosstalk import usage
        now, path = time.time(), self.dir / 'claude-usage.json'
        ts = [threading.Thread(target=usage.save_claude,
                               args=({'five_hour': dict(pct=float(p), resets_at=now + 3600)},),
                               kwargs=dict(path=path, now=now)) for p in range(10, 60, 5)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(10)
        self.assertEqual(json.loads(path.read_text())['five_hour']['used_percentage'], 55.0)

    def test_handoff_advice_needs_a_fresh_reading_above_protect(self):
        from crosstalk import windows as w
        now = 1_800_000_000.0
        v = lambda a, left, status: dict(agent=a, reset=now + 3600, left=left, status=status)
        self.assertEqual(w._auto_handoff([v('claude', 80, 'stale')], now), '')
        self.assertEqual(w._auto_handoff([v('claude', 8, 'active')], now), '')
        self.assertIn('codex has 50%', w._auto_handoff([v('claude', 80, 'stale'), v('codex', 50, 'active')], now))

    def test_doctor_uses_the_run_lines(self):
        import time
        from crosstalk import doctor
        now = time.time()
        q = lambda left: doctor.quota('claude', 'five_hour', dict(pct=100.0 - left, resets_at=now + 3600,
                                                                  seen_at=now - 5), now, 'test')
        self.assertEqual(q(50)['level'], 'ok')
        self.assertEqual(q(12)['level'], 'warn')
        self.assertIn('warn line', q(12)['note'])
        self.assertEqual(q(5)['level'], 'warn')
        self.assertIn('protect line', q(5)['note'])



class QuotaFreshnessReview(unittest.TestCase):
    """Codex review of P16: undated windows stay undated, future readings are dropped everywhere, the queue's
    next time follows the weekly reserve, history ahead of the clock is not active, one lock per cache."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def test_undated_weekly_window_stays_undated_across_a_save(self):
        import time
        from crosstalk import usage
        now, path = time.time(), self.dir / 'claude-usage.json'
        path.write_text(json.dumps({'version': 2, 'captured_at': now - 5,
                                    'seven_day': {'used_percentage': 30, 'resets_at': now + 86400}}))
        usage.save_claude({'five_hour': dict(pct=10.0, resets_at=now + 3600)}, path=path, now=now)
        raw = usage._read_claude_cache(path)
        self.assertIsNone(raw['seven_day']['seen_at'])
        self.assertTrue(usage.is_stale(raw['seven_day'], now))
        self.assertFalse(usage.is_stale(raw['five_hour'], now))

    def test_old_format_file_keeps_its_top_level_time(self):
        import time
        from crosstalk import usage
        now, path = time.time(), self.dir / 'claude-usage.json'
        path.write_text(json.dumps({'captured_at': now - 5, 'five_hour': {'used_percentage': 30,
                                                                          'resets_at': now + 3600}}))
        self.assertAlmostEqual(usage._read_claude_cache(path)['five_hour']['seen_at'], now - 5, places=3)

    def test_future_claude_capture_time_is_unknown(self):
        import time
        from crosstalk import usage
        now, path = time.time(), self.dir / 'claude-usage.json'
        path.write_text(json.dumps({'version': 2, 'five_hour': {'used_percentage': 30, 'resets_at': now + 3600,
                                                                 'captured_at': now + 3600}}))
        self.assertIsNone(usage.claude_windows(now, path)['five_hour']['seen_at'])

    def test_all_future_codex_readings_are_unknown(self):
        import time
        from unittest import mock
        from crosstalk import usage
        now = time.time()
        future = dict(pct=5.0, resets_at=now + 3600, seen_at=now + 86400)
        with mock.patch.object(usage, '_codex_file_state', return_value=({}, {'five_hour': future})), \
                mock.patch.object(usage.glob, 'glob', lambda p: ['a']), \
                mock.patch.object(usage.os.path, 'getmtime', lambda f: 0), \
                mock.patch.object(usage.os.path, 'exists', lambda f: True):
            got = usage.codex_windows(now)['five_hour']
            self.assertEqual((got['pct'], got['seen_at']), (5.0, None))    # kept only as stale, time unknown
            self.assertTrue(usage.is_stale(got, now))

    def test_future_event_later_in_one_rollout_does_not_replace_a_real_one(self):
        import time
        from crosstalk import usage
        from datetime import datetime, timezone
        now = time.time()
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')

        def line(pct, ts):
            return json.dumps({'timestamp': iso(ts), 'type': 'event_msg', 'payload': {
                'type': 'token_count', 'rate_limits': {'primary': {'used_percent': pct, 'window_minutes': 300,
                                                                   'resets_at': int(now + 3600)}}}})
        f = self.dir / 'rollout-x.jsonl'
        f.write_text(line(40, now - 60) + '\n' + line(5, now + 86400) + '\n')
        usage._file_cache.pop(str(f), None)
        self.assertEqual(usage._codex_file(str(f)), {})     # the newest event cannot be placed: unknown

    def test_queue_next_time_follows_the_weekly_reserve(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('rq_p16', str(SRC.parent.parent / 'scripts/ready_queue.py'))
        rq = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rq)
        now = 1_800_000_000.0
        snap = {'claude': dict(pct=20.0, resets_at=now + 3600, seen_at=now - 5),
                'claude_wk': dict(pct=95.0, resets_at=now + 3 * 86400, seen_at=now - 5)}
        self.assertEqual(rq.quota_reset(snap, now), now + 3 * 86400)
        snap['claude_wk']['pct'] = 50.0
        self.assertEqual(rq.quota_reset(snap, now), now + 3600)

    def test_history_reading_ahead_of_the_clock_is_not_active(self):
        from crosstalk import windows as w
        now = 1_800_000_000.0
        v = w._window_view(dict(agent='claude', start=now - 3600, reset=now + 3600,
                                readings=[[now + 120, 20.0, 'reading']]), now)
        self.assertEqual(v['status'], 'stale')

    def test_each_cache_has_its_own_lock_and_links_are_refused(self):
        import os
        import time
        from crosstalk import usage
        now = time.time()
        a, b = self.dir / 'a.json', self.dir / 'b.json'
        usage.save_claude({'five_hour': dict(pct=1.0, resets_at=now + 3600)}, path=a, now=now)
        usage.save_claude({'five_hour': dict(pct=1.0, resets_at=now + 3600)}, path=b, now=now)
        self.assertTrue((self.dir / '.a.json.lock').exists() and (self.dir / '.b.json.lock').exists())
        c = self.dir / 'c.json'
        os.symlink(str(self.dir / 'elsewhere'), str(self.dir / '.c.json.lock'))
        with self.assertRaises(OSError):
            usage.save_claude({'five_hour': dict(pct=1.0, resets_at=now + 3600)}, path=c, now=now)
        self.assertFalse((self.dir / 'elsewhere').exists())



class QuotaFreshnessReview2(unittest.TestCase):
    """Codex second review of P16."""

    def rq(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location('rq_p16b', str(SRC.parent.parent / 'scripts/ready_queue.py'))
        rq = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(rq)
        return rq

    def snap(self, h5, wk, now):
        return {'claude': dict(pct=100.0 - h5, resets_at=now + 3600, seen_at=now - 5),
                'claude_wk': dict(pct=100.0 - wk, resets_at=now + 3 * 86400, seen_at=now - 5)}

    def test_reserve_must_be_a_sane_percentage(self):
        import argparse
        rq, now = self.rq(), 1_800_000_000.0
        for bad in (-1, float('nan'), float('inf')):
            self.assertFalse(rq.quota_ok(self.snap(80, 0, now), now=now, min_left=bad)[0], bad)
            self.assertFalse(rq.quota_ok(self.snap(80, 50, now), now=now, min_left=bad)[0], bad)
        self.assertFalse(rq.quota_ok(self.snap(80, 0, now), now=now, min_left=0)[0])      # 0% weekly never runs
        for text in ('-1', 'nan', 'inf', '101'):
            with self.assertRaises(argparse.ArgumentTypeError):
                rq.reserve(text)
        self.assertEqual(rq.reserve('12.5'), 12.5)

    def test_next_time_covers_the_weekly_reserve_when_5h_is_used_up(self):
        rq, now = self.rq(), 1_800_000_000.0
        snap = self.snap(0, 5, now)
        snap['claude']['pct'] = 100.0
        kind, why, at = rq.quota_state(snap, now, rq.MIN_LEFT)
        self.assertEqual((kind, at), ('quota', now + 3 * 86400))

    def test_cached_claude_reading_is_checked_against_the_callers_clock(self):
        import tempfile
        from crosstalk import usage
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        path, t = d / 'c.json', 1_800_000_000.0
        path.write_text(json.dumps({'version': 2, 'five_hour': {'used_percentage': 30, 'resets_at': t + 7200,
                                                                 'captured_at': t}}))
        self.assertEqual(usage.claude_windows(t + 5, path)['five_hour']['seen_at'], t)
        self.assertIsNone(usage.claude_windows(t - 3600, path)['five_hour']['seen_at'])   # clock moved back

    def test_doctor_reads_undated_windows_as_usage_does(self):
        import tempfile
        from unittest import mock
        from crosstalk import doctor, usage
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        path = d / 'c.json'
        path.write_text(json.dumps({'version': 2, 'captured_at': 1_800_000_000.0,
                                    'seven_day': {'used_percentage': 30, 'resets_at': 1_900_000_000.0}}))
        with mock.patch.object(usage, 'claude_cache_path', lambda: path):
            out = doctor.claude_raw()[0]
        self.assertIsNone(out['seven_day']['seen_at'])



class QuotaFreshnessReview3(unittest.TestCase):
    """Codex third review of P16: NaN times and negative percentages are not data; the next time waits for
    every blocking window."""

    def test_nan_time_and_negative_percent_are_not_readings(self):
        import tempfile
        import time
        from crosstalk import usage
        self.assertIsNone(usage._epoch(float('nan')))
        self.assertIsNone(usage._epoch(float('inf')))
        self.assertIsNone(usage._pct(-1))
        self.assertIsNone(usage._pct(float('nan')))
        self.assertEqual(usage._pct(120), 100.0)
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        now, path = time.time(), d / 'c.json'
        path.write_text('{"version": 2, "five_hour": {"used_percentage": 10, "resets_at": %d, "captured_at": NaN},'
                        ' "seven_day": {"used_percentage": -1, "resets_at": %d, "captured_at": %d}}'
                        % (now + 3600, now + 86400, now))
        w = usage.claude_windows(now, path)
        self.assertTrue(w['five_hour'] is None or usage.is_stale(w['five_hour'], now))
        self.assertIsNone(w['seven_day'])

    def test_next_time_waits_for_every_blocking_window(self):
        rq = QuotaFreshnessReview2.rq(self)
        now = 1_800_000_000.0
        snap = {'claude': dict(pct=95.0, resets_at=now + 3 * 3600, seen_at=now - 5),
                'claude_wk': dict(pct=100.0, resets_at=now + 3600, seen_at=now - 5)}
        self.assertEqual(rq.quota_reset(snap, now), now + 3 * 3600)
        self.assertEqual(rq.quota_state(snap, now, rq.MIN_LEFT)[2], now + 3 * 3600)



class QuotaFreshnessReview4(unittest.TestCase):
    """Codex fourth review of P16: any versioned cache keeps per-window times; a quota retry waits for the weekly."""

    def test_float_version_keeps_per_window_times(self):
        import tempfile
        from crosstalk import usage
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        path = d / 'c.json'
        for v in (2, 2.0, '2', 3):
            path.write_text(json.dumps({'version': v, 'captured_at': 1_800_000_000.0,
                                        'seven_day': {'used_percentage': 30, 'resets_at': 1_900_000_000.0}}))
            self.assertIsNone(usage._read_claude_cache(path)['seven_day']['seen_at'], v)



class QuotaFreshnessReview5(unittest.TestCase):
    """Codex sixth review of P16: a newer Codex event that cannot be placed in time makes the window unknown."""

    def setUp(self):
        import tempfile
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, True)

    def line(self, pct, ts, now):
        from datetime import datetime, timezone
        d = {'type': 'event_msg', 'payload': {'type': 'token_count', 'rate_limits': {'primary': {
            'used_percent': pct, 'window_minutes': 300, 'resets_at': int(now + 3600)}}}}
        if ts is not None:
            d['timestamp'] = datetime.fromtimestamp(ts, timezone.utc).isoformat().replace('+00:00', 'Z')
        return json.dumps(d)

    def test_undated_or_future_newest_event_fails_closed(self):
        import time
        from crosstalk import usage
        now = time.time()
        f = self.dir / 'rollout-x.jsonl'
        for late in (None, now + 86400):
            f.write_text(self.line(40, now - 60, now) + '\n' + self.line(100, late, now) + '\n')
            usage._file_cache.pop(str(f), None)
            self.assertEqual(usage._codex_file(str(f), now), {})
            self.assertIn('five_hour', usage._codex_file_state(str(f), now)[1])
        f.write_text(self.line(100, None, now) + '\n' + self.line(40, now - 60, now) + '\n')   # older junk only
        usage._file_cache.pop(str(f), None)
        self.assertEqual(usage._codex_file(str(f), now)['five_hour']['pct'], 40)

    def test_a_newer_file_with_an_undated_event_hides_an_older_reading(self):
        import os
        import time
        from unittest import mock
        from crosstalk import usage
        now = time.time()
        a, b = self.dir / 'rollout-a.jsonl', self.dir / 'rollout-b.jsonl'
        a.write_text(self.line(40, now - 60, now) + '\n')
        b.write_text(self.line(100, None, now) + '\n')
        os.utime(str(a), (now - 30, now - 30))
        os.utime(str(b), (now - 10, now - 10))
        for f in (a, b):
            usage._file_cache.pop(str(f), None)
        with mock.patch.object(usage.glob, 'glob', lambda p: [str(a), str(b)]):
            got = usage.codex_windows(now)['five_hour']
            self.assertEqual((got['pct'], got['seen_at']), (100, None))   # the undated 100% counts, stale
            self.assertTrue(usage.is_stale(got, now))
        os.utime(str(b), (now - 90, now - 90))           # in an older file it still counts: mtimes cannot order it
        usage._file_cache.pop(str(b), None)
        with mock.patch.object(usage.glob, 'glob', lambda p: [str(a), str(b)]):
            got = usage.codex_windows(now)['five_hour']
            self.assertEqual((got['pct'], got['seen_at']), (100, None))


    def test_an_older_file_with_a_high_reading_then_junk_is_not_outranked(self):
        import os
        import time
        from unittest import mock
        from crosstalk import usage
        now = time.time()
        a, b = self.dir / 'rollout-a.jsonl', self.dir / 'rollout-b.jsonl'
        a.write_text(self.line(100, now - 20, now) + '\n' + self.line(100, None, now) + '\n')   # recent 100%, junk
        b.write_text(self.line(40, now - 300, now) + '\n')                                   # older 40%
        os.utime(str(a), (now - 30, now - 30))
        os.utime(str(b), (now - 10, now - 10))           # b has the newer mtime
        for f in (a, b):
            usage._file_cache.pop(str(f), None)
        with mock.patch.object(usage.glob, 'glob', lambda p: [str(a), str(b)]):
            got = usage.codex_windows(now)['five_hour']
            self.assertEqual((got['pct'], got['seen_at']), (100, None))   # the used-up reading stands, as stale


    def test_a_long_run_of_junk_never_pushes_the_trusted_reading_out(self):
        import time
        from crosstalk import usage
        now = time.time()
        f = self.dir / 'rollout-c.jsonl'
        f.write_text(self.line(100, now - 20, now) + '\n' + (self.line(5, None, now) + '\n') * 200)
        usage._file_cache.pop(str(f), None)
        good, bad = usage._codex_file_state(str(f), now)
        self.assertEqual((good['five_hour']['pct'], 'five_hour' in bad), (100, True))


    def test_untrusted_cached_reading_never_holds_off_a_fresh_one(self):
        import time
        from crosstalk import usage
        now, path = time.time(), self.dir / 'claude-usage.json'
        for seen in (now + 86400, None):
            path.write_text(json.dumps({'version': 2, 'five_hour': {'used_percentage': 100,
                                                                     'resets_at': now + 3600, 'captured_at': seen}}))
            usage.save_claude({'five_hour': dict(pct=20.0, resets_at=now + 4100)}, path=path, now=now)
            saved = json.loads(path.read_text())['five_hour']
            self.assertEqual((saved['used_percentage'], saved['resets_at']), (20.0, now + 4100), seen)


    def test_undated_weekly_reading_never_sets_the_next_time(self):
        rq = QuotaFreshnessReview2.rq(self)
        now = 1_800_000_000.0
        for seen in (None, now + 86400, float('nan')):
            snap = {'claude': dict(pct=100.0, exhausted=True, resets_at=now + 3600, seen_at=now - 5),
                    'claude_wk': dict(pct=95.0, resets_at=now + 3 * 86400, seen_at=seen)}
            self.assertEqual(rq.quota_reset(snap, now), now + 3600, seen)
            self.assertEqual(rq.quota_state(snap, now, rq.MIN_LEFT)[2], now + 3600, seen)
        snap['claude_wk']['seen_at'] = now - 5          # dated: it holds
        self.assertEqual(rq.quota_reset(snap, now), now + 3 * 86400)
        for seen in (None, now + 86400):                  # an undated 100% weekly is not a confirmed limit
            snap = {'claude': dict(pct=100.0, exhausted=True, resets_at=now + 3600, seen_at=now - 5),
                    'claude_wk': dict(pct=100.0, resets_at=now + 3 * 86400, seen_at=seen)}
            self.assertEqual(rq.quota_state(snap, now, rq.MIN_LEFT)[2], now + 3600, seen)
        snap['claude_wk']['seen_at'] = now - 5
        self.assertEqual(rq.quota_state(snap, now, rq.MIN_LEFT)[2], now + 3 * 86400)


    def test_stale_used_up_codex_window_keeps_the_coordinator_off_it(self):
        import time
        from crosstalk import orchestrate as o
        now = time.time()
        snap = {'codex': dict(pct=100.0, resets_at=now + 3600, seen_at=None), 'codex_wk': None,
                'claude': None, 'claude_wk': None}
        h = o.health('codex', snap, now, {}, lambda n: '/bin/' + n)
        self.assertIn(h['status'], ('exhausted', 'critical'), h)

    def test_undated_five_hour_reset_is_not_the_next_time(self):
        rq = QuotaFreshnessReview2.rq(self)
        now = 1_800_000_000.0
        snap = {'claude': dict(pct=50.0, resets_at=now + 3600, seen_at=None),
                'claude_wk': dict(pct=10.0, resets_at=now + 86400, seen_at=now - 5)}
        self.assertIsNone(rq.quota_reset(snap, now))


    def test_doctor_sees_the_same_vetoed_reading(self):
        import os
        import time
        from unittest import mock
        from crosstalk import doctor, usage
        now = time.time()
        a, b = self.dir / 'rollout-a.jsonl', self.dir / 'rollout-b.jsonl'
        a.write_text(self.line(40, now - 300, now) + '\n')
        b.write_text(self.line(100, now - 20, now) + '\n' + self.line(5, None, now) + '\n')
        os.utime(str(a), (now - 60, now - 60))
        os.utime(str(b), (now - 10, now - 10))
        for f in (a, b):
            usage._file_cache.pop(str(f), None)
        with mock.patch.object(doctor.glob, 'glob', lambda p: [str(a), str(b)]), \
                mock.patch.object(usage.glob, 'glob', lambda p: [str(a), str(b)]):
            got = doctor.codex_raw()[0]['five_hour']
            self.assertEqual((got['pct'], got['seen_at']), (100, None))
            self.assertEqual(usage.codex_windows(now)['five_hour']['pct'], 100)


    def test_undated_exhaustion_is_never_ignored(self):
        import time
        from crosstalk import orchestrate as o
        from crosstalk import usage
        from unittest import mock
        now = time.time()
        f = self.dir / 'rollout-d.jsonl'
        f.write_text(self.line(30, now - 60, now) + '\n' + self.line(100, None, now) + '\n')
        usage._file_cache.pop(str(f), None)
        with mock.patch.object(usage.glob, 'glob', lambda p: [str(f)]):
            got = usage.codex_windows(now)['five_hour']
        self.assertEqual((got['pct'], got['seen_at']), (100, None))
        snap = {'codex': got, 'codex_wk': dict(pct=10.0, resets_at=now + 86400, seen_at=now - 5),
                'claude': None, 'claude_wk': None}
        self.assertIn(o.health('codex', snap, now, {}, lambda n: '/bin/' + n)['status'], ('exhausted', 'critical'))
        f.write_text(self.line(100, None, now) + '\n')                    # nothing trusted at all
        usage._file_cache.pop(str(f), None)
        with mock.patch.object(usage.glob, 'glob', lambda p: [str(f)]):
            got = usage.codex_windows(now)['five_hour']
        self.assertEqual((got['pct'], got['seen_at']), (100, None))


    def test_undated_exhaustion_after_an_expired_reading_still_counts(self):
        import time
        from crosstalk import usage
        from unittest import mock
        from datetime import datetime, timezone
        now = time.time()
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')
        mk = lambda pct, ts, reset: json.dumps(dict({'type': 'event_msg', 'payload': {'type': 'token_count',
                'rate_limits': {'primary': {'used_percent': pct, 'window_minutes': 300, 'resets_at': int(reset)}}}},
                **({'timestamp': iso(ts)} if ts else {})))
        f = self.dir / 'rollout-e.jsonl'
        f.write_text(mk(30, now - 7200, now - 60) + '\n' + mk(100, None, now + 3600) + '\n')
        usage._file_cache.pop(str(f), None)
        with mock.patch.object(usage.glob, 'glob', lambda p: [str(f)]):
            got = usage.codex_windows(now)['five_hour']
        self.assertEqual((got['pct'], got['seen_at'], got['resets_at']), (100, None, int(now + 3600)))


    def test_latest_reset_is_kept_apart_from_the_highest_usage(self):
        import time
        from crosstalk import usage
        from unittest import mock
        now = time.time()
        mk = lambda pct, reset: json.dumps({'type': 'event_msg', 'payload': {'type': 'token_count', 'rate_limits': {
            'primary': {'used_percent': pct, 'window_minutes': 300, 'resets_at': int(reset)}}}})
        f, g = self.dir / 'rollout-f.jsonl', self.dir / 'rollout-g.jsonl'
        f.write_text(mk(100, now + 3600) + '\n' + mk(100, now + 3 * 3600) + '\n')          # both undated
        g.write_text(mk(100, now + 5 * 3600) + '\n')
        for x in (f, g):
            usage._file_cache.pop(str(x), None)
        self.assertEqual(usage._codex_file_state(str(f), now)[1]['five_hour']['resets_at'], int(now + 3 * 3600))
        with mock.patch.object(usage.glob, 'glob', lambda p: [str(f), str(g)]):
            got = usage.codex_windows(now)['five_hour']
        self.assertEqual((got['pct'], got['resets_at'], got['seen_at']), (100, int(now + 5 * 3600), None))


    def test_an_expired_undated_exhaustion_does_not_block_the_current_window(self):
        import time
        from crosstalk import usage
        from unittest import mock
        from datetime import datetime, timezone
        now = time.time()
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')
        mk = lambda pct, ts, reset: json.dumps(dict({'type': 'event_msg', 'payload': {'type': 'token_count',
                'rate_limits': {'primary': {'used_percent': pct, 'window_minutes': 300, 'resets_at': int(reset)}}}},
                **({'timestamp': iso(ts)} if ts else {})))
        a, b = self.dir / 'rollout-h.jsonl', self.dir / 'rollout-i.jsonl'
        a.write_text(mk(100, None, now - 86400) + '\n')                  # undated, reset yesterday
        b.write_text(mk(30, now - 60, now + 4 * 3600) + '\n' + mk(100, None, now - 3600) + '\n')
        for x in (a, b):
            usage._file_cache.pop(str(x), None)
        with mock.patch.object(usage.glob, 'glob', lambda p: [str(a), str(b)]):
            got = usage.codex_windows(now)['five_hour']
        self.assertEqual((got['pct'], got['resets_at']), (30, int(now + 4 * 3600)))
        self.assertFalse(usage.is_stale(got, now))


    def test_an_expired_trusted_exhaustion_does_not_mark_the_current_window(self):
        import time
        from crosstalk import usage
        from unittest import mock
        from datetime import datetime, timezone
        now = time.time()
        iso = lambda t: datetime.fromtimestamp(t, timezone.utc).isoformat().replace('+00:00', 'Z')
        mk = lambda pct, ts, reset: json.dumps(dict({'type': 'event_msg', 'payload': {'type': 'token_count',
                'rate_limits': {'primary': {'used_percent': pct, 'window_minutes': 300, 'resets_at': int(reset)}}}},
                **({'timestamp': iso(ts)} if ts else {})))
        f = self.dir / 'rollout-j.jsonl'
        f.write_text(mk(100, now - 7200, now - 60) + '\n' + mk(30, None, now + 4 * 3600) + '\n')
        usage._file_cache.pop(str(f), None)
        with mock.patch.object(usage.glob, 'glob', lambda p: [str(f)]):
            got = usage.codex_windows(now)['five_hour']
        self.assertEqual((got['pct'], got['resets_at'], got['seen_at']), (30, int(now + 4 * 3600), None))



class WakeScheduling(unittest.TestCase):
    """P18: strict durations and expiry, structured pause kind, cancel during a fired run, re-arm after a skip,
    a slow background start, bounded log."""

    def test_durations_need_a_unit_for_every_number(self):
        from crosstalk import wake
        self.assertEqual(wake.parse_in('1h30m'), 5400)
        self.assertEqual(wake.parse_in(' 45m '), 2700)
        self.assertEqual(wake.parse_in('1.5h'), 5400)
        for bad in ('1h30', '30', 'h', '1x', '0m', '10d', '1h 30', '-5m', '', 'nan'):
            with self.assertRaises(wake.Refused, msg=bad):
                wake.parse_in(bad)

    def test_expire_must_be_sane(self):
        import io
        from contextlib import redirect_stderr
        from crosstalk import wake
        for bad in ('nan', '-1', '0', 'inf', '100000'):
            with redirect_stderr(io.StringIO()) as err:
                self.assertEqual(wake.main(['--expire', bad, '--dry-run', '--project', '/nonexistent']), 1)
            self.assertIn('--expire', err.getvalue())

    def test_pause_kind_is_structured(self):
        from crosstalk import orchestrate as o
        self.assertEqual(o.pause_kind(o.CAPACITY_NEXT), 'capacity')
        self.assertEqual(o.pause_kind('inspect the working tree, then `crosstalk resume`'), 'other')

    def checkpoint(self, d, **st):
        import os
        from unittest import mock
        from crosstalk import wake
        proj = Path(d) / 'p'
        proj.mkdir(exist_ok=True)
        p = wake.paths(proj)
        p['dir'].mkdir(parents=True, exist_ok=True)
        base = dict(status='paused', steps=[dict(id=1, title='t', state='pending')], pause_reason='quota', next='x')
        base.update(st)
        p['state'].write_text(json.dumps(base))
        return proj

    def test_wake_reads_the_pause_kind(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            proj = self.checkpoint(d, pause_reason='usage limit reached', pause_kind='other')
            with self.assertRaises(wake.Refused):                 # text says quota, the kind says otherwise
                wake.check_checkpoint(proj)
            proj = self.checkpoint(d, pause_reason='nothing can run (step 1: no CLI)', pause_kind='capacity')
            wake.check_checkpoint(proj)
            proj = self.checkpoint(d, pause_reason='usage limit reached')          # older checkpoint: text
            wake.check_checkpoint(proj)
            proj = self.checkpoint(d, pause_reason='step 2 BLOCKED', pause_kind='capacity')
            with self.assertRaises(wake.Refused):                 # unsafe words still refuse
                wake.check_checkpoint(proj)

    def test_cancel_reaches_a_fired_job(self):
        import io
        import os
        import tempfile
        from unittest import mock
        from crosstalk import locks, wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            proj = self.checkpoint(d)
            p = wake.paths(proj)
            wake.write_json(p['job'], dict(id='j', status='fired', target=0, expires=0, pid=os.getpid()))
            out = []
            self.assertEqual(wake.cancel(proj, out=out.append), 1)         # no live process: nothing to do
            self.assertFalse(p['cancel'].exists())
            with locks.FileLock(p['lock']):
                self.assertEqual(wake.cancel(proj, out=out.append), 0)
            self.assertTrue(p['cancel'].exists())
            self.assertIn('no further wake', out[-1])
            self.assertIn('Ctrl-C', out[-1])
            wake.write_json(p['job'], dict(id='j', status='fired', target=0, expires=0, background=True,
                                           pid=os.getpid()))
            with locks.FileLock(p['lock']):
                self.assertEqual(wake.cancel(proj, out=out.append), 0)
            self.assertIn(f'kill {os.getpid()}', out[-1])              # detached: no terminal to Ctrl-C
            wake.clear_cancel(p)
            wake.write_json(p['job'], dict(id='j', status='fired', target=0, expires=0, background=True,
                                           pid=os.getpid() + 1))        # another process holds the lock now
            with locks.FileLock(p['lock']):
                self.assertEqual(wake.cancel(proj, out=out.append), 1)
            self.assertFalse(p['cancel'].exists())
            self.assertIn('changed while cancelling', out[-1])

    def test_skipped_run_armed_wake_re_arms(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            proj = self.checkpoint(d)
            p = wake.paths(proj)
            calls = []

            def rearm(project, job, p_, out, clock, snap_fn, cancelled=False, expect_sha=None):
                calls.append((job['id'], expect_sha == sha))
                return None
            _, sha = wake.check_checkpoint(proj)
            wake.write_json(p['job'], dict(id='j1', status='waiting', target=0, expires=10 ** 11, auto=True,
                                           checkpoint_sha=sha, source='t'))
            out = lambda s: None
            with mock.patch.object(wake, 'rearm', rearm), \
                    mock.patch.object(wake, 'readiness', lambda *a: {'codex': (None, 'x', True),
                                                                     'claude': (None, 'x', True)}):
                self.assertEqual(wake.execute_job(proj, out=out, clock=lambda: 1000.0, sleep=lambda s: None,
                                                  fire=lambda p: 0, snap_fn=lambda: {}, tick=0), 1)
            self.assertEqual(calls, [('j1', True)])            # for exactly the checkpoint it checked
            self.assertEqual(wake.read_json(p['job'])['status'], 'skipped')

    def test_log_is_bounded(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import wake
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / 'wake.log'
            log.write_bytes(b'x' * (wake.LOG_MAX + 1))
            p = dict(log=log, job=Path(d) / 'job.json', lock_fd=None)
            with mock.patch.object(wake.subprocess, 'Popen') as pop:
                pop.return_value.pid = 4242
                wake.spawn_child(Path(d), p)
            self.assertTrue(Path(str(log) + '.1').exists())
            self.assertLess(log.stat().st_size, 10)



class WakeSchedulingReview(unittest.TestCase):
    """Codex review of P18: a skipped wake keeps its checkpoint, a cancel always stops a re-arm, a failure that
    needs a person outranks a capacity halt, a signal leaves no 'waiting' job behind."""

    setUp = lambda self: None
    checkpoint = WakeScheduling.checkpoint

    def test_skipped_wake_never_adopts_a_replacement_checkpoint(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            proj = self.checkpoint(d, wake=True)
            p = wake.paths(proj)
            job = dict(id='j', auto=True, rearms=0, target=1000.0, expires=2000.0)
            wake.write_json(p['job'], job)
            out = []
            self.assertIsNone(wake.rearm(proj, job, p, out.append, lambda: 1000.0, lambda: {}, expect_sha='0' * 64))
            self.assertIn('changed', wake.read_json(p['job'])['rearm'])

    def test_cancel_arriving_before_the_rearm_decision_stops_it(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            proj = self.checkpoint(d)
            p = wake.paths(proj)
            _, sha = wake.check_checkpoint(proj)
            wake.write_json(p['job'], dict(id='j1', status='waiting', target=0, expires=10 ** 11, auto=True,
                                           checkpoint_sha=sha, source='t'))
            seen = []

            def fire(project):
                return 2

            real_finish = wake.finish

            def finish(p_, job, status, note='', keep_cancel=False, **kw):
                if status == 'finished':
                    p_['cancel'].touch()                 # cancel lands between the run's end and the decision
                return real_finish(p_, job, status, note, keep_cancel=keep_cancel, **kw)

            def rearm(project, job, p_, *a, **k):
                seen.append(p_['cancel'].exists())
                return None
            with mock.patch.object(wake, 'finish', finish), mock.patch.object(wake, 'rearm', rearm), \
                    mock.patch.object(wake, 'readiness', lambda *a: {'codex': (0, 'x', False),
                                                                     'claude': (0, 'x', False)}):
                wake.execute_job(proj, out=lambda s: None, clock=lambda: 1000.0, sleep=lambda s: None, fire=fire,
                                 snap_fn=lambda: {}, tick=0)
            self.assertEqual(seen, [True])                   # the decision saw the cancel
            self.assertFalse(p['cancel'].exists())           # and it was cleared afterwards

    def test_failure_outranks_a_capacity_halt(self):
        import test_orchestrate as to
        b = to.Base('run')
        b.setUp()
        self.addCleanup(b.doCleanups)
        c = b.coord()
        c.halt = None
        c.stop('claude step 1 failed (quota limit)', 'fix the cause', kind='capacity')
        c.stop('codex step 2 reply lacks SUMMARY', 'check the step')
        self.assertEqual(c.halt[2], None)
        self.assertIn('SUMMARY', c.halt[0])
        c.stop('another quota stop', 'x', kind='capacity')     # never back to capacity
        self.assertIn('SUMMARY', c.halt[0])

    def test_signal_outside_the_wait_marks_the_job(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import locks, wake
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d + '/st'):
            os.environ.pop('CROSSTALK_RUN_DEPTH', None)
            proj = self.checkpoint(d)
            p = wake.paths(proj)
            wake.write_json(p['job'], dict(id='j', status='waiting', project=str(proj.resolve()), target=0,
                                           expires=0))
            held = locks.FileLock(p['lock']).acquire()       # as the parent hands it over
            fd = held.fd
            with mock.patch.dict(os.environ, {wake.JOB_ENV: str(p['job']), wake.LOCK_FD_ENV: str(fd)}), \
                    mock.patch.object(wake.signal, 'signal', lambda *a: None), \
                    mock.patch.object(wake, 'execute_job', side_effect=KeyboardInterrupt), \
                    mock.patch.object(wake, 'say', lambda s: None):
                self.assertEqual(wake.child_main(), 1)
            self.assertEqual(wake.read_json(p['job'])['status'], 'cancelled')



class WakeSchedulingReview2(unittest.TestCase):
    """Codex second review of P18: a fired wake re-arms only for its own run's checkpoint; cancel reaches a
    process deciding a re-arm; Ctrl-C while checking leaves no 'waiting' job."""

    checkpoint = WakeScheduling.checkpoint

    def env(self):
        import os
        import tempfile
        from unittest import mock
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        m = mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d.name + '/st')
        m.start()
        self.addCleanup(m.stop)
        return d.name

    def armed(self, d):
        from crosstalk import wake
        proj = self.checkpoint(d, wake=True)
        p = wake.paths(proj)
        _, sha = wake.check_checkpoint(proj)
        wake.write_json(p['job'], dict(id='j1', status='waiting', target=0, expires=10 ** 11, auto=True,
                                       checkpoint_sha=sha, source='t'))
        return proj, p

    def run_fired(self, proj, saved):
        import hashlib
        import time
        from unittest import mock
        from crosstalk import orchestrate as o
        from crosstalk import wake
        p = wake.paths(proj)
        seen = []

        def fake_fire(project):
            if saved:
                o.LAST_SAVED[str(p['state'])] = (hashlib.sha256(p['state'].read_bytes()).hexdigest(), time.time())
            p['state'].write_text(p['state'].read_text().replace('"quota"', '"usage limit (replaced)"'))   # another run
            return 2

        def rearm(project, job, p_, *a, expect_sha=None, refuse=None, **k):
            seen.append(refuse or expect_sha)
            return None
        with mock.patch.object(wake, 'default_fire', fake_fire), mock.patch.object(wake, 'rearm', rearm), \
                mock.patch.object(wake, 'readiness', lambda *a: {'codex': (0, 'x', False), 'claude': (0, 'x', False)}):
            wake.execute_job(proj, out=lambda s: None, clock=lambda: 1000.0, sleep=lambda s: None,
                             fire=wake.default_fire, snap_fn=lambda: {}, tick=0)
        return seen

    def test_fired_wake_rearms_only_for_its_own_runs_checkpoint(self):
        import hashlib
        from crosstalk import wake
        d = self.env()
        proj, p = self.armed(d)
        before = hashlib.sha256(p['state'].read_bytes()).hexdigest()
        self.assertEqual(self.run_fired(proj, saved=True), [before])     # what the resumed run saved, not the
        proj, p = self.armed(d)                                          # replacement written after it
        self.assertEqual(self.run_fired(proj, saved=False), ['the resumed run saved no checkpoint of its own'])

    def test_real_rearm_refuses_a_replaced_checkpoint_after_firing(self):
        import hashlib
        import time
        from unittest import mock
        from crosstalk import orchestrate as o
        from crosstalk import wake
        d = self.env()
        proj, p = self.armed(d)

        def fake_fire(project):
            o.LAST_SAVED[str(p['state'])] = (hashlib.sha256(p['state'].read_bytes()).hexdigest(), time.time())
            p['state'].write_text(p['state'].read_text().replace('"quota"', '"usage limit (replaced)"'))
            return 2
        with mock.patch.object(wake, 'default_fire', fake_fire), \
                mock.patch.object(wake, 'readiness', lambda *a: {'codex': (0, 'x', False), 'claude': (0, 'x', False)}):
            wake.execute_job(proj, out=lambda s: None, clock=lambda: 1000.0, sleep=lambda s: None,
                             fire=wake.default_fire, snap_fn=lambda: {}, tick=0)
        self.assertIn('changed', wake.read_json(p['job'])['rearm'])

    def test_cancel_reaches_a_process_deciding_a_rearm(self):
        import os
        from crosstalk import locks, wake
        d = self.env()
        proj, p = self.armed(d)
        for status in ('finished', 'skipped'):
            j = wake.read_json(p['job'])
            j.update(status=status, pid=os.getpid())
            wake.write_json(p['job'], j)
            wake.clear_cancel(p)
            out = []
            self.assertEqual(wake.cancel(proj, out=out.append), 1)            # nobody alive: nothing to do
            with locks.FileLock(p['lock']):
                self.assertEqual(wake.cancel(proj, out=out.append), 0)
            self.assertTrue(p['cancel'].exists())
            self.assertIn('no further wake', out[-1])

    def test_ctrl_c_while_checking_marks_the_job_cancelled(self):
        from unittest import mock
        from crosstalk import wake
        d = self.env()
        proj, p = self.armed(d)
        with mock.patch.object(wake, 'check_checkpoint', side_effect=KeyboardInterrupt):
            self.assertEqual(wake.execute_job(proj, out=lambda s: None, clock=lambda: 1000.0, sleep=lambda s: None,
                                              fire=lambda p: 0, snap_fn=lambda: {}, tick=0), 0)
        self.assertEqual(wake.read_json(p['job'])['status'], 'cancelled')


    def test_cancel_never_overwrites_a_job_that_just_finished(self):
        from unittest import mock
        from crosstalk import wake
        d = self.env()
        proj, p = self.armed(d)
        real = wake.read_json
        calls = {'n': 0}

        def read(path):                              # the job finishes between cancel's first read and the lock
            calls['n'] += 1
            if calls['n'] == 2 and path == p['job']:
                j = real(path)
                j['status'] = 'finished'
                wake.write_json(path, j)
            return real(path)
        with mock.patch.object(wake, 'read_json', read):
            self.assertEqual(wake.cancel(proj, out=lambda s: None), 1)
        self.assertEqual(wake.read_json(p['job'])['status'], 'finished')

    def test_interrupt_right_after_marking_fired_is_a_cancel(self):
        from unittest import mock
        from crosstalk import wake
        d = self.env()
        proj, p = self.armed(d)
        said = []

        def out(s):
            said.append(s)
            if s.startswith('firing once'):
                raise KeyboardInterrupt
        fired = []
        with mock.patch.object(wake, 'readiness', lambda *a: {'codex': (0, 'x', False), 'claude': (0, 'x', False)}):
            self.assertEqual(wake.execute_job(proj, out=out, clock=lambda: 1000.0, sleep=lambda s: None,
                                              fire=lambda pr: fired.append(1) or 0, snap_fn=lambda: {}, tick=0), 0)
        self.assertEqual((fired, wake.read_json(p['job'])['status']), ([], 'cancelled'))


    def test_interrupt_during_the_finished_write_lands_after_it(self):
        import os
        import signal
        from unittest import mock
        from crosstalk import wake
        d = self.env()
        proj, p = self.armed(d)
        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        self.addCleanup(signal.signal, signal.SIGINT, old)
        real = wake.write_json

        def write(path, obj):
            if obj.get('status') == 'finished':
                os.kill(os.getpid(), signal.SIGINT)         # Ctrl-C in the middle of the final write
            return real(path, obj)
        with mock.patch.object(wake, 'write_json', write), \
                mock.patch.object(wake, 'readiness', lambda *a: {'codex': (0, 'x', False), 'claude': (0, 'x', False)}):
            with self.assertRaises(KeyboardInterrupt):
                wake.execute_job(proj, out=lambda s: None, clock=lambda: 1000.0, sleep=lambda s: None,
                                 fire=lambda pr: 0, snap_fn=lambda: {}, tick=0)
        self.assertEqual(wake.read_json(p['job'])['status'], 'finished')


    def test_no_installed_cli_is_not_a_capacity_pause(self):
        from crosstalk import orchestrate as o
        self.assertEqual(o.capacity_kind({'codex': {'status': 'missing'}, 'claude': {'status': 'missing'}}), 'other')
        self.assertEqual(o.capacity_kind({'codex': {'status': 'missing'}, 'claude': {'status': 'exhausted'}}),
                         'capacity')
        import test_orchestrate as to
        b = to.Base('run')
        b.setUp()
        self.addCleanup(b.doCleanups)
        b.installed = set()                               # neither CLI on PATH
        c = b.coord()
        self.assertEqual(c.start('goal', wake=True), 2)
        self.assertEqual(o.load_state(b.project).get('pause_kind'), 'other')

    def test_pause_kind_is_cleared_with_the_pause(self):
        import test_orchestrate as to
        from crosstalk import orchestrate as o
        b = to.Base('run')
        b.setUp()
        self.addCleanup(b.doCleanups)
        self.assertEqual(b.coord().start('goal'), 0, b.lines)
        self.assertIsNone(o.load_state(b.project).get('pause_kind'))


    def test_a_cancel_names_its_job(self):
        import os
        from crosstalk import locks, wake
        d = self.env()
        proj, p = self.armed(d)
        old = dict(id='old', status='finished', pid=os.getpid())
        wake.write_json(p['job'], old)
        with locks.FileLock(p['lock']):
            self.assertEqual(wake.cancel(proj, out=lambda s: None), 0)
        self.assertEqual(p['cancel'].read_text(), 'old\n')
        self.assertTrue(wake.cancel_requested(p, old))
        self.assertTrue(wake.cancel_requested(p, dict(id='new', previous='old')))    # its own re-arm
        self.assertFalse(wake.cancel_requested(p, dict(id='other')))                # an unrelated replacement
        p['cancel'].write_text('')
        self.assertTrue(wake.cancel_requested(p, dict(id='other')))                 # older bare marker
        wake.write_json(p['job'], dict(id='old', status='skipped', pid=os.getpid() + 1))
        wake.clear_cancel(p)
        with locks.FileLock(p['lock']):                   # another process holds the lock now
            self.assertEqual(wake.cancel(proj, out=lambda s: None), 1)
        self.assertFalse(p['cancel'].exists())


    def test_cancel_marker_is_written_whole_and_cancel_checks_identity(self):
        import os
        from unittest import mock
        from crosstalk import wake
        from crosstalk import orchestrate as o
        d = self.env()
        proj, p = self.armed(d)
        wake.mark_cancel(p, {'id': 'x'})
        self.assertEqual(p['cancel'].read_text(), 'x\n')
        wake.mark_cancel(p, {})
        self.assertEqual(p['cancel'].read_text(), 'x\n?\n')      # never an empty wildcard; x is kept
        self.assertFalse(wake.cancel_requested(p, {'id': 'y'}))
        wake.mark_cancel(p, {'id': 'b'})                          # a replacement's own cancel ...
        wake.mark_cancel(p, {'id': 'a'})                          # ... survives a late cancel for another job
        self.assertTrue(wake.cancel_requested(p, {'id': 'b'}) and wake.cancel_requested(p, {'id': 'a'}))
        wake.clear_cancel(p)
        # no holder; another wake is armed between the first read and the lock: nothing is cancelled
        real, n = wake.read_json, {'k': 0}

        def read(path):
            n['k'] += 1
            j = real(path)
            if n['k'] == 2 and path == p['job'] and j:
                j = dict(j, id='replacement')
                wake.write_json(path, j)
            return j
        with mock.patch.object(wake, 'read_json', read):
            self.assertEqual(wake.cancel(proj, out=lambda s: None), 1)
        self.assertEqual(real(p['job'])['status'], 'waiting')
        H = {'codex': {'status': 'missing'}, 'claude': {'status': 'ok'}}
        self.assertEqual(o.capacity_kind(H, {'lead': 'claude', 'steps': [dict(state='review', owner='claude')]}),
                         'other')                                   # its only reviewer is not installed
        self.assertEqual(o.capacity_kind(H, {'lead': 'claude', 'steps': [dict(state='rework', owner='codex')]}),
                         'other')
        self.assertEqual(o.capacity_kind(H, {'lead': 'claude', 'steps': [dict(state='pending', owner='codex')]}),
                         'capacity')


    def test_setup_problem_says_so_and_ensure_lead_sees_the_steps(self):
        from unittest import mock
        from crosstalk import orchestrate as o
        H = {'codex': {'status': 'missing'}, 'claude': {'status': 'exhausted'}}
        st = {'lead': 'claude', 'steps': [dict(state='rework', owner='codex')]}
        self.assertEqual(o.capacity_pause_args(H, st), (o.SETUP_NEXT, 'other'))
        self.assertEqual(o.capacity_pause_args(H, {'steps': []}), (o.CAPACITY_NEXT, 'capacity'))
        import test_orchestrate as to
        b = to.Base('run')
        b.setUp()
        self.addCleanup(b.doCleanups)
        c = b.coord()
        st = dict(st, preferred='claude', transfers=0, decisions=[], blocks={})
        with mock.patch.object(o.Coordinator, 'healths', lambda self, st, snap=None: H), \
                mock.patch.object(o.Coordinator, 'snapshot', lambda self: {}), \
                mock.patch.object(o.Coordinator, 'warn_capacity', lambda *a: None), \
                mock.patch.object(o.Coordinator, 'track', lambda *a, **k: None), \
                mock.patch.object(o, 'choose_lead', lambda *a, **k: (None, 'both out')):
            with self.assertRaises(o.Paused):
                c.ensure_lead(st)
        self.assertEqual((st['pause_kind'], st['next']), ('other', o.SETUP_NEXT))


    def test_wildcard_marker_is_kept_and_a_pinned_fallback_is_setup(self):
        from crosstalk import wake
        from crosstalk import orchestrate as o
        d = self.env()
        proj, p = self.armed(d)
        p['cancel'].write_text('')                        # a wildcard from an older version or a bare touch
        wake.mark_cancel(p, {'id': 'a'})
        self.assertTrue(wake.cancel_requested(p, {'id': 'b'}))
        H = {'codex': {'status': 'missing'}, 'claude': {'status': 'exhausted'}}
        self.assertEqual(o.capacity_kind(H, {'steps': [dict(state='pending', force='codex')]}), 'other')
        self.assertEqual(o.capacity_kind(H, {'steps': [dict(state='pending', force='claude')]}), 'capacity')


    def test_no_kill_guidance_once_the_fired_run_has_ended(self):
        import os
        from unittest import mock
        from crosstalk import locks, wake
        d = self.env()
        proj, p = self.armed(d)
        wake.write_json(p['job'], dict(id='j', status='fired', target=0, expires=0, background=True, pid=os.getpid()))
        real = wake.mark_cancel

        def slow(p_, job):                                 # the run finishes while the marker is written
            real(p_, job)
            wake.write_json(p_['job'], dict(job, status='finished'))
        out = []
        with mock.patch.object(wake, 'mark_cancel', slow), locks.FileLock(p['lock']):
            self.assertEqual(wake.cancel(proj, out=out.append), 0)
        self.assertNotIn('kill', out[-1])
        self.assertIn('just ended', out[-1])



class FeedRobustness(unittest.TestCase):
    """Review P11: one unexpected log record never aborts the timeline."""

    def test_iso_timestamps_parse_the_same_on_every_python(self):
        from crosstalk.timefmt import iso_epoch
        base = iso_epoch('2026-12-01T10:00:00+00:00')
        self.assertAlmostEqual(iso_epoch('2026-12-01T10:00:00.123456789Z'), base + 0.123456, places=5)
        self.assertAlmostEqual(iso_epoch('2026-12-01T10:00:00.5Z'), base + 0.5, places=5)
        self.assertAlmostEqual(iso_epoch('2026-12-01T10:00:00.12Z'), base + 0.12, places=5)
        for bad in (None, 5, 'yesterday', ''):
            with self.assertRaises((TypeError, ValueError)):
                iso_epoch(bad)

    def test_odd_records_are_skipped_and_counted(self):
        import json
        from crosstalk import feed
        good = lambda t: json.dumps(dict(type='response_item', timestamp='2026-12-01T10:00:00.123456789Z',
                                         payload=dict(type='message', role='assistant',
                                                      content=[dict(type='output_text', text=t)])))
        lines = [good('one'), '[1, 2]', 'null', json.dumps(dict(type='response_item', payload='text')),
                 json.dumps(dict(type='response_item', payload=dict(type='message', role='user', content='x'))),
                 json.dumps(dict(type='response_item', payload=dict(type='message', role='user',
                                                                    content=[None, 'x', dict(type='input_text', text=None)]))),
                 json.dumps(dict(type='event_msg', payload=dict(type='token_count', info='x'))),
                 good('two')]
        st = dict(events=[], tokens=None, turns={})
        feed._parse_codex(lines, st)
        self.assertEqual([e['text'] for e in st['events']], ['one', 'two'])
        self.assertGreater(st['events'][0]['at'], 0)               # nanosecond stamp kept on Python 3.9
        self.assertGreaterEqual(st.get('skipped', 0), 2)
        dumps = lambda o: json.dumps(o, separators=(',', ':'))   # Claude Code writes compact JSON
        cl = [dumps(dict(type='user', timestamp='2026-12-01T10:00:00Z', message=None)),
              dumps(dict(type='user', message='text')), '"just a string"',
              dumps(dict(type='assistant', message=dict(content=[dict(type='text', text=None),
                                                                      dict(type='tool_use', input='x'), 'y']))),
              dumps(dict(type='assistant', timestamp='2026-12-01T10:00:01Z',
                              message=dict(content=[dict(type='text', text='hello')])))]
        st = dict(events=[], headless=None, seen_user=False, turn=None, last_at=0.0, sid='s')
        feed._parse_claude(cl, st)
        self.assertEqual([e['text'] for e in st['events'] if e['frm'] == 'claude'], ['hello'])

    def test_a_file_removed_after_listing_is_ignored(self):
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock
        from crosstalk import feed
        d = tempfile.mkdtemp()
        self.addCleanup(__import__('shutil').rmtree, d, True)
        cdir = Path(d, 'codex/sessions/2026/12/01')
        cdir.mkdir(parents=True)
        (cdir / 'rollout-a.jsonl').write_text('{}\n')
        real = feed.glob.glob

        def listing(pat):
            out = real(pat)
            return out + [pat.replace('*', 'gone')]             # listed, then deleted before it is read
        with mock.patch.object(feed, 'CODEX_HOME', Path(d, 'codex')), \
                mock.patch.object(feed, 'CLAUDE_HOME', Path(d, 'claude')), \
                mock.patch.object(feed.glob, 'glob', listing), \
                mock.patch.object(feed.qwen, 'calls', lambda now: []), \
                mock.patch.object(feed.qwen, 'status', lambda *a: {}), \
                mock.patch.object(feed.qwen, 'events', lambda *a: []):
            r = feed.timeline(hours=36)
        self.assertEqual(r['skipped'], 1)               # the '{}' record (no time); the removed file adds none
        self.assertIn('codex', r['status'])

    def test_skipped_records_are_shown(self):
        from crosstalk import tui
        d = dict(events=[], status={}, skipped=3, codex_context_tokens=None)
        line = tui.header(d, 80, False, False, now=1.8e9)[1]
        self.assertIn('3 log records skipped', tui.fit(line, 80))          # before the legend: survives 80 cols

    def test_bad_bytes_infinite_numbers_and_odd_turn_ids(self):
        import json
        from crosstalk import feed
        self.assertEqual(feed._first_ts(b'first\n{"timestamp": "\xff\xfe"}\n'), 0.0)     # no crash
        st = dict(events=[], tokens=None, turns={'keep': dict(since=1.0, doing=None, kind='turn', typed=False)})
        feed._parse_codex(['{"type":"event_msg","timestamp":"2026-12-01T10:00:00Z","payload":{"type":"token_count","info":'
                           '{"last_token_usage":{"input_tokens":1e999}}}}',
                           json.dumps(dict(type='event_msg', timestamp='2026-12-01T10:00:00Z',
                                           payload=dict(type='task_started', turn_id=['x'], root_turn_id={}))),
                           ], st)
        self.assertIsNone(st['tokens'])                            # infinity is not a token count
        feed._parse_codex(['{"type":"event_msg","timestamp":"2026-12-01T10:00:00Z","payload":{"type":"token_count","info":'
                           '{"last_token_usage":{"input_tokens":' + '9' * 400 + '}}}}'], st)
        self.assertIsNone(st['tokens'])                            # nor a number too large for a float
        self.assertEqual(feed._ts('9999-12-31T23:59:59-23:59'), 0.0)   # local time would be year 10000
        self.assertEqual(feed._ts('1969-12-31T00:00:00Z'), 0.0)
        self.assertGreater(feed._ts('2026-12-01T10:00:00Z'), 0)
        from crosstalk.safetext import strip_controls
        t = strip_controls(json.loads('"a\\ud800b"'))
        self.assertEqual(t, 'a\ufffdb')
        t.encode('utf-8')                                          # writable to a UTF-8 terminal
        self.assertEqual([k[0] for k in st['turns']], ['?'])        # an unusable id becomes a fallback id
        feed._parse_codex([json.dumps(dict(type='event_msg', timestamp='2026-12-01T10:00:05Z',
                                           payload=dict(type='task_started', turn_id='t', started_at=1e100)))], st)
        self.assertEqual(st['turns']['t']['since'], feed._ts('2026-12-01T10:00:05Z'))   # bogus start: record time
        self.assertEqual(st.get('skipped', 0), 2)          # the infinite and the 400-digit token counts

    def test_a_record_with_an_unusable_time_changes_no_state(self):
        import json
        from crosstalk import feed
        c = lambda o: json.dumps(o, separators=(',', ':'))
        bogus = '9999-12-31T23:59:59-23:59'
        cl = dict(events=[], headless=None, seen_user=False, turn=None, last_at=0.0, sid='s')
        feed._parse_claude([c(dict(type='queue-operation', operation='enqueue', content='x', timestamp=bogus)),
                            c(dict(type='user', timestamp=bogus, message=dict(content='ghost'))),
                            c(dict(type='queue-operation', operation='enqueue', content='real',
                                   timestamp='2026-12-01T10:00:00Z'))], cl)
        self.assertEqual((cl['headless'], cl['seen_user']), (True, False))    # the valid enqueue decides
        self.assertEqual(cl['skipped'], 2)
        cx = dict(events=[], tokens=None, turns={})
        msg = lambda role, text, ts: json.dumps(dict(type='response_item', timestamp=ts, payload=dict(
            type='message', role=role, content=[dict(type='input_text' if role == 'user' else 'output_text',
                                                     text=text)])))
        feed._parse_codex([msg('user', '[from Claude] hi', bogus), msg('user', 'hello', '2026-12-01T10:00:00Z'),
                           msg('assistant', 'reply', '2026-12-01T10:00:01Z')], cx)
        self.assertEqual(cx['peer'], 'you')
        self.assertEqual(cx['events'][-1]['to'], 'you')


    def test_round7_malformed_lines_and_shapes_are_counted(self):
        import json
        from crosstalk import feed
        ts = '2026-12-01T10:00:00Z'
        st = dict(events=[], tokens=None, turns={})
        feed._parse_codex(['{bad', json.dumps(dict(type='response_item', timestamp=ts, payload='bad')),
                           json.dumps(dict(type='event_msg', timestamp=ts, payload=dict(type='token_count', info=None))),
                           json.dumps(dict(type='session_meta', timestamp=ts, payload=dict(id='x')))], st)
        self.assertEqual(st.get('skipped', 0), 2)          # null token info and an ignored record type are normal
        c = lambda o: json.dumps(o, separators=(',', ':'))
        cl = dict(events=[], headless=None, seen_user=False, turn=None, last_at=0.0, sid='s')
        feed._parse_claude([c(dict(type='queue-operation', operation='enqueue', timestamp=ts, content={})),
                            c(dict(type='user', timestamp='2026-12-01T10:00:01Z', message=dict(content='valid'))),
                            '{"type":"user", broken'], cl)
        self.assertIsNone(cl['headless'])                   # the malformed enqueue decided nothing
        self.assertEqual([e['text'] for e in cl['events']], ['valid'])
        self.assertEqual(cl['skipped'], 2)

    def test_round7_an_oversized_record_is_drained_not_held(self):
        import os
        import tempfile
        from unittest import mock
        from crosstalk import feed
        d = tempfile.mkdtemp()
        self.addCleanup(__import__('shutil').rmtree, d, True)
        path = os.path.join(d, 's.jsonl')
        with open(path, 'wb') as f:
            f.write(b'{"a":1}\n' + b'{"content":"' + b'x' * 5000 + b'"}\n' + b'{"b":2}\n')
        st = dict(offset=0)
        with mock.patch.object(feed, 'MAX_RECORD', 1000), mock.patch.object(feed, '_HEAD', 100), \
                mock.patch.object(feed, '_PIECE', 100):
            got = list(feed._lines_from(path, st))
        self.assertEqual([g.strip() for g in got], ['{"a":1}', '{"b":2}'])
        self.assertEqual((st['skipped'], st['offset']), (1, os.path.getsize(path)))

    def test_round7_unclosed_pasted_tags_stay_linear(self):
        import re
        import time
        from crosstalk import feed
        old = lambda c: re.sub(r'<pasted_content[^>]*>.*?</pasted_content[^>]*>', '[pasted text]', c, flags=re.S)
        for c in ('a <pasted_content x>hi</pasted_content> b', '<pasted_content><pasted_content>x</pasted_content>',
                  '<pasted_content no end', 'x</pasted_content>'):
            self.assertEqual(feed._strip_pasted(c), old(c))
        t = time.monotonic()
        feed._strip_pasted('<pasted_content' * 50000 + '</pasted_content>')
        self.assertLess(time.monotonic() - t, 1.0)

    def test_round7_usage_readings_survive_bad_numbers_and_years(self):
        import json
        from crosstalk import usage, agy_usage
        self.assertIsNone(usage._epoch('9999-12-31T23:59:59.1-23:59'))
        self.assertIsNone(usage._epoch(10 ** 400))
        self.assertIsNone(agy_usage._epoch('9999-12-31T23:59:59.1-23:59'))
        self.assertEqual(usage._pct(10 ** 400), 100.0)
        self.assertEqual(usage.reset_text(dict(resets_at=1e300)), 'unknown')
        line = json.dumps(dict(type='event_msg', timestamp='2026-12-01T10:00:00Z', payload=dict(
            type='token_count', rate_limits=dict(
                primary=dict(window_minutes=[], used_percent=5, resets_at=1.8e9),
                secondary=dict(window_minutes=10080, used_percent=20, resets_at='9' * 400)))))
        out = usage._codex_windows_from_line(line)
        self.assertEqual(list(out), ['seven_day'])          # the malformed primary costs only itself
        self.assertEqual(out['seven_day']['pct'], 20.0)
        self.assertIsNone(out['seven_day']['resets_at'])


    def test_round8_empty_enqueue_nested_nulls_and_long_pastes(self):
        import json
        from crosstalk import feed
        c = lambda o: json.dumps(o, separators=(',', ':'))
        new = lambda: dict(events=[], headless=None, seen_user=False, turn=None, last_at=0.0, sid='s')
        st = new()
        feed._parse_claude([c(dict(type='queue-operation', operation='enqueue', timestamp='2027-01-01T00:00:00Z',
                                   content=None)),
                            c(dict(type='user', timestamp='2027-01-01T00:00:01Z', message=dict(content='real')))], st)
        self.assertEqual(([e['text'] for e in st['events']], st['skipped']), (['real'], 1))
        st = new()
        feed._parse_claude([c(dict(type='user', timestamp='2027-01-01T00:00:00Z', message=dict(content=[None]))),
                            c(dict(type='queue-operation', operation='enqueue', timestamp='2027-01-01T00:00:01Z',
                                   content='queued'))], st)
        self.assertEqual((st['seen_user'], st['headless'], st['skipped']), (False, True, 1))
        st = new()
        st['turn'] = dict(since=1.8e9, doing=None, pending=False)
        feed._parse_claude([c(dict(type='assistant', timestamp='2027-01-01T00:00:00Z',
                                   message=dict(stop_reason='end_turn', content=[None])))], st)
        self.assertIsNotNone(st['turn'])                    # a malformed reply ends no turn
        text = feed._strip_pasted('<pasted_content>SECRET' + 'x' * 1_100_000 + '</pasted_content> actual question')
        self.assertEqual(text, '[pasted text] actual question')

    def test_round8_command_and_image_patterns_stay_linear(self):
        import json
        import time
        from crosstalk import feed
        ts = '2027-01-01T00:00:00Z'
        lines = [json.dumps(dict(type='response_item', timestamp=ts, payload=dict(
                     type='function_call', arguments='claude ' * 50000))),
                 json.dumps(dict(type='response_item', timestamp=ts, payload=dict(
                     type='function_call', arguments='cmd:a(' * 50000))),
                 json.dumps(dict(type='response_item', timestamp=ts, payload=dict(
                     type='message', role='assistant', content=[dict(type='output_text',
                                                                     text='<image name=[Image #1]' * 50000)])))]
        st = dict(events=[], tokens=None, turns={})
        t = time.monotonic()
        feed._parse_codex(lines, st)
        self.assertLess(time.monotonic() - t, 2.0)
        self.assertEqual(len(st['events']), 3)
        self.assertEqual(feed.CLAUDE_CALL.search('cd x && claude --model m -p "hi"') is not None, True)

    def test_round9_malformed_codex_message_parts_decide_nothing(self):
        import json
        from crosstalk import feed
        msg = lambda role, content, ts: json.dumps(dict(type='response_item', timestamp=ts, payload=dict(
            type='message', role=role, content=content)))
        st = dict(events=[], tokens=None, turns={})
        feed._parse_codex([msg('user', [None, dict(type='input_text', text='[from Claude] ghost')], '2027-01-01T00:00:00Z'),
                           msg('user', [dict(type='input_text', text='hello')], '2027-01-01T00:00:01Z'),
                           msg('assistant', [dict(type='output_text', text='reply')], '2027-01-01T00:00:02Z')], st)
        self.assertEqual((st['peer'], st['events'][-1]['to'], st['skipped']), ('you', 'you', 1))

    def test_round8_a_huge_integer_costs_only_its_own_window(self):
        import json
        from crosstalk import usage
        line = ('{"type":"event_msg","timestamp":"2026-12-01T10:00:00Z","payload":{"type":"token_count",'
                '"rate_limits":{"primary":{"window_minutes":300,"used_percent":' + '9' * 5000 + ',"resets_at":1800000000},'
                '"secondary":{"window_minutes":10080,"used_percent":20,"resets_at":1800000000}}}}')
        out = usage._codex_windows_from_line(line)
        self.assertEqual(out['seven_day']['pct'], 20.0)
        self.assertEqual(out['seven_day']['resets_at'], 1800000000.0)
        self.assertIsNone(out['five_hour']['pct'])          # junk percent: unknown, never read as free



class HistoryRobustness(unittest.TestCase):
    """Review P17: quota history is never wiped, mis-timed or read as idle when nothing was checked."""

    def env(self):
        import os
        import tempfile
        from unittest import mock
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        # both the state and the scout cache live in the temporary folder: never the real ones
        m = mock.patch.dict(os.environ, CROSSTALK_STATE_DIR=d.name, XDG_CACHE_HOME=os.path.join(d.name, 'cache'))
        m.start()
        self.addCleanup(m.stop)
        from crosstalk import windows
        return windows._paths()[1]

    def test_an_unreadable_history_is_moved_aside_not_overwritten(self):
        import contextlib
        import io
        from crosstalk import windows
        path = self.env()
        path.parent.mkdir(parents=True, exist_ok=True)
        for body in ('{"v": 2, "windows": []}', '{not json', '[1]'):
            path.write_text(body)
            with contextlib.redirect_stderr(io.StringIO()) as err:
                windows.annotate(focus='f', now=1.8e9)
            self.assertIn('moved aside', err.getvalue())
            self.assertEqual(windows._load(path)['notes'][-1]['focus'], 'f')     # a fresh, readable file
        kept = sorted(p.read_text() for p in path.parent.glob(path.name + '.bad-*'))
        self.assertEqual(kept, sorted(['{"v": 2, "windows": []}', '{not json', '[1]']))
        for i in range(windows.BAD_KEPT + 2):
            path.write_text('junk')
            with contextlib.redirect_stderr(io.StringIO()):
                windows.annotate(focus=str(i), now=1.8e9 + i)
        self.assertEqual(len(list(path.parent.glob(path.name + '.bad-*'))), windows.BAD_KEPT)
        with contextlib.redirect_stderr(io.StringIO()) as err:                   # a readable file stays put
            windows.annotate(focus='ok', now=1.8e9 + 99)
        self.assertEqual(err.getvalue(), '')

    def test_saved_history_never_exceeds_the_readable_size(self):
        from unittest import mock
        from crosstalk import windows
        data = windows._empty()
        data['samples'] = [{'t': i, 'runs': {}, 'scouts': [], 'pad': 'x' * 500} for i in range(200)]
        with mock.patch.object(windows, 'STATE_MAX_BYTES', 20_000):
            raw = windows._encode(data)
        self.assertLessEqual(len(raw), 20_000)
        self.assertEqual(data['samples'][-1]['t'], 199)                          # the newest are kept

    def test_compaction_moves_as_little_usage_as_possible(self):
        from unittest import mock
        from crosstalk import windows
        w = {}
        with mock.patch.object(windows, 'MAX_READINGS', 4):
            for t, used in ((0, 10), (100, 20), (200, 20), (300, 30), (400, 35)):
                windows._add_reading(w, t, used, 'x')
        self.assertEqual([r[0] for r in w['readings']], [0, 100, 300, 400])      # the no-change reading went
        self.assertEqual(windows._used_in([dict(w, agent='codex')], 0, 150), {'codex': 10})
        w = {}
        with mock.patch.object(windows, 'MAX_READINGS', 3):
            for t, used in ((0, 10), (100, 20), (110, 30), (400, 40)):
                windows._add_reading(w, t, used, 'x')
        self.assertEqual([r[0] for r in w['readings']], [0, 110, 400])           # moved 10 s, not 300 s
        self.assertEqual(w['readings'][-1][1] - w['readings'][0][1], 30)          # the total is kept

    def test_failed_evidence_is_never_read_as_idle(self):
        from unittest import mock
        from crosstalk import windows
        self.env()
        with mock.patch.object(windows, '_runs', side_effect=RuntimeError), \
                mock.patch.object(windows, '_scouts', lambda now: []):
            windows.record({}, now=1.8e9)
        data = windows._locked(lambda d: d, write=False)
        self.assertTrue(data['samples'][-1]['failed'])
        self.assertFalse(windows._activity_checked(data['samples'], 1.8e9 - 10, 1.8e9 + 10))
        with mock.patch.object(windows, '_runs', lambda: None), mock.patch.object(windows, '_scouts', lambda now: []):
            windows.record({}, now=1.8e9 + 60)
        with mock.patch.object(windows, '_runs', lambda: {}), mock.patch.object(windows, '_scouts', lambda now: []):
            windows.record({}, now=1.8e9 + 120)
        data = windows._locked(lambda d: d, write=False)
        self.assertEqual([bool(s.get('failed')) for s in data['samples']], [True, True, False])
        self.assertTrue(windows._activity_checked(data['samples'], 1.8e9 + 100, 1.8e9 + 200))

    def test_round1_a_damaged_v1_history_is_moved_aside(self):
        import contextlib
        import io
        import json
        from crosstalk import windows
        path = self.env()
        path.parent.mkdir(parents=True, exist_ok=True)
        for doc in ({'v': 1, 'windows': {'codex': [1, 2]}, 'samples': []},
                    {'v': 1, 'windows': [1, 2]},
                    {'v': 1, 'windows': [{'agent': 'codex', 'reset': 1.8e9, 'start': 1.8e9 - 18000,
                                          'readings': [['x', 5, 'k']]}]},
                    {'v': 1, 'samples': [{'t': 'soon'}]},
                    {'v': 1, 'samples': [{'t': 100, 'scouts': [{}]}]},
                    {'v': 1, 'samples': [{'t': 100, 'runs': {'r': 5}}]},
                    {'v': 1, 'samples': [{'t': 100, 'runs': {'r': {'done': [1]}}}]},
                    {'v': 1, 'samples': [{'t': 100, 'scouts': [{'at': 1, 'id': 'a', 'type': 'req', 'who': 'you',
                                                                'label': [1]}]}]},
                    {'v': 1, 'samples': [{'t': 10 ** 309}]},
                    {'v': 1, 'windows': [{'agent': 'codex', 'start': 1799999982000, 'reset': 1800000000000}]}):
            path.write_text(json.dumps(doc))
            self.assertIn('_bad', windows._load(path), doc)
        ok = {'v': 1, 'windows': [{'agent': 'codex', 'reset': 1.8e9, 'start': 1.8e9 - 18000,
                                   'readings': [[1.79e9, 5, 'k'], [1.79e9 + 60, 9, 'k', 2.5]]}],
              'samples': [{'t': 1.79e9, 'runs': {}, 'scouts': []}]}
        path.write_text(json.dumps(ok))
        self.assertNotIn('_bad', windows._load(path))
        path.write_text(json.dumps({'v': 1, 'windows': {'codex': [1, 2]}}))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            windows.annotate(focus='f', now=1.8e9)
        self.assertIn('moved aside', err.getvalue())

    def test_round1_the_real_evidence_readers_fail_closed(self):
        import json
        import os
        from unittest import mock
        from crosstalk import scout, windows
        path = self.env()
        root = path.parent / 'runs'
        (root / 'run-abc').mkdir(parents=True)
        self.assertEqual(windows._runs(), {})               # a run folder with no checkpoint yet
        cp = root / 'run-abc' / 'state.json'
        cp.write_text('{}')
        from crosstalk import report
        odd = dict(outcome='blocked', steps=[], steps_total=[], owner=5, lead=None, blocker=['x'], next_safe_action=7)
        with mock.patch.object(report, 'read_checkpoint', lambda f: {'updated_at': 1e12, 'steps': []}), \
                mock.patch.object(report, 'build', lambda st: odd):
            r = windows._runs()
        self.assertEqual(r['abc'], {'status': 'blocked', 'done': {}, 'steps': 0, 'owner': None, 'lead': None,
                                    'blocker': None, 'next': '', 'updated': None})
        self.assertTrue(windows._run_ok(r['abc']))          # what is saved is what loads
        with mock.patch.object(windows, 'RUN_MAX_BYTES', 1):
            self.assertIsNone(windows._runs())              # too large to read: proves nothing
        real = type(cp).lstat
        with mock.patch.object(type(cp), 'lstat', lambda self: (_ for _ in ()).throw(PermissionError())
                               if self.name == 'state.json' else real(self)):
            self.assertIsNone(windows._runs())
        hist = scout._cache() / scout.HISTORY_FILE
        self.assertTrue(str(hist).startswith(str(path.parent)))   # the temporary cache, not ~/.cache
        hist.parent.mkdir(parents=True, exist_ok=True)
        self.assertEqual(windows._scouts(1.8e9), [])        # never ran: nothing to report
        hist.write_text('{broken')
        self.assertIsNone(windows._scouts(1.8e9))
        ok_fail = {'at': 1.8e9 - 5, 'id': 'abc', 'type': 'fail', 'who': 'you'}
        for bad in ({'events': {}}, {'events': [{}]}, {'events': [{}] + [ok_fail] * 64},
                    {'events': [dict(ok_fail, at=1e12)]}):
            hist.write_text(json.dumps(bad))
            self.assertIsNone(windows._scouts(1.8e9), bad)  # the wrong shape is damage, not "no jobs"
        hist.write_text(json.dumps({'events': []}))
        self.assertEqual(windows._scouts(1.8e9), [])
        os.chmod(hist, 0)
        self.addCleanup(os.chmod, hist, 0o600)
        if os.geteuid() != 0:
            self.assertIsNone(windows._scouts(1.8e9))
        with mock.patch.object(windows, '_runs', lambda: {}):
            windows.record({}, now=1.8e9)
        data = windows._locked(lambda d: d, write=False)
        if os.geteuid() != 0:
            self.assertTrue(data['samples'][-1]['failed'])
            self.assertFalse(windows._activity_checked(data['samples'], 1.8e9 - 10, 1.8e9 + 10))

    def test_round1_compaction_never_loses_measured_usage(self):
        import random
        from unittest import mock
        from crosstalk import windows
        w = {}
        with mock.patch.object(windows, 'MAX_READINGS', 3):
            for t, used in ((0, 10), (100, 30), (200, 20), (300, 40)):
                windows._add_reading(w, t, used, 'x')
        self.assertEqual(windows._used_in([dict(w, agent='codex')], 0, 400), {'codex': 40})
        self.assertEqual(windows._window_view(dict(w, agent='codex', reset=1e9, start=0), 500)['used_observed'], 40)
        rnd = random.Random(7)
        for _ in range(500):
            with mock.patch.object(windows, 'MAX_READINGS', rnd.randint(3, 6)):
                w, vals = {}, [rnd.randint(0, 100) for _ in range(rnd.randint(2, 20))]
                for t, used in enumerate(vals):
                    windows._add_reading(w, t * 10.0, used, 'x')
            full = sum(max(0, b - a) for a, b in zip(vals, vals[1:]))
            self.assertAlmostEqual(sum(windows._delta(a, b) for a, b in zip(w['readings'], w['readings'][1:])), full)

    def test_round6_record_never_saves_what_the_next_load_refuses(self):
        import contextlib
        import io
        from unittest import mock
        from crosstalk import windows
        path = self.env()
        with mock.patch.object(windows, '_runs', lambda: {}), mock.patch.object(windows, '_scouts', lambda now: []):
            windows.record({}, now=1.8e9)
            windows.record({'codex': {'seen_at': 1, 'resets_at': 3600, 'pct': 5}}, now=1.8e9 + 1)
            windows.record({}, now=1e12)
        self.assertNotIn('_bad', windows._load(path))
        w = {'agent': 'codex', 'reset': 1.8e9 + 1000, 'start': 1.8e9 - 17000,
             'readings': [[1.8e9 + i, 5, 'reading', windows.MAX_CREDIT if i in (1, 2) else 1] for i in range(48)]}
        self.assertIsNone(windows._shape_problem({'v': 1, 'windows': [w]}))
        windows._add_reading(w, 1.8e9 + 48, 6, 'reading')
        self.assertIsNone(windows._shape_problem({'v': 1, 'windows': [w]}))   # compaction stays loadable
        self.assertIn('malformed', windows._shape_problem({'v': 1, 'windows': [dict(w, readings=[[1.8e9, 1e308, 'r']])]}))
        with contextlib.redirect_stderr(io.StringIO()) as err:
            windows.annotate(focus='f', now=1.8e9 + 2)
        self.assertEqual(err.getvalue(), '')                # nothing was moved aside

    def test_round1_rotation_keeps_the_file_just_rescued_and_fifos_do_not_hang(self):
        import contextlib
        import io
        import os
        from crosstalk import windows
        path = self.env()
        path.parent.mkdir(parents=True, exist_ok=True)
        for i in range(windows.BAD_KEPT):
            (path.parent / f'{path.name}.bad-{2_000_000_000 + i}').write_text('newer')
        path.write_text('junk')
        os.utime(path, (1, 1))                              # an old corrupt file restored from a backup
        with contextlib.redirect_stderr(io.StringIO()):
            dest = windows._set_aside(path, 'unreadable', now=1.8e9)
        left = list(path.parent.glob(path.name + '.bad-*'))
        self.assertIn(dest, left)
        self.assertEqual(len(left), windows.BAD_KEPT)
        os.mkfifo(path)
        self.assertIn('_bad', windows._load(path))          # returns at once, without a writer



if __name__ == '__main__':
    unittest.main()
