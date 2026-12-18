"""Offline tests for scripts/refresh_claude.py. Fake terminals only; no claude process is started."""
import importlib.util
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'src'))
from crosstalk import usage  # noqa: E402

_spec = importlib.util.spec_from_file_location('refresh_claude', ROOT / 'scripts' / 'refresh_claude.py')
rc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(rc)

IDLE = b'\x1b[2m?\x1b[1Cfor\x1b[1Cshortcuts\x1b[0m'
USAGE = b'\x1b[1mCurrent session\x1b[0m 12% used'
ECHO = b'\x1b[2K\r\xe2\x9d\xaf /usage  \x1b[2mShow plan usage limits\x1b[0m'
FOOTER = '❯ \x1b[2m⏵⏵ shift+tab to cycle · /effort\x1b[0m'.encode()
# Animation on its own row (row 20): save cursor, move, erase that row, draw, restore cursor.
SPINNER = [f'\x1b7\x1b[20;1H\x1b[2K{c} Booting…\x1b8'.encode() for c in '✻✽✶✳✢·']
CLEAR = b'\x1b[2J\x1b[3J\x1b[H'


class Clock:
    def __init__(self):
        self.t = 0.0

    def __call__(self):
        return self.t


class FakeTerm:
    """Scripted terminal: `screens` maps the number of writes so far to output bytes."""

    def __init__(self, clock, screens, on_escape=None, die_after=None):
        self.clock, self.screens, self.on_escape, self.die_after = clock, screens, on_escape, die_after
        self.writes, self.closed, self.argv, self.cwd = [], False, None, None
        self._sent = set()

    def read(self, timeout):
        self.clock.t += max(timeout, 0.05)
        if self.die_after is not None and self.clock.t > self.die_after:
            return None
        n = len(self.writes)
        if n in self.screens and n not in self._sent:
            self._sent.add(n)
            return self.screens[n]
        return b''

    def write(self, data):
        self.writes.append(data)
        if data == b'\x1b' and self.on_escape:
            self.on_escape()

    def close(self):
        self.closed = True


class StreamTerm:
    """Fake terminal driven by `script(writes, t, reads) -> bytes`: output on every read.

    `writes` is the number of keys sent so far, `t` the fake time after this read and `reads` the
    read count. Lets tests model endless animation and output that changes over time.
    """

    def __init__(self, clock, script, on_escape=None):
        self.clock, self.script, self.on_escape = clock, script, on_escape
        self.writes, self.reads = [], 0

    def read(self, timeout):
        self.clock.t += max(timeout, 0.05)
        self.reads += 1
        return self.script(len(self.writes), self.clock.t, self.reads)

    def write(self, data):
        self.writes.append(data)
        if data == b'\x1b' and self.on_escape:
            self.on_escape()


def spin(reads):
    return SPINNER[reads % len(SPINNER)]


def after_keys(writes, reads):
    """Normal behaviour once keys are sent: echo then the usage screen, both while animating."""
    return {1: ECHO, 2: USAGE}.get(writes, b'') + spin(reads)


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.cache = d / 'state' / 'claude-usage.json'
        self.projects = d / 'projects'
        self.cwd = d / 'trusted'
        self.cwd.mkdir()
        self.exe = d / 'claude'
        self.exe.write_text('#!/bin/sh\nexit 99\n')
        self.exe.chmod(0o755)
        self._env = {k: os.environ.get(k) for k in ('CROSSTALK_USAGE_DIR', 'CROSSTALK_CLAUDE_USAGE')}
        os.environ['CROSSTALK_USAGE_DIR'] = str(d / 'state')
        os.environ['CROSSTALK_CLAUDE_USAGE'] = str(self.cache)
        self._projects = usage.CLAUDE_PROJECTS
        usage.CLAUDE_PROJECTS = self.projects
        self.saved = dict(cooldown=rc.COOLDOWN)

    def tearDown(self):
        usage.CLAUDE_PROJECTS = self._projects
        for k, v in self._env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        self.tmp.cleanup()

    def write_cache(self, seen, resets=None):
        resets = resets or time.time() + 3600
        self.cache.parent.mkdir(parents=True, exist_ok=True)
        self.cache.write_text(json.dumps({
            'five_hour': {'used_percentage': 20, 'resets_at': resets, 'captured_at': seen},
            'seven_day': {'used_percentage': 5, 'resets_at': resets + 86400, 'captured_at': seen},
            'captured_at': seen, 'version': 2}))

    def transcript(self, session='abc', ts=None, model='claude-opus-5-5', kind='assistant', **extra):
        ts = ts or time.time() - 60
        p = self.projects / 'proj' / f'{session}.jsonl'
        p.parent.mkdir(parents=True, exist_ok=True)
        entry = dict(type=kind, sessionId=session, timestamp=ts,
                     message=dict(role=kind, model=model, content='x'), **extra)
        with open(p, 'a') as fh:
            fh.write(json.dumps(entry) + '\n')
        os.utime(p, (ts, ts))
        return p

    def factory(self, **kw):
        clock = Clock()
        made = {}

        def make(argv, cwd, env):
            t = FakeTerm(clock, **kw)
            t.argv, t.cwd = argv, cwd
            made['term'] = t
            return t
        return make, clock, made


