"""Next workflow retry for the headers. Temporary folders only: no live queue, launchd, process or provider."""
import contextlib
import fcntl
import hashlib
import http.client
import io
import json
import os
import plistlib
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk import retry, tui, usage, wake, web

NOW = 1_800_000_000.0
SECRET = 'SECRET-free-text'


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.root, self.qdir, self.home = self.tmp / 'state', self.tmp / 'queue', self.tmp / 'home'
        self.plist = self.tmp / 'checks.plist'
        for d in (self.root, self.qdir, self.home):
            d.mkdir()
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(('READY_QUEUE_', 'CROSSTALK_')) and k != 'XDG_STATE_HOME'}
        env.update(HOME=str(self.home), CROSSTALK_STATE_DIR=str(self.root))
        p = patch.dict(os.environ, env, clear=True)
        p.start()
        self.addCleanup(p.stop)

    def status(self, now=NOW):
        r = retry.status(now=now, state_root=self.root, queue_dir=self.qdir, plist=self.plist)
        json.dumps(r, allow_nan=False)
        self.assertNotIn(SECRET, json.dumps(r))
        self.assertNotIn(str(self.tmp), json.dumps(r))
        self.assertEqual(set(r), {'now', 'state', 'next', 'agents', 'checks', 'problems'})
        self.assertNotIn('internal-error', self.codes(r))
        return r

    def codes(self, r):
        return [p['code'] for p in r['problems']]

    def checks(self, **kw):
        self.plist.write_bytes(plistlib.dumps(dict(dict(Label='x', StartInterval=300), **kw)))

    def job(self, jid='job-1', **kw):
        return dict(dict(id=jid, type='research', goal=SECRET, cwd=str(self.tmp), ready=True, deps=[],
                         status='pending', note=SECRET), **kw)

    def queue(self, *jobs, last=NOW - 60, plist=True, **kw):
        if plist:
            self.checks()
        data = dict(version=1, jobs=list(jobs), last_tick=dict(at=last, reason=SECRET))
        data.update(kw)
        (self.qdir / 'queue.json').write_text(json.dumps(data))

    def dispatch(self, state='quota', detail='job-1 waits: ' + SECRET, at=NOW + 900):
        return dict(at=NOW - 60, state=state, detail=detail, next_at=at, key=SECRET)

    def wake(self, name='proj', state=None, lock=None, **kw):
        project = self.tmp / name
        project.mkdir(exist_ok=True)
        d = wake.paths(project)['dir']
        d.mkdir(parents=True)
        raw = json.dumps(dict(dict(status='paused', goal=SECRET, pause_reason='quota: ' + SECRET, next='resume',
                                   steps=[], lead='codex', owner=None), **(state or {}))).encode()
        (d / 'state.json').write_bytes(raw)
        job = dict(dict(id='abc123', project=str(project), status='waiting', target=NOW + 600, expires=NOW + 9000,
                        pid=os.getpid(), checkpoint_sha=hashlib.sha256(raw).hexdigest(), note=SECRET,
                        source=SECRET), **kw)
        (d / 'wake.json').write_text(json.dumps(job))
        (d / 'wake.lock').write_text(json.dumps(dict(pid=os.getpid() if lock is None else lock)))
        return d

    def rejected(self, code, now=NOW, task='wake abc123'):
        r = self.status(now)
        self.assertEqual((r['state'], r['next']), ('none', None))
        self.assertEqual(r['problems'], [dict(code=code, task=task)])


