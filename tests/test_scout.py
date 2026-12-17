import contextlib
import io
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from crosstalk import scout, cli


class ScoutTest(unittest.TestCase):
    def setUp(self):
        root = tempfile.TemporaryDirectory()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        old = Path.cwd()
        self.addCleanup(os.chdir, old)
        os.chdir(self.root)
        env = patch.dict(os.environ, XDG_CACHE_HOME=str(self.root / "cache"))
        env.start()
        self.addCleanup(env.stop)
        for key, result in [("which", "/bin/agy"), ("run", None)]:
            p = patch(
                "crosstalk.scout." + ("shutil." if key == "which" else "subprocess.") + key,
                return_value=result,
            )
            setattr(self, key, p.start())
            self.addCleanup(p.stop)

    def call(self, *args):
        self.output = io.StringIO()
        with (
            contextlib.redirect_stdout(self.output),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as e,
        ):
            cli.main(["scout", *args])
        return e.exception.code

    def result(self, **kwargs):
        d = dict(status="SUCCESS", response="answer")
        d.update(kwargs)
        self.run.return_value = subprocess.CompletedProcess(
            [], 0, json.dumps(dict(event="result", result=d)), ""
        )

    def test_scoped(self):
        self.result()
        Path("facts").write_text("fixture123")
        self.assertEqual(self.call("question", "--file", "facts"), 0)
        cmd = self.run.call_args.args[0]
        kw = self.run.call_args.kwargs
        self.assertEqual(cmd[0], "/bin/agy")
        self.assertIn("--sandbox", cmd)
        self.assertIn("plan", cmd)
        self.assertNotIn("fixture123", str(cmd))
        self.assertIn("fixture123", kw["input"])
        self.assertFalse(Path(kw["cwd"]).exists())
        self.assertEqual(self.output.getvalue(), "answer\n")
        self.assertEqual(scout.status()["state"], "done")
        self.assertEqual(set(scout.status()), {"state", "pid", "started", "finished"})
        self.assertEqual((scout._cache() / "scout.json").stat().st_mode & 0o777, 0o600)
        self.run.assert_called_once()

    def test_no_fallback(self):
        for response in [dict(status="ERROR"), dict(response=""), dict(denied_actions=[{}])]:
            self.result(**response)
            self.assertEqual(self.call("question"), 1)
            self.assertEqual(scout.status()["state"], "failed")
        self.run.side_effect = subprocess.TimeoutExpired("agy", 1)
        self.assertEqual(self.call("question"), 1)
        self.assertEqual(self.run.call_count, 4)
        self.which.return_value = None
        self.assertEqual(self.call("question"), 1)
        self.assertEqual(self.run.call_count, 4)

    def test_private_files(self):
        Path("bad").write_bytes(b"x" * 32769)
        Path("link").symlink_to("bad")
        Path(".env").write_text("secret")
        for path in ["bad", "link", ".env", "../bad", str(self.root / "bad")]:
            self.assertNotEqual(self.call("task", "--file", path), 0)
        self.run.assert_not_called()

    def test_passive(self):
        self.assertEqual(self.call("check", "--dry-run"), 0)
        self.assertEqual(self.call("--status"), 0)
        self.assertFalse(scout._cache().exists())
        scout._with_lock(lambda p: scout._claim(p, "now"))
        self.assertEqual(self.call("question"), 1)
        self.run.assert_not_called()
        with patch.object(scout, "_alive", return_value=False):
            self.assertEqual(scout.status()["state"], "failed")

    def test_cascade_dry_run_uses_shared_delegation_threshold(self):
        from crosstalk import usage
        self.assertEqual(self.call("check", "--cascade", "--dry-run", "--lead", "claude"), 0)
        plan = json.loads(self.output.getvalue())
        self.assertEqual(plan["priority"], ["agy", "codex", "claude"])
        self.assertEqual(plan["primary_min_left"], usage.DELEGATE_BELOW)
        self.assertEqual(plan["primary_min_left"], 40)
        self.run.assert_not_called()


class CascadeTest(unittest.TestCase):
    def test_priority_and_recovery(self):
        from crosstalk import cascade
        import time
        now = time.time()
        def window(left):
            return dict(pct=100-left, seen_at=now, resets_at=now+600)
        readings = dict(codex=window(80), codex_wk=window(78), claude=window(1), claude_wk=window(50))
        with patch.dict(os.environ, {'CROSSTALK_RUN_DEPTH':''}), \
             patch('crosstalk.agy_usage.read_quota',return_value=window(40)) as quota, \
             patch('shutil.which',return_value='/fake/agy'), \
             patch.object(cascade.coord,'binary',return_value='/fake/cli'), \
             patch.object(cascade.usage,'snapshot',return_value=readings), \
             patch.object(cascade.scout,'_run_agy',return_value='agy') as scout_call, \
             patch.object(cascade,'_run_text',side_effect=lambda a,*args:a), \
             contextlib.redirect_stderr(io.StringIO()):
            def job(lead='codex'):
                return cascade.run('test',30,lead)
            self.assertEqual(job(),'agy')
            quota.return_value=window(0)
            self.assertEqual(job(),'claude')
            self.assertEqual(job('claude'),'codex')
            readings['claude']=window(0)
            self.assertEqual(job(),'codex')
            readings['codex_wk']=window(2)
            with self.assertRaises(RuntimeError):
                job()
            del readings['codex_wk']
            with self.assertRaises(RuntimeError):
                job()
            quota.return_value=window(70)
            self.assertEqual(job(),'agy')
            scout_call.side_effect=RuntimeError('denied')
            with self.assertRaisesRegex(RuntimeError,'denied'):
                job()
