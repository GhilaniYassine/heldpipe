import base64
import dataclasses
import unittest

import heldpipe
from heldpipe import _api


def result(**changes):
    values = dict(
        output="done\n",
        output_bytes=b"done\n",
        exit_code=0,
        timed_out=False,
        truncated=False,
        total_bytes=5,
        leftovers=(heldpipe.Leftover(48213, "sleep 10", "killed"),),
        leftover_count=1,
        log_path=None,
        output_still_open=False,
        duration=0.2104,
    )
    values.update(changes)
    return heldpipe.Result(**values)


class ResultTest(unittest.TestCase):
    def test_json_shape(self):
        self.assertEqual(
            result().to_dict(),
            {
                "schema": 1,
                "exit_code": 0,
                "timed_out": False,
                "output": "done\n",
                "truncated": False,
                "total_bytes": 5,
                "leftovers": [{"pid": 48213, "command": "sleep 10", "status": "killed"}],
                "leftover_count": 1,
                "log_path": None,
                "output_still_open": False,
                "duration_seconds": 0.21,
            },
        )

    def test_base64_only_when_decoding_lost_information(self):
        self.assertNotIn("output_base64", result(output="é", output_bytes="é".encode()).to_dict())
        lossy = result(output="�", output_bytes=b"\xff").to_dict()
        self.assertEqual(base64.b64decode(lossy["output_base64"]), b"\xff")

    def test_ok_ignores_leftovers(self):
        self.assertTrue(result().ok)
        self.assertFalse(result(exit_code=1).ok)
        self.assertFalse(result(exit_code=None, timed_out=True).ok)

    def test_results_are_frozen(self):
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result().exit_code = 1

    def test_an_unreadable_answer_is_a_supervisor_error(self):
        for line in (b"", b"nonsense\n", b"{}\n", b"[]\n", b'{"error": {}}\n', b'"x"\n', b"\xff\n"):
            with self.subTest(line=line), self.assertRaises(heldpipe.SupervisorError):
                _api._result(line)

    def test_errors_from_the_supervisor(self):
        missing = _api._error(
            dict(kind="oserror", errno=2, message="No such file", filename=None, stage="command")
        )
        self.assertIsInstance(missing, FileNotFoundError)
        self.assertIsInstance(
            _api._error(dict(kind="unsupported", message="no")), heldpipe.UnsupportedPlatformError
        )
        self.assertIsInstance(
            _api._error(dict(kind="internal", message="boom")), heldpipe.SupervisorError
        )
        for error in (heldpipe.SupervisorError, heldpipe.UnsupportedPlatformError):
            self.assertTrue(issubclass(error, heldpipe.HeldpipeError))