class Wakes(Base):
    def test_verified_wake_is_scheduled(self):
        self.wake()
        r = self.status()
        self.assertEqual(r['next'], dict(kind='scheduled', at=NOW + 600, due=False, owner='codex',
                                         task='wake abc123', reason=retry.REASONS['wake']))
        self.assertEqual((r['state'], r['problems'], r['checks']['state']), ('pending', [], 'absent'))
        self.assertEqual(r['agents'], dict(codex=r['next'], claude=None, agy=None, qwen=None))

    def test_owner(self):
        for i, (st, owner) in enumerate([
                (dict(owner='claude'), 'claude'), (dict(lead='claude'), 'claude'),
                (dict(owner='claude,codex'), 'codex'), (dict(lead=None), None), (dict(lead='qwen'), None),
                (dict(lead=['codex']), None)]):
            with self.subTest(st):
                d = self.wake(f'p{i}', st)
                self.assertEqual(self.status()['next']['owner'], owner)
                (d / 'wake.json').unlink()

    def test_due_until_expiry(self):
        self.wake()
        self.assertTrue(self.status(NOW + 600)['next']['due'])
        self.assertTrue(self.status(NOW + 9000)['next']['due'])
        self.rejected('wake-expired', NOW + 9001)

    def test_process_not_running(self):
        self.wake()
        with patch.object(wake, 'alive', return_value=False):
            self.rejected('wake-not-running')

    def test_bad_pids(self):
        for i, (pid, lock) in enumerate([(os.getpid(), os.getpid() + 1), (None, 0), (True, True), (-1, -1),
                                         (str(os.getpid()), str(os.getpid()))]):
            with self.subTest(pid=pid):
                d = self.wake(f'p{i}', pid=pid, lock=lock)
                self.rejected('wake-not-running')
                (d / 'wake.json').unlink()

    def test_missing_or_linked_lock(self):
        d = self.wake()
        (d / 'wake.lock').rename(d / 'other')
        self.rejected('wake-not-running')
        (d / 'wake.lock').symlink_to(d / 'other')
        self.rejected('wake-not-running')

    def test_checkpoint_changed(self):
        d = self.wake()
        with (d / 'state.json').open('a') as f:
            f.write('\n')
        self.rejected('wake-checkpoint-changed')

    def test_checkpoint_not_resumable(self):
        for i, st in enumerate([dict(status='done'), dict(pause_reason='BLOCKED: question'), dict(steps=[3]),
                                dict(steps=[dict(title='x', state='interrupted')])]):
            with self.subTest(st):
                d = self.wake(f'p{i}', st)
                self.rejected('wake-unverified')
                (d / 'wake.json').unlink()

    def test_checkpoint_missing_or_linked(self):
        d = self.wake()
        (d / 'state.json').rename(d / 'other')
        self.rejected('wake-unverified')
        (d / 'state.json').symlink_to(d / 'other')
        self.rejected('wake-unverified')

    def test_project_maps_elsewhere(self):
        d = self.wake()
        d.rename(d.with_name('copied'))
        self.rejected('wake-unverified')

    def test_unusable_fields(self):
        for i, kw in enumerate([dict(target=float('nan')), dict(target=float('inf')), dict(target=True),
                                dict(target='soon'), dict(target=10 ** 400), dict(expires=None), dict(project=7),
                                dict(project='relative'), dict(project='/a\0b'), dict(checkpoint_sha=None),
                                dict(status='starting'), dict(status='odd'), dict(status=[])]):
            with self.subTest(kw):
                d = self.wake(f'p{i}', **kw)
                self.rejected('wake-unverified')
                (d / 'wake.json').unlink()

    def test_bad_id_is_not_echoed(self):
        for i, wid in enumerate([SECRET + ' x', 'a\n', 5, None]):
            d = self.wake(f'p{i}', id=wid)
            self.rejected('wake-unverified', task=None)
            (d / 'wake.json').unlink()

    def test_ended_and_cancelling_wakes_are_ignored(self):
        for i, s in enumerate(('finished', 'fired', 'cancelled', 'refused', 'skipped', 'expired')):
            self.wake(f'p{i}', status=s)
        (self.wake('cancelling') / 'wake.cancel').touch()
        r = self.status()
        self.assertEqual((r['state'], r['next'], r['problems']), ('none', None, []))

    def test_malformed_or_linked_record(self):
        d = self.wake()
        (d / 'wake.json').write_text('{')
        self.rejected('wake-unverified', task=None)
        (d / 'wake.json').unlink()
        (d / 'wake.json').symlink_to(d / 'state.json')
        self.rejected('wake-unverified', task=None)

    def test_linked_run_dir_is_ignored(self):
        d = self.wake()
        d.rename(self.tmp / 'real')
        d.symlink_to(self.tmp / 'real')
        self.assertEqual(self.status()['state'], 'absent')

    def test_run_cap(self):
        for n in 'abc':
            self.wake(n)
        with patch.object(retry, 'RUNS_MAX', 2):
            self.assertEqual(self.codes(self.status()), ['runs-truncated'])


class Queue(Base):
    def none(self, *jobs, **kw):
        self.queue(*jobs, **kw)
        r = self.status()
        self.assertEqual((r['state'], r['next'], r['problems']), ('none', None, []))
        self.assertEqual(set(r['agents'].values()), {None})

    def test_research_retry_is_eligible_not_scheduled(self):
        self.queue(self.job(status='quota_wait', retry_after=NOW + 300))
        r = self.status()
        self.assertEqual(r['next'], dict(kind='eligible', at=NOW + 300, due=False, owner='claude', task='job-1',
                                         reason=retry.REASONS['quota_wait']))
        self.assertEqual(r['agents'], dict(codex=None, claude=r['next'], agy=None, qwen=None))
        self.assertEqual(r['checks'], dict(state='on', interval=300, last_check=NOW - 60))

    def test_paused_job(self):
        self.queue(self.job(type='edit', status='paused', not_before=NOW + 5, recheck_at=None))
        self.assertEqual(self.status()['next']['kind'], 'eligible')
        self.queue(self.job(type='edit', status='paused', not_before=None, recheck_at=NOW + 5))
        e = self.status()['next']
        self.assertEqual((e['kind'], e['at'], e['reason']), ('recheck', NOW + 5, retry.REASONS['recheck']))

    def test_past_time_is_due(self):
        self.queue(self.job(status='quota_wait', retry_after=NOW - 5))
        self.assertTrue(self.status()['next']['due'])

    def test_dispatch(self):
        self.queue(self.job(), dispatch=self.dispatch())
        e = self.status()['next']
        self.assertEqual((e['kind'], e['at'], e['task'], e['owner']), ('eligible', NOW + 900, 'job-1', 'claude'))
        for d in (self.dispatch('quota_unknown'), self.dispatch(at=None)):
            self.queue(self.job(), dispatch=d)
            e = self.status()['next']
            self.assertEqual((e['at'], e['due'], e['reason']), (None, False, retry.REASONS['quota_unknown']))

    def test_dispatch_that_assigns_nothing(self):
        for d in (self.dispatch(detail='gone waits: x'), self.dispatch(detail='Claude limit reached'),
                  self.dispatch(detail=None), self.dispatch('blocked'), self.dispatch('empty'), 'x', None,
                  dict(state=[], detail='job-1 waits: x')):
            with self.subTest(d):
                self.none(self.job(), dispatch=d)
        for kw in (dict(ready=False), dict(status='done'), dict(status='failed'), dict(deps=['gone']),
                   dict(type='direct')):
            with self.subTest(kw):
                self.none(self.job(**kw), dispatch=self.dispatch())

    def test_never_a_retry(self):
        t = dict(retry_after=NOW + 9, not_before=NOW + 9, recheck_at=NOW + 9)
        for kw in (dict(status='quota_wait', ready=False), dict(status='quota_wait', ready=1),
                   dict(status='paused', type='edit', ready=False), dict(status='failed'), dict(status='uncertain'),
                   dict(status='watching', type='direct'), dict(status='paused', type='direct'),
                   dict(status='quota_wait', type='edit'), dict(status='running', started_at=NOW - 5),
                   dict(status='done'), dict(status='pending')):
            with self.subTest(kw):
                self.none(self.job(**dict(t, **kw)))

    def test_dependencies(self):
        wait = self.job('b', status='quota_wait', retry_after=NOW + 9, deps=['a'])
        self.none(self.job('a'), wait)
        self.none(self.job('a', status='failed'), wait)
        self.none(wait)
        self.none(dict(wait, deps=[['a']]))
        self.queue(self.job('a', status='done'), wait)
        self.assertEqual(self.status()['next']['task'], 'b')

    def test_unusable_times(self):
        for t in (float('nan'), float('inf'), True, 'soon', -1, 1e15, 10 ** 400):
            for job, d in ((self.job(status='quota_wait', retry_after=t), None),
                           (self.job(status='paused', type='edit', not_before=t), None),
                           (self.job(status='paused', type='edit', recheck_at=t), None),
                           (self.job(), self.dispatch(at=t))):
                with self.subTest(t=t, job=job['status']):
                    self.queue(job, dispatch=d)
                    r = self.status()
                    self.assertIsNone(r['next'])
                    self.assertEqual(r['problems'], [dict(code='queue-time-invalid', task='job-1')])

    def test_damaged_jobs_do_not_hide_good_ones(self):
        good = self.job(status='quota_wait', retry_after=NOW + 9)
        self.queue(3, self.job('bad id ' + SECRET), self.job('nl\n'), self.job('x', status=[]),
                   self.job('y', type={'a': 1}), self.job('z', deps='a'), good, good)
        r = self.status()
        self.assertEqual(r['next']['task'], 'job-1')
        self.assertEqual([p['task'] for p in r['problems']], [None, None, None, 'x', 'y', 'z', 'job-1'])
        with patch.object(retry, 'JOBS_MAX', 1):
            self.assertIn('queue-truncated', self.codes(self.status()))

    def test_unavailable(self):
        self.checks()
        q = self.qdir / 'queue.json'
        for text in ('{', '', '[]', '[' * 200000, '{"version": 2, "jobs": []}', '{"version": true, "jobs": []}',
                     '{"version": 1, "jobs": {}}'):
            with self.subTest(text[:40]):
                q.write_text(text)
                r = self.status()
                self.assertEqual((r['state'], r['next'], self.codes(r)), ('unavailable', None, ['queue-unreadable']))
        q.write_bytes(b'\xff\xfe\xfd')
        self.assertEqual(self.status()['state'], 'unavailable')
        self.queue()
        with patch.object(retry, 'JSON_CAP', 10):
            self.assertEqual(self.status()['state'], 'unavailable')

    def test_links_and_special_files(self):
        self.queue(self.job(status='quota_wait', retry_after=NOW + 9))
        q = self.qdir / 'queue.json'
        q.rename(self.tmp / 'real.json')
        q.symlink_to(self.tmp / 'real.json')
        self.assertEqual(self.status()['state'], 'unavailable')
        q.unlink()
        os.mkfifo(str(q))
        self.assertEqual(self.status()['state'], 'unavailable')
        q.unlink()
        q.mkdir()
        self.assertEqual(self.status()['state'], 'unavailable')

    def test_verified_wake_survives_an_unreadable_queue(self):
        self.wake()
        (self.qdir / 'queue.json').write_text('{')
        r = self.status()
        self.assertEqual((r['state'], r['next']['kind']), ('unavailable', 'scheduled'))
        self.assertNotIn('held', r['next'])