class DriveTests(Base):
    def happy(self):
        clock = Clock()
        state = {'ok': False}
        t = FakeTerm(clock, {0: IDLE, 1: ECHO, 2: USAGE}, on_escape=lambda: state.update(ok=True))
        return t, clock, state

    def test_sends_only_usage_enter_escape(self):
        t, clock, state = self.happy()
        self.assertEqual(rc.drive(t, lambda: state['ok'], clock), 'ok')
        self.assertEqual(t.writes, [b'/usage', b'\r', b'\x1b'])

    def test_trust_dialog_aborts_without_input(self):
        clock = Clock()
        t = FakeTerm(clock, {0: b'Do you trust the files in this folder?\n' + IDLE})
        self.assertEqual(rc.drive(t, lambda: True, clock), 'blocked-screen')
        self.assertEqual(t.writes, [])

    def test_permission_prompt_after_command_aborts_before_enter(self):
        clock = Clock()
        t = FakeTerm(clock, {0: IDLE, 1: b'Do you want to proceed?'})
        self.assertEqual(rc.drive(t, lambda: True, clock), 'blocked-screen')
        self.assertEqual(t.writes, [b'/usage'])

    def test_no_idle_prompt_times_out(self):
        clock = Clock()
        t = FakeTerm(clock, {0: b'loading...'})
        self.assertEqual(rc.drive(t, lambda: True, clock), 'startup-timeout')
        self.assertEqual(t.writes, [])

    def test_missing_usage_screen_never_escapes(self):
        clock = Clock()
        t = FakeTerm(clock, {0: IDLE, 1: ECHO, 2: b'Unknown command'})
        self.assertEqual(rc.drive(t, lambda: True, clock), 'no-usage-screen')
        self.assertEqual(t.writes, [b'/usage', b'\r'])

    def test_cache_not_written_fails(self):
        clock = Clock()
        t = FakeTerm(clock, {0: IDLE, 1: ECHO, 2: USAGE})
        self.assertEqual(rc.drive(t, lambda: False, clock), 'cache-not-refreshed')

    def test_early_exit(self):
        clock = Clock()
        t = FakeTerm(clock, {}, die_after=1.0)
        self.assertEqual(rc.drive(t, lambda: True, clock), 'exited-early')


