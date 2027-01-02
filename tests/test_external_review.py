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


if __name__ == '__main__':
    unittest.main()
