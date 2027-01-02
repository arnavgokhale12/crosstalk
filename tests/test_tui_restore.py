"""Review P21 (TST-08): tui.main() always gives the terminal back, however it ends."""
import io
import unittest
from unittest import mock

from crosstalk import tui


class Out(io.StringIO):
    """Records how much had been written at each flush."""

    def __init__(self):
        super().__init__()
        self.flushed = []

    def flush(self):
        self.flushed.append(len(self.getvalue()))
        super().flush()


class TerminalRestore(unittest.TestCase):
    def run_main(self, reads, **patch_more):
        out = Out()
        fake_stdin = mock.Mock()
        fake_stdin.fileno.return_value = 7
        restored = []
        patches = [
            mock.patch.object(tui.sys, 'stdin', fake_stdin), mock.patch.object(tui.sys, 'stdout', out),
            mock.patch.object(tui.termios, 'tcgetattr', return_value=['saved']),
            mock.patch.object(tui.termios, 'tcsetattr', lambda fd, when, attrs: restored.append((fd, when, attrs))),
            mock.patch.object(tui.tty, 'setcbreak', lambda fd: None),
            mock.patch.object(tui.agy_usage, 'start', lambda: None),
            mock.patch.object(tui.web, 'QuotaRecorder', lambda: mock.Mock(maybe=lambda now: None)),
            mock.patch.object(tui.qwen, 'refresh', lambda d, now: None),
            mock.patch.object(tui.retry, 'status', lambda now: {}),
            mock.patch.object(tui, 'fetch', lambda: None),
            mock.patch.object(tui, 'compose', lambda *a: ['frame']),
            mock.patch.object(tui.select, 'select', lambda r, w, x, t: (r, [], [])),
            mock.patch.object(tui.os, 'read', mock.Mock(side_effect=reads)),
        ] + [mock.patch.object(*k) if isinstance(k, tuple) else k for k in patch_more.values()]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return out, restored

    def check_restored(self, out, restored):
        # The saved mode goes back on stdin's own descriptor, after output drains.
        self.assertEqual(restored, [(7, tui.termios.TCSADRAIN, ['saved'])])
        tail = out.getvalue()[-40:]
        for seq in ('?7h', '?25h', '?1049l'):                         # autowrap, cursor, main screen
            self.assertIn(tui.CSI + seq, tail)
        self.assertEqual(out.flushed[-1], len(out.getvalue()))        # and the restore was flushed

    def test_quit_restores_the_terminal(self):
        out, restored = self.run_main([b'q'])
        self.assertIsNone(tui.main())
        self.check_restored(out, restored)

    def test_ctrl_c_restores_the_terminal(self):
        out, restored = self.run_main(KeyboardInterrupt)
        with self.assertRaises(KeyboardInterrupt):
            tui.main()
        self.check_restored(out, restored)

    def test_a_crash_while_drawing_restores_the_terminal(self):
        out, restored = self.run_main([b'x'])
        with mock.patch.object(tui, 'compose', side_effect=RuntimeError('draw failed')):
            with self.assertRaises(RuntimeError):
                tui.main()
        self.check_restored(out, restored)

    def test_a_failure_during_startup_restores_the_terminal(self):
        out, restored = self.run_main([b'q'])
        with mock.patch.object(tui.agy_usage, 'start', side_effect=RuntimeError('start failed')):
            with self.assertRaises(RuntimeError):
                tui.main()
        self.check_restored(out, restored)


if __name__ == '__main__':
    unittest.main()