class StabilityTests(unittest.TestCase):
    """Prompt readiness under animation, transient cues and late blockers (synthetic screens)."""

    KEYS = [b'/usage', b'\r', b'\x1b']

    def drive(self, before, after=after_keys):
        """`before(t, reads)` is output until the first key; `after(writes, reads)` afterwards."""
        clock, state, times = Clock(), {'ok': False}, []

        def script(writes, t, reads):
            return before(t, reads) if writes == 0 else after(writes, reads)
        term = StreamTerm(clock, script, on_escape=lambda: state.update(ok=True))
        real_write = term.write

        def write(data):
            times.append(clock.t)
            real_write(data)
        term.write = write
        return rc.drive(term, lambda: state['ok'], clock), term.writes, times

    def test_continuous_animation_does_not_prevent_ready_prompt(self):
        result, writes, times = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r))
        self.assertEqual(result, 'ok')
        self.assertEqual(writes, self.KEYS)
        self.assertGreaterEqual(times[0], rc.STABLE)
        self.assertLess(times[0], rc.STABLE + 1.0)

    def test_full_repaint_every_frame_stays_ready(self):
        result, writes, _ = self.drive(lambda t, r: CLEAR + IDLE + spin(r))
        self.assertEqual((result, writes), ('ok', self.KEYS))

    def test_repaint_split_across_reads_within_grace(self):
        result, writes, _ = self.drive(lambda t, r: CLEAR + spin(r) if r % 2 else IDLE)
        self.assertEqual((result, writes), ('ok', self.KEYS))

    def test_transient_cue_removed_by_clear_never_authorises(self):
        result, writes, _ = self.drive(lambda t, r: {1: IDLE, 3: CLEAR}.get(r, b'') + spin(r))
        self.assertEqual((result, writes), ('startup-timeout', []))

    def test_cue_lost_just_before_stable_is_not_reused(self):
        result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else CLEAR if abs(t - 1.8) < 0.01 else b'')
                                       + spin(r))
        self.assertEqual((result, writes), ('startup-timeout', []))

    def test_flickering_cue_restarts_stability(self):
        def before(t, r):
            return CLEAR + (IDLE if int(t / 1.5) % 2 == 0 else b'') + spin(r)
        result, writes, _ = self.drive(before)
        self.assertEqual((result, writes), ('startup-timeout', []))

    def test_incomplete_cues_fail_closed(self):
        for partial in (b'? for short', '❯ shift+tab to cycle'.encode(), b'/effort shift+tab to cycle'):
            with self.subTest(partial=partial):
                result, writes, _ = self.drive(lambda t, r: partial + spin(r))
                self.assertEqual((result, writes), ('startup-timeout', []))

    def test_unknown_animated_screen_fails_closed(self):
        result, writes, _ = self.drive(lambda t, r: b'Welcome! Something new happened.' + spin(r))
        self.assertEqual((result, writes), ('startup-timeout', []))

    def test_trusted_prompt_variants(self):
        variants = {
            'plain': b'? for shortcuts',
            'cursor-forward': IDLE,
            'footer': FOOTER,
            'split-text': None,
            'split-utf8': None,
        }
        split = {'split-text': [b'\x1b[2m? for sh', b'ortcuts\x1b[0m'],
                 'split-utf8': [FOOTER[:1], FOOTER[1:]]}
        for name, cue in variants.items():
            with self.subTest(name=name):
                parts = split.get(name, [cue])

                def before(t, r, parts=parts):
                    return parts[r - 1] if r <= len(parts) else spin(r)
                result, writes, _ = self.drive(before)
                self.assertEqual((result, writes), ('ok', self.KEYS))

    def test_delayed_blocker_before_stability_sends_nothing(self):
        def before(t, r):
            late = b'Do you trust the files in this folder?' if 0.95 <= t < 1.15 else b''
            return (IDLE if r == 1 else b'') + late + spin(r)
        result, writes, _ = self.drive(before)
        self.assertEqual((result, writes), ('blocked-screen', []))

    def test_blocker_stays_dominant_after_clear_and_redraw(self):
        def before(t, r):
            return {1: b'Is this a project you trust?', 2: CLEAR + IDLE}.get(r, b'') + spin(r)
        result, writes, _ = self.drive(before)
        self.assertEqual((result, writes), ('blocked-screen', []))

    def test_blocker_after_echo_aborts_before_enter(self):
        def after(writes, r):
            return ECHO + (b'Do you want to proceed?' if r > 12 else b'') + spin(r)
        result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r), after)
        self.assertEqual((result, writes), ('blocked-screen', [b'/usage']))

    def test_blocker_with_echo_aborts_before_enter(self):
        result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r),
                                       lambda w, r: ECHO + b'\nLogin required' + spin(r))
        self.assertEqual((result, writes), ('blocked-screen', [b'/usage']))

    def test_missing_echo_never_presses_enter(self):
        result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r),
                                       lambda w, r: spin(r))
        self.assertEqual((result, writes), ('no-command-echo', [b'/usage']))

    def test_command_text_before_typing_is_not_echo(self):
        result, writes, _ = self.drive(lambda t, r: (b'Tip: run /usage any time\n' + IDLE if r == 1 else b'') + spin(r),
                                       lambda w, r: spin(r))
        self.assertEqual((result, writes), ('no-command-echo', [b'/usage']))

    def test_echo_removed_by_clear_never_presses_enter(self):
        result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r),
                                       lambda w, r: (ECHO if r % 30 == 0 else CLEAR) + spin(r))
        self.assertEqual((result, writes), ('no-command-echo', [b'/usage']))


    # -- review regressions: none of these may send the full key sequence --------------------
    def test_erased_prompt_without_full_clear_never_authorises(self):
        for erase in (b'\r\x1b[2K', b'\x1b[1;1H\x1b[0J', b'\r\x1b[K', b'\x1b[1;1H\x1b[M',
                      b'\r' + b' ' * 40, b'\x1b[1;1H\x1b[20P', b'\x1b[1;1H\x1b[40X', b'\x1b[S'):
            with self.subTest(erase=erase):
                result, writes, _ = self.drive(lambda t, r, e=erase: {1: IDLE, 3: e}.get(r, b'') + spin(r))
                self.assertEqual((result, writes), ('startup-timeout', []))

    def test_prompt_scrolled_off_screen_never_authorises(self):
        result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'\n' * 50 if r == 3 else b'') + spin(r))
        self.assertEqual((result, writes), ('startup-timeout', []))

    def test_prompt_in_abandoned_alternate_screen_never_authorises(self):
        result, writes, _ = self.drive(lambda t, r: {1: IDLE, 3: b'\x1b[?1049h'}.get(r, b'') + spin(r))
        self.assertEqual((result, writes), ('startup-timeout', []))

    def test_wrong_command_echo_never_presses_enter(self):
        for echo in ('❯ /usage-other', '❯ /usages', '❯ /usage now', '❯ x/usage', '/usage  Show plan usage',
                     '❯ /us', '❯ /usage\x1b[2D-x'):
            with self.subTest(echo=echo):
                bad = b'\x1b[2K\r' + echo.encode()
                result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r),
                                               lambda w, r, b=bad: b + spin(r))
                self.assertEqual((result, writes), ('no-command-echo', [b'/usage']))

    def test_echo_variants_accepted(self):
        for echo in (ECHO, '│ > /usage                 │'.encode(), b'\x1b[2K\r\xe2\x9d\xaf /usage',
                     b'\x1b[2K\r\xe2\x9d\xaf /usage\x1b[2m  hint\x1b[22m'):
            with self.subTest(echo=echo):
                result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r),
                                               lambda w, r, e=echo: {1: e, 2: USAGE}.get(w, b'') + spin(r))
                self.assertEqual((result, writes), ('ok', self.KEYS))

    def test_blocker_with_usage_screen_never_escapes(self):
        for late in (0, 1, 2):
            with self.subTest(late=late):
                seen = {}

                def after(w, r, late=late):
                    if w == 1:
                        return ECHO + spin(r)
                    seen.setdefault('r', r)
                    extra = b'\nAllow this permission?' if r - seen['r'] >= late else b''
                    return USAGE + extra + spin(r)
                result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r), after)
                self.assertEqual((result, writes), ('blocked-screen', [b'/usage', b'\r']))

    def test_usage_text_before_enter_is_not_the_usage_screen(self):
        result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r),
                                       lambda w, r: (ECHO + b'\nCurrent session' if w == 1 else b'') + spin(r))
        self.assertEqual((result, writes), ('no-usage-screen', [b'/usage', b'\r']))

    def test_usage_screen_erased_before_settling_never_escapes(self):
        result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r),
                                       lambda w, r: (ECHO if w == 1 else USAGE if r % 20 == 0 else CLEAR) + spin(r))
        self.assertEqual((result, writes), ('no-usage-screen', [b'/usage', b'\r']))

    def test_prompt_on_its_own_row_survives_animation_elsewhere(self):
        placed = b'\x1b[30;1H' + IDLE
        result, writes, times = self.drive(lambda t, r: (placed if r == 1 else b'') + spin(r))
        self.assertEqual((result, writes), ('ok', self.KEYS))
        self.assertLess(times[0], rc.STABLE + 1.0)

    def test_osc_title_and_charset_sequences_are_not_text(self):
        noisy = b'\x1b]0;\xe2\x9c\xb3 Claude Code\x07\x1b(B' + IDLE
        result, writes, _ = self.drive(lambda t, r: (noisy if r == 1 else b'') + spin(r))
        self.assertEqual((result, writes), ('ok', self.KEYS))

    def test_exact_writes_are_bytes_one_per_key(self):
        result, writes, _ = self.drive(lambda t, r: (IDLE if r == 1 else b'') + spin(r))
        self.assertEqual(result, 'ok')
        self.assertEqual(writes, [b'/usage', b'\r', b'\x1b'])
        self.assertTrue(all(isinstance(w, bytes) for w in writes))