class Order(Base):
    def test_order_and_agents(self):
        self.wake()
        j = lambda jid, at: self.job(jid, status='quota_wait', retry_after=at)
        self.queue(j('same', NOW + 600))
        self.assertEqual(self.status()['next']['kind'], 'scheduled')
        self.queue(j('late', NOW + 700), j('soon', NOW + 500))
        r = self.status()
        self.assertEqual((r['next']['task'], r['agents']['claude']['task'], r['agents']['codex']['task']),
                         ('soon', 'soon', 'wake abc123'))
        self.queue(j('soon', NOW + 500), j('past', NOW - 1))
        self.assertEqual(self.status()['next']['task'], 'past')
        self.queue(self.job(), dispatch=self.dispatch('quota_unknown'))
        r = self.status()
        self.assertEqual((r['next']['task'], r['agents']['claude']['at']), ('wake abc123', None))
        self.assertEqual((r['agents']['agy'], r['agents']['qwen']), (None, None))


class Checks(Base):
    def setUp(self):
        super().setUp()
        self.wait = self.job(status='quota_wait', retry_after=NOW + 9)

    def state(self):
        r = self.status()
        self.assertEqual(r['next'].get('held', False), r['checks']['state'] in ('off', 'stale'))
        return r['checks']['state']

    def test_off(self):
        self.queue(self.wait, plist=False)
        self.assertEqual(self.state(), 'off')
        self.checks(Disabled=True)
        self.assertEqual(self.state(), 'off')
        self.checks(Disabled=False)
        self.assertEqual(self.state(), 'on')

    def test_unusable_plist(self):
        self.queue(self.wait)
        good = self.tmp / 'good.plist'
        self.plist.rename(good)
        self.plist.symlink_to(good)
        self.assertEqual((self.state(), self.codes(self.status())), ('off', ['checks-unreadable']))
        self.plist.unlink()
        for raw in (b'', b'<plist>', plistlib.dumps([1]), plistlib.dumps(dict(StartInterval=True)),
                    plistlib.dumps(dict(StartInterval=float('nan'))), plistlib.dumps(dict(Label='x'))):
            with self.subTest(raw[-60:]):
                self.plist.write_bytes(raw)
                self.assertEqual((self.state(), self.codes(self.status())), ('off', ['checks-unreadable']))

    def test_stale(self):
        for last, want in ((NOW - 900, 'on'), (NOW - 901, 'stale'), (None, 'stale'), (NOW + 3600, 'stale'),
                           (float('nan'), 'stale')):
            with self.subTest(last):
                self.queue(self.wait, last=last)
                self.assertEqual(self.state(), want)
        self.queue(self.wait, last=NOW - 601)
        self.checks(StartInterval=60)
        self.assertEqual(self.state(), 'stale')         # 600 s is the floor
        self.queue(self.wait, last=NOW - 9999, dispatch=dict(at=NOW - 30, state='empty'))
        self.assertEqual((self.state(), self.status()['checks']['last_check']), ('on', NOW - 30))

    def test_running_job_holds_off_checks(self):
        for start, last, want in ((NOW - 6300, NOW - 6400, 'busy'), (NOW - 6301, NOW - 6400, 'stale'),
                                  (NOW - 90000, NOW - 1200, 'busy'),        # resumed: keeps its first start
                                  (None, None, 'stale'), (NOW - 5, None, 'busy')):
            with self.subTest(start=start, last=last):
                self.queue(self.wait, self.job('run', status='running', started_at=start), last=last)
                self.assertEqual(self.state(), want)

    def test_wake_is_never_held(self):
        self.wake()
        self.queue(plist=False)
        self.assertNotIn('held', self.status()['next'])

    def test_interval_is_never_a_retry(self):
        self.queue()
        r = self.status()
        self.assertEqual((r['state'], r['next'], r['checks']['state']), ('none', None, 'on'))


