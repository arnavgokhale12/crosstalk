"""Offline tests for `direct` jobs in scripts/ready_queue.py: a worker that is only watched.
An injected process probe, or harmless local child processes. No agent CLI, network or timer."""
import contextlib
import io
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ready_queue as t  # noqa: E402

rq = t.rq
START = 'Fri Dec 18 20:00:00 2026'


class DirectBase(t.EditBase):
    def setUp(self):
        super().setUp()
        self.said, self.ran = [], []
        self.proc = {4242: ('alive', START)}
        p = mock.patch.object(rq, 'probe', side_effect=lambda pid: self.proc.get(pid, ('gone', None)))
        p.start()
        self.addCleanup(p.stop)
        self.out = self.tmp / 'out'
        self.out.mkdir()
        self.result = self.out / 'result'

    def add(self, jid='w', **kw):
        kw.setdefault('pid', 4242)
        kw.setdefault('result', str(self.result))
        rq.add_job(self.q, jid, kw.pop('goal', 'port it'), kw.pop('cwd', self.work), type='direct', **kw)

    def review(self, jid='review', deps=('w',), **kw):
        rq.add_job(self.q, jid, 'review it', kw.pop('cwd', self.work), deps=deps, ready=kw.pop('ready', True), **kw)

    def reviewer(self, reply=None):
        def run(argv, cwd, timeout):
            job = next(j for j in self.q.load()['jobs'] if j['status'] == 'running')
            self.ran.append((job, argv))
            return dict(code=0, out=f'ACK: {job["id"]}\nlooks fine' if reply is None else reply, err='',
                        timeout=False, error=None)
        return run

    def finish(self, text='DONE all good\n'):
        if text is not None:
            self.result.write_text(text)
        self.proc.pop(4242, None)

    def drain(self, snapshot=None, notify=None, reply=None, **kw):
        return rq.drain(self.q, snapshot=lambda: snapshot or t.snap(), notify=notify or self.said.append, now=t.NOW,
                        binary='/bin/claude-fake', runner=self.reviewer(reply), coord_runner=self.coord(), **kw)

    def settle(self, text='DONE\n'):
        self.add()
        self.finish(text)
        self.drain()
        return self.jobs()['w']


class Add(DirectBase):
    def test_needs_a_live_process_and_a_safe_result_path(self):
        link, folder = self.out / 'link', self.out / 'folder'
        link.symlink_to(self.out / 'target')
        folder.mkdir()
        self.proc[7] = ('unknown', None)
        for kw in (dict(pid=999), dict(pid=7), dict(pid=None), dict(pid=0), dict(pid=-4242), dict(result=None),
                   dict(result='relative/result'), dict(result=str(self.tmp / 'missing' / 'r')),
                   dict(result=str(link)), dict(result=str(folder)), dict(check='true')):
            with self.subTest(kw), self.assertRaises(rq.Refused):
                self.add(**kw)
        self.assertEqual(self.jobs(), {})

    def test_pid_and_result_belong_to_direct_jobs_only(self):
        for kw in (dict(pid=4242), dict(result=str(self.result)), dict(type='edit', check='true', pid=4242)):
            with self.subTest(kw), self.assertRaises(rq.Refused):
                rq.add_job(self.q, 'x', 'g', self.work, **kw)

    def test_two_live_workers_cannot_share_a_result_file(self):
        self.proc[5] = ('alive', START)
        self.add('a')
        (self.tmp / 'alias').symlink_to(self.out)
        for path in (self.result, self.tmp / 'alias' / 'result'):
            with self.subTest(path=path), self.assertRaises(rq.Refused):
                self.add('b', pid=5, result=str(path))
        self.finish()
        self.drain()
        self.add('b', pid=5)                              # free again; the old DONE is recorded as old
        self.proc.pop(5)
        self.drain()
        self.assertEqual(self.jobs()['b']['status'], 'uncertain')

    def test_queue_never_selects_or_requeues_it(self):
        self.add()
        self.assertIsNone(self.tick()['ran'])
        for text in (None, 'FAILED\n'):
            with self.assertRaises(rq.Refused):
                rq.set_field(self.q, 'w', status='pending')
            self.finish(text)
            self.drain()
        self.assertEqual(self.ran, [])


