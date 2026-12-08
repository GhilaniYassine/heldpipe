"""Verdicts, templates, tokens and tables. No processes."""

import types
import unittest

from heldpipe import _api, _check, _judge

SUCCEEDS = _check.Case("c", "")
TIMES_OUT = _check.Case("c", "", succeeds=False)
FLOOD = _check.Case("c", "", judges_output=False)


def observed(**changes):
    seen = dict(
        returned=True, seconds=0.2, marker=True, raised=None, timed_out=False, exit=None, left=0
    )
    seen.update(changes)
    return seen


class VerdictTest(unittest.TestCase):
    def check(self, case, output, passed, **seen):
        verdict = _check.judge(case, observed(**seen))
        self.assertEqual((verdict.output, verdict.passed), (output, passed))

    def test_every_output_value(self):
        self.check(SUCCEEDS, "kept", True)
        self.check(SUCCEEDS, "lost", False, marker=False)
        self.check(SUCCEEDS, "raised TimeoutExpired", False, raised="TimeoutExpired")
        self.check(SUCCEEDS, "timeout flagged", False, timed_out=True)
        self.check(SUCCEEDS, "exit 124", False, exit=124)
        self.check(FLOOD, "n/a", True, marker=False)
        self.check(FLOOD, "exit -9", False, exit=-9)

    def test_a_command_that_times_out_may_be_reported_any_way(self):
        self.check(TIMES_OUT, "kept", True, raised="TimeoutExpired", timed_out=True, exit=124)
        self.check(TIMES_OUT, "lost", False, raised="TimeoutError", marker=False)

    def test_leftovers_and_hangs_fail(self):
        self.check(SUCCEEDS, "kept", False, left=1)
        self.check(SUCCEEDS, "kept", False, left=None)
        self.check(SUCCEEDS, "lost", False, returned=False)
        self.check(FLOOD, "n/a", False, returned=False)


class TemplateTest(unittest.TestCase):
    def test_the_command_stays_one_argument(self):
        command = "sleep 1 & echo 'a  b'; {timeout}"
        self.assertEqual(
            _check.expand_template("run --t={timeout} -- {command}", command, 2.0),
            ["run", "--t=2", "--", command],
        )
        self.assertEqual(_check.expand_template('x "{command} y"', "a b", 2.5), ["x", "a b y"])

    def test_parse(self):
        self.assertEqual(_check.parse_runner("m:f", None).kind, "python")
        self.assertEqual(_check.parse_runner(None, "r {command}").kind, "cmd")
        for python, cmd in (("m", None), (":f", None), (None, "r"), (None, "r '{command}")):
            with self.subTest(python=python, cmd=cmd), self.assertRaises(ValueError):
                _check.parse_runner(python, cmd)


class CaseTest(unittest.TestCase):
    def test_the_eight_cases(self):
        self.assertEqual(
            [case.name for case in _check.CASES],
            [
                "background-child",
                "stderr-only",
                "double-fork-timeout",
                "setsid-child",
                "reads-stdin",
                "ignores-sigterm",
                "output-flood",
                "control",
            ],
        )

    def test_the_marker_is_never_in_the_command(self):
        for case in _check.CASES:
            command, mark, tokens = _check.build(case, 20)
            self.assertNotIn(mark, command)
            self.assertIn("printf '%s%s\\n' ", command)
            self.assertNotIn("{L}", command)
            self.assertRegex(tokens[0], r"^20\.\d{9}$")
        command, _, tokens = _check.build(_check.CASES[6], 20)
        self.assertIn(f"{{ yes | head -c 33554432; sleep {tokens[0]}; }} &", command)


class ObservationTest(unittest.TestCase):
    def test_only_the_cases_own_sleeps_count(self):
        tokens = {b"20.5"}
        for cmdline in (
            b"sleep\x0020.5\0",
            b"/usr/bin/setsid\0sleep\x0020.5\0",
            b"timeout\0--foreground\x0020.5\0cat\0",
        ):
            self.assertTrue(_judge.matches(cmdline, tokens), cmdline)
        for cmdline in (
            b"sh\0-c\0sleep 20.5\0",
            b"sleep\x0020.51\0",
            b"python3\x0020.5\0",
            b"timeout\x002\0sh\0-c\0sleep 20.5\0",
            b"",
        ):
            self.assertFalse(_judge.matches(cmdline, tokens), cmdline)

    def test_output_is_read_from_the_usual_shapes(self):
        shape = types.SimpleNamespace
        self.assertEqual(_judge.texts("a"), [b"a"])
        self.assertEqual(_judge.texts(b"a"), [b"a"])
        self.assertEqual(_judge.texts(None), [])
        self.assertEqual(_judge.texts(shape(output="a")), [b"a"])
        self.assertEqual(_judge.texts(shape(stdout=b"a", stderr="b")), [b"a", b"b"])
        self.assertEqual(_judge.texts(ValueError("the command text")), [])

    def test_claims_of_failure(self):
        shape = types.SimpleNamespace
        self.assertEqual(_judge.claims("x"), {"timed_out": False, "exit": None})
        self.assertEqual(_judge.claims(shape(returncode=0)), {"timed_out": False, "exit": None})
        self.assertEqual(
            _judge.claims(shape(exit_code=3, timed_out=1)), {"timed_out": True, "exit": 3}
        )

    def test_the_judge_fits_in_one_argument(self):
        self.assertLess(len(_api._source("_judge.py").encode()), 100 * 1024)


class TableTest(unittest.TestCase):
    def test_rows_line_up(self):
        passed = _check.Verdict("control", True, 0.01, "kept", 0, True)
        hung = _check.Verdict("setsid-child", False, 6.0, "lost", 1, False)
        rows = [_check.CHECK_HEADER, _check.check_row(passed, 6), _check.check_row(hung, 6)]
        self.assertEqual(
            rows,
            [
                "case                  returned      output                  left  result",
                "control               0.0 s         kept                       0  pass",
                "setsid-child          > 6.0 s       lost                       1  FAIL",
            ],
        )
        self.assertEqual(
            _check.demo_row("heldpipe", passed, 5).index("pass"), _check.DEMO_HEADER.index("result")
        )

    def test_json(self):
        runner = _check.Runner("python", "m:f")
        verdict = _check.Verdict("control", True, 0.012345, "kept", 0, True)
        data = _check.check_json(runner, 2.0, [verdict])
        self.assertEqual(
            data,
            {
                "schema": 1,
                "runner": "m:f",
                "timeout": 2.0,
                "limit": 6.0,
                "cases": [
                    {
                        "name": "control",
                        "returned": True,
                        "seconds": 0.012,
                        "output": "kept",
                        "left": 0,
                        "passed": True,
                    }
                ],
                "passed": 1,
                "total": 1,
            },
        )
