"""Goals, answers and step instructions reach the agents whole, or are refused before anything starts.
Regression for stall #8: the checkpoint held a 3.8k goal, every prompt carried its first 2000 characters."""
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_orchestrate as t  # noqa: E402
import test_ready_queue as trq  # noqa: E402
from test_orchestrate import o  # noqa: E402

ROLES = ('planner', 'transfer', 'researcher', 'executor', 'reviewer')


def long_goal(n):
    head, tail = 'Build it.\n\n1. first rule\n2. `a -> b` rule\n', '\nLAST RULE: keep the tail'
    return head + 'x' * (n - len(head) - len(tail)) + tail


class WholeGoal(unittest.TestCase):
    def test_every_role_gets_the_whole_goal_with_its_line_breaks(self):
        step = o.new_step(1, 'do it')
        for n in (2001, trq.rq.GOAL_MAX, o.GOAL_MAX):
            goal = long_goal(n)
            st = dict(project='/p', goal=goal, steps=[step])
            for role in ROLES:
                with self.subTest(n=n, role=role):
                    text = o.prompt(role, st, None if role in ('planner', 'transfer') else step)
                    self.assertIn(f'Goal: {goal}\n', text)

    def test_a_goal_the_queue_accepts_is_accepted_by_the_coordinator(self):
        self.assertLessEqual(trq.rq.GOAL_MAX, o.GOAL_MAX)

    def test_long_step_instructions_are_whole_or_the_plan_is_refused(self):
        def plan(n):
            return json.dumps({'steps': [{'title': 'a', 'instructions': 'line one\n' + 'i' * (n - 13) + 'TAIL'}]})
        steps, err = o.parse_plan(plan(o.INSTRUCTIONS_MAX))
        self.assertIsNone(err)
        self.assertEqual(len(steps[0]['instructions']), o.INSTRUCTIONS_MAX)
        self.assertTrue(steps[0]['instructions'].endswith('TAIL'))
        self.assertIn('line one\n', o.prompt('executor', dict(project='/p', goal='g', steps=steps), steps[0]))
        steps, err = o.parse_plan(plan(o.INSTRUCTIONS_MAX + 1))
        self.assertIsNone(steps)
        self.assertIn(f'limit is {o.INSTRUCTIONS_MAX}', err)


