"""What happens when someone dies or is interrupted in the middle of a call."""

import asyncio
import os
import signal
import subprocess
import sys
import tempfile
import threading
import time
from unittest import mock

import heldpipe
from heldpipe import _api
from tests.support import ProcessTestCase, describe, marked_pids, wait_until

# The command writes an empty line to the caller's stdout once it is running.
# SIGINT is restored because a shell may start the tests with it ignored.
CALLER = """
import os, signal, heldpipe
signal.signal(signal.SIGINT, signal.default_int_handler)
command = f'setsid sleep 21 & (sleep 22 &); echo > /proc/{os.getpid()}/fd/1; sleep 23'
try:
    heldpipe.run(command, timeout=60)
except KeyboardInterrupt:
    print('interrupted', flush=True)
"""


class CallerCase(ProcessTestCase):
    def sleeps(self):
        found = []
        for pid in marked_pids(self.mark):
            text = describe(pid)
            if "b'sleep 2" in text:
                found.append(text)
        return found

    def start_caller(self, program=CALLER):
        caller = subprocess.Popen(
            [sys.executable, "-c", program], stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        self.addCleanup(self.finish, caller)
        return caller

    def finish(self, caller):
        caller.kill()
        caller.wait()
        caller.stdout.close()
        caller.stderr.close()

    def nothing_left(self, timeout=6):
        self.assertTrue(
            wait_until(lambda: not marked_pids(self.mark), timeout),
            [describe(pid) for pid in marked_pids(self.mark)],
        )


class CallerDiesTest(CallerCase):
    def setUp(self):
        super().setUp()
        self.caller = self.start_caller()
        self.assertEqual(self.caller.stdout.readline(), b"\n")
        self.assertTrue(wait_until(lambda: len(self.sleeps()) == 3))

    def test_ctrl_c_cancels_and_nothing_is_left_when_it_is_reraised(self):
        started = time.monotonic()
        self.caller.send_signal(signal.SIGINT)
        self.assertEqual(self.caller.stdout.readline(), b"interrupted\n")
        self.assertEqual(self.sleeps(), [])
        self.assertLess(time.monotonic() - started, 4)
        self.assertEqual(self.caller.wait(timeout=5), 0)

    def test_sigkill_of_the_caller(self):
        self.caller.kill()
        self.caller.wait()
        self.nothing_left()


class ForkedCallerTest(CallerCase):
    def test_caller_killed_while_a_fork_of_it_keeps_the_pipes_open(self):
        caller = self.start_caller(
            "import os, threading, time, heldpipe\n"
            "threading.Thread(target=heldpipe.run, args=('sleep 24',)).start()\n"
            "time.sleep(1)\n"
            "if os.fork() == 0:\n"
            "    time.sleep(8); os._exit(0)\n"
            "print(flush=True)\n"
            "time.sleep(30)\n"
        )
        self.assertEqual(caller.stdout.readline(), b"\n")
        self.assertTrue(wait_until(lambda: self.sleeps()))
        caller.kill()
        caller.wait()
        self.assertTrue(wait_until(lambda: not self.sleeps(), 4), self.sleeps())
        # Only the fork is left; the hygiene check would also see a supervisor.
        self.assertTrue(wait_until(lambda: len(marked_pids(self.mark)) == 1, 4))
        self.leaves_processes = True


class SupervisorSignalTest(ProcessTestCase):
    def run_in_thread(self, command, **options):
        outcome = []

        def call():
            try:
                outcome.append(heldpipe.run(command, **options))
            except BaseException as exc:
                outcome.append(exc)

        thread = threading.Thread(target=call)
        thread.start()
        return thread, outcome

    def test_termination_signals_to_the_supervisor_cancel_the_call(self):
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            with self.subTest(signum=signum):
                started = time.monotonic()
                result = None
                try:
                    result = heldpipe.run(f"sleep 21 & kill -{int(signum)} $PPID; sleep 22")
                except heldpipe.SupervisorError as exc:
                    self.assertIn(signum.name, str(exc))
                self.assertIsNone(result)
                self.assertLess(time.monotonic() - started, 4)
                self.assertEqual(marked_pids(self.mark), [])

    def test_a_command_writing_into_the_supervisors_pipe(self):
        # Not a security boundary, but it must fail as a heldpipe error.
        with self.assertRaises(heldpipe.SupervisorError):
            heldpipe.run("echo '{}' > /proc/$PPID/fd/1; sleep 1")
        self.assertTrue(wait_until(lambda: not marked_pids(self.mark), 5))

    def test_a_killed_supervisor_raises_quickly(self):
        self.leaves_processes = True  # documented: other descendants may keep running
        started = time.monotonic()
        with self.assertRaises(heldpipe.SupervisorError):
            heldpipe.run("(sleep 4 &); kill -9 $PPID; sleep 5")
        self.assertLess(time.monotonic() - started, 3)

    def test_the_command_process_dies_with_a_killed_supervisor(self):
        with self.assertRaises(heldpipe.SupervisorError):
            heldpipe.run(["sh", "-c", "kill -9 $PPID; exec sleep 25"])
        self.assertTrue(wait_until(lambda: not marked_pids(self.mark), 3))

    def test_a_stopped_supervisor_is_continued(self):
        started = time.monotonic()
        result = heldpipe.run("echo hi; kill -STOP $PPID", timeout=1, kill_grace=0.5)
        self.assertEqual((result.exit_code, result.timed_out, result.output), (0, False, "hi\n"))
        self.assertLess(time.monotonic() - started, 1 + 0.5 + 8)

    def test_a_silent_supervisor_is_killed_at_the_backstop(self):
        silent = "import time; time.sleep(60)"
        with mock.patch.object(_api, "_source", lambda name: silent):
            started = time.monotonic()
            with self.assertRaisesRegex(heldpipe.SupervisorError, "in time"):
                heldpipe.run("true", timeout=0.5, kill_grace=0)
        self.assertLess(time.monotonic() - started, 0.5 + 8)

    def test_an_exception_in_the_caller_cancels_before_it_propagates(self):
        class Stop(BaseException):
            pass

        def interrupt(*_):
            raise Stop

        previous = signal.signal(signal.SIGALRM, interrupt)
        try:
            signal.setitimer(signal.ITIMER_REAL, 0.8)
            with self.assertRaises(Stop):
                heldpipe.run("setsid sleep 21 & sleep 22", timeout=30)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous)
        self.assertEqual(marked_pids(self.mark), [])

    def test_concurrent_calls_do_not_touch_each_other(self):
        results = {}

        def call(number):
            late = number % 5 == 0
            results[number] = heldpipe.run(
                f"echo out-{number}; sleep 30.{number:02d} & "
                + ("sleep 20" if late else "sleep 0.5"),
                timeout=1.5 if late else 20,
            )

        threads = [threading.Thread(target=call, args=(number,)) for number in range(20)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertEqual(sorted(results), list(range(20)))
        for number, result in results.items():
            self.assertEqual(result.output, f"out-{number}\n")
            self.assertEqual(result.timed_out, number % 5 == 0)
            commands = {item.command for item in result.leftovers}
            expected = {f"sleep 30.{number:02d}"}
            if result.timed_out:
                expected.add("sleep 20")
            self.assertEqual(commands, expected)

    def test_nested_calls(self):
        program = "import heldpipe; print(heldpipe.run('sleep 21 & echo inner').output, end='')"
        result = heldpipe.run([sys.executable, "-c", program], timeout=20)
        self.assertEqual((result.output, result.exit_code, result.leftovers), ("inner\n", 0, ()))


class DocumentedBehaviourTest(ProcessTestCase):
    """Claims the README makes."""

    def test_an_inner_keep_is_treated_by_the_outer_calls_rule(self):
        program = (
            "import heldpipe, os\n"
            "r = heldpipe.run('sleep 21 &', leftovers='keep')\n"
            "os.unlink(r.log_path)\n"
            "print(r.leftovers[0].status)\n"
        )
        result = heldpipe.run([sys.executable, "-c", program], timeout=20)
        self.assertEqual(result.output, "kept\n")
        self.assertEqual(
            [(i.command, i.status) for i in result.leftovers], [("sleep 21", "killed")]
        )

    def test_cancelling_an_asyncio_wait_does_not_stop_the_command(self):
        seen = []

        async def main():
            call = asyncio.to_thread(heldpipe.run, "sleep 21", timeout=2)
            with self.assertRaises(asyncio.TimeoutError):
                await asyncio.wait_for(call, 0.7)
            seen.extend(marked_pids(self.mark))

        asyncio.run(main())  # returns once the worker thread is done
        self.assertTrue(seen, "the command should still have been running")

    def test_a_grandchild_behind_a_stubborn_parent_gets_only_sigkill(self):
        child = (
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, lambda *a: print('got TERM', flush=True))\n"
            "time.sleep(21)\n"
        )
        parent = (
            "import signal, subprocess, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "subprocess.Popen([sys.executable, '-c', sys.argv[1]])\n"
            "time.sleep(21)\n"
        )
        result = heldpipe.run([sys.executable, "-c", parent, child], timeout=1, kill_grace=0.5)
        self.assertEqual(result.output, "")
        self.assertEqual([item.status for item in result.leftovers], ["killed"])

    def test_a_caller_without_standard_streams(self):
        with tempfile.NamedTemporaryFile("r") as report:
            program = (
                "import os, heldpipe\n"
                "for fd in (0, 1, 2): os.close(fd)\n"
                "r = heldpipe.run('echo ok; echo err >&2')\n"
                f"open({report.name!r}, 'w').write(r.output)\n"
            )
            done = subprocess.run([sys.executable, "-c", program], timeout=20)
            self.assertEqual((done.returncode, report.read()), (0, "ok\nerr\n"))


