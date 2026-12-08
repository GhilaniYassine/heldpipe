"""`check` and `demo` against real runners, including ones that try to fool it."""

import json
import os
import signal
import subprocess
import sys
import tempfile
import textwrap
import time

from heldpipe import _check
from tests.integration.test_cli import HELDPIPE, restore_signals
from tests.support import MARK, ProcessTestCase, marked_pids, wait_until

RUNNERS = textwrap.dedent('''
    import asyncio, os, signal, subprocess, time, types

    def sh(command, timeout, **options):
        """A runner with the common bug."""
        return subprocess.run(command, shell=True, capture_output=True, timeout=timeout, **options)

    def good(command, timeout):
        import heldpipe
        print("noise on the runner's own stdout")
        return heldpipe.run(command, timeout=timeout)

    def as_text(command, timeout):
        return good(command, timeout).output

    def as_bytes(command, timeout):
        return good(command, timeout).output_bytes

    async def as_coroutine(command, timeout):
        return await asyncio.to_thread(as_text, command, timeout)

    def as_streams(command, timeout):
        return types.SimpleNamespace(stdout="", stderr=as_text(command, timeout))

    def no_timeout(command, timeout):
        return subprocess.run(command, shell=True, capture_output=True)

    def forks_a_daemon(command, timeout):
        subprocess.Popen(["setsid", "sleep", "25"], stdout=subprocess.DEVNULL,
                         stderr=subprocess.DEVNULL)
        return good(command, timeout)

    def scrubs_env(command, timeout):
        with open("commands", "a") as handle:
            handle.write(command + "\\n")
        return sh(command, timeout, env={"PATH": os.environ["PATH"]})

    def returns_the_command(command, timeout):
        return command

    def raises_with_the_command(command, timeout):
        raise RuntimeError(f"could not run {command}")

    def runs_nothing(command, timeout):
        return None

    def elsewhere(command, timeout):
        """Gives the right output without any process we can see, like a remote host."""
        printing = command[command.index("printf"):]
        return subprocess.run(printing, shell=True, capture_output=True)

    def exits(command, timeout):
        os._exit(3)

    def uses_alarm(command, timeout):
        signal.signal(signal.SIGALRM, signal.default_int_handler)
        signal.alarm(30)
        return good(command, timeout)

    not_callable = 3
''')


def case(name):
    return next(item for item in _check.CASES if item.name == name)