class RefusedBeforeStart(t.Base):
    def coordinator(self):
        return o.Coordinator(self.project, out=lambda s: None, snap_fn=lambda: self.fail('went past the size check'))

    def test_oversized_goal_starts_nothing(self):
        for dry in (True, False):
            with self.assertRaises(o.Refused) as e:
                self.coordinator().start('g' * (o.GOAL_MAX + 1), lead='claude', dry=dry)
            self.assertIn(str(o.GOAL_MAX), str(e.exception))
        self.assertIsNone(o.load_state(self.project))

    def test_oversized_answer_changes_nothing(self):
        st = dict(version=2, project=str(Path(self.project).resolve()), goal='g', status='paused', steps=[],
                  lead='claude', created_at=1, decisions=[], blocks={}, pause_reason='q', next='n')
        o.save_state(st)
        before = o.load_state(self.project)
        with self.assertRaises(o.Refused):
            self.coordinator().resume(answer='a' * (o.ANSWER_MAX + 1))
        self.assertEqual(o.load_state(self.project), before)

    def test_answer_to_a_blocked_planner_reaches_the_next_planner(self):
        self.scenario({'planner': [{'out': 'BLOCKED: which database?'}, {'out': 'BLOCKED: which version?'},
                                   {'out': t.PLAN}],
                       'reviewer': [{'out': 'VERDICT: pass\nNOTES: ok'}]})
        self.assertEqual(self.coord().start('build it', lead='claude', direct=True), 2)
        self.assertEqual(self.coord().resume(answer='use sqlite\nversion 3'), 2)
        self.assertEqual(o.load_state(self.project)['answers'][0]['answer'], 'use sqlite\nversion 3')  # kept
        prompts = [c['text'] for c in self.calls(role='planner')]
        self.assertNotIn('use sqlite', prompts[0])
        self.assertIn('use sqlite\nversion 3\n', prompts[1])

    def test_a_second_planner_answer_keeps_the_first_and_both_questions(self):
        self.scenario({'planner': [{'out': 'BLOCKED: which database?'}, {'out': 'BLOCKED: which version?'},
                                   {'out': t.PLAN}],
                       'reviewer': [{'out': 'VERDICT: pass\nNOTES: ok'}]})
        self.assertEqual(self.coord().start('build it', lead='claude', direct=True), 2)
        self.assertEqual(self.coord().resume(answer='use sqlite'), 2)
        self.coord().resume(answer='version 3')
        prompts = [c['text'] for c in self.calls(role='planner')]
        for text in ('which database?', 'use sqlite', 'which version?', 'version 3'):
            self.assertIn(text, prompts[2])
        self.assertLess(prompts[2].index('use sqlite'), prompts[2].index('version 3'))
        answers = o.load_state(self.project)['answers']
        self.assertEqual([a['answer'] for a in answers], ['use sqlite', 'version 3'])

    def test_a_second_step_answer_keeps_the_first(self):
        steps = [dict(o.new_step(1, 'b', deps=[]), state='blocked', blocked='which table?')]
        o.save_state(dict(version=2, project=str(Path(self.project).resolve()), goal='g', status='paused', steps=steps,
                          lead='claude', preferred='claude', direct=True, parallel=False, created_at=1, decisions=[],
                          blocks={}, transfers=0, running={}, owner=None, pause_reason='q', next='n'))
        self.coord().take_answer(o.load_state(self.project), 'users')
        st = o.load_state(self.project)
        st['steps'][0].update(state='blocked', blocked='which column?')
        self.coord().take_answer(st, 'email')
        step = o.load_state(self.project)['steps'][0]
        text = o.prompt('executor', o.load_state(self.project), step)
        for part in ('which table?', 'users', 'which column?', 'email'):
            self.assertIn(part, text)

    def test_planner_pause_names_answer(self):
        self.scenario({'planner': [{'out': 'BLOCKED: which database?'}]})
        self.coord().start('build it', lead='claude', direct=True)
        self.assertIn('crosstalk resume --answer', o.load_state(self.project)['next'])

    def test_run_note_reaches_every_prompt_and_the_goal_is_unchanged(self):
        self.scenario({'planner': [{'out': t.PLAN}], 'reviewer': [{'out': 'VERDICT: pass\nNOTES: ok'}]})
        self.coord().start('build it', lead='claude', direct=True, note='Handoff: worker w reported DONE')
        st = o.load_state(self.project)
        self.assertEqual((st['goal'], st['note']), ('build it', 'Handoff: worker w reported DONE'))
        self.assertIn('Handoff: worker w reported DONE', self.calls(role='planner')[0]['text'])
        with self.assertRaises(o.Refused):
            self.coordinator().start('g', lead='claude', note='n' * (o.NOTE_MAX + 1))

    def test_answer_survives_a_pause_on_an_earlier_interrupted_step(self):
        steps = [dict(o.new_step(1, 'a', deps=[]), state='interrupted'),
                 dict(o.new_step(2, 'b', deps=[]), state='blocked', blocked='which?')]
        o.save_state(dict(version=2, project=str(Path(self.project).resolve()), goal='g', status='paused', steps=steps,
                          lead='claude', preferred='claude', direct=True, parallel=False, created_at=1, decisions=[],
                          blocks={}, transfers=0, running={}, owner=None, pause_reason='q', next='n'))
        self.assertEqual(self.coord().resume(answer='the second'), 2)
        self.assertEqual(o.load_state(self.project)['steps'][1]['answer'], 'the second')


if __name__ == '__main__':
    unittest.main()