class ScreenTests(unittest.TestCase):
    def test_cue_stays_while_other_rows_animate_and_goes_on_clear(self):
        s = rc.Screen()
        s.feed(IDLE)
        for i in range(500):
            s.feed(SPINNER[i % len(SPINNER)])
        self.assertTrue(s.idle())
        s.feed(CLEAR)
        self.assertFalse(s.idle())

    def test_overwritten_cue_is_gone(self):
        s = rc.Screen()
        s.feed(IDLE)
        s.feed(b'\rLoading project files...')
        self.assertFalse(s.idle())

    def test_clear_split_across_chunks_invalidates_cue(self):
        s = rc.Screen()
        s.feed(IDLE + b'\x1b[2')
        self.assertTrue(s.idle())
        s.feed(b'J\x1b[Hloading')
        self.assertFalse(s.idle())

    def test_blocker_survives_clear_and_idle_redraw(self):
        s = rc.Screen()
        s.feed(b'Do you want to allow this?')
        s.feed(CLEAR + IDLE)
        self.assertTrue(s.idle())
        self.assertTrue(s.blocked)

    def test_blocker_split_across_chunks_detected(self):
        s = rc.Screen()
        s.feed(b'Do you tr')
        s.feed(b'ust this folder?')
        self.assertTrue(s.blocked)

    def test_echo_requires_output_after_mark(self):
        s = rc.Screen()
        s.feed(b'\xe2\x9d\xaf /usage')
        s.mark()
        self.assertFalse(s.echo())
        s.feed(b'\r\xe2\x9d\xaf /usage')
        self.assertTrue(s.echo())

    def test_wide_characters_and_256_colour_do_not_misplace_text(self):
        s = rc.Screen()
        s.feed('\x1b[38;5;2m界界\x1b[0m ? for shortcuts'.encode())
        self.assertTrue(s.idle())
        self.assertFalse(s.dim)


