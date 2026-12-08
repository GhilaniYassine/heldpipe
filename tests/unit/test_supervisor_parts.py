"""The pure parts of the supervisor: output cap, /proc parsing, formatting."""

import os
import tempfile
import unittest

from heldpipe import _api, _supervisor
from heldpipe._supervisor import Capture, Stat, descendants, format_command


def capture(limit, *chunks):
    kept = Capture(limit)
    for chunk in chunks:
        kept.add(chunk)
    return kept


class CaptureTest(unittest.TestCase):
    def test_under_and_exactly_at_the_limit_nothing_is_cut(self):
        for data in (b"", b"abc", b"abcdefgh"):
            kept = capture(8, data)
            self.assertEqual((kept.value(), kept.truncated, kept.total), (data, False, len(data)))

    def test_one_byte_over_keeps_head_and_tail(self):
        kept = capture(8, b"abcdefghi")
        self.assertEqual(kept.value(), b"abcd\n[heldpipe: 1 bytes omitted]\nfghi")
        self.assertTrue(kept.truncated)

    def test_odd_limit_gives_the_extra_byte_to_the_tail(self):
        self.assertEqual(capture(5, b"0123456789").value(), b"01\n[heldpipe: 5 bytes omitted]\n789")

    def test_limit_zero_and_one(self):
        self.assertEqual(capture(0, b"abc").value(), b"\n[heldpipe: 3 bytes omitted]\n")
        self.assertEqual(capture(1, b"abc").value(), b"\n[heldpipe: 2 bytes omitted]\nc")
        self.assertEqual((capture(0).value(), capture(0).truncated), (b"", False))

    def test_chunking_does_not_change_the_result_and_memory_stays_bounded(self):
        data = bytes(range(256)) * 40
        for size in (1, 7, 100, 3000):
            kept = Capture(100)
            for start in range(0, len(data), size):
                kept.add(data[start : start + size])
                self.assertLessEqual(len(kept.head) + len(kept.tail), 150)
            self.assertEqual(kept.value(), capture(100, data).value())


def stat_line(name, state=b"S", ppid=1, threads=1, start=99):
    fields = [state, str(ppid).encode()] + [b"0"] * 15 + [str(threads).encode(), b"0"]
    return b"7 (" + name + b") " + b" ".join(fields + [str(start).encode(), b"0"])


class StatTest(unittest.TestCase):
    def test_hostile_process_names(self):
        for name in (b"sleep", b"a b", b") R 1 (", b"x)) Z 0 0", b"", b"\xff\n)"):
            stat = Stat(stat_line(name, ppid=42, start=1234))
            self.assertEqual((stat.comm, stat.ppid, stat.start, stat.live), (name, 42, 1234, True))

    def test_zombies_are_not_live_unless_threads_remain(self):
        self.assertFalse(Stat(stat_line(b"z", state=b"Z")).live)
        self.assertTrue(Stat(stat_line(b"z", state=b"Z", threads=3)).live)

    def test_matches_the_real_proc(self):
        stat = _supervisor.read_stat(os.getpid())
        self.assertEqual(stat.ppid, os.getppid())
        self.assertIsNone(_supervisor.read_stat(2**30))

    def test_descendants_walks_the_whole_tree_once(self):
        table = {
            pid: Stat(stat_line(b"x", ppid=ppid))
            for pid, ppid in {2: 1, 3: 2, 4: 3, 5: 1, 6: 99, 1: 2}.items()
        }
        self.assertEqual(descendants(table, 2), [1, 3, 4, 5])


class CommandLineTest(unittest.TestCase):
    def test_arguments_are_shell_quoted(self):
        self.assertEqual(format_command(b"sh\0-c\0a b\0\0", b"sh"), "sh -c 'a b' ''")

    def test_empty_cmdline_uses_the_name(self):
        self.assertEqual(format_command(b"", b"kworker"), "[kworker]")

    def test_bad_bytes_are_replaced_and_long_lines_cut(self):
        self.assertIn("�", format_command(b"\xff\0", b"x"))
        self.assertEqual(len(format_command(b"a" * 5000, b"x")), 1000)


class SignalRuleTest(unittest.TestCase):
    def test_a_process_that_is_not_our_child_is_never_signalled(self):
        sent = []
        original = os.kill
        os.kill = lambda *call: sent.append(call)
        try:
            for pid in (1, os.getppid(), os.getpid(), 2**30):
                _supervisor.signal_child(pid, 9)
        finally:
            os.kill = original
        self.assertEqual(sent, [])


class SnapshotTest(unittest.TestCase):
    def test_a_log_is_cut_like_a_stream(self):
        with tempfile.TemporaryFile() as handle:
            handle.write(b"0123456789")
            handle.flush()
            for limit in (0, 1, 4, 5, 10, 11):
                output, total, truncated = _supervisor.snapshot(handle.fileno(), limit)
                kept = capture(limit, b"0123456789")
                self.assertEqual((output, total, truncated), (kept.value(), 10, kept.truncated))


class SourceTest(unittest.TestCase):
    def test_the_supervisor_fits_in_one_argument(self):
        self.assertLess(len(_api._source("_supervisor.py").encode()), 100 * 1024)
