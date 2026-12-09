"""heldpipe.run against real processes: the eight fixtures and the time guarantees.

A pass takes about a second and a failure ten seconds or more.
"""

import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

import heldpipe
from heldpipe import _api
from tests.support import MARK, ProcessTestCase, marked_pids


class RunCase(ProcessTestCase):
    shell = "/bin/sh"

    def run_timed(self, command, **options):
        options.setdefault("shell", self.shell)
        started = time.monotonic()
        result = heldpipe.run(command, **options)
        self.elapsed = time.monotonic() - started
        return result

    def assert_killed(self, result, *commands):
        self.assertEqual(sorted(item.command for item in result.leftovers), sorted(commands))
        self.assertEqual({item.status for item in result.leftovers}, {"killed"})
        self.assertEqual(result.leftover_count, len(commands))


class FixtureTest(RunCase):
    def test_background_child(self):
        result = self.run_timed("sleep 10 & echo done")
        self.assertLess(self.elapsed, 4)
        self.assertEqual((result.output, result.exit_code, result.timed_out), ("done\n", 0, False))
        self.assert_killed(result, "sleep 10")
        self.assertFalse(result.output_still_open)

    def test_child_holding_only_stderr(self):
        result = self.run_timed("sleep 10 >/dev/null & echo done")
        self.assertLess(self.elapsed, 4)
        self.assertEqual((result.output, result.exit_code), ("done\n", 0))
        self.assert_killed(result, "sleep 10")

    def test_double_fork_and_timeout(self):
        result = self.run_timed("echo start; (sleep 11 &); sleep 12", timeout=1)
        self.assertLess(self.elapsed, 5)
        self.assertEqual(
            (result.output, result.exit_code, result.timed_out), ("start\n", None, True)
        )
        # The foreground child counts as a leftover on a timeout. The shell does not.
        commands = {item.command for item in result.leftovers}
        self.assertLessEqual({"sleep 11"}, commands)
        self.assertLessEqual(commands, {"sleep 11", "sleep 12"})

    def test_setsid_child(self):
        result = self.run_timed("setsid sleep 10 & echo done")
        self.assertLess(self.elapsed, 4)
        self.assertEqual(result.output, "done\n")
        self.assert_killed(result, "sleep 10")

    def test_stdin_is_dev_null(self):
        result = self.run_timed("cat; echo done", timeout=5)
        self.assertLess(self.elapsed, 4)
        self.assertEqual((result.output, result.exit_code, result.leftovers), ("done\n", 0, ()))

    def test_child_that_ignores_sigterm(self):
        result = self.run_timed("echo start; trap '' TERM; sleep 10", timeout=1, kill_grace=0.5)
        self.assertGreater(self.elapsed, 1.4)
        self.assertLess(self.elapsed, 5)
        self.assertEqual((result.output, result.timed_out), ("start\n", True))
        self.assertNotIn("survived", {item.status for item in result.leftovers})

    def test_background_flood(self):
        result = self.run_timed("yes & sleep 0.3; echo end", max_output=4096)
        self.assertLess(self.elapsed, 4)
        self.assertEqual(result.exit_code, 0)
        self.assertTrue(result.truncated)
        self.assertLess(len(result.output_bytes), 4200)
        self.assertGreater(result.total_bytes, 100_000)

    def test_control(self):
        result = self.run_timed("echo ok")
        self.assertLess(self.elapsed, 2)
        self.assertEqual((result.output, result.exit_code, result.ok), ("ok\n", 0, True))
        self.assertEqual((result.leftovers, result.leftover_count), ((), 0))
        self.assertEqual((result.truncated, result.total_bytes, result.log_path), (False, 3, None))


@unittest.skipUnless(os.path.exists("/bin/bash"), "bash not installed")
class BashFixtureTest(FixtureTest):
    shell = "/bin/bash"


