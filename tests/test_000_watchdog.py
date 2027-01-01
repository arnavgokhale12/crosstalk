"""CI only: with CROSSTALK_TEST_WATCHDOG=<seconds>, a suite that runs longer prints every thread's stack and
exits, so a hang leaves a log instead of a silent job timeout. Discovery imports this module first."""
import faulthandler
import os
import unittest

_SECS = os.environ.get('CROSSTALK_TEST_WATCHDOG', '')
if _SECS.isdigit() and int(_SECS) > 0:
    faulthandler.dump_traceback_later(int(_SECS), exit=True)


class Watchdog(unittest.TestCase):
    def test_setting_is_a_number_of_seconds(self):
        self.assertTrue(_SECS == '' or _SECS.isdigit(), _SECS)