class ActivityTests(Base):
    def test_real_assistant_counts(self):
        self.transcript()
        self.assertTrue(rc.recent_activity(time.time() - 600, time.time()))

    def test_synthetic_error_user_and_old_ignored(self):
        now = time.time()
        self.transcript('s1', model='<synthetic>')
        self.transcript('s2', isApiErrorMessage=True)
        self.transcript('s3', kind='user')
        self.transcript('s4', ts=now - rc.RECENT - 10)
        self.assertFalse(rc.recent_activity(now - 7200, now))

    def test_activity_before_previous_attempt_ignored(self):
        now = time.time()
        self.transcript(ts=now - 300)
        self.assertFalse(rc.recent_activity(now - 100, now))

    def test_own_session_excluded(self):
        self.transcript('mine')
        self.assertFalse(rc.recent_activity(time.time() - 600, time.time(), exclude={'mine'}))


class RunTests(Base):
    def test_skip_when_fresh(self):
        self.write_cache(time.time() - 10)
        self.transcript()
        make, _, made = self.factory(screens={})
        self.assertEqual(rc.run(str(self.cwd), claude=str(self.exe), term_factory=make)[1],
                         'skip: five-hour data is fresh')
        self.assertNotIn('term', made)

    def test_skip_when_inactive(self):
        make, _, made = self.factory(screens={})
        code, status = rc.run(str(self.cwd), claude=str(self.exe), term_factory=make)
        self.assertEqual((code, status), (0, 'skip: no recent Claude activity'))
        self.assertNotIn('term', made)

    def test_refresh_success_then_cooldown(self):
        self.write_cache(time.time() - 3600)
        self.transcript()
        make, clock, made = self.factory(screens={0: IDLE, 1: ECHO, 2: USAGE},
                                         on_escape=lambda: self.write_cache(time.time() + 1))
        code, status = rc.run(str(self.cwd), claude=str(self.exe), term_factory=make, clock=clock)
        self.assertEqual((code, status), (0, 'ok: five-hour refreshed'))
        t = made['term']
        self.assertTrue(t.closed)
        self.assertEqual(t.writes, [b'/usage', b'\r', b'\x1b'])
        self.assertEqual(t.cwd, str(self.cwd))
        a = t.argv
        self.assertEqual(a[:8], [str(self.exe), '--setting-sources', 'user', '--strict-mcp-config',
                                 '--mcp-config', a[5], '--tools', ''])
        self.assertEqual(a[8], '--session-id')
        for bad in ('-p', '--print', '--resume', '-r', '--continue', '-c', '--dangerously-skip-permissions'):
            self.assertNotIn(bad, a)
        st = rc.load_state()
        self.assertEqual(st['last_result'], 'ok')
        self.assertIn(a[9], st['sessions'])
        self.assertEqual(oct(rc.state_path().stat().st_mode & 0o777), '0o600')
        self.cache.unlink()
        self.assertEqual(rc.run(str(self.cwd), claude=str(self.exe), term_factory=make)[1], 'skip: cooldown')

    def test_old_cache_is_not_success(self):
        self.transcript()
        make, clock, _ = self.factory(screens={0: IDLE, 1: ECHO, 2: USAGE},
                                      on_escape=lambda: self.write_cache(time.time() - 5))
        code, status = rc.run(str(self.cwd), claude=str(self.exe), term_factory=make, clock=clock)
        self.assertEqual((code, status), (1, 'fail: cache-not-refreshed'))

    def test_force_skips_activity_and_reports_failure_closed(self):
        make, clock, made = self.factory(screens={0: b'Do you trust this folder?'})
        code, status = rc.run(str(self.cwd), force=True, claude=str(self.exe), term_factory=make, clock=clock)
        self.assertEqual((code, status), (1, 'fail: blocked-screen'))
        self.assertEqual(made['term'].writes, [])
        self.assertTrue(made['term'].closed)

    def test_bad_cwd_and_missing_claude(self):
        make, _, made = self.factory(screens={})
        self.assertEqual(rc.run('relative/dir', force=True, claude=str(self.exe), term_factory=make)[0], 2)
        self.assertEqual(rc.run(str(self.cwd), force=True, claude='/nonexistent/claude', term_factory=make)[0], 1)
        self.assertNotIn('term', made)

    def test_lock_held_skips(self):
        held = rc._lock(rc.usage.usage_dir() / 'refresh-claude.lock')
        try:
            self.assertEqual(rc.run(str(self.cwd), force=True, claude=str(self.exe))[1],
                             'skip: another refresh is running')
        finally:
            held.close()

    def test_status_never_contains_screen_text(self):
        self.transcript()
        secret = b'SECRET-SCREEN-TEXT ' + IDLE
        make, clock, _ = self.factory(screens={0: secret, 2: b'nothing'})
        _, status = rc.run(str(self.cwd), claude=str(self.exe), term_factory=make, clock=clock)
        self.assertNotIn('SECRET', status)
        self.assertNotIn('SECRET', rc.state_path().read_text())


if __name__ == '__main__':
    unittest.main()