class BehaviourTest(RunCase):
    def test_exit_status_and_signals(self):
        self.assertEqual(self.run_timed("exit 7").exit_code, 7)
        self.assertEqual(self.run_timed("kill -TERM $$").exit_code, -15)
        self.assertEqual(self.run_timed(["false"]).exit_code, 1)

    def test_streams_are_merged_in_write_order(self):
        result = self.run_timed("echo 1; echo 2 >&2; echo 3")
        self.assertEqual(result.output, "1\n2\n3\n")

    def test_a_sequence_is_not_interpreted_by_a_shell(self):
        self.assertEqual(self.run_timed(["echo", "$HOME; exit 3"]).output, "$HOME; exit 3\n")

    def test_the_command_sees_only_the_three_standard_fds(self):
        extra = os.open("/dev/null", os.O_RDONLY)
        os.set_inheritable(extra, True)
        try:
            listing = self.run_timed(
                [
                    sys.executable,
                    "-c",
                    "import os\n"
                    "for fd in range(3, 1024):\n"
                    "    try: os.fstat(fd); print(fd)\n"
                    "    except OSError: pass",
                ]
            )
        finally:
            os.close(extra)
        self.assertEqual((listing.exit_code, listing.output), (0, ""))
        self.assertEqual(self.run_timed("readlink /proc/self/fd/0").output, "/dev/null\n")

    def test_exactly_the_given_environment(self):
        env = {"LC_ALL": "C", MARK: self.mark, "ODD": os.fsdecode(b"\xff x")}
        result = self.run_timed(["/usr/bin/env", "-0"], env=env)
        got = sorted(result.output_bytes.split(b"\0")[:-1])
        self.assertEqual(got, sorted(os.fsencode(f"{k}={v}") for k, v in env.items()))

    def test_non_utf8_argument_and_output_round_trip(self):
        result = self.run_timed(["printf", "%s", b"\xff\xfe"])
        self.assertEqual(result.output_bytes, b"\xff\xfe")
        self.assertEqual(result.output, "��")

    def test_cwd_and_a_stray_json_module(self):
        with tempfile.TemporaryDirectory() as folder:
            with open(os.path.join(folder, "json.py"), "w") as handle:
                handle.write("raise SystemExit('imported from the cwd')\n")
            previous = os.getcwd()
            os.chdir(folder)
            try:
                result = self.run_timed("pwd")
            finally:
                os.chdir(previous)
            self.assertEqual(result.output.strip(), os.path.realpath(folder))
            self.assertEqual(self.run_timed("pwd", cwd="/").output, "/\n")

    def test_exact_output_cap(self):
        result = self.run_timed("printf 0123456789", max_output=4)
        self.assertEqual(result.output, "01\n[heldpipe: 6 bytes omitted]\n89")
        self.assertEqual((result.total_bytes, result.truncated), (10, True))

    def test_large_output_is_complete_when_under_the_cap(self):
        result = self.run_timed("head -c 3000000 /dev/zero", max_output=4_000_000)
        self.assertEqual((len(result.output_bytes), result.truncated), (3_000_000, False))


class TimeGuaranteeTest(RunCase):
    def test_no_settle_wait_without_descendants(self):
        # `duration` is measured inside the supervisor, so it includes any settle wait
        # and excludes interpreter startup, which can itself take over 0.2 s.
        times = [self.run_timed("true").duration for _ in range(5)]
        self.assertLess(min(times), 0.2)

    def test_an_exit_just_before_the_deadline_is_not_a_timeout(self):
        result = self.run_timed("sleep 0.9; echo made it", timeout=1.5)
        self.assertEqual((result.timed_out, result.exit_code), (False, 0))

    def test_a_short_lived_child_is_not_a_leftover(self):
        result = self.run_timed("sleep 0.05 & echo hi")
        self.assertEqual(result.leftovers, ())

    def test_leftovers_that_ignore_sigterm_are_bounded_by_the_grace(self):
        result = self.run_timed("trap '' TERM; sleep 10 & echo hi", kill_grace=0.5)
        self.assertLess(self.elapsed, 0.2 + 0.5 + 2.2)
        self.assertGreater(self.elapsed, 0.6)
        self.assertEqual([item.status for item in result.leftovers], ["killed"])

    def test_zero_grace_goes_straight_to_sigkill(self):
        self.run_timed("trap 'sleep 5' TERM; sleep 10", timeout=0.5, kill_grace=0)
        self.assertLess(self.elapsed, 3)

    def test_a_flood_cannot_postpone_the_deadline(self):
        result = self.run_timed("yes", timeout=1, max_output=100)
        self.assertTrue(result.timed_out)
        self.assertLess(self.elapsed, 4)