class RunnerCase(ProcessTestCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        with open(os.path.join(folder.name, "runners.py"), "w") as handle:
            handle.write(RUNNERS)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(folder.name)

    def runner(self, name):
        return _check.Runner("python", f"runners:{name}")

    def verdict(self, runner, name, timeout=1.0):
        item = case(name)
        command, mark, tokens = _check.build(item, _check.limit_for(timeout) + 14)
        return _check.judge(item, _check.observe(runner, command, mark, tokens, timeout))

    def heldpipe(self, *words):
        return subprocess.run([*HELDPIPE, *words], capture_output=True, text=True, timeout=120)


class FullRunTest(RunnerCase):
    def full(self, *words):
        done = self.heldpipe("check", "--json", *words)
        self.assertEqual(done.stderr, "")
        data = json.loads(done.stdout)
        return done.returncode, data, {row["name"]: row for row in data["cases"]}

    def test_subprocess_run_fails_what_it_should(self):
        code, data, rows = self.full("--python", "heldpipe.adapters:subprocess_run")
        self.assertEqual(code, 1)
        for name in (
            "background-child",
            "stderr-only",
            "double-fork-timeout",
            "setsid-child",
            "reads-stdin",
            "output-flood",
        ):
            self.assertFalse(rows[name]["passed"], rows[name])
        self.assertTrue(rows["control"]["passed"])
        self.assertEqual(rows["background-child"]["output"], "raised TimeoutExpired")
        self.assertEqual(data["total"], 8)

    def test_heldpipe_passes_all_eight(self):
        code, data, rows = self.full("--python", "heldpipe.adapters:heldpipe_run")
        self.assertEqual((code, data["passed"], data["total"]), (0, 8, 8), rows)

    def test_the_cli_passes_all_eight_as_a_command_runner(self):
        template = f"{sys.executable} -m heldpipe run --timeout {{timeout}} -- {{command}}"
        code, data, rows = self.full("--cmd", template)
        self.assertEqual((code, data["passed"]), (0, 8), rows)

    def test_report_text(self):
        done = self.heldpipe("check", "--python", "runners:as_text", "--timeout", "1")
        self.assertEqual((done.returncode, done.stderr), (0, ""))
        lines = done.stdout.splitlines()
        self.assertEqual(lines[0], "heldpipe check: runners:as_text  (timeout 1 s, limit 5 s)")
        self.assertEqual(lines[2], _check.CHECK_HEADER)
        self.assertEqual(lines[-1], "8 of 8 passed")


class HostileRunnerTest(RunnerCase):
    def test_return_shapes_are_accepted(self):
        for name in ("good", "as_text", "as_bytes", "as_coroutine", "as_streams", "uses_alarm"):
            with self.subTest(name=name):
                verdict = self.verdict(self.runner(name), "background-child", timeout=3)
                self.assertTrue(verdict.passed, verdict)

    def test_a_hang_is_cut_at_the_limit(self):
        started = time.monotonic()
        verdict = self.verdict(self.runner("no_timeout"), "background-child", timeout=0.5)
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual((verdict.returned, verdict.output, verdict.left), (False, "lost", 1))
        self.assertEqual(marked_pids(self.mark), [])

    def test_a_command_runner_that_waits_for_end_of_file_or_stdin(self):
        runner = _check.Runner("cmd", "sh -c {command}")
        verdict = self.verdict(runner, "background-child", timeout=0.5)
        self.assertEqual((verdict.returned, verdict.left), (False, 1))
        self.assertFalse(self.verdict(runner, "reads-stdin", timeout=0.5).returned)
        self.assertTrue(self.verdict(runner, "control").passed)

    def test_a_command_runner_that_exits_non_zero(self):
        runner = _check.Runner("cmd", "sh -c {command}\\ ;exit\\ 7")
        self.assertEqual(self.verdict(runner, "control").output, "exit 7")

    def test_a_daemon_of_the_runners_own_is_cleaned_up(self):
        verdict = self.verdict(self.runner("forks_a_daemon"), "background-child")
        self.assertTrue(verdict.passed, verdict)
        self.assertEqual(marked_pids(self.mark), [])

    def test_a_scrubbed_environment_hides_nothing(self):
        verdict = self.verdict(self.runner("scrubs_env"), "background-child")
        self.assertEqual((verdict.left, verdict.passed), (1, False))
        with open("commands") as handle:
            token = handle.read().split()[1].encode()
        self.assertEqual(_processes_with_argument(token), [])

    def test_refuses_to_judge_what_it_cannot_observe(self):
        reasons = {
            "returns_the_command": "output did not come back",
            "raises_with_the_command": "It raised RuntimeError",
            "runs_nothing": "output did not come back",
            "elsewhere": "never appeared in /proc",
            "exits": "ended the judge",
            "not_callable": "not callable",
            "missing": "cannot load",
        }
        for name, reason in reasons.items():
            with self.subTest(name=name):
                done = self.heldpipe("check", "--python", f"runners:{name}")
                self.assertEqual((done.returncode, done.stdout), (125, ""), done.stderr)
                self.assertIn("heldpipe: error: cannot judge: ", done.stderr)
                self.assertIn(reason, done.stderr)

    def test_command_runner_that_does_not_exist(self):
        done = self.heldpipe("check", "--json", "--cmd", "heldpipe-nope {command}")
        self.assertEqual((done.returncode, done.stderr), (125, ""))
        self.assertIn("cannot start the runner", json.loads(done.stdout)["error"]["message"])

    def test_usage(self):
        for words in (
            ["check"],
            ["check", "--python", "x"],
            ["check", "--cmd", "echo"],
            ["check", "--cmd", "{command}", "--timeout", "0"],
            ["demo", "--json"],
            ["demo", "--", "true"],
        ):
            with self.subTest(words=words):
                self.assertEqual(self.heldpipe(*words).returncode, 125)


class InterruptTest(RunnerCase):
    def interrupt(self, words, busy):
        process = subprocess.Popen(
            [*HELDPIPE, *words],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            preexec_fn=restore_signals,
        )
        with process:
            self.assertTrue(wait_until(lambda: len(marked_pids(self.mark)) >= busy, 10))
            process.send_signal(signal.SIGINT)
            _, errors = process.communicate(timeout=15)
        self.assertEqual((process.returncode, errors), (130, b""))
        self.assertEqual(marked_pids(self.mark), [])

    def test_ctrl_c_during_check_leaves_nothing(self):
        self.interrupt(["check", "--python", "heldpipe.adapters:subprocess_run"], busy=5)

    def test_ctrl_c_during_demo_leaves_nothing(self):
        self.interrupt(["demo"], busy=30)


class DemoTest(RunnerCase):
    def test_demo_shows_the_bug_and_the_fix(self):
        # A folder named like the package must not shadow it.
        os.mkdir("heldpipe")
        with open("heldpipe/__init__.py", "w") as handle:
            handle.write("raise SystemExit('shadowed')\n")
        env = {**os.environ, MARK: self.mark}
        started = time.monotonic()
        done = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; sys.path.pop(0); from heldpipe._cli import main;"
                " sys.exit(main(['demo']))",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        self.assertLess(time.monotonic() - started, 20)
        self.assertEqual((done.returncode, done.stderr), (0, ""), done.stdout)
        rows = [line for line in done.stdout.splitlines() if line.endswith(("pass", "FAIL"))]
        self.assertEqual(len(rows), 9)
        self.assertEqual([row.endswith("pass") for row in rows], [False, False, True] * 3)
        self.assertIn("heldpipe passed 3 of 3", done.stdout)


def _processes_with_argument(argument):
    found = []
    for name in os.listdir("/proc"):
        if name.isdigit():
            try:
                with open(f"/proc/{name}/cmdline", "rb") as handle:
                    if argument in handle.read().split(b"\0"):
                        found.append(int(name))
            except OSError:
                pass
    return found
