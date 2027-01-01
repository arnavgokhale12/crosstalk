"""Open items from the Dec 18 continuity review (1, 3-6) and the 64ea1a8 review (L2-L5) of the ready queue."""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_completion_status as c  # noqa: E402
import test_ready_queue as t  # noqa: E402
from test_ready_queue import o, rq  # noqa: E402

BLOCKED = dict(status='paused', steps=[], pause_reason='claude blocked: which db?', next='clarify the goal')


class Drain(t.TestDrain):
    """TestDrain's helpers without re-running its tests."""


for _name in [n for n in vars(t.TestDrain) if n.startswith('test_')]:
    setattr(Drain, _name, None)


class AdoptFinishedOutside(Drain):
    """Continuity 1: a run finished with `crosstalk resume --answer` is adopted explicitly, never replayed."""

    def blocked_then_finished(self):
        self.add_edit('a')
        rq.add_job(self.q, 'b', 'g', self.other, deps=['a'], ready=True)
        self.drain(coord=self.coord(**BLOCKED))
        self.assertEqual(self.jobs()['a']['status'], 'uncertain')
        created = o.load_state(self.work)['created_at']
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                        created=created)
        return created

    def test_adopt_verifies_the_finished_run_and_releases_dependents_without_a_new_run(self):
        self.blocked_then_finished()
        calls = len(self.coord_calls)
        status, _note = rq.adopt(self.q, 'a')
        self.assertEqual(status, 'done')
        r = self.drain()
        self.assertEqual(r['ran'], [('b', 'done')])
        self.assertEqual(self.jobs()['a']['status'], 'done')
        self.assertEqual(len(self.coord_calls), calls)          # the coordinator never ran `a` again

    def test_adopt_refuses_another_run_or_an_unfinished_one(self):
        created = self.blocked_then_finished()
        self.checkpoint(self.work, 'edit a', status='paused', steps=[self.step()], check=self.user_check(),
                        created=created)
        with self.assertRaises(rq.Refused):
            rq.adopt(self.q, 'a')
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                        created=created + 50)
        with self.assertRaises(rq.Refused) as e:
            rq.adopt(self.q, 'a')
        self.assertIn('not the run this job started', str(e.exception))
        self.assertEqual(self.jobs()['a']['status'], 'uncertain')

    def test_adopt_keeps_an_unverified_run_uncertain(self):
        created = self.blocked_then_finished()
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step(check='fail')], check=self.user_check(),
                        created=created)
        status, note = rq.adopt(self.q, 'a')
        self.assertEqual(status, 'uncertain')
        self.assertIn('without a passing independent check', note)
        self.assertEqual(self.drain()['ran'], [])

    def test_adopt_is_only_for_edit_jobs_that_stopped(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        with self.assertRaises(rq.Refused):
            rq.adopt(self.q, 'r')
        self.add_edit('p')
        with self.assertRaises(rq.Refused):
            rq.adopt(self.q, 'p')

    def test_status_and_alert_name_answer_and_adopt(self):
        self.blocked_then_finished()
        data = self.q.load()
        line = rq.job_action(rq.find(data, 'a'), data, t.NOW)
        self.assertIn('`--answer "..."`', line)
        self.assertIn('`adopt a`', line)
        self.assertTrue(any('`adopt a`' in m for m in self.said), self.said)

    def test_cli_adopt(self):
        self.blocked_then_finished()
        self.assertEqual(rq.main(['--dir', str(self.state), 'adopt', 'a']), 0)
        self.assertEqual(self.jobs()['a']['status'], 'done')


class AlertsAreNotLost(Drain):
    """Continuity 3: queue alerts that fail are sent again, and a failing callback never stops the drain."""

    def test_failed_queue_alert_is_sent_by_the_next_drain(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        rq.drain(self.q, snapshot=lambda: t.snap(), notify=lambda m: False, now=t.NOW, binary='/bin/claude-fake',
                 runner=self.runner(), coord_runner=self.coord())
        self.drain()
        self.assertTrue(any('Queue empty' in m for m in self.said), self.said)

    def test_raising_callback_does_not_stop_the_drain(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        self.patch_job('a', status='running')
        rq.add_job(self.q, 'free', 'g', self.other, ready=True)
        r = rq.drain(self.q, snapshot=lambda: t.snap(), notify=mock.Mock(side_effect=OSError), now=t.NOW,
                     binary='/bin/claude-fake', runner=self.runner(), coord_runner=self.coord())
        self.assertEqual(self.jobs()['free']['status'], 'done')
        self.assertIn(('free', 'done'), r['ran'])

    def test_recovery_note_is_kept_when_the_alert_fails(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        self.patch_job('a', status='running')
        rq.drain(self.q, snapshot=lambda: t.snap(), notify=lambda m: False, now=t.NOW, binary='/bin/claude-fake',
                 runner=self.runner(), coord_runner=self.coord())
        self.drain()
        self.assertTrue(any('a was interrupted' in m for m in self.said), self.said)


class EditHandoff(c.Case):
    """Continuity 4: an edit follow-up is acknowledged only once a plan exists, and it is told about the worker."""

    def test_refused_planner_leaves_the_handoff_offered(self):
        self.add()
        self.add_edit('next', deps=['w'])
        self.finish()
        rq.drain(self.q, snapshot=lambda: t.snap(), notify=self.said.append, now=t.NOW, binary='/bin/claude-fake',
                 runner=self.reviewer(), coord_runner=self.coord(**BLOCKED))
        self.assertEqual(self.jobs()['next']['handoff']['state'], 'offered')

    def test_edit_run_gets_the_handoff_as_a_note_and_the_goal_stays_exact(self):
        self.add()
        self.add_edit('next', deps=['w'], goal='exact goal')
        self.finish()
        self.drain()
        argv = self.coord_calls[-1][0]
        self.assertEqual(argv[4], 'exact goal')
        note = argv[argv.index('--note') + 1]
        self.assertIn('direct worker w ended and reported DONE', note)
        self.assertIn('port it', note)
        self.assertEqual(self.jobs()['next']['handoff']['state'], 'acknowledged')

    def test_note_is_checked_in_the_final_argv(self):
        job = dict(id='e', goal='g', cwd=str(self.work), check=t.CHECK_ARGV if hasattr(t, 'CHECK_ARGV') else
                   rq.parse_check_argv(t.CHECK))
        argv = rq.build_coord_argv(job, note='hello')
        with self.assertRaises(rq.Refused):
            rq.verify_coord_argv(argv, job, False, note='other')
        rq.verify_coord_argv(argv, job, False, note='hello')
        with self.assertRaises(rq.Refused):
            rq.verify_coord_argv(rq.build_coord_argv(job), job, False, note='hello')


class AcceptOutcome(c.Case):
    """Continuity 5: an explicit, recorded acceptance releases the follow-ups of a failed or uncertain worker."""

    def test_accept_releases_the_review_once_and_it_is_told_the_outcome(self):
        self.add()
        self.review()
        self.finish('FAILED\n')
        self.assertEqual(self.drain()['ran'], [])
        self.assertEqual(self.drain()['ran'], [])               # stays blocked without acceptance
        rq.accept(self.q, 'w')
        self.assertEqual(self.drain()['ran'], [('review', 'done')])
        self.assertEqual(len(self.ran), 1)
        self.assertIn('direct worker w ended and reported FAILED', self.ran[0][1][2])
        w = self.jobs()['w']
        self.assertTrue(w['accepted_at'])
        self.assertFalse(w['ready'])                            # its edit hold is released too

    def test_accept_refuses_running_done_and_non_direct_jobs(self):
        self.add()
        with self.assertRaises(rq.Refused):
            rq.accept(self.q, 'w')                              # still running
        self.finish()
        self.drain()
        with self.assertRaises(rq.Refused):
            rq.accept(self.q, 'w')                              # done needs no acceptance
        self.free('r')
        with self.assertRaises(rq.Refused):
            rq.accept(self.q, 'r')

    def test_failed_worker_alert_names_accept(self):
        self.add()
        self.review()
        self.finish('BLOCKED\n')
        self.drain()
        self.assertIn('`accept w`', self.about())

    def test_cli_accept(self):
        self.add()
        self.finish('eh\n')
        self.drain()
        self.assertEqual(rq.main(['--dir', str(self.state), 'accept', 'w']), 0)
        self.assertTrue(self.jobs()['w']['accepted_at'])


class DryRunChangesNothing(Drain):
    """Continuity 6: `tick --dry-run` leaves queue.json byte-identical."""

    def assert_untouched(self):
        before = self.q.path.read_bytes()
        self.etick(dry_run=True)
        self.assertEqual(self.q.path.read_bytes(), before)

    def test_crash_recovery(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        self.patch_job('a', status='running')
        self.assert_untouched()

    def test_invalid_cwd(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        self.patch_job('a', cwd=str(self.tmp / 'gone'))
        self.assert_untouched()

    def test_adoption(self):
        self.add_edit('a')
        self.etick(coord=self.coord(status='paused', steps=[self.step(state='pending', check=None)],
                                    pause_reason='claude limit reached', next='wait for capacity'))
        self.assertEqual(self.jobs()['a']['status'], 'paused')
        st = o.load_state(self.work)
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                        created=st['created_at'])
        self.assert_untouched()


class NextJobWording(Drain):
    """L2: a job named as next that will not start is worded as what will happen."""

    def test_adoption_is_not_called_a_start(self):
        self.add_edit('a')
        self.etick(coord=self.coord(status='paused', steps=[self.step(state='pending', check=None)],
                                    pause_reason='claude limit reached', next='wait for capacity'))
        st = o.load_state(self.work)
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                        created=st['created_at'])
        _jid, line = rq.next_step(self.q.load(), t.snap(), t.NOW, rq.MIN_LEFT)
        self.assertIn('a is checked against a run finished outside the queue', line)

    def test_missing_folder_is_named(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        self.patch_job('r', cwd=str(self.tmp / 'gone'))
        _jid, line = rq.next_step(self.q.load(), t.snap(), t.NOW, rq.MIN_LEFT)
        self.assertIn('r fails: its folder is missing', line)


class AdviceForEveryFailure(Drain):
    """L3: jobs that fail on a missing folder, or become uncertain when adopted, get advice in the alert."""

    def test_missing_folder_failure_gets_advice(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        self.patch_job('r', cwd=str(self.tmp / 'gone'))
        self.drain()
        self.assertTrue(any('r blocked' in m and '`requeue r`' in m for m in self.said), self.said)

    def test_uncertain_adoption_gets_advice(self):
        self.add_edit('a')
        self.etick(coord=self.coord(status='paused', steps=[self.step(state='pending', check=None)],
                                    pause_reason='claude limit reached', next='wait for capacity'))
        st = o.load_state(self.work)
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step(check='fail')],
                        check=self.user_check(), created=st['created_at'])
        self.drain()
        self.assertTrue(any('a stalled' in m and 'pause a' in m for m in self.said), self.said)


class SettleUnderLock(Drain):
    """L4: the idle state is recomputed under the lock, so a job approved meanwhile is never called empty."""

    def test_job_approved_before_settle_is_not_reported_empty(self):
        rq.add_job(self.q, 'late', 'g', self.work)
        real = rq.idle_state

        def approve_then_idle(data, blocked, now):
            res = real(data, blocked, now)
            if res[0] == 'empty' and not rq.find(self.q.load(), 'late')['ready']:
                rq.set_field(self.q, 'late', ready=True)
            return res
        with mock.patch.object(rq, 'idle_state', side_effect=approve_then_idle):
            r = self.drain(max_jobs=0)
        self.assertNotEqual(r['state'], 'empty')
        self.assertFalse(any('Queue empty' in m and 'Next approved job: late' in m for m in self.said), self.said)


class UnapprovedPaused(Drain):
    """L5: an unapproved paused edit job is listed with an empty queue."""

    def test_paused_unapproved_edit_is_listed(self):
        self.add_edit('p')
        self.patch_job('p', status='paused', ready=False)
        r = self.drain()
        self.assertEqual(r['state'], 'empty')
        self.assertIn('not approved yet: p', r['detail'])


# ---------- Codex review of the fixes above (Jan 1, 2027) ----------

class AdoptStrict(AdoptFinishedOutside):
    """R1: adoption certifies only the run this job started, checked with the job's own check on every step."""

    def test_step_checked_with_another_command_is_not_certified(self):
        created = self.blocked_then_finished()
        step = self.step()
        step['verification']['check']['argv'] = ['true']
        self.checkpoint(self.work, 'edit a', status='done', steps=[step], check=self.user_check(), created=created)
        status, note = rq.adopt(self.q, 'a')
        self.assertEqual(status, 'uncertain')
        self.assertIn('another check', note)

    def test_step_check_that_matches_is_certified(self):
        created = self.blocked_then_finished()
        step = self.step()
        step['verification']['check']['argv'] = rq.parse_check_argv(t.CHECK)
        self.checkpoint(self.work, 'edit a', status='done', steps=[step], check=self.user_check(), created=created)
        self.assertEqual(rq.adopt(self.q, 'a')[0], 'done')

    def test_live_run_in_the_project_refuses(self):
        self.blocked_then_finished()
        d = o.run_dir(str(self.work))
        from crosstalk import locks
        lock = locks.FileLock(d / 'lock').acquire()
        self.addCleanup(lock.release)
        with self.assertRaises(rq.Refused) as e:
            rq.adopt(self.q, 'a')
        self.assertIn('holds this project', str(e.exception))


class AnswersKeepPriority(unittest.TestCase):
    """R2: the current answer always fits the prompt, and a legacy single answer is kept."""

    def test_long_note_never_pushes_out_the_current_answer(self):
        step = dict(o.new_step(1, 'b', deps=[]), answers=[dict(question='which?', answer='THE ANSWER')])
        st = dict(project='/p', goal='g', steps=[step], note='n' * o.NOTE_MAX)
        with mock.patch.object(o, 'HANDOFF_MAX', o.HANDOFF_FLOOR):
            text = o.prompt('executor', st, step)
        self.assertIn('THE ANSWER', text)

    def test_latest_planner_answer_is_kept_whole_when_older_ones_are_trimmed(self):
        answers = [dict(question='Q' * 400, answer=f'A{i}-' + 'x' * 900 + f'-END{i}') for i in range(8)]
        st = dict(project='/p', goal='g', steps=[], answers=answers)
        with mock.patch.object(o, 'HANDOFF_MAX', o.HANDOFF_FLOOR):
            text, meta = o.prompt_meta('planner', st)
        self.assertIn(answers[-1]['answer'], text)
        self.assertGreater(meta['trimmed'] + meta['omitted'], 0)

    def test_latest_step_answer_is_kept_whole(self):
        pairs = [dict(question='Q' * 300, answer=f'S{i}-' + 'y' * 990 + f'-END{i}') for i in range(6)]
        step = dict(o.new_step(1, 'b', deps=[]), answers=pairs)
        with mock.patch.object(o, 'HANDOFF_MAX', o.HANDOFF_FLOOR):
            text = o.prompt('executor', dict(project='/p', goal='g', steps=[step]), step)
        self.assertIn(pairs[-1]['answer'], text)

    def test_legacy_step_answer_is_kept(self):
        import test_orchestrate as to
        base = to.Base('run')
        base.setUp()
        self.addCleanup(base.doCleanups)
        steps = [dict(o.new_step(1, 'b', deps=[]), state='blocked', blocked='which column?', answer='old answer')]
        st = dict(version=2, project=str(Path(base.project).resolve()), goal='g', status='paused', steps=steps,
                  lead='claude', created_at=1, decisions=[], blocks={}, pause_reason='q', next='n')
        o.save_state(st)
        base.coord().take_answer(o.load_state(base.project), 'new answer')
        step = o.load_state(base.project)['steps'][0]
        self.assertEqual([a['answer'] for a in step['answers']], ['old answer', 'new answer'])


class AlertContentIsKept(Drain):
    """R3/R4: a failed alert is resent whole, at most once per drain, and notes wait for a drain that can say them."""

    def quiet(self, notify):
        return rq.drain(self.q, snapshot=lambda: t.snap(), notify=notify, now=t.NOW, binary='/bin/claude-fake',
                        runner=self.runner(), coord_runner=self.coord())

    def test_failed_completion_alert_is_resent_with_what_finished(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        self.quiet(lambda m: False)
        self.drain()
        self.assertTrue(any(m.split('): ', 1)[-1].startswith('r done') and m.startswith('Delayed alert from ')
                            for m in self.said), self.said)

    def test_a_failing_callback_is_tried_once_per_drain(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        self.patch_job('a', status='running')
        self.quiet(lambda m: False)
        tries = []
        rq.add_job(self.q, 'b', 'g', self.other, ready=True)
        self.quiet(lambda m: tries.append(m) or False)
        self.assertEqual(sum('a was interrupted' in m for m in tries), 1, tries)

    def test_notes_from_a_drain_without_callback_wait_for_one_with_it(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        self.patch_job('a', status='running')
        self.quiet(None)
        self.drain()
        self.assertTrue(any('a was interrupted' in m for m in self.said), self.said)
        self.drain()
        self.assertEqual(sum('a was interrupted' in m for m in self.said), 1, self.said)


class LockContention(Drain):
    """R5: another holder of the queue lock makes the drain `busy`, never an exception."""

    def test_locked_tick_is_busy(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        with mock.patch.object(rq, 'tick', side_effect=rq.Refused('queue is locked by another tick or edit')):
            r = self.drain()
        self.assertEqual(r['state'], 'busy')


class NoteArgv(Drain):
    """R6: the final argv is compared whole, so `--note=` forms can't override or sneak in a note."""

    def test_equals_forms_are_refused(self):
        self.add_edit()
        job = self.jobs()['e']
        with_note = rq.build_coord_argv(job, note='hello')
        for argv, note in ((with_note + ['--note=other'], 'hello'), (rq.build_coord_argv(job) + ['--note=x'], None),
                           (with_note + ['--check=true'], 'hello')):
            with self.assertRaises(rq.Refused):
                rq.verify_coord_argv(argv, job, False, note)


class HonestWording(Drain):
    """R7: routes, next-job lines and status say what will really happen; those actions need no Claude quota."""

    def finished_outside(self):
        self.add_edit('a')
        self.etick(coord=self.coord(status='paused', steps=[self.step(state='pending', check=None)],
                                    pause_reason='claude limit reached', next='wait for capacity'))
        st = o.load_state(self.work)
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                        created=st['created_at'])

    def test_missing_folder_dependent_is_not_routed_to_claude(self):
        rq.add_job(self.q, 'w0', 'g', self.work, ready=True)
        self.patch_job('w0', status='done')
        rq.add_job(self.q, 'r', 'g', self.work, deps=['w0'], ready=True)
        self.patch_job('r', cwd=str(self.tmp / 'gone'))
        lines = rq.route(self.q.load(), 'w0', t.snap(), t.NOW, rq.MIN_LEFT)
        self.assertEqual(lines, ['r blocked: its folder is missing'])

    def test_adoption_is_worded_as_a_check_in_next_step_and_status(self):
        self.finished_outside()
        data = self.q.load()
        line = rq.next_step(data, t.snap(), t.NOW, rq.MIN_LEFT)[1]
        self.assertIn('is checked against a run finished outside the queue', line)
        self.assertNotIn('verified', line)
        self.assertIn('finished outside the queue', rq.job_action(rq.find(data, 'a'), data, t.NOW))

    def test_adoption_and_missing_folder_need_no_quota(self):
        self.finished_outside()
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        self.patch_job('r', cwd=str(self.tmp / 'gone'))
        self.drain(snapshot=t.snap(h5=None))
        jobs = self.jobs()
        self.assertEqual((jobs['a']['status'], jobs['r']['status']), ('done', 'failed'))

    def test_job_limit_wording(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        r = self.drain(max_jobs=0)
        self.assertEqual((r['state'], r['detail']), ('ready', 'r is next; drain again (job limit reached)'))


class AcceptedInRetryHeader(unittest.TestCase):
    """R8: the retry header counts an accepted worker as met, like the queue does."""

    def test_accepted_dependency_is_met(self):
        import test_retry_header as rh
        case = rh.Base('run')
        case.setUp()
        self.addCleanup(case.doCleanups)
        w = case.job('w', type='direct', status='failed', accepted_at=rh.NOW - 10, ready=False)
        r = case.job(status='quota_wait', retry_after=rh.NOW + 300, deps=['w'])
        case.queue(w, r)
        self.assertEqual(case.status()['next']['task'], 'job-1')


class NoteLimit(c.Case):
    """R9: a follow-up whose handoff would be too long is refused when it is added, with a remedy that exists."""

    def test_add_refuses_an_oversized_handoff(self):
        self.add(goal='g' * 60)
        with mock.patch.object(o, 'NOTE_MAX', 100):
            with self.assertRaises(rq.Refused) as e:
                self.add_edit('next', deps=['w'])
        self.assertIn('fewer direct workers', str(e.exception))


class DryRunFiles(Drain):
    """R10: a research dry run writes no file at all."""

    def test_no_mcp_file(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        self.q.mcp.unlink(missing_ok=True)
        self.tick(dry_run=True)
        self.assertFalse(self.q.mcp.exists())



# ---------- Codex second review (Jan 1, 2027) ----------

class AutomaticAdoptionIdentity(Drain):
    """2R1/2R2: automatic adoption and ordinary completion certify only this run, checked with the job's check."""

    def paused_then(self, created_shift=0, argv=None):
        self.add_edit('a')
        self.etick(coord=self.coord(status='paused', steps=[self.step(state='pending', check=None)],
                                    pause_reason='claude limit reached', next='wait for capacity'))
        st = o.load_state(self.work)
        step = self.step()
        if argv is not None:
            step['verification']['check']['argv'] = argv
        self.checkpoint(self.work, 'edit a', status='done', steps=[step], check=self.user_check(),
                        created=st['created_at'] + created_shift)

    def test_replacement_run_with_the_same_goal_is_not_adopted(self):
        self.paused_then(created_shift=5)
        self.etick()
        self.assertNotEqual(self.jobs()['a']['status'], 'done')

    def test_automatic_adoption_needs_the_jobs_own_check(self):
        self.paused_then(argv=['true'])
        self.etick()
        self.assertEqual(self.jobs()['a']['status'], 'uncertain')

    def test_ordinary_completion_needs_the_jobs_own_check_on_every_step(self):
        self.add_edit('b')
        mixed = self.step()
        mixed['verification']['check']['argv'] = ['true']
        self.etick(coord=self.coord(steps=[self.step(), mixed]))
        self.assertEqual(self.jobs()['b']['status'], 'uncertain')


class StepRecordsItsCheck(unittest.TestCase):
    """2R2: the coordinator's real check path saves the command each write step passed."""

    def test_finish_check_records_argv(self):
        import test_unclear_check as uc
        case = uc._Fixture('run')
        case.setUp()
        self.addCleanup(case.doCleanups)
        self.assertEqual(case.coord().start('goal', check=case.cmd), 0, case.lines)
        want = o.parse_check(case.cmd)['argv']
        for s in case.state()['steps']:
            if s.get('kind', 'write') == 'write':
                self.assertEqual(s['verification']['check']['argv'], want)


class Outbox(Drain):
    """2R4/2R5: every alert is saved with the change it reports, sent under the queue lock, once per drain."""

    def quiet(self, notify, **kw):
        return rq.drain(self.q, snapshot=lambda: t.snap(), notify=notify, now=t.NOW, binary='/bin/claude-fake',
                        runner=self.runner(), coord_runner=self.coord(), **kw)

    def test_fresh_recovery_note_is_tried_once_in_the_drain_that_made_it(self):
        rq.add_job(self.q, 'a', 'g', self.work, ready=True)
        self.patch_job('a', status='running')
        rq.add_job(self.q, 'b', 'g', self.other, ready=True)
        tries = []
        self.quiet(lambda m: tries.append(m) or False)
        self.assertEqual(sum('a was interrupted' in m for m in tries), 1, tries)

    def test_alert_is_saved_with_the_state_it_reports(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        seen = []

        def notify(m):
            seen.append([e['text'] for e in self.q.load().get('outbox') or []])
            return True
        self.quiet(notify)
        self.assertTrue(seen and any(m.startswith('r done') for m in seen[-1]), seen)
        self.assertEqual(self.q.load().get('outbox'), [])

    def test_undelivered_alert_stops_after_the_limit_and_is_listed(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        for _ in range(rq.NOTICE_TRIES):
            self.quiet(lambda m: False)
        data = self.q.load()
        self.assertEqual(data.get('outbox'), [])
        self.assertTrue(any(m.startswith('r done') for m in data['undelivered']))
        lines = []
        rq.print_status(self.q, out=lines.append, now=t.NOW)
        self.assertTrue(any('could not be delivered' in ln for ln in lines), lines)

    def test_old_unsent_list_is_delivered(self):
        data = self.q.load()
        data['unsent'] = ['legacy note']
        self.q.save(data)
        self.drain()
        self.assertIn('legacy note', self.said)
        self.assertNotIn('unsent', self.q.load())


class StrictNoteIsRedacted(Drain):
    """2R6: a strict-check diagnostic never shows step titles in an alert."""

    def test_title_is_not_in_the_alert(self):
        self.add_edit('b')
        mixed = dict(self.step(), title='PRIVATE-TITLE')
        mixed['verification']['check']['argv'] = ['true']
        self.drain(coord=self.coord(steps=[mixed]))
        self.assertEqual(self.jobs()['b']['status'], 'uncertain')
        self.assertTrue(self.said)
        self.assertFalse(any('PRIVATE-TITLE' in m for m in self.said), self.said)


class SpinLimit(Drain):
    """2R7: once the recheck limit is used up, a startable job is reported as ready, never as empty."""

    def test_limit_reports_ready(self):
        rq.add_job(self.q, 'late', 'g', self.work)
        real_peek = rq.peek
        calls = []

        def peek(data, now):
            calls.append(1)
            job, blocked = real_peek(data, now)
            if len(calls) == 1:          # the loop's own peek sees nothing
                return None, blocked
            return rq.find(data, 'late') if rq.find(data, 'late')['ready'] else None, blocked
        rq.set_field(self.q, 'late', ready=True)
        with mock.patch.object(rq, 'peek', side_effect=peek), mock.patch.object(rq, 'RECHECK_SPINS', 0):
            r = self.drain()
        self.assertEqual(r['state'], 'ready')
        self.assertIn('late is next', r['detail'])


# ---------- Codex third review (Jan 1, 2027) ----------

class ResumeExactRun(Drain):
    """3R1: a queue resume names the exact run; the coordinator refuses another one under its project lock."""

    def paused(self):
        self.add_edit('a')
        self.etick(coord=self.coord(status='paused', steps=[self.step(state='pending', check=None)],
                                    pause_reason='claude limit reached', next='wait for capacity'))
        return self.jobs()['a']

    def test_resume_argv_carries_the_run_identity(self):
        job = self.paused()
        argv = rq.build_coord_argv(job, resume=True)
        self.assertEqual(float(argv[argv.index('--expect-run') + 1]), job['run_created_at'])
        with self.assertRaises(rq.Refused):
            rq.verify_coord_argv(argv[:-1] + ['1.0'], job, True)

    def test_replacement_checkpoint_after_preflight_is_not_certified(self):
        job = self.paused()

        def replaced(argv, cwd, t):
            self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                            created=job['run_created_at'] + 5)
            return {'code': 1, 'out': '', 'err': 'crosstalk: refused', 'timeout': False, 'error': None}
        self.etick(coord=replaced)
        self.assertEqual(self.jobs()['a']['status'], 'uncertain')
        self.assertEqual(self.jobs()['a']['run_created_at'], job['run_created_at'])

    def test_coordinator_refuses_an_unexpected_run(self):
        import test_orchestrate as to
        base = to.Base('run')
        base.setUp()
        self.addCleanup(base.doCleanups)
        o.save_state(dict(version=2, project=str(Path(base.project).resolve()), goal='g', status='paused', steps=[],
                          lead='claude', created_at=100.5, decisions=[], blocks={}, pause_reason='q', next='n'))
        with self.assertRaises(o.Refused) as e:
            base.coord().resume(expect_run=99.0)
        self.assertIn('not the run', str(e.exception))
        self.assertEqual(o.load_state(base.project)['status'], 'paused')


class CompletionEventsAreDurable(Drain):
    """3R2: a finished job is announced even when the drain that ran it died before settling."""

    def test_result_saved_by_a_tick_is_announced_by_the_next_drain(self):
        self.drain()                                          # records `Queue empty`
        self.said.clear()
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        self.tick()                                           # a drain that died right after its tick
        self.drain()
        self.assertTrue(any(m.startswith('r done') for m in self.said), self.said)
        self.drain()
        self.assertEqual(sum(m.startswith('r done') for m in self.said), 1, self.said)

    def test_failure_advice_survives_too(self):
        self.drain()
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        self.patch_job('r', cwd=str(self.tmp / 'gone'))
        self.tick()
        self.drain()
        self.assertTrue(any('r failed' in m and '`requeue r`' in m for m in self.said), self.said)


class ExhaustedAlert(Drain):
    """3R3: the third failed attempt moves the alert to `undelivered` at once."""

    def test_after_exactly_the_limit(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        for _ in range(rq.NOTICE_TRIES):
            rq.drain(self.q, snapshot=lambda: t.snap(), notify=lambda m: False, now=t.NOW,
                     binary='/bin/claude-fake', runner=self.runner(), coord_runner=self.coord())
        data = self.q.load()
        self.assertEqual(data.get('outbox'), [])
        self.assertTrue(any(m.startswith('r done') for m in data['undelivered']))


class AutomaticAdoptionHandoff(c.Case):
    """3R4: a handoff is acknowledged when its job is adopted automatically with a planned run."""

    def test_acknowledged(self):
        self.add()
        self.add_edit('next', deps=['w'])
        self.finish()
        rq.drain(self.q, snapshot=lambda: t.snap(), notify=self.said.append, now=t.NOW, binary='/bin/claude-fake',
                 runner=self.reviewer(), coord_runner=self.coord(status='paused', steps=[],
                                                                  pause_reason='claude limit reached',
                                                                  next='wait for capacity'))
        job = self.jobs()['next']
        self.assertEqual((job['status'], job['handoff']['state']), ('paused', 'offered'))
        self.checkpoint(self.work, 'edit next', status='done', steps=[self.step()], check=self.user_check(),
                        created=job['run_created_at'])
        self.drain()
        job = self.jobs()['next']
        self.assertEqual((job['status'], job['handoff']['state']), ('done', 'acknowledged'))


class PeekOrder(Drain):
    """3R5: drain selection checks the folder before edit preflight, like a tick."""

    def test_missing_folder_edit_job_fails_instead_of_blocking(self):
        self.add_edit('e')
        self.patch_job('e', cwd=str(self.tmp / 'gone'))
        self.trust(self.other)                                # preflight would also refuse it
        self.drain()
        self.assertEqual(self.jobs()['e']['status'], 'failed')


class DryRunKeepsTheFolder(Drain):
    """10: a dry run doesn't change the queue folder's permissions."""

    def test_mode_unchanged(self):
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        self.q.dir.chmod(0o755)
        self.addCleanup(self.q.dir.chmod, 0o700)
        self.tick(dry_run=True)
        self.assertEqual(self.q.dir.stat().st_mode & 0o777, 0o755)



# ---------- Codex fourth review (Jan 1, 2027) ----------

class ConcurrentResume(unittest.TestCase):
    """4R1: a resume whose checkpoint changed while it waited for the project lock refuses, keeping that change."""

    def test_changed_checkpoint_is_not_overwritten(self):
        import test_orchestrate as to
        base = to.Base('run')
        base.setUp()
        self.addCleanup(base.doCleanups)
        project = str(Path(base.project).resolve())
        o.save_state(dict(version=2, project=project, goal='g', status='paused', steps=[], lead='claude',
                          created_at=100.5, decisions=[], blocks={}, pause_reason='q', next='n'))
        real_enter = o.Lock.__enter__

        def other_resume_first(lock):
            st = o.load_state(project)
            st['answers'] = [dict(question='q', answer='from the other resume')]
            o.save_state(st)
            return real_enter(lock)
        with mock.patch.object(o.Lock, '__enter__', other_resume_first):
            with self.assertRaises(o.Refused) as e:
                base.coord().resume(answer='mine')
        self.assertIn('changed while waiting', str(e.exception))
        self.assertEqual(o.load_state(project)['answers'][0]['answer'], 'from the other resume')


class FreshLaunchToken(Drain):
    """4R2: a fresh edit launch is matched to its checkpoint by a token, never by goal and time."""

    def test_launch_carries_a_token_saved_before_it_starts(self):
        self.add_edit('a')
        self.etick()
        argv, _cwd, _states = self.coord_calls[-1]
        token = argv[argv.index('--run-token') + 1]
        self.assertEqual(self.jobs()['a']['run_token'], token)
        self.assertEqual(self.jobs()['a']['status'], 'done')

    def test_another_run_with_the_same_goal_is_not_certified(self):
        self.add_edit('a')

        def other(argv, cwd, t):
            self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                            run_token='someone-else')
            return {'code': 1, 'out': '', 'err': 'crosstalk: refused', 'timeout': False, 'error': None}
        self.etick(coord=other)
        self.assertEqual(self.jobs()['a']['status'], 'failed')
        self.assertNotIn('run_created_at', self.jobs()['a'])

    def test_token_is_checked_in_the_final_argv(self):
        self.add_edit('a')
        job = dict(self.jobs()['a'], run_token='t1')
        argv = rq.build_coord_argv(job)
        with self.assertRaises(rq.Refused):
            rq.verify_coord_argv(argv[:-1] + ['t2'], job, False)

    def test_coordinator_saves_the_token(self):
        import test_orchestrate as to
        base = to.Base('run')
        base.setUp()
        self.addCleanup(base.doCleanups)
        base.scenario({'planner': [{'out': 'BLOCKED: which?'}]})
        base.coord().start('g', lead='claude', direct=True, run_token='tok-1')
        self.assertEqual(o.load_state(base.project)['run_token'], 'tok-1')


class RejectedAdoptionIsSaid(Drain):
    """4R3: a tick says when an automatic adoption was rejected and exits unsuccessfully."""

    def test_cli_output_and_exit(self):
        self.add_edit('a')
        self.etick(coord=self.coord(status='paused', steps=[self.step(state='pending', check=None)],
                                    pause_reason='claude limit reached', next='wait for capacity'))
        st = o.load_state(self.work)
        step = self.step()
        step['verification']['check']['argv'] = ['true']
        self.checkpoint(self.work, 'edit a', status='done', steps=[step], check=self.user_check(),
                        created=st['created_at'], run_token=st.get('run_token'))
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(rq, 'read_snapshot', lambda: t.snap()):
            code = rq.main(['--dir', str(self.state), 'tick'])
        self.assertNotEqual(code, 0)
        self.assertIn('not adopted: a', buf.getvalue())
        self.assertFalse(any(ln.startswith('adopted: a') for ln in buf.getvalue().splitlines()))


class AcceptedBeforeDelivery(c.Case):
    """4R4: a direct-worker alert sent after `accept` says the follow-ups are released."""

    def test_delayed_alert_matches_the_acceptance(self):
        self.add()
        self.review(ready=False)
        self.finish('FAILED\n')
        self.drain(notify=lambda m: False)
        rq.accept(self.q, 'w')
        self.drain()
        text = self.about()
        self.assertIn('You accepted this outcome; review may run', text)
        self.assertNotIn('`accept w` records', text)


class DirectNoticeExhaustion(c.Case):
    """4R5: the final failed try of a direct-worker alert marks it undelivered at once."""

    def test_after_exactly_the_limit(self):
        self.add()
        self.finish()
        for _ in range(rq.NOTICE_TRIES):
            self.drain(notify=lambda m: False)
        self.assertEqual(self.jobs()['w']['notice'], 'undelivered')



# ---------- Codex fifth review (Jan 1, 2027) ----------

def orch_base(test):
    import test_orchestrate as to
    base = to.Base('run')
    base.setUp()
    test.addCleanup(base.doCleanups)
    return base, str(Path(base.project).resolve())


class WakeBookkeeping(unittest.TestCase):
    """5R1: arming a wake never overwrites a checkpoint another resume changed meanwhile."""

    def paused(self, project):
        st = dict(version=2, project=project, goal='g', status='paused', steps=[], lead='claude', created_at=7.5,
                  decisions=[], blocks={}, pause_reason='claude limit reached', next='wait', wake=True)
        o.save_state(st)
        return o.load_state(project)

    def test_changed_checkpoint_is_kept_and_no_wake_is_armed(self):
        base, project = orch_base(self)
        st = self.paused(project)
        newer = dict(st, answers=[dict(question='q', answer='newer')])
        o.save_state(newer)
        coord = base.coord()
        coord.wake_fn = lambda *a: self.fail('armed a wake for a changed checkpoint')
        self.assertFalse(coord.arm_wake(st))
        self.assertEqual(o.load_state(project)['answers'][0]['answer'], 'newer')

    def test_failed_arm_cleanup_keeps_a_newer_checkpoint(self):
        base, project = orch_base(self)
        st = self.paused(project)
        coord = base.coord()
        from crosstalk import wake as wk

        def arm_fails(project_, at):
            cur = o.load_state(project)
            o.save_state(dict(cur, answers=[dict(question='q', answer='during arm')]))
            return 1
        coord.wake_fn = arm_fails
        with mock.patch.object(wk, 'check_checkpoint', lambda p: None):
            self.assertFalse(coord.arm_wake(st))
        self.assertEqual(o.load_state(project)['answers'][0]['answer'], 'during arm')


class FreshStartRechecks(unittest.TestCase):
    """5R2: a fresh run refuses when an unfinished checkpoint appeared while it waited for the lock."""

    def test_intervening_run_is_kept(self):
        base, project = orch_base(self)
        base.scenario({'planner': [{'out': 'BLOCKED: which?'}]})
        real_enter = o.Lock.__enter__

        def other_run_first(lock):
            o.save_state(dict(version=2, project=project, goal='other', status='paused', steps=[], lead='claude',
                              created_at=3.0, decisions=[], blocks={}, pause_reason='q', next='n',
                              answers=[dict(question='q', answer='keep me')]))
            return real_enter(lock)
        with mock.patch.object(o.Lock, '__enter__', other_run_first):
            with self.assertRaises(o.Refused) as e:
                base.coord().start('mine', lead='claude', direct=True)
        self.assertIn('changed while waiting', str(e.exception))
        self.assertEqual(o.load_state(project)['answers'][0]['answer'], 'keep me')


class TokenRecovery(Drain):
    """5R3: a job that died before recording its run can adopt it by its exact launch token."""

    def test_adopt_by_token(self):
        self.add_edit('a')
        self.patch_job('a', status='uncertain', run_token='tok-9', note='found running at next tick; result unknown')
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                        run_token='tok-9')
        calls = len(self.coord_calls)
        self.assertEqual(rq.adopt(self.q, 'a')[0], 'done')
        self.assertEqual(self.jobs()['a']['run_created_at'], o.load_state(self.work)['created_at'])
        self.assertEqual(len(self.coord_calls), calls)

    def test_other_token_is_refused(self):
        self.add_edit('a')
        self.patch_job('a', status='uncertain', run_token='tok-9')
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                        run_token='tok-8')
        with self.assertRaises(rq.Refused):
            rq.adopt(self.q, 'a')


class DelayedAlertsSaySo(c.Case):
    """5R4: an alert sent by a later drain is marked as delayed, so stale advice is not read as current."""

    def test_marked(self):
        self.add()
        self.review(ready=False)
        self.finish('FAILED\n')
        self.drain(notify=lambda m: False)
        rq.accept(self.q, 'w')
        self.drain()
        queue_alerts = [m for m in self.said if 'Queue ' in m and not m.startswith('w ')]
        self.assertTrue(queue_alerts, self.said)
        self.assertTrue(all(m.startswith('Delayed alert from ') for m in queue_alerts if 'blocked' in m), self.said)


class DrainExitStatus(Drain):
    """5R5: the drain CLI exits 1 after a rejected automatic adoption."""

    def test_exit(self):
        self.add_edit('a')
        self.etick(coord=self.coord(status='paused', steps=[self.step(state='pending', check=None)],
                                    pause_reason='claude limit reached', next='wait for capacity'))
        st = o.load_state(self.work)
        step = self.step()
        step['verification']['check']['argv'] = ['true']
        self.checkpoint(self.work, 'edit a', status='done', steps=[step], check=self.user_check(),
                        created=st['created_at'], run_token=st.get('run_token'))
        import contextlib
        import io
        with contextlib.redirect_stdout(io.StringIO()), mock.patch.object(rq, 'read_snapshot', lambda: t.snap()):
            code = rq.main(['--dir', str(self.state), 'drain'])
        self.assertEqual(code, 1)


class DryRunWording(Drain):
    """5R6: a dry run says what it would do, not what it did."""

    def test_would_adopt_and_would_fail(self):
        self.add_edit('a')
        self.etick(coord=self.coord(status='paused', steps=[self.step(state='pending', check=None)],
                                    pause_reason='claude limit reached', next='wait for capacity'))
        st = o.load_state(self.work)
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                        created=st['created_at'], run_token=st.get('run_token'))
        rq.add_job(self.q, 'r', 'g', self.work, ready=True)
        self.patch_job('r', cwd=str(self.tmp / 'gone'))
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), mock.patch.object(rq, 'read_snapshot', lambda: t.snap()):
            rq.main(['--dir', str(self.state), 'tick', '--dry-run'])
        out = buf.getvalue()
        self.assertIn('would adopt: a', out)
        self.assertNotIn('\nadopted: a', '\n' + out)
        self.assertEqual(self.jobs()['a']['status'], 'paused')



# ---------- Codex sixth review (Jan 1, 2027) ----------

class AdoptionSupersedesEvent(Drain):
    """6R1: an unannounced `uncertain` end is replaced by the verified outcome of a later `adopt`."""

    def test_alert_names_only_the_current_outcome(self):
        self.add_edit('a')
        self.etick(coord=self.coord(status='paused', steps=[self.step(state='pending', check=None)],
                                    pause_reason='BLOCKED: which file?', next='answer it', code=2))
        self.assertIn(self.jobs()['a']['status'], ('uncertain', 'failed'))
        st = o.load_state(self.work)
        self.checkpoint(self.work, 'edit a', status='done', steps=[self.step()], check=self.user_check(),
                        created=st['created_at'], run_token=st.get('run_token'))
        self.assertEqual(rq.adopt(self.q, 'a')[0], 'done')
        self.drain()
        text = ' | '.join(self.said)
        self.assertIn('a done', text)
        self.assertNotIn('a uncertain', text)
        self.assertNotIn('a failed', text)


if __name__ == '__main__':
    unittest.main()
