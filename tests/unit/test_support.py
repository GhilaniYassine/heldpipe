"""The hygiene check itself must see processes, or every test passes blind."""

import os
import subprocess
import unittest

import heldpipe
from tests.support import MARK, kill_marked, marked_pids, wait_until


class MarkTest(unittest.TestCase):
    def test_a_marked_process_is_found_and_only_it_is_killed(self):
        other = subprocess.Popen(["sleep", "30"], env={**os.environ, MARK: "other-value"})
        mine = subprocess.Popen(["sleep", "30"], env={**os.environ, MARK: "mine-value"})
        try:
            self.assertTrue(wait_until(lambda: marked_pids("mine-value") == [mine.pid]))
            kill_marked("mine-value")
            self.assertEqual(mine.wait(timeout=5), -9)
            self.assertIsNone(other.poll())
        finally:
            for process in (other, mine):
                process.kill()
                process.wait()

    def test_version(self):
        self.assertEqual(heldpipe.__version__, "0.1.0")
