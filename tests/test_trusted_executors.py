import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from crosstalk.orchestrate import build_argv, claude_skip_permissions

class Trust(unittest.TestCase):
    def test_unclear_requires_clean_completion(self):
        from crosstalk.orchestrate import checkable_unclear
        self.assertTrue(checkable_unclear('unclear - python3 permission denied'))
        for v in ('pass - 61 tests passed. The full test suite was not run.', 'pass (could not run integration tests)',
                  'pass - 12 tests, 0 failures, lint skipped'):
            self.assertTrue(checkable_unclear(v), v)
        for v in ('pass - 3 errors, rest not run', 'pass - docs partially done, tests not run', 'pass - build broken, not run',
                  'pass - todo: edge cases, not tested', 'pass - works when it failed', 'tests pass', 'fail - not run',
                  'partial', 'pass but 2 failed', 'unclear - partial edit', 'unclear - tests failed', 'unknown - error', ''):
            self.assertFalse(checkable_unclear(v), v)

    def test_executors_are_told_to_keep_caveats_off_the_verified_line(self):
        from crosstalk.orchestrate import ROLE_TEXT
        self.assertIn('Put caveats and descriptions of error-handling tests above', ROLE_TEXT['executor'])

    def test_exact_local_trust(self):
        with tempfile.TemporaryDirectory() as home, patch.dict(os.environ, HOME=home):
            os.environ.pop('CROSSTALK_CLAUDE_SKIP_PERMISSIONS', None)
            project = Path(home) / 'project'
            project.mkdir()
            other = project / 'child'
            other.mkdir()
            def bypass(role='executor', cwd=project):
                return '--dangerously-skip-permissions' in build_argv('claude','claude',role,cwd,skip_permissions=claude_skip_permissions(project=cwd))
            self.assertFalse(bypass())
            f = Path(home) / '.config/crosstalk/trusted-executors'
            f.parent.mkdir(parents=True)
            f.write_text(str(project.resolve())+'\n')
            f.chmod(0o600)
            self.assertTrue(bypass())
            self.assertFalse(bypass(cwd=other))
            for role in ['reviewer','planner','transfer','research']:
                self.assertFalse(bypass(role))
            with patch.dict(os.environ,CROSSTALK_CLAUDE_SKIP_PERMISSIONS='0'):
                self.assertFalse(bypass())
            f.chmod(0o644)
            self.assertFalse(bypass())
