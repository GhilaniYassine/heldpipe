"""Argument checks and the spec sent to the supervisor. No processes."""

import base64
import json
import math
import os
import unittest
from pathlib import Path

from heldpipe import _api


def spec(command="true", **changes):
    arguments = dict(
        timeout=120.0,
        leftovers="kill",
        max_output=1024,
        kill_grace=1.0,
        cwd=None,
        env=None,
        shell="/bin/sh",
    )
    arguments.update(changes)
    return _api._build_spec(command, **arguments)


def words(built):
    return [base64.b64decode(word) for word in built["argv"]]


class CommandTest(unittest.TestCase):
    def test_a_string_runs_through_the_shell(self):
        self.assertEqual(words(spec("echo a b")), [b"/bin/sh", b"-c", b"echo a b"])
        self.assertEqual(words(spec("x", shell="/bin/bash"))[0], b"/bin/bash")

    def test_a_sequence_runs_directly(self):
        built = spec(["printf", b"\xff", Path("/tmp/x")], shell="/nowhere")
        self.assertEqual(words(built), [b"printf", b"\xff", b"/tmp/x"])

    def test_non_utf8_names_survive_the_spec(self):
        name = os.fsdecode(b"caf\xe9")
        built = json.loads(json.dumps(spec([name], env={name: name}, cwd=name)))
        self.assertEqual(words(built), [b"caf\xe9"])
        self.assertEqual(
            [[base64.b64decode(x) for x in p] for p in built["env"]], [[b"caf\xe9"] * 2]
        )
        self.assertEqual(base64.b64decode(built["cwd"]), b"caf\xe9")

    def test_bad_commands(self):
        for command in ("", [], (), [""], "a\0b", ["a", "b\0"]):
            with self.subTest(command=command), self.assertRaises(ValueError):
                spec(command)
        for command in (None, 3, b"ls", ["ls", 3], {"ls"}):
            with self.subTest(command=command), self.assertRaises(TypeError):
                spec(command)

    def test_bad_environment_and_paths(self):
        for env in ({"": "1"}, {"A=B": "1"}, {"A": "\0"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                spec(env=env)
        for changes in ({"env": [("A", "1")]}, {"env": {"A": 1}}, {"cwd": 3}, {"shell": None}):
            with self.subTest(changes=changes), self.assertRaises(TypeError):
                spec(**changes)
        with self.assertRaises(ValueError):
            spec(shell="")

    def test_env_none_copies_the_callers_environment(self):
        self.assertEqual(len(spec()["env"]), len(os.environb))
        self.assertEqual(spec(env={})["env"], [])


class LimitTest(unittest.TestCase):
    def test_timeout_must_be_a_finite_positive_number(self):
        for value in (0, -1, math.inf, math.nan, 10**400):
            with self.subTest(value=value), self.assertRaises(ValueError):
                spec(timeout=value)
        for value in (None, "5", True):
            with self.subTest(value=value), self.assertRaises(TypeError):
                spec(timeout=value)

    def test_kill_grace_range(self):
        spec(kill_grace=0)
        spec(kill_grace=30)
        for value in (-0.1, 30.1, math.nan):
            with self.subTest(value=value), self.assertRaises(ValueError):
                spec(kill_grace=value)

    def test_max_output(self):
        spec(max_output=0)
        with self.assertRaises(ValueError):
            spec(max_output=-1)
        for value in (1.5, None, True):
            with self.subTest(value=value), self.assertRaises(TypeError):
                spec(max_output=value)

    def test_unknown_leftovers_mode(self):
        with self.assertRaises(ValueError):
            spec(leftovers="ignore")


class KeepArgumentTest(unittest.TestCase):
    def test_modes(self):
        self.assertFalse(spec()["keep"])
        self.assertTrue(spec(leftovers="keep")["keep"])

    def test_log_dir_is_absolute_and_only_for_keep(self):
        built = spec(leftovers="keep", log_dir="logs")
        self.assertEqual(base64.b64decode(built["log_dir"]), os.fsencode(os.path.abspath("logs")))
        with self.assertRaises(ValueError):
            spec(log_dir="/tmp")