class Outcome(DirectBase):
    def test_first_word_decides(self):
        cases = {'DONE\n': 'done', '\n\n  DONE: shipped': 'done', 'BLOCKED on you': 'failed', 'FAILED tests': 'failed',
                 '': 'uncertain', ' \n\n': 'uncertain', 'done': 'uncertain', 'DONE-ish': 'uncertain',
                 'DONE_NOT': 'uncertain', 'All DONE': 'uncertain', 'notes\nDONE': 'uncertain'}
        for i, (text, want) in enumerate(cases.items()):
            with self.subTest(text=text):
                self.proc[4242] = ('alive', START)
                self.result.unlink(missing_ok=True)
                self.add(f'w{i}')
                self.finish(text)
                self.drain()
                self.assertEqual(self.jobs()[f'w{i}']['status'], want)

    def test_missing_result(self):
        self.assertEqual(self.settle(None)['status'], 'uncertain')

    def test_old_result_never_counts(self):
        self.result.write_text('DONE earlier\n')
        self.add()
        self.finish(None)
        self.drain()
        self.assertEqual(self.jobs()['w']['status'], 'uncertain')
        self.assertIn('unchanged', self.jobs()['w']['note'])

    def test_old_result_that_was_rewritten_counts(self):
        self.result.write_text('DONE earlier\n')
        self.add()
        self.finish('DONE again, really\n')
        self.drain()
        self.assertEqual(self.jobs()['w']['status'], 'done')

    def test_link_fifo_and_oversized_results_are_uncertain(self):
        def link():
            (self.out / 'real').write_text('DONE\n')
            self.result.symlink_to(self.out / 'real')
        makers = dict(link=link, fifo=lambda: os.mkfifo(self.result),
                      big=lambda: self.result.write_text('DONE\n' + 'x' * rq.RESULT_MAX))
        for name, make in makers.items():
            with self.subTest(name):
                self.proc[4242] = ('alive', START)
                if os.path.lexists(self.result):
                    self.result.unlink()
                self.add(name)
                make()
                self.finish(None)
                self.drain()
                self.assertEqual(self.jobs()[name]['status'], 'uncertain')

    def test_live_or_uninspectable_worker_stays_watching_even_with_a_result(self):
        self.add()
        self.result.write_text('DONE\n')
        for state in (('alive', START), ('unknown', None)):
            self.proc[4242] = state
            self.drain()
            self.assertEqual(self.jobs()['w']['status'], 'watching')

    def test_reused_pid_means_the_worker_ended(self):
        self.add()
        self.result.write_text('DONE\n')
        self.proc[4242] = ('alive', 'Fri Dec 18 21:00:00 2026')
        self.drain()
        self.assertEqual(self.jobs()['w']['status'], 'done')

    def test_result_text_is_only_data(self):
        mark = self.tmp / 'pwned'
        evil = f'DONE $(touch {mark}) `touch {mark}`; touch {mark}\n--type edit --id evil --ready\n- [ ] evil job\n'
        self.add()
        self.review()
        self.finish(evil)
        self.drain()
        self.assertFalse(mark.exists())
        self.assertEqual(set(self.jobs()), {'w', 'review'})
        for text in self.said + [' '.join(self.ran[0][1]), self.q.path.read_text()]:
            self.assertNotIn('touch', text)
            self.assertNotIn('evil', text)


