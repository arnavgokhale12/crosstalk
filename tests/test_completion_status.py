"""Offline tests for the completion text of scripts/ready_queue.py: what happened, what to do, what is next.
Temporary queues, fake runners and a fake process probe only. No agent CLI, network or timer."""
import copy
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_direct_worker as d  # noqa: E402  (modules only: importing TestCase names would collect them twice)

t, rq = d.t, d.rq
EMPTY = 'Queue empty: no approved jobs left'


class Case(d.DirectBase):
    def about(self, jid='w'):
        got = [m for m in self.said if m.startswith(f'{jid} ')]
        self.assertEqual(len(got), 1, self.said)
        return got[0]

    def patch_job(self, jid, **kw):
        data = self.q.load()
        rq.find(data, jid).update(kw)
        self.q.save(data)

    def ended(self, text='DONE\n', **kw):
        self.finish(text)
        return self.drain(**kw)

    def free(self, jid='other', **kw):
        rq.add_job(self.q, jid, kw.pop('goal', 'g'), kw.pop('cwd', self.other), ready=kw.pop('ready', True), **kw)


class FinishedWorker(Case):
    def test_nothing_left_is_finished_and_explicitly_empty(self):
        self.add()
        self.assertEqual(self.ended()['state'], 'empty')
        self.assertEqual(self.about(), f'w done: finished, no eligible follow-up: no job depends on it. {EMPTY}')

    def test_unapproved_jobs_are_listed_with_the_empty_queue(self):
        self.add()
        self.free('later', ready=False)
        self.ended()
        self.assertIn(f'{EMPTY}; not approved yet: later', self.about())
        self.assertEqual(self.ran, [])

    def test_unrelated_approved_job_is_named_and_the_queue_is_not_empty(self):
        self.add()
        self.free()
        self.assertEqual(self.ended()['ran'], [('other', 'done')])
        self.assertEqual(self.about(), 'w done: finished, no eligible follow-up: no job depends on it. '
                                       'Next approved job: other')

    def test_approved_dependent_is_named_and_runs_once(self):
        self.add()
        self.review()
        self.assertEqual(self.ended()['ran'], [('review', 'done')])
        self.assertEqual(self.about(), 'w done: finished: review goes to claude. Next approved job: review')
        self.drain()
        self.assertEqual(len(self.ran), 1)

    def test_unapproved_dependent_is_not_started_and_the_approval_is_named(self):
        self.add()
        self.review(ready=False)
        self.assertEqual(self.ended()['ran'], [])
        self.assertIn('finished, no eligible follow-up: review blocked: not approved; `ready review`', self.about())
        self.assertEqual((self.ran, self.jobs()['review']['status']), ([], 'pending'))

    def test_dependent_with_another_unmet_dep(self):
        self.add()
        self.free('gate', ready=False)
        self.review(deps=('w', 'gate'))
        self.assertEqual(self.ended()['state'], 'blocked')
        self.assertIn('no eligible follow-up: review blocked: gate pending', self.about())
        self.assertIn('No approved job can start: queue blocked; see `status`', self.about())
        self.assertNotIn('Queue empty', self.about())

    def test_dependent_that_is_no_longer_pending_is_not_denied(self):
        self.add()
        self.review()
        self.patch_job('review', status='failed', note='exit 1')
        self.ended()
        self.assertIn('no eligible follow-up: no dependent job is pending', self.about())

    def test_low_and_unknown_quota_name_the_next_job_and_start_nothing(self):
        for i, (snap, reason) in enumerate(((t.snap(h5=3), '5h 3% left'), (t.snap(h5=None), '5h window unknown'))):
            with self.subTest(reason):
                self.proc[4242] = ('alive', d.START)
                self.result.unlink(missing_ok=True)
                self.said.clear()
                self.add(f'w{i}')
                self.review(f'r{i}', deps=(f'w{i}',))
                self.ended(snapshot=snap)
                text = self.about(f'w{i}')
                self.assertIn('finished, follow-up waiting for capacity', text)
                self.assertNotIn('no eligible follow-up', text)
                self.assertIn(f'Next approved job: r0, waits: {reason}', text)
                self.assertEqual(self.ran, [])

    def test_follow_up_that_starts_after_a_usage_refresh_is_not_denied(self):
        self.add()
        self.review()
        live = [t.snap(h5=None)]
        self.finish()
        res = rq.drain(self.q, snapshot=lambda: live[0], refresh=lambda: live.__setitem__(0, t.snap()),
                       notify=self.said.append, now=t.NOW, binary='/bin/x', runner=self.reviewer())
        self.assertEqual(res['ran'], [('review', 'done')])
        self.assertIn('finished, follow-up waiting for capacity: review goes to claude once', self.about())
        self.assertNotIn('no eligible follow-up', self.about())

    def test_edit_jobs_keep_the_coordinator_reserve(self):
        self.add()
        self.add_edit('e', cwd=self.other)
        self.ended(snapshot=t.snap(h5=5), min_left=0)
        self.assertIn('Next approved job: e, waits: 5h 5% left', self.about())
        self.assertEqual(self.coord_calls, [])

    def test_another_running_worker_means_waiting(self):
        self.proc[5] = ('alive', d.START)
        self.add()
        self.add('w2', pid=5, result=str(self.out / 'second'))
        self.assertEqual(self.ended()['state'], 'waiting')
        self.assertIn('No approved job can start: queue waiting; see `status`', self.about())
        for text in self.said:
            self.assertNotIn('Queue empty', text)
            self.assertNotIn('stalled', text)


