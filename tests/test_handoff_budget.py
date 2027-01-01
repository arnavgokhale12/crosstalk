"""Bounded handoff for coordinated calls (M8): prompt budget, per-call size records, input tokens only when the
provider reports them, and no repeated work after a crash. Fake CLIs only; no real agent, network or quota."""
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_orchestrate as t  # noqa: E402
from test_orchestrate import o  # noqa: E402
import test_return as tr  # noqa: E402
import test_structured as ts  # noqa: E402

STEP_ROLES = ('researcher', 'executor', 'reviewer')
LEAD_ROLES = ('planner', 'transfer')
FIELDS = {'step', 'kind', 'agent', 'role', 'at', 'prompt_chars', 'handoff_chars', 'budget', 'trimmed', 'omitted',
          'input_tokens', 'token_source'}


def old_prompt(role, st, step=None, extra=''):
    """The prompt builder as it was before the budget, with the goal whole: the reference for prompts that fit."""
    lines = [f'[crosstalk run] ROLE: {role}', f'Project: {st["project"]}', f'Goal: {st["goal"]}',
             f'Your role: {o.ROLE_TEXT[role].format(n=o.MAX_STEPS)}', o.RULES]
    if not step and st['steps']:
        lines.append('Plan so far:')
        for i, s in enumerate(st['steps'], 1):
            done = f' - {s["summary"]}' if s.get('summary') else ''
            lines.append(f'  {s.get("id", i)}. [{s["state"]}] ({s.get("kind", "write")}) {s["title"]}{o.clip(done, 300)}')
    if st.get('note'):
        lines.append(f'User note: {st["note"]}')
    if step:
        lines += [f'Current step: {step["title"]} ({step["size"]})', f'Instructions: {step["instructions"]}']
        byid = {s.get('id'): s for s in st['steps']}
        deps = [byid[d] for d in step.get('deps', []) if d in byid]
        if deps:
            lines.append('Results of the steps this one depends on:')
            for d in deps:
                lines.append(f'  [step {d["id"]}: {d["title"]}] {d.get("result") or d.get("summary") or "(no report)"}')
        if step.get('answer'):
            lines.append(f'Answer to your earlier BLOCKED question: {step["answer"]}')
        if role == 'executor' and st.get('check'):
            lines.append(f'After your reply, crosstalk runs the check the user selected: {o.check_text(st["check"])}. '
                         'The step completes only if it passes.')
    if extra:
        lines.append(extra)
    return '\n'.join(lines) + '\n'


def state(results, summary='did it', note='', answer='', instructions='implement the thing', goal='ship'):
    """A run whose last step depends on one finished research step per entry in `results`."""
    steps = [dict(o.new_step(i, f'research {i}', kind='read', deps=[]), state='done', result=r, summary=summary)
             for i, r in enumerate(results, 1)]
    cur = o.new_step(len(steps) + 1, 'build it', instructions=instructions, deps=[s['id'] for s in steps])
    cur['answer'] = answer
    return dict(project='/p', goal=goal, steps=steps + [cur], note=note,
                check={'source': 'user --check', 'argv': ['python3', '-m', 'pytest'], 'timeout': 600}), cur


def budget(n):
    return mock.patch.object(o, 'HANDOFF_MAX', n)


