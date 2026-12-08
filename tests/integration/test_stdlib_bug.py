"""The bug heldpipe exists for, as measured on this interpreter.

`sleep 4 & echo hi` exits 0 at once, but the background sleep holds the pipes.
If one of these fails, the premise changed and the README needs another look.
"""

import asyncio
import subprocess
import time

from tests.support import ProcessTestCase, kill_marked, marked_pids, wait_until

COMMAND = "sleep 4 & echo hi"


class StandardLibraryTest(ProcessTestCase):
    leaves_processes = True

    def test_the_shell_exits_at_once_while_the_pipe_stays_open(self):
        with subprocess.Popen(COMMAND, shell=True, stdout=subprocess.PIPE) as process:
            self.assertEqual(process.wait(timeout=2), 0)
            # /proc shows no environment while the child is still inside exec.
            self.assertTrue(wait_until(lambda: marked_pids(self.mark), 1))

    def test_run_without_timeout_blocks_until_the_background_child_exits(self):
        started = time.monotonic()
        done = subprocess.run(COMMAND, shell=True, capture_output=True)
        self.assertGreater(time.monotonic() - started, 3.5)
        self.assertEqual((done.returncode, done.stdout), (0, b"hi\n"))

    def test_run_with_timeout_reports_a_successful_command_as_timed_out(self):
        started = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            subprocess.run(COMMAND, shell=True, capture_output=True, timeout=1)
        self.assertLess(time.monotonic() - started, 3.0)
        self.assertEqual(caught.exception.stdout, b"hi\n")
        self.assertTrue(marked_pids(self.mark), "the background child survives")

    def test_the_recipe_from_the_python_docs_blocks(self):
        started = time.monotonic()
        with subprocess.Popen(
            COMMAND, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
        ) as process:
            try:
                process.communicate(timeout=1)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
        self.assertGreater(time.monotonic() - started, 3.5)

    def test_asyncio_wait_for_times_out_and_leaves_the_child(self):
        async def attempt():
            process = await asyncio.create_subprocess_shell(COMMAND, stdout=asyncio.subprocess.PIPE)
            started = time.monotonic()
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(process.communicate(), 1)
            self.assertLess(time.monotonic() - started, 3.0)
            self.assertTrue(marked_pids(self.mark), "the background child survives")
            # Let the pipe close before the loop does.
            kill_marked(self.mark)
            await process.communicate()

        asyncio.run(attempt())