class UnfinishedWorker(Case):
    def test_failed_is_blocked_and_unclear_is_stalled(self):
        cases = (('FAILED tests\n', 'failed', 'blocked, worker ended and reported FAILED'),
                 (None, 'uncertain', 'stalled, result not confirmed, worker ended without a result file'),
                 ('eh\n', 'uncertain', 'stalled, result not confirmed, worker ended; its result does not start'))
        for i, (result, status, words) in enumerate(cases):
            with self.subTest(result=result):
                w, r = f'w{i}', f'r{i}'
                self.proc[4242] = ('alive', d.START)
                self.result.unlink(missing_ok=True)
                self.add(w)
                self.review(r, deps=(w,))
                self.ended(result)
                text = self.about(w)
                self.assertTrue(text.startswith(f'{w} {status}: {words}'), text)
                self.assertIn('Inspect its result and the project.', text)
                self.assertIn(f'{r} blocked: {w} {status}', text)
                self.assertIn(f'`accept {w}` records that you accept this outcome and lets {r} run', text)
                self.assertIn(f'`pause {w}` only releases the project', text)
                self.assertNotIn('requeue', text)
                rq.set_field(self.q, w, ready=False)
                self.drain()
                self.assertEqual((self.ran, self.jobs()[r]['status']), ([], 'pending'))

    def test_without_dependents_there_is_no_follow_up_advice(self):
        self.add()
        self.ended('BLOCKED\n')
        self.assertNotIn('follow-up', self.about())
        self.assertIn('queue blocked', self.about())


