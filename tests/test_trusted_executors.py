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


class TrustGateBranches(unittest.TestCase):
    """Review P21 (TST-03): every way the trust file can be wrong leaves the bypass off."""

    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.home = Path(d.name).resolve()
        p = patch.dict(os.environ, HOME=str(self.home))
        p.start()
        self.addCleanup(p.stop)
        os.environ.pop('CROSSTALK_CLAUDE_SKIP_PERMISSIONS', None)
        self.project = self.home / 'project'
        self.project.mkdir()
        self.f = self.home / '.config/crosstalk/trusted-executors'
        self.f.parent.mkdir(parents=True)

    def trust(self, text=None, mode=0o600):
        self.f.write_text(str(self.project) + '\n' if text is None else text)
        self.f.chmod(mode)

    def ok(self):
        from crosstalk import permissions
        return permissions.skip_claude_permissions(str(self.project))

    def test_a_correct_file_trusts_and_crlf_lines_still_match_exactly(self):
        self.trust()
        self.assertTrue(self.ok())
        self.trust(f'/elsewhere\r\n{self.project}\r\n')
        self.assertTrue(self.ok())
        self.trust(f'{self.project}/\n{self.project} \n{self.project.parent}\n')   # near misses never match
        self.assertFalse(self.ok())

    def test_a_symlinked_trust_file_is_refused(self):
        real = self.home / 'real-trust'
        real.write_text(str(self.project) + '\n')
        real.chmod(0o600)
        self.f.symlink_to(real)
        self.assertFalse(self.ok())

    def test_a_file_owned_by_someone_else_is_refused(self):
        self.trust()
        real = Path.lstat
        f = self.f
        def foreign(p):
            st = real(p)
            if p == f:
                return os.stat_result((st.st_mode, st.st_ino, st.st_dev, st.st_nlink, st.st_uid + 1, st.st_gid,
                                       st.st_size, st.st_atime, st.st_mtime, st.st_ctime))
            return st
        with patch.object(Path, 'lstat', foreign):
            self.assertFalse(self.ok())
        self.assertTrue(self.ok())

    def test_group_or_world_access_oversize_or_a_directory_is_refused(self):
        for mode in (0o640, 0o604, 0o620):
            self.trust(mode=mode)
            self.assertFalse(self.ok(), oct(mode))
        self.trust(str(self.project) + '\n' + '#' * 17000 + '\n')
        self.assertFalse(self.ok())
        self.f.unlink()
        self.f.mkdir(mode=0o700)                        # owner-only, so only the S_ISREG check can refuse it
        self.f.chmod(0o700)
        with patch.object(Path, 'read_text', side_effect=AssertionError('read a non-regular file')) as rt:
            self.assertFalse(self.ok())
        rt.assert_not_called()                          # refused by the S_ISREG check, not by the read

    def test_a_trust_file_inside_the_project_is_refused(self):
        self.project = self.home                       # the project contains ~/.config/crosstalk/...
        self.trust()
        self.assertFalse(self.ok())

    def test_the_environment_can_only_turn_it_off(self):
        for v in ('1', 'true', 'yes'):
            with patch.dict(os.environ, CROSSTALK_CLAUDE_SKIP_PERMISSIONS=v):
                self.assertFalse(self.ok(), v)            # no trust file: an env value never enables
        self.trust()
        with patch.dict(os.environ, CROSSTALK_CLAUDE_SKIP_PERMISSIONS='0'):
            self.assertFalse(self.ok())
        self.assertTrue(self.ok())

    def test_a_missing_or_vanished_project_is_refused(self):
        from crosstalk import permissions
        self.trust()
        self.assertTrue(self.ok())
        self.assertFalse(permissions.skip_claude_permissions(''))
        self.project.rmdir()                            # the trusted path itself is gone
        self.assertFalse(self.ok())


class WebHostGuard(unittest.TestCase):
    """Review P21 (TST-07): only loopback Host headers reach the viewer (DNS rebinding guard)."""

    def test_host_variants(self):
        from crosstalk.web import _local_host
        for h in ('127.0.0.1', '127.0.0.1:8765', 'localhost', 'LOCALHOST:80', '[::1]', '[::1]:8765', ' localhost ',
                  '\tlocalhost:1', 'localhost:65535'):
            self.assertTrue(_local_host(h), h)
        for h in ('localhost.evil.com', 'evil.com', '127.0.0.1.nip.io', 'localhost.', '[::1].evil', '::1',
                  '[::ffff:127.0.0.1]', '0.0.0.0', '', None, '127.0.0.2', 'localhost@evil.com', '[::1',
                  'localhost:', 'localhost:abc', '[::1]:80:90', 'localhost:65536', '[::1]:99999', 'localhost:0',
                  'localhost:80.evil', 'localhost:123456', 'localhost:\uff18\uff10', 'localhost\xa0'):
            self.assertFalse(_local_host(h), repr(h))
