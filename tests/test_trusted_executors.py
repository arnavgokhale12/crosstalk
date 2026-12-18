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
        for v in ('partial', 'pass but 2 failed', 'unclear - partial edit', 'unclear - tests failed', 'unknown - error', ''):
            self.assertFalse(checkable_unclear(v))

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