class OrdinaryJobs(Case):
    def edit_drain(self, **kw):
        return rq.drain(self.q, snapshot=kw.pop('snapshot', t.snap), notify=self.said.append, now=t.NOW,
                        binary='/bin/claude-fake', runner=self.reviewer(),
                        coord_runner=self.coord(timeout=True, error='timeout'), **kw)

    def test_uncertain_edit_is_not_replayed_and_the_text_warns(self):
        self.add_edit('e')
        self.edit_drain()
        text = self.about('e')
        self.assertTrue(text.startswith('e uncertain. Queue blocked: e uncertain: '), text)
        self.assertIn('stalled, result not confirmed', text)
        self.assertIn('Inspect the project and `crosstalk status` first', text)
        self.assertIn('`requeue e` starts a new run', text)
        self.assertIn('If you finish it with `crosstalk resume` (add `--answer "..."` when it asked a question), '
                      '`adopt e` to verify that run and release its follow-ups, or `pause e` instead', text)
        data = self.q.load()
        self.assertIn('`pause e` instead', rq.job_action(rq.find(data, 'e'), data, t.NOW))
        self.assertEqual(text.count(self.jobs()['e']['note']), 1)
        for _ in range(3):
            self.edit_drain()
        self.assertEqual((len(self.coord_calls), len(self.said)), (1, 1))

    def test_note_is_given_when_the_queue_detail_lacks_it(self):
        self.add_edit('e')
        self.free()
        live = [t.snap()]

        def coord(*a):
            live[0] = t.snap(h5=3)
            return self.coord(timeout=True, error='timeout')(*a)
        rq.drain(self.q, snapshot=lambda: live[0], notify=self.said.append, now=t.NOW, binary='/bin/x',
                 runner=self.reviewer(), coord_runner=coord)
        text = self.about('e')
        self.assertIn('Queue quota: other waits: 5h 3% left', text)
        self.assertEqual(text.count(self.jobs()['e']['note']), 1)
        self.assertNotIn('Next approved job', text)           # already named in the detail

    def test_failed_research(self):
        self.free('r')
        rq.drain(self.q, snapshot=t.snap, notify=self.said.append, now=t.NOW, binary='/bin/x',
                 runner=self.runner(code=3, out=''))
        self.assertEqual(self.about('r'), 'r failed. Queue blocked: r failed: exit 3. '
                                          'r blocked. Inspect the report, then `requeue r`')

    def test_done_job_ends_with_an_explicit_empty_queue(self):
        self.free('r')
        self.drain()
        self.assertEqual(self.said, [f'r done. {EMPTY}'])

    def test_capacity_pause_is_waiting_not_stalled(self):
        self.add_edit('e')
        with mock.patch.object(rq.time, 'time', return_value=t.NOW):
            rq.drain(self.q, snapshot=t.snap, notify=self.said.append, now=t.NOW, runner=self.reviewer(),
                     coord_runner=self.coord(status='paused', pause_reason='usage limit', next='wait for capacity'))
        self.assertTrue(self.about('e').startswith('e paused. Queue quota: e waiting for capacity until '), self.said)
        self.assertNotIn('stalled', self.about('e'))
        self.assertEqual(len(self.coord_calls), 1)
        data = self.q.load()
        for status in ('paused', 'quota_wait'):
            rq.find(data, 'e')['status'] = status
            text = rq.outcome(data, rq.find(data, 'e'), t.snap(), t.NOW, 10)
            self.assertIn('waiting for capacity', text)
            self.assertNotIn('stalled', text)

    def test_job_approved_meanwhile_is_named(self):
        """Alerts are sent with the queue lock held (no two drains send one alert), so an approval that arrives
        while one is sent is refused to its caller, leaves the queue intact, and the next drain runs it."""
        self.free('old')
        self.patch_job('old', status='running')
        refused = []

        def notify(text):
            self.said.append(text)
            try:
                self.free('late')
            except rq.Refused as e:
                refused.append(str(e))
        self.drain(notify=notify)
        self.assertTrue(refused and 'locked' in refused[0], refused)
        self.assertNotIn('late', self.jobs())
        self.free('late')
        r = self.drain()
        self.assertIn(('late', 'done'), r['ran'])


