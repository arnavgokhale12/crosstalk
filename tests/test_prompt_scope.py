import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))
from crosstalk.orchestrate import prompt


class PromptScope(unittest.TestCase):
    def test_workers_get_only_relevant_context(self):
        steps = [
            dict(id=1, state='done', title='Source', summary='short report', result='verified result'),
            dict(id=2, state='done', title='Unrelated', summary='unrelated notes'),
            dict(id=3, state='running', title='Implement', size='small', instructions='edit only x',
                 deps=[1], answer='approved option'),
        ]
        state = dict(project='project', goal='goal', note='keep changes local', steps=steps)
        for role in ('researcher', 'executor', 'reviewer'):
            text = prompt(role, state, steps[-1], 'review evidence')
            for expected in ('edit only x', 'keep changes local', 'approved option', 'review evidence'):
                self.assertIn(expected, text)
            self.assertEqual(text.count('verified result'), 1)
            for excluded in ('Unrelated', 'unrelated notes', 'short report'):
                self.assertNotIn(excluded, text)
        self.assertIn('unrelated notes', prompt('transfer', state))