class Passive(Base):
    def test_absent(self):
        r = self.status()
        self.assertEqual((r['state'], r['next'], r['checks']),
                         ('absent', None, dict(state='absent', interval=None, last_check=None)))

    def test_default_locations(self):
        agents = self.home / 'Library/LaunchAgents'
        agents.mkdir(parents=True)
        self.queue(self.job(status='quota_wait', retry_after=NOW + 9))
        self.plist.rename(agents / 'local.crosstalk.ready-queue.plist')
        text = (self.qdir / 'queue.json').read_text()
        os.environ['READY_QUEUE_DIR'] = str(self.qdir)
        self.assertEqual(retry.status(now=NOW)['checks']['state'], 'on')
        del os.environ['READY_QUEUE_DIR']
        self.assertEqual(retry.status(now=NOW)['state'], 'absent')
        for base in (self.root, self.tmp / 'xdg/crosstalk', self.home / '.local/state/crosstalk'):
            (base / 'ready-queue').mkdir(parents=True)
            (base / 'ready-queue/queue.json').write_text(text)
            self.assertEqual(retry.status(now=NOW)['state'], 'pending')
            (base / 'ready-queue/queue.json').unlink()
            if base == self.root:
                del os.environ['CROSSTALK_STATE_DIR']
                os.environ['XDG_STATE_HOME'] = str(self.tmp / 'xdg')
            else:
                os.environ.pop('XDG_STATE_HOME', None)

    def test_changes_nothing_and_starts_nothing(self):
        d = self.wake()
        self.queue(self.job(status='quota_wait', retry_after=NOW + 9), self.job('b'), dispatch=self.dispatch())
        (self.qdir / 'queue.lock').touch()

        def snap():
            return {str(p): (p.lstat().st_mtime_ns, p.lstat().st_ino, p.read_bytes() if p.is_file() else None)
                    for p in self.tmp.rglob('*')}
        before, opened, real = snap(), [], os.open

        def spy(path, flags, *a, **kw):
            opened.append((os.path.basename(str(path)), flags))
            return real(path, flags, *a, **kw)
        with contextlib.ExitStack() as s:
            never = [s.enter_context(patch.object(o, n)) for o, n in (
                (fcntl, 'flock'), (fcntl, 'lockf'), (subprocess, 'Popen'), (subprocess, 'run'), (os, 'system'),
                (socket, 'socket'), (usage, 'snapshot'))]
            s.enter_context(patch.object(os, 'open', spy))
            self.assertEqual(self.status()['state'], 'pending')
        for m in never:
            m.assert_not_called()
        self.assertEqual(snap(), before)
        self.assertEqual({n for n, _f in opened}, {'wake.json', 'wake.lock', 'state.json', 'queue.json', 'checks.plist'})
        self.assertFalse([n for n, f in opened if f & (os.O_WRONLY | os.O_RDWR | os.O_CREAT)])
        self.assertTrue((d / 'wake.lock').exists())

    def test_never_raises(self):
        for now in (None, float('nan'), True, 'x'):
            self.assertLess(abs(self.status(now)['now'] - time.time()), 60)
        self.assertEqual(retry.status(now=NOW, state_root=3, queue_dir=self.qdir, plist=self.plist)['state'],
                         'unavailable')
        with patch.object(retry, '_wakes', side_effect=RuntimeError(SECRET)):
            r = retry.status(now=NOW, state_root=self.root, queue_dir=self.qdir, plist=self.plist)
        self.assertEqual((r['state'], self.codes(r)), ('unavailable', ['internal-error']))
        self.assertNotIn(SECRET, json.dumps(r))


class Text(unittest.TestCase):
    def test_countdown(self):
        for s, want in ((245, '4m 05s'), (3900, '1h 05m'), (2 * 86400 + 3 * 3600, '2d 03h'), (45.9, '45s'),
                        (60, '1m 00s'), (3599, '59m 59s'), (86399, '23h 59m'), (-5, '0s'), (None, 'unknown'),
                        (float('nan'), 'unknown'), (float('inf'), 'unknown')):
            self.assertEqual(retry.countdown(s), want)

    def test_clock(self):
        now = datetime(2027, 1, 13, 23, 50).timestamp()         # a Wednesday
        at = lambda *a: retry.clock(datetime(2027, 1, *a).timestamp(), now)
        day = lambda n: datetime(2027, 1, n).strftime('%a')
        self.assertEqual(at(13, 9, 5), '9:05 AM')
        self.assertEqual(at(14, 0, 5), f'{day(14)} 12:05 AM')
        self.assertEqual(at(12, 8, 0), f'{day(12)} 8:00 AM')
        self.assertEqual(at(20, 8, 0), datetime(2027, 1, 20).strftime('%a %d %b') + ' 8:00 AM')
        for bad in (None, True, float('nan'), 'x', 1e15):
            self.assertEqual(retry.clock(bad, now), 'unknown')