class Budget(unittest.TestCase):
    def build(self, role, st, cur, extra=''):
        return o.prompt_meta(role, st, cur if role in STEP_ROLES else None, extra)

    def fixed(self, role, st, cur):
        """The same prompt without any variable part, from the old builder."""
        bare = dict(st, note='', steps=[])      # the newest answer is fixed text too: never trimmed or counted
        return old_prompt(role, bare, dict(cur, deps=[]) if role in STEP_ROLES else None)

    def test_within_budget_equals_the_old_prompt(self):
        multi = 'Reason: low.\nHandoff:  two  spaces\n\n  indented line\n' + 'e' * 3500
        cases = {'plain': state([]), 'skewed deps': state(['L' * 6000, 'short', '', 'x']),
                 'all fields': state(['r' * 1500, 'b'], note='N' * 1000, answer='A' * 1000)}
        for name, (st, cur) in cases.items():
            for role in STEP_ROLES + LEAD_ROLES:
                for extra in ('', 'one line', multi):
                    with self.subTest(case=name, role=role, extra=extra[:8]):
                        text, meta = self.build(role, st, cur, extra)
                        self.assertEqual(text, old_prompt(role, st, cur if role in STEP_ROLES else None, extra))
                        self.assertEqual((meta['trimmed'], meta['omitted']), (0, 0))
                        self.assertEqual(meta['prompt_chars'], len(text))
                        self.assertEqual(meta['handoff_chars'], len(text) - len(self.fixed(role, st, cur)))
        with_no_steps = dict(project='/p', goal='g', steps=[])
        self.assertEqual(o.prompt('planner', with_no_steps), old_prompt('planner', with_no_steps))

    def test_exact_boundary(self):
        st, cur = state(['r' * 1500] * 3, note='n' * 500)
        need = o.prompt_meta('executor', st, cur)[1]['handoff_chars']
        with budget(need):
            self.assertEqual(o.prompt('executor', st, cur), old_prompt('executor', st, cur))
        with budget(need - 1):
            text, meta = o.prompt_meta('executor', st, cur)
        self.assertGreater(meta['trimmed'], 0)
        self.assertLessEqual(meta['handoff_chars'], need - 1)

    def test_max_size_fields_stay_bounded_and_fixed_text_is_whole(self):
        st, cur = state(['r' * o.RESULT_LEN] * 7, summary='s' * o.SUMMARY_LEN, note='N' * 1000, answer='A' * 1000,
                        instructions='I' * 1500, goal='G' * 2000)
        for s in st['steps']:
            s['title'] = 'T' * 120
        extra = 'Reason: x.\n' + '\n'.join('Handoff: ' + 'h' * 3300 for _ in range(8))
        for size in (o.HANDOFF_FLOOR, 12000):
            for role in STEP_ROLES + LEAD_ROLES:
                with self.subTest(size=size, role=role), budget(size):
                    text, meta = self.build(role, st, cur, extra)
                    variable = len(text) - len(self.fixed(role, st, cur))
                    self.assertEqual(meta['handoff_chars'], variable)
                    self.assertLessEqual(variable, size)
                    for line in self.fixed(role, st, cur).splitlines():
                        self.assertIn(line + '\n', text)
                    self.assertIn('User note: ' + 'N' * 1000 + '\n', text)
                    if role in STEP_ROLES:
                        self.assertIn('BLOCKED question: ' + 'A' * 1000 + '\n', text)
                    self.assertTrue(text.endswith(f'Note: this handoff was kept within {size} characters: '
                                                  f'{meta["trimmed"]} item(s) shortened, {meta["omitted"]} left out. '
                                                  'Inspect the project for details you need instead of guessing.\n'))

    def test_short_items_stay_whole_and_long_ones_share_the_rest(self):
        st, cur = state(['L' * 5000, 'short one', 'M' * 5000, 'short two'])
        with budget(3000):
            text, meta = o.prompt_meta('executor', st, cur)
        self.assertEqual((meta['trimmed'], meta['omitted']), (2, 0))
        self.assertIn('[step 2: research 2] short one\n', text)
        self.assertIn('[step 4: research 4] short two\n', text)
        self.assertLessEqual(abs(text.count('L') - text.count('M')), 5)
        self.assertGreater(meta['handoff_chars'], 2900)              # the budget is used, not wasted

    def test_claim_order_and_section_order(self):
        st, cur = state(['D' * 1500] * 2)
        with budget(3000):
            text, meta = o.prompt_meta('executor', st, cur, 'Review notes to address: ' + 'E' * 2000)
            self.assertIn('E' * 2000, text)                          # extra claims before dependency reports
            self.assertNotIn('D' * 1500, text)
            lead, m2 = o.prompt_meta('transfer', dict(st, steps=[dict(s, summary='P' * 400) for s in st['steps']]),
                                     extra='E' * 2700)
        self.assertGreater(meta['trimmed'] + meta['omitted'], 0)
        marks = ('Goal:', 'Current step:', 'Instructions:', 'Results of the steps', 'After your reply',
                 'Review notes', 'Note: this handoff')
        at = [text.index('\n' + m) for m in marks]
        self.assertEqual(at, sorted(at))
        self.assertIn('E' * 2700, lead)                              # extra claims before the plan
        self.assertEqual(m2['omitted'], 3)
        self.assertNotIn('Plan so far:', lead)                       # no label without items

    def test_trimmed_extra_keeps_its_lines(self):
        st, _ = state([])
        with budget(3000):
            text, _ = o.prompt_meta('transfer', st, extra='Reason: r.\n' + 'h' * 9000 + '\nHandoff: last line')
        self.assertIn('\nReason: r.\nhhh', text)
        self.assertIn('h …\nHandoff: last line\n', text)

    def test_env_value(self):
        for value, want in (('50', 3000), ('-1', 3000), ('lots', 12000), ('', 12000), ('20000', 20000)):
            with mock.patch.dict(os.environ, {'CROSSTALK_HANDOFF_CHARS': value}):
                self.assertEqual(o._handoff_max(), want, value)