class EscapeTest(RunCase):
    def test_deep_tree_with_new_sessions(self):
        result = self.run_timed(
            "setsid sh -c 'sh -c \"setsid sleep 13 & sleep 14\" & sleep 15' & echo hi"
        )
        self.assertLess(self.elapsed, 5)
        commands = {item.command for item in result.leftovers}
        self.assertLessEqual({"sleep 13", "sleep 14", "sleep 15"}, commands)

    def test_a_child_that_forks_again_on_sigterm(self):
        script = (
            "import os, signal, time\n"
            "def again(*_):\n"
            "    if os.fork() == 0:\n"
            "        os.setsid(); signal.signal(signal.SIGTERM, again); time.sleep(8)\n"
            "    os._exit(0)\n"
            "signal.signal(signal.SIGTERM, again)\n"
            "print('ready', flush=True)\n"
            "time.sleep(8)\n"
        )
        result = self.run_timed([sys.executable, "-c", script], timeout=1)
        self.assertLess(self.elapsed, 1 + 1 + 2.2 + 1)
        self.assertEqual(result.output, "ready\n")
        self.assertNotIn("survived", {item.status for item in result.leftovers})

    def test_a_stopped_child(self):
        result = self.run_timed("sleep 10 & kill -STOP $!; echo hi")
        self.assertLess(self.elapsed, 4)
        self.assertEqual([item.status for item in result.leftovers], ["killed"])

    def test_more_than_a_hundred_leftovers_are_counted(self):
        result = self.run_timed("i=0; while [ $i -lt 120 ]; do sleep 10 & i=$((i+1)); done")
        self.assertEqual((len(result.leftovers), result.leftover_count), (100, 120))


class MemoryTest(RunCase):
    """Peak memory must not follow the amount printed (hundreds of MiB here)."""

    def peak_of_supervisor(self, command):
        with tempfile.TemporaryDirectory() as folder:
            report = os.path.join(folder, "peak")
            result = self.run_timed(
                f"{command}; grep VmHWM /proc/$PPID/status > {report}", max_output=65536
            )
            with open(report) as handle:
                peak = int(handle.read().split()[1])
        self.assertGreater(result.total_bytes, 100 * 1024 * 1024)
        return peak

    def test_supervisor_with_a_foreground_flood(self):
        self.assertLess(self.peak_of_supervisor("timeout 2 yes"), 60 * 1024)

    def test_supervisor_with_a_background_flood(self):
        self.assertLess(self.peak_of_supervisor("timeout 5 yes & sleep 2"), 60 * 1024)

    def test_caller(self):
        # A fresh interpreter, so earlier tests do not hide the peak.
        program = (
            "import heldpipe\n"
            "result = heldpipe.run('timeout 2 yes', max_output=65536)\n"
            "peak = [l for l in open('/proc/self/status') if l.startswith('VmHWM')][0]\n"
            "print(result.total_bytes, peak.split()[1])\n"
        )
        done = subprocess.run(
            [sys.executable, "-c", program], capture_output=True, text=True, timeout=30, check=True
        )
        total, peak = map(int, done.stdout.split())
        self.assertGreater(total, 100 * 1024 * 1024)
        self.assertLess(peak, 60 * 1024)