AT = datetime(2027, 1, 13, 15, 15).timestamp()          # 3:15 PM local
LATER = AT + 3900                                       # 4:20 PM, 1h 05m away
WIDTHS = (20, 40, 60, 80, 120, 160)


def entry(kind='scheduled', at=LATER, owner='claude', task='wake abc123', why='wake', **kw):
    return dict(dict(kind=kind, at=at, due=False, owner=owner, task=task, reason=retry.REASONS[why]), **kw)


def eligible(at=LATER, **kw):
    return entry('eligible', at, **dict(dict(task='job-1', why='quota'), **kw))


def recheck(**kw):
    return entry('recheck', **dict(dict(task='job-1', why='recheck'), **kw))


def stat(*entries, state=None, checks='on', problems=(), interval=180):
    agents = {a: next((e for e in entries if e['owner'] == a), None) for a in retry.AGENTS}
    return dict(now=AT, state=state or ('pending' if entries else 'none'), next=entries[0] if entries else None,
                agents=agents, checks=dict(state=checks, interval=interval, last_check=AT - 70),
                problems=[dict(code=c, task=t) for c, t in problems])


def vis(s):
    return tui.ANSI.sub('', s)


def rows(st, cols=200, now=AT):
    return [vis(r) for r in tui.retry_rows(st, now, cols)]


CASES = dict(
    wake=stat(entry()), wake_day=stat(entry(at=AT + 2 * 86400)), eligible=stat(eligible(task='j' * 64)),
    recheck=stat(recheck()), unknown=stat(eligible(None, why='quota_unknown')), due=stat(eligible(AT - 5)),
    due_wake=stat(entry(at=AT - 5)), held=stat(eligible(held=True), checks='off'),
    held_day=stat(recheck(at=AT + 80000, held=True), checks='stale'), none=stat(),
    two=stat(entry(owner='codex'), eligible(LATER + 60)), no_owner=stat(entry(owner=None)),
    unavailable=stat(state='unavailable', checks='off', problems=[('queue-unreadable', None)]),
    problem=stat(problems=[('wake-not-running', 'wake abc123'), ('queue-job-invalid', 'x')]),
    everything=stat(entry(owner='codex'), eligible(held=True), checks='stale',
                    problems=[('wake-checkpoint-changed', None)]))


class Rows(unittest.TestCase):
    CHECKS = ' · queue checks every 3m · last 1m ago'

    def one(self, st, want, **kw):
        self.assertEqual(rows(st, **kw), [want])

    def test_scheduled(self):
        self.one(stat(entry()), 'Next retry  Claude wakes 4:20 PM · in 1h 05m · resumes the paused run · wake abc123'
                 + self.CHECKS)
        self.one(stat(entry(owner='codex'), checks='absent'),
                 'Next retry  Codex wakes 4:20 PM · in 1h 05m · resumes the paused run · wake abc123')
        self.one(stat(entry(owner=None), checks='off'),         # the queue does not matter to a wake
                 'Next retry  Paused run wakes 4:20 PM · in 1h 05m · resumes the paused run · wake abc123')

    def test_eligible_never_promises_a_start(self):
        self.one(stat(eligible(AT + 725)), 'Next retry  Claude eligible after 3:27 PM · in 12m 05s · '
                 'waits for Claude capacity · job-1' + self.CHECKS)
        for cols in range(1, 201):
            for st in (stat(eligible()), stat(recheck())):
                self.assertNotRegex(rows(st, cols)[0], 'wake|start|at 4')

    def test_recheck(self):
        self.one(stat(recheck()), 'Next retry  Claude · queue looks again after 4:20 PM · in 1h 05m · '
                 'reset unknown · job-1' + self.CHECKS)

    def test_due(self):
        for at in (AT - 5, AT):
            self.one(stat(eligible(at)), 'Next retry  Claude eligible now, waiting for the next queue check · '
                     'waits for Claude capacity · job-1' + self.CHECKS)
            self.one(stat(entry(at=at), checks='absent'),
                     'Next retry  Claude wake due now · resumes the paused run · wake abc123')

    def test_unknown_time(self):
        self.one(stat(eligible(None, why='quota_unknown')), 'Next retry  Claude eligible, time unknown · '
                 'waits for Claude capacity, reset unknown · job-1' + self.CHECKS)

    def test_held(self):
        for state, word in (('off', 'queue checks off'), ('stale', 'queue checks stopped')):
            self.one(stat(eligible(held=True), checks=state), 'Next retry  Claude eligible after 4:20 PM · in 1h 05m · '
                     f'{word} · waits for Claude capacity · job-1')

    def test_none_absent_unavailable(self):
        self.one(stat(), 'Next retry  none pending' + self.CHECKS)
        self.assertTrue(tui.retry_rows(stat(), AT, 200)[0].startswith(tui.DIM))
        self.one(stat(checks='absent'), 'Next retry  none pending')
        self.one(stat(checks='off'), 'Next retry  none pending · queue checks off')
        self.one(stat(checks='busy'), 'Next retry  none pending · queue busy with a job · last 1m ago')
        self.assertEqual(rows(stat(state='absent', checks='absent', problems=[('checks-unreadable', None)])), [])
        self.assertEqual(rows(None), [])
        self.assertEqual(rows({}), [])
        self.one(stat(state='unavailable', problems=[('queue-unreadable', None)]),
                 'Next retry  unknown · queue state unreadable')

    def test_wake_with_an_unreadable_queue(self):
        r = rows(stat(entry(), state='unavailable', checks='off', problems=[('queue-unreadable', None)]))
        self.assertIn('Claude wakes 4:20 PM', r[0])
        self.assertEqual(r[1:], ['! queue state unreadable'])

    def test_problem_is_not_a_retry(self):
        r = rows(stat(checks='absent', problems=[('wake-not-running', 'wake abc123'), ('queue-job-invalid', None)]))
        self.assertEqual(r, ['Next retry  none pending', '! armed wake is not running · wake abc123 · +1 more'])
        src = Path(retry.__file__).read_text()
        for code in tui.RETRY_PROBLEMS:
            self.assertIn(f"'{code}'", src)

    def test_second_row_only_for_another_assigned_agent(self):
        r = rows(stat(entry(owner='codex'), eligible()))
        self.assertEqual(r[1:], ['Also        Claude eligible after 4:20 PM · in 1h 05m · job-1'])
        self.assertEqual(len(rows(stat(entry(), eligible()))), 1)        # same owner
        text = ' '.join(r)
        self.assertNotRegex(text, 'Qwen|Antigravity')
        self.assertIn('Antigravity', rows(stat(entry(owner='codex'), eligible(owner='agy')))[1])
        self.assertIn('Qwen (local)', rows(stat(entry(owner='qwen')))[0])

    def test_narrow_order(self):
        st = stat(eligible(task='a-rather-long-task-identifier'))
        text = {c: rows(st, c)[0] for c in range(20, 201)}
        parts = dict(checks='queue checks every', reason='waits for', task='identifier', some='a-rath',
                     clock='4:20', count='1h')
        first = {k: min(c for c in text if v in text[c]) for k, v in parts.items()}
        self.assertGreater(first['checks'], first['reason'])
        self.assertGreater(first['reason'], first['task'])
        self.assertGreater(first['task'], first['some'])
        self.assertGreater(first['some'], first['count'])
        self.assertEqual(first['clock'], 20)

    def test_every_width_fits_and_keeps_owner_and_kind(self):
        kinds = dict(wake='wakes', wake_day='wakes', eligible='after', recheck='recheck|looks again', held='after',
                     held_day='recheck|looks again', unknown='eligible', due='eligible now', due_wake='wake due')
        for name, st in CASES.items():
            for cols in range(1, 201):
                with self.subTest(name, cols=cols):
                    got = rows(st, cols)
                    self.assertTrue(got)
                    self.assertTrue(all(0 < len(r) <= cols for r in got), got)
                    if cols >= 20 and name in kinds:
                        self.assertRegex(got[0], 'Cla')
                        self.assertRegex(got[0], kinds[name])
                        if name.startswith('held'):
                            self.assertRegex(got[0], 'held|checks (off|stopped)')

    def test_malformed_value_is_ignored(self):
        for bad in (dict(state='pending'), dict(stat(), checks=None), 'x', [1]):
            self.assertEqual(rows(bad), [])