class Measured(unittest.TestCase):
    def claude(self, **usage):
        return o.measured_input('claude', json.dumps({'type': 'result', 'usage': usage}))

    def test_claude_usage(self):
        self.assertEqual(self.claude(input_tokens=10, cache_creation_input_tokens=200, cache_read_input_tokens=3000,
                                     output_tokens=9), dict(tokens=3210, source='claude json usage'))
        self.assertEqual(self.claude(input_tokens=0)['tokens'], 0)
        for bad in (dict(output_tokens=3), dict(input_tokens=True), dict(input_tokens=-1), dict(input_tokens='5'),
                    dict(input_tokens=5, cache_read_input_tokens='9'), dict(input_tokens=5, cache_read_input_tokens=None),
                    dict(input_tokens=5, cache_creation_input_tokens=-2)):
            self.assertIsNone(self.claude(**bad), bad)
        for raw in ('', None, 'not json', '[]', '{}', json.dumps({'type': 'result', 'usage': 3})):
            self.assertIsNone(o.measured_input('claude', raw), raw)

    def test_codex_usage(self):
        def turns(*usages):
            return '\n'.join(json.dumps(e) for e in [{'type': 'thread.started', 'thread_id': 'x'}]
                             + [{'type': 'turn.completed', 'usage': u} for u in usages])
        self.assertEqual(o.measured_input('codex', turns({'input_tokens': 1200, 'cached_input_tokens': 1000},
                                                         {'input_tokens': 300})),
                         dict(tokens=1500, source='codex json usage'))
        for raw in ('', turns(), turns({}), turns(None), turns({'input_tokens': 5}, {'input_tokens': 'x'}),
                    turns({'input_tokens': 5}) + '\n{broken'):
            self.assertIsNone(o.measured_input('codex', raw), raw)


class Records(t.Base):
    def status_text(self):
        out = []
        self.assertEqual(o.status(self.project, out=out.append, snap_fn=lambda: self.snap), 0)
        return '\n'.join(out)

    def assert_records_match_calls(self):
        """One record per call the fake CLIs saw, in order, with the real prompt size."""
        recs, calls = self.state()['calls'], self.calls()
        self.assertEqual([(r['agent'], r['role'], r['prompt_chars']) for r in recs],
                         [(c['agent'], c['role'], len(c['text'])) for c in calls])
        for r in recs:
            self.assertEqual(set(r), FIELDS)
            self.assertLessEqual(r['handoff_chars'], r['budget'])
        return recs

    def test_every_call_is_recorded_without_prompt_text(self):
        self.update(reviewer=[{'out': 'VERDICT: fail\nNOTES: missing test'}, {'out': 'VERDICT: pass'}])
        self.assertEqual(self.coord().start('goal', lead='codex'), 0, self.lines)
        recs = self.assert_records_match_calls()
        self.assertEqual([(r['step'], r['kind']) for r in recs],
                         [(None, 'plan'), (1, 'execute'), (2, 'execute'), (2, 'review'), (2, 'rework'), (2, 'review')])
        self.assertTrue(all(r['input_tokens'] is None and r['token_source'] is None for r in recs))
        raw = (o.run_dir(self.project) / 'state.json').read_text()
        for text in ('ROLE:', 'Your role:', 'Rules: you were started', 'Review notes to address'):
            self.assertNotIn(text, raw)
        shown = self.status_text()
        self.assertIn('recent calls (each a fresh process; 6 recorded)', shown)
        self.assertIn('step 2 rework claude: prompt', shown)
        self.assertIn('input tokens unknown', shown)

    def test_research_quota_retry_and_transfer_are_recorded(self):
        plan = json.dumps({'steps': [{'title': 'Look', 'kind': 'read', 'size': 'substantial', 'instructions': 'look'}]})
        self.update(**{'codex:planner': [t.QUOTA], 'claude:planner': [{'out': plan}]})
        self.coord().start('goal', lead='codex')
        recs = self.assert_records_match_calls()
        self.assertEqual([(r['kind'], r['agent']) for r in recs][:3],
                         [('plan', 'codex'), ('transfer', 'claude'), ('plan', 'claude')])
        self.assertIn('research', [r['kind'] for r in recs])

    def test_executor_fallback_is_recorded_twice(self):
        self.update(**{'claude:executor': [t.QUOTA]})
        self.assertEqual(self.coord().start('goal', lead='codex'), 0, self.lines)
        recs = self.assert_records_match_calls()
        self.assertEqual([r['agent'] for r in recs if r['step'] == 2 and r['kind'] == 'execute'], ['claude', 'codex'])

    def test_record_is_saved_before_each_call(self):
        seen, real = [], o.call

        def spy(agent, path, role, text, *a, **kw):
            rec = self.state()['calls'][-1]
            seen.append((rec['agent'], rec['role'], rec['prompt_chars']) == (agent, role, len(text)))
            return real(agent, path, role, text, *a, **kw)
        with mock.patch.object(o, 'call', spy):
            self.assertEqual(self.coord().start('goal', lead='codex'), 0, self.lines)
        self.assertEqual(seen, [True] * 4)

    def test_trim_is_stated_in_prompt_log_and_status(self):
        with budget(300):                    # below the env floor, to force a trim with short fake replies
            self.update(reviewer=[{'out': 'VERDICT: fail\nNOTES: ' + 'z' * 290}, {'out': 'VERDICT: pass'}])
            self.assertEqual(self.coord().start('goal', lead='codex'), 0, self.lines)
        rework = [c for c in self.calls() if 'Note: this handoff was kept within 300 characters' in c['text']]
        self.assertTrue(rework)
        self.assertTrue(any('handoff to claude kept within 300 characters' in d for d in self.state()['decisions']))
        self.assertTrue(any(r['trimmed'] or r['omitted'] for r in self.assert_records_match_calls()))
        self.assertIn('left out', self.status_text())

    def test_records_are_capped(self):
        c, st = self.coord(), {'decisions': []}
        meta = dict(prompt_chars=1, handoff_chars=0, budget=12000, trimmed=0, omitted=0)
        for _ in range(o.CALLS_KEPT + 5):
            last = c.record_call(st, 'plan', 'codex', 'planner', meta)
        self.assertEqual(len(st['calls']), 64)
        self.assertIs(st['calls'][-1], last)

    def test_old_checkpoint_without_calls(self):
        self.update(**{'claude:executor': [{'code': 1, 'out': '', 'err': 'boom'}, {}]})
        self.assertEqual(self.coord().start('goal', lead='codex'), 2)
        st = self.state()
        del st['calls']
        o.save_state(st)
        self.assertNotIn('recent calls', self.status_text())
        self.assertEqual(self.coord().resume(), 0, self.lines)
        self.assertEqual([r['kind'] for r in self.state()['calls']], ['execute', 'review'])

    def test_crash_after_save_never_resends_a_finished_step(self):
        class Crash(BaseException):
            pass
        real = o.save_state

        def save(st):
            real(st)
            if st['steps'] and st['steps'][0]['state'] == 'done':
                raise Crash
        with mock.patch.object(o, 'save_state', save), self.assertRaises(Crash):
            self.coord().start('goal', lead='codex')
        st = self.state()
        self.assertEqual((st['status'], st['steps'][0]['state']), ('running', 'done'))
        self.assertEqual([c['role'] for c in self.calls()], ['planner', 'executor'])
        self.assertEqual(self.coord().resume(cont=True), 0, self.lines)
        self.assertEqual(len(self.calls(role='planner')), 1)
        self.assertEqual(len(self.calls(role='executor', step='Tweak docs')), 1)
        self.assertEqual(len(self.calls(role='executor', step='Build feature')), 1)


