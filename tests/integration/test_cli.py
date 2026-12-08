"""`python -m heldpipe run` as a user or another language would call it."""

import base64
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time

from tests.support import ProcessTestCase, marked_pids, wait_until

HELDPIPE = [sys.executable, "-m", "heldpipe"]


def restore_signals():
    # A shell may start the tests with SIGINT ignored, which the CLI respects.
    for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(signum, signal.SIG_DFL)


class CliCase(ProcessTestCase):
    def heldpipe(self, *words):
        return subprocess.run([*HELDPIPE, *words], capture_output=True, timeout=30)


class RunTest(CliCase):
    def test_a_clean_success_is_silent(self):
        done = self.heldpipe("run", "--", "echo hi")
        self.assertEqual((done.returncode, done.stdout, done.stderr), (0, b"hi\n", b""))

    def test_output_is_byte_for_byte(self):
        done = self.heldpipe("run", "--", "printf", r"\377\000\r\n\033x")
        self.assertEqual((done.stdout, done.stderr), (b"\xff\x00\r\n\x1bx", b""))

    def test_one_argument_is_a_shell_string_and_more_are_an_argv(self):
        self.assertEqual(self.heldpipe("run", "--", "echo $((1+1))").stdout, b"2\n")
        self.assertEqual(self.heldpipe("run", "--", "echo", "$((1+1))").stdout, b"$((1+1))\n")
        self.assertEqual(self.heldpipe("run", "--", "echo", "--", "-x").stdout, b"-- -x\n")

    def test_leftovers_are_reported_and_do_not_change_the_status(self):
        done = self.heldpipe("run", "--timeout", "30", "--", "sleep 10 & echo done")
        self.assertEqual((done.returncode, done.stdout), (0, b"done\n"))
        self.assertRegex(
            done.stderr.decode(),
            r"^heldpipe: command exited 0; 1 process was still running and was killed\n"
            r"heldpipe:   killed    \d+  sleep 10\n$",
        )

    def test_exit_statuses(self):
        for command, status in (("exit 3", 3), ("exit 255", 255), ("kill -KILL $$", 137)):
            with self.subTest(command=command):
                self.assertEqual(self.heldpipe("run", "--", command).returncode, status)
        done = self.heldpipe("run", "--timeout", "0.5", "--", "echo start; sleep 20")
        self.assertEqual((done.returncode, done.stdout), (124, b"start\n"))
        self.assertIn(b"command timed out after 0.5 s and was stopped", done.stderr)

    def test_commands_that_cannot_run(self):
        done = self.heldpipe("run", "--", "heldpipe-nope", "x")
        self.assertEqual(done.returncode, 127)
        self.assertEqual(done.stderr, b"heldpipe: error: no such command: heldpipe-nope\n")
        self.assertEqual(self.heldpipe("run", "--", "/etc/hostname", "x").returncode, 126)
        self.assertEqual(self.heldpipe("run", "--cwd", "/no/where", "--", "true").returncode, 125)
        done = self.heldpipe("run", "--timeout", "-1", "--", "true")
        self.assertEqual(done.returncode, 125)
        self.assertEqual(done.stderr, b"heldpipe: error: timeout must be greater than 0\n")

    def test_json(self):
        done = self.heldpipe("run", "--json", "--", "sleep 10 & echo done")
        self.assertEqual((done.returncode, done.stderr), (0, b""))
        data = json.loads(done.stdout)
        self.assertEqual((data["schema"], data["exit_code"], data["output"]), (1, 0, "done\n"))
        self.assertEqual(data["leftovers"][0]["command"], "sleep 10")
        self.assertNotIn("output_base64", data)
        data = json.loads(self.heldpipe("run", "--json", "--", r"printf '\377'; exit 124").stdout)
        self.assertEqual(base64.b64decode(data["output_base64"]), b"\xff")
        self.assertEqual((data["exit_code"], data["timed_out"]), (124, False))

    def test_json_error(self):
        done = self.heldpipe("run", "--json", "--", "heldpipe-nope", "x")
        self.assertEqual((done.returncode, done.stderr), (127, b""))
        self.assertEqual(
            json.loads(done.stdout),
            {
                "schema": 1,
                "error": {"type": "FileNotFoundError", "message": "no such command: heldpipe-nope"},
            },
        )

    def test_output_cap_cwd_and_keep(self):
        done = self.heldpipe("run", "--max-output", "4", "--", "printf 0123456789")
        self.assertIn(b"heldpipe: output cut: kept 4 of 10 bytes", done.stderr)
        self.assertEqual(self.heldpipe("run", "--cwd", "/", "--", "pwd").stdout, b"/\n")
        self.leaves_processes = True
        with tempfile.TemporaryDirectory() as folder:
            done = self.heldpipe(
                "run", "--leftovers", "keep", "--log-dir", folder, "--", "sleep 5 & echo up"
            )
            self.assertEqual((done.returncode, done.stdout), (0, b"up\n"))
            log = re.search(rb"heldpipe:   log: (.+)\n", done.stderr).group(1)
            self.assertEqual(os.path.dirname(os.fsdecode(log)), folder)
            self.assertIn(b"1 process was left running", done.stderr)

    def test_hostile_process_names_cannot_reach_the_terminal(self):
        script = "import time; time.sleep(10)  # \x1b[2J\x1b]0;owned\x07"
        done = self.heldpipe(
            "run",
            "--",
            sys.executable,
            "-c",
            "import subprocess, sys; subprocess.Popen([sys.executable, '-c', sys.argv[1]])",
            script,
        )
        self.assertIn(b"killed", done.stderr)
        self.assertNotIn(b"\x1b", done.stderr)
        self.assertNotIn(b"\x07", done.stderr)

    def test_a_reader_that_leaves_early(self):
        done = subprocess.run(
            f"{sys.executable} -m heldpipe run -- 'yes | head -c 5000000' | head -n 1",
            shell=True,
            capture_output=True,
            timeout=30,
        )
        self.assertEqual(done.stdout, b"y\n")
        self.assertNotIn(b"Traceback", done.stderr)
        self.assertNotIn(b"BrokenPipe", done.stderr)


class SignalTest(CliCase):
    def test_signals_clean_up_before_heldpipe_exits(self):
        for signum, status in ((signal.SIGINT, 130), (signal.SIGTERM, 143), (signal.SIGHUP, 129)):
            with self.subTest(signum=signum.name):
                cli = subprocess.Popen(
                    [*HELDPIPE, "run", "--", "setsid sleep 21 & sleep 22"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    preexec_fn=restore_signals,
                )
                with cli:
                    # heldpipe, its supervisor, the shell and both sleeps
                    self.assertTrue(wait_until(lambda: len(marked_pids(self.mark)) == 5))
                    started = time.monotonic()
                    cli.send_signal(signum)
                    out, err = cli.communicate(timeout=10)
                self.assertLess(time.monotonic() - started, 4)
                self.assertEqual((cli.returncode, out, err), (status, b"", b""))
                self.assertEqual(marked_pids(self.mark), [])