class SignalStateTest(ProcessTestCase):
    """The caller's signal settings must not leak into the supervisor or the command."""

    def caller_output(self, program):
        done = subprocess.run(
            [sys.executable, "-c", program], capture_output=True, text=True, timeout=30
        )
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_caller_ignoring_sigchld(self):
        output = self.caller_output(
            "import signal, heldpipe\n"
            "signal.signal(signal.SIGCHLD, signal.SIG_IGN)\n"
            "r = heldpipe.run('sleep 21 & exit 3')\n"
            "print(r.exit_code, len(r.leftovers), signal.getsignal(signal.SIGCHLD).name)\n"
        )
        self.assertEqual(output, "3 1 SIG_IGN\n")

    def test_caller_with_blocked_and_ignored_signals(self):
        output = self.caller_output(
            "import signal, heldpipe\n"
            "signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM, signal.SIGCHLD])\n"
            "for s in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):\n"
            "    signal.signal(s, signal.SIG_IGN)\n"
            "r = heldpipe.run('grep -E \"^Sig(Blk|Ign)\" /proc/self/status', timeout=5)\n"
            "print(r.output, end='')\n"
            "r = heldpipe.run('sleep 21', timeout=0.5, kill_grace=5)\n"
            "print(r.duration < 3)\n"
        )
        lines = dict(line.split(":") for line in output.splitlines()[:2])
        self.assertEqual(int(lines["SigBlk"], 16), 0)
        # 32 and 33 are glibc's own. Since CPython 3.13 a process started by subprocess
        # can arrive with them ignored, and no Python code can change that.
        glibc_internal = (1 << 31) | (1 << 32)
        self.assertEqual(int(lines["SigIgn"], 16) & ~glibc_internal, 0)
        self.assertEqual(output.splitlines()[2], "True")

    def test_run_from_a_worker_thread_changes_nothing_in_the_caller(self):
        output = self.caller_output(
            "import signal, threading, heldpipe, ctypes\n"
            "def state():\n"
            "    mask = signal.pthread_sigmask(signal.SIG_BLOCK, [])\n"
            "    return signal.getsignal(signal.SIGCHLD), mask\n"
            "def work():\n"
            "    before = state()\n"
            "    r = heldpipe.run('sleep 21 & echo ok')\n"
            "    after = state()\n"
            "    flag = ctypes.c_int(-1)\n"
            "    ctypes.CDLL(None).prctl(37, ctypes.byref(flag), 0, 0, 0)\n"
            "    print(r.output.strip(), before == after, flag.value, threading.active_count())\n"
            "t = threading.Thread(target=work); t.start(); t.join()\n"
        )
        self.assertEqual(output, "ok True 0 2\n")


class ResourceTest(ProcessTestCase):
    def test_no_fds_or_zombies_after_many_calls_and_errors(self):
        heldpipe.run("true")
        before = sorted(os.listdir("/proc/self/fd"))
        for _ in range(100):
            heldpipe.run("true")
            with self.assertRaises(FileNotFoundError):
                heldpipe.run(["heldpipe-no-such-program"])
        for _ in range(3):
            heldpipe.run("sleep 21 & sleep 22", timeout=0.05)
            with self.assertRaises(heldpipe.SupervisorError):
                heldpipe.run("exec sh -c 'kill -9 $PPID'")
        self.assertEqual(sorted(os.listdir("/proc/self/fd")), before)