class ErrorTest(RunCase):
    def test_missing_command(self):
        with self.assertRaises(FileNotFoundError) as caught:
            self.run_timed(["heldpipe-no-such-program"])
        self.assertEqual(caught.exception.filename, "heldpipe-no-such-program")

    def test_not_executable(self):
        with self.assertRaises(PermissionError):
            self.run_timed(["/etc/hostname"])

    def test_bad_cwd_and_shell(self):
        with self.assertRaises(FileNotFoundError) as caught:
            self.run_timed("true", cwd="/heldpipe/nowhere")
        self.assertEqual(caught.exception.heldpipe_stage, "cwd")
        with self.assertRaises(NotADirectoryError):
            self.run_timed("true", cwd="/etc/hostname")
        with self.assertRaises(FileNotFoundError):
            self.run_timed("true", shell="/heldpipe/no-shell")

    def test_refused_prctl_is_reported_and_nothing_runs(self):
        broken = _api._source("_supervisor.py").replace(
            "PR_SET_CHILD_SUBREAPER = 36", "PR_SET_CHILD_SUBREAPER = 9999"
        )
        with tempfile.TemporaryDirectory() as folder:
            trace = os.path.join(folder, "ran")
            with mock.patch.object(_api, "_source", lambda name: broken):
                with self.assertRaises(heldpipe.UnsupportedPlatformError):
                    heldpipe.run(["touch", trace])
            self.assertFalse(os.path.exists(trace))

    def test_a_crashing_supervisor_raises_with_its_complaint(self):
        with mock.patch.object(_api, "_source", lambda name: "raise SystemExit('kaput')"):
            with self.assertRaisesRegex(heldpipe.SupervisorError, "kaput"):
                heldpipe.run("true")

    def test_a_bug_after_the_spawn_leaves_nothing_running(self):
        broken = (
            _api._source("_supervisor.py")
            .replace(
                "        entries, count = self.leftovers()\n", "        raise RuntimeError('bug')\n"
            )
            .replace("        self.kill_all()\n        raise", "        raise")
        )
        with mock.patch.object(_api, "_source", lambda name: broken):
            with self.assertRaisesRegex(heldpipe.SupervisorError, "RuntimeError: bug"):
                heldpipe.run("sleep 10 & echo hi")


class UnreachableTest(RunCase):
    def test_what_cannot_be_killed_is_reported_as_survived(self):
        harmless = _api._source("_supervisor.py").replace("os.kill(pid, signum)", "pass")
        self.leaves_processes = True
        with mock.patch.object(_api, "_source", lambda name: harmless):
            result = self.run_timed("sleep 6 & echo hi", kill_grace=0.2)
        self.assertLess(self.elapsed, 5)
        self.assertEqual([item.status for item in result.leftovers], ["survived"])
        self.assertEqual((result.output, result.output_still_open), ("hi\n", True))
        self.assertEqual(len(marked_pids(self.mark)), 1)

    def test_a_pipe_held_from_outside_does_not_hold_the_call(self):
        with tempfile.TemporaryDirectory() as folder:
            pidfile = os.path.join(folder, "pid")
            held = []

            def hold():
                while not (os.path.exists(pidfile) and os.path.getsize(pidfile)):
                    time.sleep(0.01)
                with open(pidfile) as handle:
                    held.append(os.open(f"/proc/{int(handle.read())}/fd/1", os.O_WRONLY))

            holder = threading.Thread(target=hold, daemon=True)
            holder.start()
            try:
                result = self.run_timed(f"echo $$ > {pidfile}; echo hi; sleep 0.5", timeout=10)
                holder.join(5)
            finally:
                for fd in held:
                    os.close(fd)
        self.assertLess(self.elapsed, 3)
        self.assertEqual((result.output, result.exit_code), ("hi\n", 0))
        self.assertTrue(result.output_still_open)
