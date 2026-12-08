"""Exit statuses and the words heldpipe prints. No processes."""

import contextlib
import errno
import io
import unittest

import heldpipe
from heldpipe import _cli
from tests.unit.test_result import result


def leftover(status="killed", pid=48213, command="sleep 10"):
    return heldpipe.Leftover(pid, command, status)


def notes(timeout=30.0, max_output=1_048_576, **changes):
    return _cli.notes(result(**changes), timeout, max_output)


def os_error(number, stage, filename="nope"):
    exc = OSError(number, "reason", filename)
    exc.heldpipe_stage = stage
    return exc


class ExitStatusTest(unittest.TestCase):
    def test_the_commands_own_status_signals_and_timeouts(self):
        self.assertEqual(_cli.exit_status(result(exit_code=0)), 0)
        self.assertEqual(_cli.exit_status(result(exit_code=255)), 255)
        self.assertEqual(_cli.exit_status(result(exit_code=-9)), 137)
        self.assertEqual(_cli.exit_status(result(exit_code=None, timed_out=True)), 124)

    def test_commands_that_cannot_run(self):
        cases = {
            os_error(errno.ENOENT, "command"): (127, "no such command: nope"),
            os_error(errno.EACCES, "command"): (126, "cannot run nope: reason"),
            os_error(errno.ENOEXEC, "command"): (126, "cannot run nope: reason"),
            os_error(errno.ENOENT, "cwd", "/no"): (125, "cannot use --cwd /no: reason"),
            os_error(errno.ENOENT, "log_dir", "/no/x.log"): (
                125,
                "cannot create the log in /no: reason",
            ),
        }
        for exc, expected in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(_cli.failure(exc), expected)
        self.assertEqual(_cli.failure(os_error(errno.EAGAIN, "command"))[0], 125)
        self.assertEqual(_cli.failure(heldpipe.SupervisorError("died")), (125, "died"))


class NotesTest(unittest.TestCase):
    def test_a_clean_success_says_nothing(self):
        self.assertEqual(notes(leftovers=(), leftover_count=0), [])
        self.assertEqual(notes(leftovers=(), leftover_count=0, exit_code=3), [])

    def test_killed_leftover(self):
        self.assertEqual(
            notes(),
            [
                "command exited 0; 1 process was still running and was killed",
                "  killed    48213  sleep 10",
            ],
        )

    def test_timeout(self):
        two = (leftover(), leftover(pid=2))
        lines = notes(exit_code=None, timed_out=True, leftovers=two, leftover_count=2)
        self.assertEqual(
            lines[0], "command timed out after 30 s and was stopped; 2 processes killed"
        )
        alone = notes(timeout=2.5, exit_code=None, timed_out=True, leftovers=(), leftover_count=0)
        self.assertEqual(alone, ["command timed out after 2.5 s and was stopped"])

    def test_kept(self):
        lines = notes(leftovers=(leftover("kept"),), log_path="/tmp/heldpipe-x.log")
        self.assertEqual(
            lines,
            [
                "command exited 0; 1 process was left running",
                "  kept      48213  sleep 10",
                "  log: /tmp/heldpipe-x.log",
            ],
        )

    def test_survivors_hidden_entries_cut_output_and_held_pipe(self):
        lines = notes(
            max_output=100,
            exit_code=-15,
            leftovers=(leftover("survived"), leftover()),
            leftover_count=5,
            truncated=True,
            total_bytes=999,
            output_still_open=True,
        )
        self.assertEqual(
            lines,
            [
                "command was ended by SIGTERM; 4 processes were still running and were killed",
                "  survived  48213  sleep 10",
                "  killed    48213  sleep 10",
                "  and 3 more",
                "1 process could not be killed",
                "output cut: kept 100 of 999 bytes",
                "something still holds the output open; stopped reading",
            ],
        )

    def test_no_terminal_escapes(self):
        self.assertEqual(_cli.printable("a\x1b[2J\r\nb‮ é"), "a?[2J??b? é")


class UsageTest(unittest.TestCase):
    def status_of(self, *argv):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            with self.assertRaises(SystemExit) as caught:
                _cli.main(list(argv))
        return caught.exception.code, out.getvalue(), err.getvalue()

    def test_usage_errors_exit_125(self):
        for argv in (
            [],
            ["run"],
            ["run", "true"],
            ["run", "--"],
            ["run", "--timeout", "x", "--", "true"],
            ["run", "--leftovers", "maybe", "--", "true"],
            ["run", "--time", "1", "--", "true"],
            ["unknown"],
        ):
            with self.subTest(argv=argv):
                code, out, err = self.status_of(*argv)
                self.assertEqual((code, out), (125, ""))
                self.assertIn("heldpipe: error: ", err)

    def test_help_and_version(self):
        self.assertEqual(self.status_of("--version"), (0, "heldpipe 0.1.0\n", ""))
        for argv in (["--help"], ["run", "--help"]):
            code, out, _ = self.status_of(*argv)
            self.assertEqual(code, 0)
            self.assertIn("usage: heldpipe", out)
