import contextlib
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from crosstalk import cascade, cli, scout

DETECT_ENV = ("CLAUDECODE", "CODEX_THREAD_ID", "CODEX_SESSION_ID")


class ScoutResultsTest(unittest.TestCase):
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
        for k in (scout.HISTORY_ENV, *DETECT_ENV):
            os.environ.pop(k, None)
        self.cache = self.root / "cache" / "crosstalk"
        self.hist = self.cache / scout.HISTORY_FILE
        for target, value in (("crosstalk.scout.shutil.which", "/bin/agy"),
                              ("crosstalk.scout.subprocess.run", None)):
            p = patch(target, return_value=value)
            setattr(self, target.rsplit(".", 1)[1], p.start())
            self.addCleanup(p.stop)

    def call(self, *args):
        with (
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as e,
        ):
            cli.main(["scout", *args])
        return e.exception.code

    def result(self, text="answer", **kw):
        d = dict(status="SUCCESS", response=text, **kw)
        return subprocess.CompletedProcess([], 0, json.dumps(dict(event="result", result=d)), "")

    def answer(self, text="answer", **kw):
        self.run.return_value = self.result(text, **kw)

    def write_hist(self, payload):
        self.cache.mkdir(parents=True, exist_ok=True)
        self.hist.write_text(payload if isinstance(payload, str) else json.dumps(payload))

    def flow(self, now=None):
        return [(e["frm"], e["to"], e["text"]) for e in scout.result_events(now)]

    def texts(self, now=None):
        return [e["text"] for e in scout.result_events(now)]

    def answers(self, now=None):
        return [e["text"] for e in scout.result_events(now) if e["frm"] == "agy"]

    @staticmethod
    def via(*steps):
        """Fake cascade: select each agent in turn; the last one returns its answer."""
        def fake(prompt, timeout, lead, selected):
            for agent in steps:
                selected(agent)
            return "from " + steps[-1]
        return fake

    def test_direct_success_both_directions(self):
        self.answer("hello there")
        before = time.time()
        Path("facts").write_text("SECRETFILE")
        self.assertEqual(self.call("SECRETPROMPT", "--file", "facts"), 0)
        events = scout.result_events()
        self.assertEqual(len(events), 2)
        for e in events:
            self.assertEqual(set(e), {"at", "frm", "to", "kind", "text"})
            self.assertEqual(e["kind"], "say")
            self.assertIsInstance(e["at"], float)
            self.assertGreaterEqual(e["at"], before)
        self.assertEqual(self.flow(), [("you", "agy", scout.DEFAULT_LABEL), ("agy", "you", "hello there")])
        self.assertLessEqual(events[0]["at"], events[1]["at"])
        raw = self.hist.read_text()
        for secret in ("SECRETPROMPT", "SECRETFILE", "facts", str(self.root)):
            self.assertNotIn(secret, raw)
        self.assertEqual(stat.S_IMODE(self.hist.stat().st_mode), 0o600)

    def test_live_request_visible_before_answer(self):
        seen = {}

        def slow(*a, **kw):
            seen["flow"] = self.flow()
            seen["state"] = scout.status()["state"]
            return self.result("done now")

        self.run.side_effect = slow
        self.assertEqual(self.call("q", "--label", "Triage CI"), 0)
        self.assertEqual(seen, {"flow": [("you", "agy", "Triage CI")], "state": "running"})
        self.assertEqual(self.flow(), [("you", "agy", "Triage CI"), ("agy", "you", "done now")])

    def test_failures_are_generic(self):
        self.answer("bad", error="SECRETERR")
        self.assertEqual(self.call("q"), 1)
        self.run.return_value = subprocess.CompletedProcess([], 3, "", "SECRETERR")
        self.assertEqual(self.call("q"), 1)
        self.assertEqual(self.flow(), [("you", "agy", scout.DEFAULT_LABEL), ("agy", "you", scout.FAILED_TEXT)] * 2)
        raw = self.hist.read_text()
        self.assertNotIn("SECRETERR", raw)
        self.assertNotIn("exited", raw)

    def test_nothing_recorded_without_send(self):
        self.answer("x")
        self.assertEqual(self.call("q", "--file", "missing"), 1)
        self.assertEqual(self.call("q", "--dry-run"), 0)
        self.assertEqual(self.call("q", "--cascade", "--dry-run"), 0)
        self.assertFalse(self.hist.exists())
        self.assertEqual(scout.result_events(), [])

    def test_cascade_agy_recorded_fallback_not(self):
        with patch.object(cascade, "run", side_effect=self.via("agy")):
            self.assertEqual(self.call("q", "--cascade", "--lead", "claude"), 0)
        for agent in ("claude", "codex"):
            with patch.object(cascade, "run", side_effect=self.via(agent)):
                self.assertEqual(self.call("q", "--cascade"), 0)
        with patch.object(cascade, "run", side_effect=RuntimeError("none")):
            self.assertEqual(self.call("q", "--cascade"), 1)
        # --lead never sets the requester.
        self.assertEqual(self.flow(), [("you", "agy", scout.DEFAULT_LABEL), ("agy", "you", "from agy")])

    def test_cascade_agy_failure_and_fallback_never_misattributed(self):
        def agy_fails(prompt, timeout, lead, selected):
            selected("agy")
            raise RuntimeError("SECRETERR")

        with patch.object(cascade, "run", side_effect=agy_fails):
            self.assertEqual(self.call("q", "--cascade"), 1)
        with patch.object(cascade, "run", side_effect=self.via("agy", "claude")):
            self.assertEqual(self.call("q", "--cascade", "--requester", "codex"), 0)
        self.assertEqual(self.flow(), [
            ("you", "agy", scout.DEFAULT_LABEL), ("agy", "you", scout.FAILED_TEXT),
            ("codex", "agy", scout.DEFAULT_LABEL), ("agy", "codex", scout.FAILED_TEXT),
        ])
        raw = self.hist.read_text()
        self.assertNotIn("from claude", raw)
        self.assertNotIn("SECRETERR", raw)

    def test_requester_detection_and_override(self):
        self.answer("a")
        cases = [
            ({}, (), "you"),
            ({"CODEX_SESSION_ID": "s"}, (), "codex"),
            ({"CODEX_THREAD_ID": "t"}, (), "codex"),
            ({"CLAUDECODE": "1", "CODEX_THREAD_ID": "t"}, (), "claude"),
            ({"CLAUDECODE": "1"}, ("--requester", "you"), "you"),
            ({"CODEX_THREAD_ID": "t"}, ("--requester", "claude"), "claude"),
            ({"CLAUDECODE": "0"}, (), "you"),
        ]
        for env, extra, who in cases:
            with self.subTest(env=env, extra=extra), patch.dict(os.environ, env):
                self.hist.unlink(missing_ok=True)
                self.assertEqual(self.call("q", *extra), 0)
                self.assertEqual(self.flow(), [(who, "agy", scout.DEFAULT_LABEL), ("agy", who, "a")])
        with patch.object(cascade, "run", side_effect=self.via("agy")):
            self.hist.unlink()
            self.assertEqual(self.call("q", "--cascade", "--lead", "claude"), 0)
            self.assertEqual(self.flow()[0][0], "you")
        self.assertEqual(self.call("q", "--requester", "agy"), 2)

    def test_label_validation(self):
        self.answer("a")
        self.assertEqual(self.call("q", "--label", "  Compare   options  "), 0)
        self.assertEqual(self.texts()[0], "Compare options")
        self.hist.unlink()
        for bad in ("src/secret.py", "a\\b", "x" * 61, "\x1b[31mred", "", "   ", "-dash"):
            with self.subTest(bad=bad):
                self.assertEqual(self.call("q", "--label=" + bad), 2)
        self.assertFalse(self.hist.exists())
        # A tampered stored label falls back to the generic title.
        self.write_hist({"v": 2, "events": [{"at": time.time(), "id": "a1", "type": "req",
                                              "who": "you", "text": "/etc/passwd"}]})
        self.assertEqual(self.texts(), [scout.DEFAULT_LABEL])

    def test_no_stale_results_or_duplicates(self):
        self.answer("first")
        self.assertEqual(self.call("q", "--label", "One"), 0)
        seen = []
        self.run.side_effect = lambda *a, **kw: (seen.append(self.flow()), self.result("second"))[1]
        self.assertEqual(self.call("q", "--label", "Two"), 0)
        self.assertEqual(seen, [[("you", "agy", "One"), ("agy", "you", "first"), ("you", "agy", "Two")]])
        self.assertEqual(self.texts(), ["One", "first", "Two", "second"])
        # Re-recording an outcome or request for the same job never duplicates.
        data = json.loads(self.hist.read_text())
        jid = data["events"][-1]["id"]
        scout._record(jid, "ok", "you", "again")
        scout._record(jid, "fail", "you")
        data = json.loads(self.hist.read_text())
        self.assertEqual(self.texts(), ["One", "first", "Two", "second"])
        self.write_hist({"v": 2, "events": data["events"] + data["events"]})
        self.assertEqual(self.texts(), ["One", "first", "Two", "second"])

    def test_interrupted_request_closed_by_next_job(self):
        now = time.time()
        self.write_hist({"v": 2, "events": [{"at": now - 5, "id": "dead1", "type": "req",
                                              "who": "claude", "text": "Old"}]})
        self.assertEqual(self.flow(), [("claude", "agy", "Old")])
        self.answer("fresh")
        self.assertEqual(self.call("q"), 0)
        self.assertEqual(self.flow(), [
            ("claude", "agy", "Old"), ("agy", "claude", scout.FAILED_TEXT),
            ("you", "agy", scout.DEFAULT_LABEL), ("agy", "you", "fresh"),
        ])

    def test_bounds_and_order(self):
        for i in range(11):
            self.answer(f"a{i}")
            self.assertEqual(self.call("q"), 0)
        self.answer("x" * 5000)
        self.assertEqual(self.call("q"), 0)
        answers = self.answers()
        self.assertEqual(len(answers), scout.HISTORY_MAX)
        self.assertEqual(len(scout.result_events()), 2 * scout.HISTORY_MAX)
        self.assertEqual(answers[:-1], [f"a{i}" for i in range(4, 11)])
        self.assertEqual(len(answers[-1]), scout.HISTORY_CHARS)
        ats = [e["at"] for e in scout.result_events()]
        self.assertEqual(ats, sorted(ats))
        self.assertEqual([e["frm"] for e in scout.result_events()], ["you", "agy"] * scout.HISTORY_MAX)

    def test_legacy_v1_records(self):
        now = 1_000_000.0
        self.write_hist({"answers": [
            {"at": now - 7 * 3600, "text": "old"},
            {"at": now - 3600, "text": "recent"},
            {"at": now - 10, "text": "newer"},
            {"at": now + 3600, "text": "future"},
        ]})
        self.assertEqual(self.texts(now), ["recent", "newer"])
        self.assertEqual(self.flow(now)[0], ("agy", "you", "recent"))
        self.assertEqual(self.texts(now + 6 * 3600 - 20), ["newer", "future"])
        self.assertEqual(self.texts(now + 6 * 3600 - 5), ["future"])
        self.assertEqual(self.texts(float("nan")), [])
        # Old records survive alongside new two-way events and are rewritten once.
        t = time.time()
        self.write_hist({"v": 1, "answers": [{"at": t - 60, "text": "legacy"}]})
        self.answer("new")
        self.assertEqual(self.call("q"), 0)
        self.assertEqual(self.texts(), ["legacy", scout.DEFAULT_LABEL, "new"])
        self.assertNotIn("answers", json.loads(self.hist.read_text()))
        self.answer("newer")
        self.assertEqual(self.call("q"), 0)
        self.assertEqual(self.texts(), ["legacy", scout.DEFAULT_LABEL, "new", scout.DEFAULT_LABEL, "newer"])

    def test_strips_ansi_and_control(self):
        raw = "\x1b[31mred\x1b[0m \x1b]0;title\x07ok\x9b2J\x07 done"
        with patch.object(cascade, "run", side_effect=lambda p, t, l, sel: (sel("agy"), raw)[1]):
            self.assertEqual(self.call("q", "--cascade"), 0)
        self.assertEqual(self.answers(), ["red ok done"])
        self.write_hist({"answers": [
            {"at": time.time(), "text": "\x1b[1mbold\x1b[0m\x00\x1b]8;;http://x\x1b\\link\r\nnext\x7f"},
        ]})
        self.assertEqual(self.texts(), ["boldlink\nnext"])
        # An answer with nothing displayable is closed as a generic failure, not left pending.
        self.hist.unlink()
        self.answer("\x1b[0m")
        self.assertEqual(self.call("q"), 0)
        self.assertEqual(self.answers(), [scout.FAILED_TEXT])

    def test_malformed_data(self):
        now = time.time()
        for bad in ("not json", "[]", "null", '{"answers": 5}', '{"events": 5}', "\xff",
                    json.dumps({"answers": [1, "x", None, {"at": "1", "text": "s"},
                                            {"at": True, "text": "b"}, {"at": now, "text": 7},
                                            {"at": now, "text": "\x1b[0m  "}]}),
                    json.dumps({"events": [1, None, {"at": now, "id": "a", "type": "req", "who": "agy"},
                                           {"at": now, "id": "A/B", "type": "req", "who": "you"},
                                           {"at": now, "id": "a", "type": "boom", "who": "you"},
                                           {"at": "x", "id": "a", "type": "req", "who": "you"},
                                           {"at": now, "id": "a", "type": "ok", "who": "you", "text": ""}]}),
                    "[" * 100000):
            self.write_hist(bad)
            self.assertEqual(scout.result_events(), [], bad[:30])
        self.write_hist(json.dumps({"answers": [{"at": now, "text": "ok"}],
                                    "pad": "x" * (scout.HISTORY_READ_CAP + 1)}))
        self.assertEqual(scout.result_events(), [])
        # Recording still succeeds over garbage.
        self.write_hist("garbage")
        self.answer("fresh")
        self.assertEqual(self.call("q"), 0)
        self.assertEqual(self.answers(), ["fresh"])

    def test_symlink_and_directory_ignored(self):
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps({"answers": [{"at": time.time(), "text": "leak"}]}))
        self.cache.mkdir(parents=True)
        self.hist.symlink_to(target)
        self.assertEqual(scout.result_events(), [])
        self.hist.unlink()
        self.hist.mkdir()
        self.assertEqual(scout.result_events(), [])
        self.answer("ok")
        self.assertEqual(self.call("q"), 0)  # history write fails quietly
        self.assertEqual(scout.status()["state"], "done")

    def test_disabled(self):
        with patch.dict(os.environ, {scout.HISTORY_ENV: "0"}):
            self.answer("nope")
            self.assertEqual(self.call("q", "--label", "Hidden"), 0)
            self.run.return_value = subprocess.CompletedProcess([], 3, "", "")
            self.assertEqual(self.call("q"), 1)
            self.assertFalse(self.hist.exists())
            self.write_hist({"answers": [{"at": time.time(), "text": "hidden"}]})
            self.assertEqual(scout.result_events(), [])
        self.assertEqual(self.texts(), ["hidden"])

    def test_cache_failure_never_fails_scout(self):
        self.answer("ok")
        real = scout._atomic_write

        def flaky(path, data):
            if path.name == scout.HISTORY_FILE:
                raise OSError("disk full")
            return real(path, data)

        with patch.object(scout, "_atomic_write", side_effect=flaky):
            self.assertEqual(self.call("q"), 0)
        self.assertEqual(scout.status()["state"], "done")
        with patch.object(scout, "_load_history", side_effect=RuntimeError("boom")):
            self.assertEqual(scout.result_events(), [])
        self.assertFalse(self.hist.exists())

    def test_state_schema_and_status_unchanged(self):
        self.answer("ok")
        self.assertEqual(self.call("q", "--requester", "claude", "--label", "T"), 0)
        state = json.loads((self.cache / "scout.json").read_text())
        self.assertEqual(set(state), {"pid", "started", "finished", "state"})
        out = io.StringIO()
        with contextlib.redirect_stdout(out), self.assertRaises(SystemExit):
            cli.main(["scout", "--status"])
        self.assertEqual(set(json.loads(out.getvalue())), {"pid", "started", "finished", "state"})
        self.assertEqual(self.call("--status", "--requester", "you"), 2)
        self.assertEqual(self.call("--status", "--label", "x"), 2)
        self.assertFalse(list(self.cache.glob(".scout-*.tmp")))


    def test_workspace_tracked_and_explicit(self):
        self.run.return_value = subprocess.CompletedProcess([], 0, "Checks passed", "")
        self.assertEqual(self.call("Review", "--workspace", "--requester", "codex", "--label", "QA"), 0)
        self.assertEqual(self.flow(), [("codex", "agy", "QA"), ("agy", "codex", "Checks passed")])
        self.assertIn("--sandbox", self.run.call_args.args[0])
        self.assertEqual(self.call("Review", "--workspace", "--cascade"), 2)
        self.assertEqual(self.call("Review", "--workspace", "--file", "x"), 2)


if __name__ == "__main__":
    unittest.main()
