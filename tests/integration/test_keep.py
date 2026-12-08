"""leftovers="keep": what finishes running stays running, writing to a private log."""

import os
import signal
import stat
import subprocess
import sys
import tempfile
import time

import heldpipe
from tests.support import ProcessTestCase, marked_pids, wait_until


class KeepCase(ProcessTestCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def keep(self, command, **options):
        options.setdefault("log_dir", self.folder)
        return heldpipe.run(command, leftovers="keep", **options)


class KeptTest(KeepCase):
    def setUp(self):
        super().setUp()
        self.leaves_processes = True

    def test_the_child_stays_alive_and_keeps_writing(self):
        started = time.monotonic()
        result = self.keep(
            "echo up; (i=0; while [ $i -lt 40 ]; do echo tick; echo err >&2; sleep 0.1;"
            " i=$((i+1)); done) &"
        )
        self.assertLess(time.monotonic() - started, 3)
        self.assertEqual((result.exit_code, result.timed_out), (0, False))
        self.assertTrue(result.output.startswith("up\n"))
        self.assertTrue(result.leftovers)
        self.assertEqual({item.status for item in result.leftovers}, {"kept"})
        self.assertFalse(result.output_still_open)
        self.assertEqual(os.path.dirname(result.log_path), self.folder)
        self.assertEqual(stat.S_IMODE(os.stat(result.log_path).st_mode), 0o600)
        size = os.path.getsize(result.log_path)
        self.assertTrue(wait_until(lambda: os.path.getsize(result.log_path) > size + 20, 3))
        self.assertTrue(marked_pids(self.mark))

    def test_a_kept_writer_survives_the_end_of_the_call(self):
        # With a pipe it would get SIGPIPE on its next write.
        result = self.keep("(sleep 0.6; echo late; sleep 3) & echo early")
        self.assertEqual(result.output, "early\n")

        def log():
            with open(result.log_path) as handle:
                return handle.read()

        self.assertTrue(wait_until(lambda: log() == "early\nlate\n", 3))
        self.assertTrue(marked_pids(self.mark), "the subshell should have outlived its write")

    def test_output_is_cut_from_the_log(self):
        result = self.keep("printf 0123456789; sleep 4 &", max_output=4)
        self.assertEqual(result.output, "01\n[heldpipe: 6 bytes omitted]\n89")
        self.assertEqual((result.total_bytes, result.truncated), (10, True))
        self.assertEqual(os.path.getsize(result.log_path), 10)

    def test_default_log_directory_and_a_relative_one(self):
        result = heldpipe.run("sleep 4 &", leftovers="keep")
        self.addCleanup(os.unlink, result.log_path)
        self.assertEqual(os.path.dirname(result.log_path), tempfile.gettempdir())
        self.assertTrue(os.path.basename(result.log_path).startswith("heldpipe-"))
        previous = os.getcwd()
        os.chdir(self.folder)
        try:
            relative = heldpipe.run("sleep 4 &", leftovers="keep", log_dir=".", cwd="/")
        finally:
            os.chdir(previous)
        self.assertEqual(os.path.dirname(relative.log_path), os.path.realpath(self.folder))

    def test_non_utf8_log_directory(self):
        folder = os.path.join(os.fsencode(self.folder), b"caf\xe9")
        os.mkdir(folder)
        result = self.keep("sleep 4 &", log_dir=folder)
        self.assertTrue(os.path.exists(result.log_path))

    def test_a_script_writing_to_dev_stderr_truncates_the_log(self):
        # Documented difference from kill mode.
        result = self.keep("echo first; echo second > /dev/stderr; sleep 4 &")
        self.assertEqual(result.output, "second\n")


class NothingKeptTest(KeepCase):
    def test_no_log_when_nothing_is_left(self):
        result = self.keep("echo ok")
        self.assertEqual((result.output, result.log_path, result.leftovers), ("ok\n", None, ()))
        self.assertEqual(os.listdir(self.folder), [])

    def test_a_timeout_kills_everything_and_removes_the_log(self):
        result = self.keep("echo start; sleep 11 & sleep 12", timeout=1)
        self.assertEqual(
            (result.output, result.timed_out, result.log_path), ("start\n", True, None)
        )
        self.assertEqual({item.status for item in result.leftovers}, {"killed"})
        self.assertEqual(os.listdir(self.folder), [])
        self.assertEqual(marked_pids(self.mark), [])

    def test_errors_leave_no_log(self):
        with self.assertRaises(FileNotFoundError):
            self.keep(["heldpipe-no-such-program"])
        self.assertEqual(os.listdir(self.folder), [])

    def test_bad_log_directory(self):
        with self.assertRaises(FileNotFoundError) as caught:
            self.keep("true", log_dir=os.path.join(self.folder, "absent"))
        self.assertEqual(caught.exception.heldpipe_stage, "log_dir")
        with self.assertRaises(NotADirectoryError):
            self.keep("true", log_dir="/etc/hostname")

    def test_a_cancel_kills_and_removes_the_log(self):
        with self.assertRaisesRegex(heldpipe.SupervisorError, "SIGTERM"):
            self.keep("sleep 11 & kill $PPID; sleep 12")
        self.assertEqual(os.listdir(self.folder), [])
        self.assertEqual(marked_pids(self.mark), [])

    def test_an_interrupted_or_killed_caller_keeps_nothing(self):
        for signum in (signal.SIGINT, signal.SIGKILL):
            with self.subTest(signum=signum):
                program = (
                    "import os, signal, heldpipe\n"
                    "signal.signal(signal.SIGINT, signal.default_int_handler)\n"
                    "heldpipe.run(f'sleep 11 & echo > /proc/{os.getpid()}/fd/1; sleep 12',\n"
                    f"             leftovers='keep', log_dir={self.folder!r})\n"
                )
                caller = subprocess.Popen(
                    [sys.executable, "-c", program],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                )
                with caller:
                    self.assertEqual(caller.stdout.readline(), b"\n")
                    caller.send_signal(signum)
                    caller.wait(timeout=8)
                self.assertTrue(wait_until(lambda: not marked_pids(self.mark), 5))
                self.assertEqual(os.listdir(self.folder), [])
