"""The caller's handle on the supervisor, without starting one."""

import signal
import unittest
from unittest import mock

from heldpipe import _api


class FakeProcess:
    pid = 4242

    def __init__(self):
        self.signals = []

    def send_signal(self, signum):
        self.signals.append(signum)


class SignalTest(unittest.TestCase):
    def test_the_pidfd_is_preferred(self):
        supervisor = _api._Supervisor.__new__(_api._Supervisor)
        supervisor.process, supervisor.pidfd = FakeProcess(), 99
        with mock.patch.object(signal, "pidfd_send_signal") as send:
            supervisor.signal(signal.SIGCONT)
        send.assert_called_once_with(99, signal.SIGCONT)
        self.assertEqual(supervisor.process.signals, [])

    def test_without_a_pidfd_popen_signals_only_an_unreaped_child(self):
        supervisor = _api._Supervisor.__new__(_api._Supervisor)
        supervisor.process, supervisor.pidfd = FakeProcess(), None
        supervisor.signal(signal.SIGKILL)
        self.assertEqual(supervisor.process.signals, [signal.SIGKILL])

    def test_a_supervisor_that_is_already_gone_is_not_an_error(self):
        supervisor = _api._Supervisor.__new__(_api._Supervisor)
        supervisor.process, supervisor.pidfd = FakeProcess(), 99
        with mock.patch.object(signal, "pidfd_send_signal", side_effect=ProcessLookupError):
            supervisor.signal(signal.SIGKILL)

    def test_the_nudge_comes_before_the_backstop(self):
        self.assertLess(_api.NUDGE + 3, _api.BACKSTOP)
        self.assertLessEqual(_api.BACKSTOP, 8)