class ReturnRecord(tr.ReturnBase):
    def test_return_is_recorded(self):
        self.after('planner', tr.snapshot(codex=3), tr.snapshot())
        self.assertEqual(self.coord().start('ship it', lead='codex'), 0, self.lines)
        recs = [r for r in self.state()['calls'] if r['kind'] == 'return']
        self.assertEqual([(r['agent'], r['role'], r['step']) for r in recs], [('codex', 'transfer', None)])
        self.assertEqual(recs[0]['prompt_chars'], len(self.transfers()[0]['text']))


class StructuredTokens(t.Base):
    install = ts.Structured.install

    def test_only_reported_tokens_are_recorded(self):
        reply = json.dumps({'type': 'result', 'subtype': 'success', 'is_error': False, 'session_id': ts.CSID,
                            'result': 'SUMMARY: ok\nVERIFIED: pass - tests pass\nNEXT: none',
                            'usage': {'input_tokens': 5000, 'cache_read_input_tokens': 170000}})
        turn = {'type': 'turn.completed', 'usage': {'input_tokens': 42}}
        self.update(**{'claude:executor': [{'raw': reply}], 'planner': [{'out': t.PLAN, 'events': [turn]}]})
        self.assertEqual(self.coord().start('goal', lead='codex', structured=True), 0, self.lines)
        st = self.state()
        self.assertEqual([(r['kind'], r['input_tokens'], r['token_source']) for r in st['calls']],
                         [('plan', 42, 'codex json usage'), ('execute', None, None),
                          ('execute', 175000, 'claude json usage'), ('review', None, None)])
        self.assertFalse(any('context' in d for d in st['decisions']))     # usage is not called context size
        out = []
        o.status(self.project, out=out.append, snap_fn=lambda: self.snap)
        self.assertIn('175000 input tokens for the call (claude json usage)', '\n'.join(out))


if __name__ == '__main__':
    unittest.main()