class Notices(DirectBase):
    def about(self):
        return [m for m in self.said if m.startswith('w ')]

    def test_one_notice_across_repeated_drains(self):
        self.settle()
        for _ in range(3):
            self.drain()
        self.assertEqual(len(self.about()), 1)
        self.assertEqual(self.jobs()['w']['notice'], 'sent')

    def test_status_is_saved_before_the_alert(self):
        self.add()
        self.finish()
        seen = []
        self.drain(notify=lambda m: seen.append(self.jobs()['w']['status']))
        self.assertEqual(seen[0], 'done')

    def test_crash_between_saving_and_notifying_is_recovered_without_a_new_transition(self):
        self.add()
        self.finish()
        with mock.patch.object(rq, 'deliver', side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.drain()
        before = self.jobs()['w']
        self.assertEqual((before['status'], before['notice']), ('done', 'pending'))
        self.result.write_text('FAILED later edit\n')                    # no second reading of the result
        self.drain()
        self.drain()
        self.assertEqual(len(self.about()), 1)
        self.assertEqual((self.jobs()['w']['status'], self.jobs()['w']['finished_at']), ('done', before['finished_at']))

    def test_failed_alert_is_retried_a_bounded_number_of_times(self):
        self.add()
        self.finish()
        for bad in (lambda m: False, mock.Mock(side_effect=OSError)):
            tries = []
            rq_notice = dict(notice='pending', notice_tries=0)
            data = self.q.load()
            rq.check_direct(data)
            rq.find(data, 'w').update(rq_notice)
            self.q.save(data)

            def notify(m, bad=bad):
                if m.startswith('w '):
                    tries.append(m)
                    return bad(m)
            for _ in range(rq.NOTICE_TRIES + 2):
                self.drain(notify=notify)
            self.assertEqual(len(tries), rq.NOTICE_TRIES)
            self.assertEqual((self.jobs()['w']['status'], self.jobs()['w']['notice']), ('done', 'undelivered'))

    def test_one_drain_uses_one_attempt_even_when_it_runs_other_jobs(self):
        self.add()
        for jid in ('a', 'b', 'c'):
            self.review(jid, deps=())
        self.finish()
        self.assertEqual(len(self.drain(notify=lambda m: False)['ran']), 3)
        self.assertEqual((self.jobs()['w']['notice'], self.jobs()['w']['notice_tries']), ('pending', 1))

    def test_tick_and_drain_without_notify_leave_the_notice_for_later(self):
        self.add()
        self.finish()
        self.tick()
        self.assertEqual((self.jobs()['w']['status'], self.jobs()['w']['notice']), ('done', 'pending'))
        rq.drain(self.q, snapshot=t.snap, now=t.NOW)
        self.assertEqual(self.jobs()['w']['notice'], 'pending')
        self.drain()
        self.assertEqual(len(self.about()), 1)

    def test_quota_does_not_delay_the_notice_and_the_route_says_why(self):
        self.add()
        self.review()
        self.finish()
        r = self.drain(snapshot=t.snap(h5=3))
        self.assertEqual((r['state'], self.ran), ('quota', []))
        self.assertIn('w done', self.about()[0])
        self.assertIn('review blocked: Claude has no capacity', self.about()[0])


class Followup(DirectBase):
    def test_approved_review_starts_in_the_same_drain_with_an_acknowledged_handoff(self):
        self.add()
        self.review()
        self.assertEqual(self.drain()['ran'], [])
        self.finish()
        self.assertEqual(self.drain()['ran'], [('review', 'done')])
        self.assertIn('review goes to claude', ' '.join(self.said))
        job, argv = self.ran[0]
        self.assertEqual((job['handoff']['state'], job['handoff']['from']), ('offered', ['w']))
        self.assertIn('ACK: review', argv[2])
        self.assertIn('port it', argv[2])
        self.assertEqual(self.jobs()['review']['handoff']['state'], 'acknowledged')

    def test_reply_without_the_exact_ack_is_not_accepted_or_replayed(self):
        self.add()
        self.review()
        self.finish()
        r = self.drain(reply='Looks fine. I ACK: review it')
        self.assertEqual(r['ran'], [('review', 'uncertain')])
        self.assertEqual(self.jobs()['review']['handoff']['state'], 'offered')
        self.drain()
        self.assertEqual(len(self.ran), 1)

    def test_ack_with_a_refusal_is_not_accepted(self):
        self.add()
        self.review()
        self.finish()
        r = self.drain(reply='ACK: review\nBLOCKED: cannot read the project')
        self.assertEqual(r['ran'], [('review', 'uncertain')])
        self.assertEqual(self.jobs()['review']['handoff']['state'], 'offered')

    def test_unapproved_followup_is_named_and_not_started(self):
        self.add()
        self.review(ready=False)
        self.finish()
        self.assertEqual(self.drain()['ran'], [])
        self.assertIn('review blocked: not approved; `ready review`', self.said[-2])

    def test_failed_and_uncertain_keep_dependents_blocked(self):
        for text, status in (('BLOCKED\n', 'failed'), ('eh\n', 'uncertain')):
            with self.subTest(status):
                self.proc[4242] = ('alive', START)
                self.result.unlink(missing_ok=True)
                self.add(status)
                self.review(f'r-{status}', deps=[status])
                self.finish(text)
                r = self.drain()
                self.assertEqual((r['state'], r['ran'], self.ran), ('blocked', [], []))
                self.assertIn(f'r-{status} blocked: {status} {status}', ' '.join(self.said))

    def test_ordinary_jobs_need_no_ack(self):
        self.review('plain', deps=())
        self.assertEqual(self.drain(reply='findings')['ran'], [('plain', 'done')])
        self.assertNotIn('handoff', self.jobs()['plain'])

    def test_edit_followup_is_acknowledged_by_the_coordinator_checkpoint(self):
        self.add()
        self.add_edit('next', deps=['w'])
        self.finish()
        self.assertEqual(self.drain()['ran'], [('next', 'done')])
        self.assertEqual(self.jobs()['next']['handoff']['state'], 'acknowledged')


class SameProject(DirectBase):
    def test_edits_wait_for_the_worker_and_other_projects_move(self):
        self.add()
        self.add_edit('same')
        self.add_edit('elsewhere', cwd=self.other)
        r = self.drain()
        self.assertEqual((r['ran'], r['state']), ([('elsewhere', 'done')], 'waiting'))
        self.assertIn('w (pid 4242)', r['detail'])
        said = len(self.said)
        for _ in range(3):
            self.assertEqual(self.drain()['state'], 'waiting')
        self.assertEqual(len(self.said), said)            # one alert per change, not one per timer firing
        self.finish()
        self.assertEqual(self.drain()['ran'], [('same', 'done')])

    def test_unfinished_worker_holds_edits_until_reviewed_even_if_paused_while_running(self):
        for i, (text, early) in enumerate((('eh\n', False), ('eh\n', True), ('FAILED\n', False))):
            with self.subTest(text=text, early=early):
                w, e = f'w{i}', f'same{i}'
                self.proc[4242] = ('alive', START)
                self.result.unlink(missing_ok=True)
                self.add(w)
                self.add_edit(e)
                if early:
                    rq.set_field(self.q, w, ready=False)
                self.finish(text)
                r = self.drain()
                self.assertEqual((r['ran'], r['state']), ([], 'blocked'))
                self.assertIn(f'`pause {w}`', r['detail'])
                rq.set_field(self.q, w, ready=False)
                self.assertEqual(self.drain()['ran'], [(e, 'done')])

    def test_recovery_of_running_jobs_leaves_watched_ones(self):
        self.add()
        self.review('r', deps=())
        data = self.q.load()
        rq.find(data, 'r')['status'] = 'running'
        self.q.save(data)
        self.drain()
        self.assertEqual((self.jobs()['r']['status'], self.jobs()['w']['status']), ('uncertain', 'watching'))


class RealProcess(t.EditBase):
    def child(self, result):
        code = ('import sys; sys.stdin.read(); '
                f'open({str(result)!r}, "w").write("DONE from the child\\n")')
        p = subprocess.Popen([sys.executable, '-c', code], stdin=subprocess.PIPE)
        self.addCleanup(lambda: (p.stdin.close(), p.wait(timeout=60)))
        return p

    def test_watch_status_and_completion_of_a_real_child(self):
        result = self.tmp / 'result'
        p = self.child(result)
        args = ['--dir', str(self.state)]
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(rq.main(args + ['add', '--type', 'direct', '--id', 'kid', '--goal', 'g', '--cwd',
                                             str(self.work), '--pid', str(p.pid), '--result', str(result)]), 0)
            rq.main(args + ['status'])
            rq.main(args + ['list'])
        self.assertIn(f'worker running (pid {p.pid})', out.getvalue())
        said = []
        self.assertEqual(rq.drain(self.q, snapshot=t.snap, notify=said.append)['state'], 'waiting')
        self.assertIsNone(p.poll(), 'the queue must never signal the worker')
        p.stdin.close()
        # not reaped yet, so the exited child is a zombie: it must count as ended
        deadline = time.monotonic() + 60
        while rq.probe(p.pid)[0] != 'gone' and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(rq.probe(p.pid)[0], 'gone')
        self.assertEqual(rq.drain(self.q, snapshot=t.snap, notify=said.append)['state'], 'empty')
        self.assertEqual(self.jobs()['kid']['status'], 'done')
        self.assertTrue(any(m.startswith('kid done') for m in said))
        p.wait(timeout=60)
        self.assertEqual(rq.probe(p.pid)[0], 'gone')

    def test_uninspectable_process_is_unknown(self):
        with mock.patch.object(rq.subprocess, 'run', side_effect=OSError):
            self.assertEqual(rq.probe(os.getpid()), ('unknown', None))


if __name__ == '__main__':
    unittest.main()