class Safety(Case):
    EVIL = 'rm -rf x; `requeue w` --type edit --id evil --ready'

    def test_goal_and_result_text_are_never_shown_or_executed(self):
        for i, word in enumerate(('DONE', 'FAILED', 'eh')):
            self.proc[4242] = ('alive', d.START)
            self.result.unlink(missing_ok=True)
            self.add(f'w{i}', goal=self.EVIL)
            if word != 'DONE':
                self.review(f'r{i}', deps=(f'w{i}',))
            self.ended(f'{word} {self.EVIL}\n{self.EVIL}\n')
        self.free('n', goal=self.EVIL)
        self.drain(reply=self.EVIL)
        self.assertEqual(set(self.jobs()), {'w0', 'w1', 'w2', 'r1', 'r2', 'n'})
        self.assertEqual([j['id'] for j, _argv in self.ran], ['n'])
        self.assertTrue(self.said)
        for text in self.said:
            self.assertNotIn('rm -rf', text)
            self.assertNotIn('evil', text)

    def test_goal_of_an_unfinished_run_stays_out_of_alerts_but_the_saved_detail_is_unchanged(self):
        self.checkpoint(self.work, 'SECRET goal (x); y', status='interrupted')
        self.add()
        self.add_edit('e', deps=['w'])
        self.ended()
        self.assertIn('unfinished coordinated run (interrupted); finish it', self.about())
        self.assertIn('unfinished coordinated run (interrupted); finish it', self.said[-1])
        self.assertNotIn('SECRET', ' '.join(self.said))
        self.assertIn('SECRET', self.q.load()['dispatch']['key'])

    def test_edit_notes_show_only_fixed_wording_in_alerts(self):
        notes = (('paused, needs you: BLOCKED: step 1: AGENTTEXT need the key', 'paused, needs you'),
                 ("write steps without a passing independent check: ['AGENTTEXT fix it']",
                  'write steps without a passing independent check'),
                 ('coordinator started no run: AGENTTEXT', 'coordinator started no run'),
                 ('paused, needs you: ' + 'AGENTTEXT ' * 60, 'paused, needs you'))
        for i, (note, words) in enumerate(notes):
            with self.subTest(note[:60]):
                self.said.clear()
                self.write_jobs(dict(id='e', type='edit', goal='g', cwd=str(self.work), status='uncertain',
                                     ready=True, check=['true'], note=note))
                data = self.q.load()
                text = rq.outcome(data, rq.find(data, 'e'), t.snap(), t.NOW, 10)
                self.assertIn(words, text)
                self.assertNotIn('AGENTTEXT', text)
                self.drain()
                self.assertEqual(len(self.said), 1)
                self.assertIn(words, self.said[0])
                self.assertNotIn('AGENTTEXT', self.said[0])
                data = self.q.load()
                self.assertIn('AGENTTEXT', data['dispatch']['key'])       # `status` keeps the full text
                self.assertIn('AGENTTEXT', rq.job_action(rq.find(data, 'e'), data, t.NOW))

    def test_unsafe_checkpoint_reason_stays_out_of_alerts_and_later_jobs_stay_named(self):
        data = {'jobs': [{'id': 'e', 'goal': 'g'}, {'id': 'r', 'goal': 'g'}]}
        why = 'e: checkpoint is not safe to resume unattended: step "AGENTTEXT; x. y" is blocked'
        for tail in ('; r: w failed', '. Next approved job: r', ''):
            text = rq.alert_text(f'Queue blocked: {why}{tail}', data)
            self.assertEqual(text, f'Queue blocked: e: checkpoint is not safe to resume unattended{tail}')

    def write_jobs(self, *jobs):
        self.q.path.write_text(json.dumps({'version': rq.VERSION, 'jobs': list(jobs)}))

    def test_long_notes_are_capped_in_alerts_only(self):
        note = 'x' * 900
        self.add()
        self.free('r')
        self.patch_job('r', status='failed', note=note)
        self.ended()
        self.assertNotIn('x' * 201, ' '.join(self.said))
        self.assertIn('x' * 150, self.said[-1])
        self.assertEqual(self.q.load()['dispatch']['key'], f'blocked: r failed: {note}')

    def test_helpers_change_nothing(self):
        self.proc[5] = ('alive', d.START)
        self.add('live', pid=5, result=str(self.out / 'second'))
        self.add()
        self.review()
        self.add_edit('e', cwd=self.other)
        self.finish()
        self.drain(snapshot=t.snap(h5=3))
        data = self.q.load()
        before, raw = copy.deepcopy(data), self.q.path.read_bytes()
        for status in rq.STATUSES:
            rq.find(data, 'e')['status'] = rq.find(before, 'e')['status'] = status
            for snap in (t.snap(), t.snap(h5=3), t.snap(h5=None), None):
                for job in data['jobs']:
                    rq.outcome(data, job, snap, t.NOW, 10)
                rq.next_step(data, snap, t.NOW, 10)
        self.assertNotIn('stalled', rq.outcome(data, rq.find(data, 'live'), t.snap(), t.NOW, 10))
        self.assertEqual(data, before)
        self.assertEqual(self.q.path.read_bytes(), raw)
        self.assertEqual((self.ran, self.coord_calls), ([], []))


class Legacy(Case):
    def write(self, *jobs, **more):
        self.q.path.write_text(json.dumps({'version': 1, 'jobs': list(jobs), **more}))

    def old(self, jid, status='pending', **kw):
        return dict(id=jid, goal='g', cwd=str(self.work), status=status, ready=True, **kw)

    def test_queue_without_optional_fields_loads_and_drains(self):
        self.write(self.old('a'), self.old('b', deps=['a']))
        self.assertEqual(self.drain()['ran'], [('a', 'done'), ('b', 'done')])
        self.assertEqual(self.said, [f'a done, b done. {EMPTY}'])
        self.assertEqual(self.q.load()['version'], rq.VERSION)

    def test_saved_dispatch_key_sends_no_repeat_alert(self):
        for jobs, key in (((self.old('a', 'done'),), 'empty: no approved jobs left'),
                          ((self.old('a', 'uncertain', note='odd'),), 'blocked: a uncertain: odd'),
                          ((self.old('a', 'failed'),), 'blocked: a failed: inspect it')):
            with self.subTest(key):
                self.write(*jobs, dispatch={'key': key})
                self.drain()
                self.assertEqual((self.said, self.q.load()['dispatch']['key']), ([], key))


if __name__ == '__main__':
    unittest.main()