class Compose(unittest.TestCase):
    def setUp(self):
        # compose must never read retry state itself.
        for n in ('status', '_read'):
            p = patch.object(retry, n, side_effect=AssertionError('compose read retry state'))
            p.start()
            self.addCleanup(p.stop)

    def screen(self, *st, cols=120, height=30, now=AT, scroll=0, snap=None):
        day = dict(status={}, events=[dict(at=AT - 60, frm='you', to='codex', kind='say', text=f'line {i}')
                                      for i in range(60)])
        vs = dict(show_work=True, only_hand=False, scroll=scroll, compact=True, scout_next=AT + 1e6, scout_record={})
        if st:
            vs['retry'] = st[0]
        return [vis(l) for l in tui.compose(day, cols, height, vs, tui.Body(), now, dict(snap or {}, agy_wk=None), 'codex')]

    def test_placed_between_quota_and_rule(self):
        s = self.screen(CASES['two'])
        self.assertTrue(s[4].startswith('Antigravity'))
        self.assertTrue(s[5].startswith('Next retry  Codex wakes'))
        self.assertTrue(s[6].startswith('Also        Claude eligible after'))
        self.assertEqual(s[7], '─' * 120)

    def test_unchanged_without_a_value(self):
        for cols in WIDTHS:
            for height in (6, 12, 30):
                plain = self.screen(cols=cols, height=height)
                self.assertEqual(plain, self.screen(None, cols=cols, height=height))
                self.assertNotRegex('\n'.join(plain), '(?i)retry')
                self.assertEqual(plain, self.screen(stat(state='absent', checks='absent'), cols=cols, height=height))

    def test_countdown_follows_now(self):
        st = stat(eligible(AT + 125))
        for later, want in ((0, 'in 2m 05s'), (1, 'in 2m 04s'), (100, 'in 25s'), (125, 'eligible now')):
            self.assertIn(want, self.screen(st, now=AT + later)[5])

    def test_widths_and_heights(self):
        for name, st in CASES.items():
            for cols in WIDTHS:
                for height in (1, 4, 8, 11, 12, 14, 30):
                    with self.subTest(name, cols=cols, height=height):
                        s = self.screen(st, cols=cols, height=height)
                        self.assertEqual(len(s), height)
                        self.assertTrue(all(len(l) <= cols for l in s))
                self.assertRegex(s[5], '(?i)retry|Cod|Cla|Run|!')

    def test_short_panes_lose_retry_rows_first(self):
        low = dict(codex=dict(pct=95, resets_at=AT + 3600, seen_at=AT - 5))
        is_retry = lambda l: l.startswith(('Next retry', 'Also', '! '))
        counts = []
        for height in range(1, 40):
            plain = self.screen(height=height, scroll=3, snap=low)
            s = self.screen(CASES['everything'], height=height, scroll=3, snap=low)
            extra = [l for l in s if is_retry(l)]
            counts.append(len(extra))
            head = lambda scr: [l for l in scr if l.strip() and not is_retry(l)
                                and not l.startswith(('You →', '│', '  '))]     # all but retry rows and messages
            self.assertEqual(head(s), head(plain), height)        # nothing else was displaced
        self.assertEqual((counts[0], counts[-1]), (0, 3))
        self.assertEqual(counts, sorted(counts))

    def test_no_quota_text_for_qwen(self):
        for st in (CASES['two'], stat(entry(owner='qwen'))):
            for l in self.screen(st):
                if 'Qwen' in l and l.startswith(('Next', 'Also', 'Qwen')):
                    self.assertNotRegex(l, r'%|5h|wk|quota|unavailable|left')
        self.assertFalse([l for l in self.screen(CASES['two'])[1:] if 'Qwen' in l])


