"""Process hygiene for tests.

Every test marks its environment with a random value. Anything it starts inherits
the mark, so survivors are found without ever matching by name. Only processes
that carry the mark of the running test are ever signalled.
"""

import os
import signal
import subprocess
import time
import unittest
import uuid

MARK = "HELDPIPE_TEST_MARK"


def marked_pids(value):
    """Pids of live processes whose environment holds MARK=value."""
    wanted = f"{MARK}={value}".encode()
    found = []
    for name in os.listdir("/proc"):
        if not name.isdigit() or int(name) == os.getpid():
            continue
        try:
            with open(f"/proc/{name}/environ", "rb") as handle:
                entries = handle.read().split(b"\0")
        except OSError:
            continue
        if wanted in entries:
            found.append(int(name))
    return found


def kill_marked(value):
    """SIGKILL the processes carrying this mark. A pidfd rules out pid reuse."""
    for pid in marked_pids(value):
        try:
            pidfd = os.pidfd_open(pid)
        except OSError:
            continue
        try:
            if pid in marked_pids(value):
                signal.pidfd_send_signal(pidfd, signal.SIGKILL)
        except OSError:
            pass
        finally:
            os.close(pidfd)
    deadline = time.monotonic() + 5
    while marked_pids(value) and time.monotonic() < deadline:
        time.sleep(0.01)


def describe(pid):
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            return f"{pid} {handle.read().replace(bytes(1), b' ')[:200]!r}"
    except OSError:
        return f"{pid} (gone)"


def zombie_children():
    zombies = []
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/stat", "rb") as handle:
                data = handle.read()
        except OSError:
            continue
        state, ppid = data[data.rindex(b")") + 2 :].split()[:2]
        if state == b"Z" and int(ppid) == os.getpid():
            zombies.append(int(name))
    return zombies


def wait_until(predicate, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


class ProcessTestCase(unittest.TestCase):
    """Fails a test that leaves a process, kills a stranger or leaves a zombie.

    Set `leaves_processes` on tests that keep or deliberately orphan processes;
    they are then cleaned up without failing.
    """

    leaves_processes = False

    def setUp(self):
        super().setUp()
        self.mark = uuid.uuid4().hex
        previous = os.environ.get(MARK)
        # Started before the mark is set: a stranger nothing under test may touch.
        self.bystander = subprocess.Popen(["sleep", "300"])
        os.environ[MARK] = self.mark
        self.addCleanup(self._check_hygiene, previous)

    def _check_hygiene(self, previous):
        survivors = [describe(pid) for pid in marked_pids(self.mark)]
        kill_marked(self.mark)
        stranger_alive = self.bystander.poll() is None
        self.bystander.kill()
        self.bystander.wait()
        if previous is None:
            os.environ.pop(MARK, None)
        else:
            os.environ[MARK] = previous
        self.assertTrue(stranger_alive, "a process outside the test was ended")
        self.assertEqual(zombie_children(), [], "zombie children left")
        if not self.leaves_processes:
            self.assertEqual(survivors, [], "processes left behind")