class Main(unittest.TestCase):
    def test_refreshes_at_most_every_five_seconds(self):
        clock, calls, seen = [AT], [], []

        def select(*_a):
            clock[0] += 0.5
            return ([0] if clock[0] >= AT + 12 else []), [], []
        with contextlib.ExitStack() as s:
            for o, n, v in ((tui.termios, 'tcgetattr', lambda fd: []), (tui.termios, 'tcsetattr', lambda *a: None),
                            (tui.tty, 'setcbreak', lambda fd: None), (tui.agy_usage, 'start', lambda: None),
                            (tui.web, 'QuotaRecorder', Mock()), (tui, 'fetch', lambda: None),
                            (tui.qwen, 'refresh', lambda *a: None), (tui.time, 'time', lambda: clock[0]),
                            (tui.select, 'select', select), (tui.os, 'read', lambda *a: b'q'),
                            (tui.sys, 'stdin', Mock()), (tui.sys, 'stdout', io.StringIO()),
                            (tui, 'compose', lambda d, c, r, vs, b, now: seen.append(vs['retry']) or [''] * r),
                            (retry, 'status', lambda now: calls.append(now) or dict(n=len(calls)))):
                s.enter_context(patch.object(o, n, v))
            tui.main()
        self.assertEqual(calls, [AT, AT + 5, AT + 10])
        self.assertEqual((seen[0], seen[-1]), (dict(n=1), dict(n=3)))


# ---------- browser: GET /retry and the page ----------

PAGE = (Path(web.__file__).parent / 'index.html').read_text() + (Path(__file__).resolve().parents[1] / 'src/crosstalk/app.js').read_text()   # the page and its script


class Server(unittest.TestCase):
    """A temporary port; retry.status and feed.timeline are patched, so no live state is read."""

    def setUp(self):
        self.value = stat(eligible())
        for mod, name, fn in ((retry, 'status', lambda *a, **k: self.call()),
                              (web.feed, 'timeline', lambda **k: dict(events=[], status={}, now=AT))):
            p = patch.object(mod, name, fn)
            p.start()
            self.addCleanup(p.stop)
        self.srv = ThreadingHTTPServer(('127.0.0.1', 0), web.make_handler(PAGE.encode(), 12))
        self.addCleanup(self.srv.server_close)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self.srv.shutdown)

    def call(self):
        if isinstance(self.value, Exception):
            raise self.value
        return self.value

    def get(self, path='/retry', host='127.0.0.1'):
        c = http.client.HTTPConnection('127.0.0.1', self.srv.server_address[1], timeout=5)
        try:
            c.request('GET', path, headers=dict(Host=host))
            r = c.getresponse()
            return r, r.read()
        finally:
            c.close()

    def payload(self):
        r, body = self.get()
        self.assertEqual(r.status, 200)

        def bad(name):
            raise AssertionError(name)
        return json.loads(body, parse_constant=bad)

    def test_documented_values_pass_unchanged(self):
        for name, st in CASES.items():
            self.value = st
            self.assertEqual(self.payload(), st, name)
        r, _ = self.get('/retry?x=1')
        self.assertEqual((r.status, r.getheader('Content-Type'), r.getheader('Cache-Control'),
                          r.getheader('X-Content-Type-Options')), (200, 'application/json', 'no-store', 'nosniff'))

    def test_unknown_keys_and_names_are_dropped(self):
        st = stat(eligible(goal=SECRET, held='yes'), problems=[('wake-expired', None), (SECRET, None), (7, None)])
        st.update(path=SECRET)
        st['checks'].update(detail=SECRET)
        st['agents'][SECRET] = eligible()
        st['agents']['codex'] = eligible(owner=SECRET)
        st['agents']['qwen'] = dict(eligible(), kind=SECRET)
        st['problems'][0]['note'] = SECRET
        self.value = st
        d = self.payload()
        self.assertNotIn(SECRET, json.dumps(d))
        self.assertEqual(set(d), {'now', 'state', 'next', 'agents', 'checks', 'problems'})
        self.assertEqual(d['next'], eligible())
        self.assertEqual(d['agents'], dict(codex=eligible(owner=None), claude=eligible(), agy=None, qwen=None))
        self.assertEqual(d['problems'], [dict(code='wake-expired', task=None)])

    def test_unusable_numbers_and_long_strings(self):
        for bad in (float('nan'), float('inf'), -1, True, '5', 10 ** 400, 1e15):
            st = stat(eligible(bad), interval=bad)
            st['now'] = st['checks']['last_check'] = bad
            self.value = st
            d = self.payload()
            self.assertIsNone(d['next']['at'])
            self.assertEqual(d['checks'], dict(state='on', interval=None, last_check=None))
            self.assertLess(abs(d['now'] - time.time()), 60)
        self.value = stat(eligible(task='t' * 5000, reason='r' * 5000), problems=[('wake-expired', 'p' * 5000)] * 500)
        d = self.payload()
        self.assertEqual((len(d['next']['task']), len(d['next']['reason'])), (100, 200))
        self.assertEqual((len(d['problems']), len(d['problems'][0]['task'])), (50, 100))

    def test_errors_become_unavailable(self):
        for bad in (RuntimeError(SECRET), None, [], {}, dict(stat(), checks=None), dict(stat(), problems=3)):
            self.value = bad
            d = self.payload()
            self.assertEqual((d['state'], d['next'], set(d['agents'].values()), d['problems']),
                             ('unavailable', None, {None}, []))
            self.assertNotIn(SECRET, json.dumps(d))
        self.value = dict(stat(), state='odd')
        self.assertEqual(self.payload()['state'], 'unavailable')

    def test_foreign_host_is_rejected(self):
        self.value = AssertionError('must not be read')
        r, body = self.get(host='evil.example')
        self.assertEqual((r.status, body), (403, b''))

    def test_feed_is_unchanged(self):
        r, body = self.get('/feed')
        self.assertEqual((r.status, set(json.loads(body))), (200, {'events', 'status', 'now'}))


class Page(unittest.TestCase):
    JS = PAGE.split('// ---------- Next workflow retry')[1].split('// ---------- Windows view')[0]
    PURE = JS[JS.index('const RWHO'):JS.index('// end retry wording')]

    def run_js(self, script, data):
        r = subprocess.run(['node', '-e', f'{self.PURE}\nconst D={json.dumps(data)};\n{script}'],
                           capture_output=True, text=True, timeout=20)
        self.assertEqual(r.returncode, 0, r.stderr)
        return json.loads(r.stdout)

    def view(self, st, now=AT):
        return self.run_js('console.log(JSON.stringify(retryView(D[0],D[1])))', [st, now])

    def test_strip_is_in_the_header_and_safe(self):
        head = PAGE[PAGE.index('<header>'):PAGE.index('</header>')]
        self.assertIn('id=retry-strip', head)
        self.assertGreater(head.index('id=retry-strip'), head.index('id=w-qwen'))
        self.assertNotIn('aria-live', head)
        for who in ('codex', 'claude', 'qwen'):
            self.assertIn(f'id={who}-retry', head)
        self.assertNotIn('agy', head)
        for bad in ('innerHTML', 'outerHTML', 'insertAdjacentHTML', 'document.write', 'eval('):
            self.assertNotIn(bad, self.JS)
        self.assertIn('textContent', self.JS)
        self.assertIn("fetch('/retry'", self.JS)
        self.assertNotIn('/retry', PAGE[PAGE.index('async function tick'):PAGE.index('// ---------- Next workflow')])
        self.assertNotIn('document', self.PURE)
        self.assertRegex(PAGE, r'@media\(max-width:640px\)\{\.rt-reason,\.rt-checks\{display:none\}')

    @unittest.skipUnless(shutil.which('node'), 'node not installed')
    def test_same_words_as_the_terminal(self):
        """Every case, joined the way the terminal writes it, equals the terminal's widest first row."""
        script = """console.log(JSON.stringify(D.map(([r,now])=>{const v=retryView(r,now),e=v.rows[0];
          const first=e?[`${e.label}  ${e.who}${e.queue?' ·':''} ${e.verb}${e.time?' '+e.time:''}`,e.left,e.held,e.reason,e.task]
            :['Next retry  '+v.note];
          return [v.show,[...first,v.checks].filter(Boolean).join(' · '),v.bad];})))"""
        cases = [(st, now) for st in CASES.values() for now in (AT, LATER - 0.5, LATER, LATER + 9 * 86400)]
        cases += [(stat(eligible(AT + d * 86400)), AT) for d in (-1, 1, 6, 7, 40)]
        cases += [(stat(checks=c, interval=i), AT) for c in web.RETRY_CHECKS for i in (45, 180, 3600, 5400)]
        for (st, now), (show, first, bad) in zip(cases, self.run_js(script, cases)):
            want = rows(st, 400, now)
            self.assertTrue(show)
            self.assertEqual(first, want[0])
            self.assertEqual([bad] if bad else [], [w for w in want if w.startswith('! ')])
        self.assertEqual(self.run_js('console.log(JSON.stringify(RBAD))', 0), tui.RETRY_PROBLEMS)

    @unittest.skipUnless(shutil.which('node'), 'node not installed')
    def test_offline_and_absent(self):
        v = self.view(None)
        self.assertEqual((v['note'], v['rows'], v['pills'], v['checks']), ('retry status offline', [], {}, ''))
        self.assertFalse(self.view(stat(state='absent', checks='absent'))['show'])
        # Like the terminal: unreadable check settings don't matter without a queue, unreadable wakes do.
        for code, text in (('checks-unreadable', ''), ('runs-unreadable', '! wake records unreadable')):
            st = stat(state='absent', checks='absent', problems=[(code, None)])
            v = self.view(st)
            self.assertEqual((v['show'], v['rows'], v['note'], v['checks'], v['bad']), (bool(text), [], '', '', text))
            self.assertEqual(rows(st), [text] if text else [])

    @unittest.skipUnless(shutil.which('node'), 'node not installed')
    def test_reaching_zero_switches_to_due(self):
        st = stat(eligible())
        before, after = self.view(st, LATER - 1)['rows'][0], self.view(st, LATER)['rows'][0]
        self.assertEqual((before['verb'], before['left']), ('eligible after', 'in 1s'))
        self.assertEqual((after['verb'], after['time'], after['left']),
                         ('eligible now, waiting for the next queue check', '', ''))

    @unittest.skipUnless(shutil.which('node'), 'node not installed')
    def test_only_assigned_agents_are_named(self):
        v = self.view(stat(entry(owner='codex'), eligible(held=True), eligible(owner='agy', at=None), checks='off'))
        self.assertEqual(v['pills'], dict(codex='· wakes 4:20 PM', claude='· eligible after 4:20 PM · checks off'))
        self.assertEqual([(r['label'], r['who']) for r in v['rows']],
                         [('Next retry', 'Codex'), ('Also', 'Claude'), ('Also', 'Antigravity')])
        v = self.view(stat(recheck(owner='qwen')))
        self.assertEqual(v['pills'], dict(qwen='· recheck after 4:20 PM'))
        self.assertNotRegex(json.dumps(v), '%|quota')
        self.assertEqual(self.view(stat(entry(owner=None)))['pills'], {})
        self.assertEqual(self.view(stat())['pills'], {})


if __name__ == '__main__':
    unittest.main()
