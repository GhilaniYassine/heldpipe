"""The supervisor: one per heldpipe.run call, in a process of its own.

The caller runs this file as `python -I -S -c <source>`, so it imports nothing from
heldpipe. It reads one JSON line (the spec) on stdin, runs the command as a child
subreaper, ends what the command leaves behind and answers with one JSON line.

The signalling rule: only direct children that have not been reaped are signalled.
Linux cannot reuse such a pid. `signal_child` is the only place a signal is sent.
"""

import base64
import ctypes
import fcntl
import json
import os
import select
import selectors
import shlex
import signal
import subprocess
import sys
import tempfile
import time
from typing import Any

PR_SET_PDEATHSIG = 1
PR_SET_CHILD_SUBREAPER = 36

READ_SIZE = 65536
TICK = 0.5
SETTLE = 0.2
KILL_WAIT = 2.0
DRAIN = 0.2
REAPS_PER_TURN = 1000
MAX_LEFTOVERS = 100
MAX_COMMAND_CHARS = 1000


class Capture:
    """Keeps the first and last bytes of a stream, in memory bounded by `limit`."""

    def __init__(self, limit: int) -> None:
        self.head_size = limit // 2
        self.tail_size = limit - self.head_size
        self.head = bytearray()
        self.tail = bytearray()
        self.total = 0

    def add(self, data: bytes) -> None:
        self.total += len(data)
        room = self.head_size - len(self.head)
        if room > 0:
            self.head += data[:room]
            data = data[room:]
        if data and self.tail_size:
            self.tail += data[-self.tail_size :]
            if len(self.tail) > 2 * self.tail_size:
                del self.tail[: -self.tail_size]

    @property
    def truncated(self) -> bool:
        return self.total > self.head_size + self.tail_size

    def value(self) -> bytes:
        tail = bytes(self.tail[-self.tail_size :]) if self.tail_size else b""
        return join_cut(bytes(self.head), tail, self.total)


def join_cut(head: bytes, tail: bytes, total: int) -> bytes:
    """Head and tail of `total` bytes, with a marker if something is missing."""
    omitted = total - len(head) - len(tail)
    if omitted <= 0:
        return head + tail
    return head + b"\n[heldpipe: %d bytes omitted]\n" % omitted + tail


class Stat:
    def __init__(self, data: bytes) -> None:
        """Parse /proc/<pid>/stat. The name may hold spaces and brackets."""
        close = data.rindex(b")")
        fields = data[close + 2 :].split()
        self.comm = data[data.index(b"(") + 1 : close]
        self.state = fields[0]
        self.ppid = int(fields[1])
        self.threads = int(fields[17])
        self.start = int(fields[19])

    @property
    def live(self) -> bool:
        # A zombie leader with other threads still running is not gone.
        return self.state not in (b"Z", b"X") or self.threads > 1


def read_stat(pid: int) -> Stat | None:
    try:
        with open(f"/proc/{pid}/stat", "rb") as handle:
            return Stat(handle.read())
    except (OSError, ValueError, IndexError):
        return None


def read_table() -> dict[int, Stat]:
    table = {}
    for name in os.listdir("/proc"):
        if name.isdigit():
            stat = read_stat(int(name))
            if stat is not None:
                table[int(name)] = stat
    return table


def descendants(table: dict[int, Stat], root: int) -> list[int]:
    children: dict[int, list[int]] = {}
    for pid, stat in table.items():
        children.setdefault(stat.ppid, []).append(pid)
    found = []
    queue = [root]
    seen = {root}
    while queue:
        for pid in children.get(queue.pop(), ()):
            if pid not in seen:
                seen.add(pid)
                found.append(pid)
                queue.append(pid)
    return sorted(found)


def format_command(cmdline: bytes, comm: bytes) -> str:
    if cmdline.endswith(b"\0"):
        cmdline = cmdline[:-1]
    if not cmdline:
        return f"[{comm.decode('utf-8', 'replace')}]"[:MAX_COMMAND_CHARS]
    words = [word.decode("utf-8", "replace") for word in cmdline.split(b"\0")]
    return shlex.join(words)[:MAX_COMMAND_CHARS]


def command_line(pid: int, comm: bytes) -> str:
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as handle:
            cmdline = handle.read(4 * MAX_COMMAND_CHARS)
    except OSError:
        cmdline = b""
    return format_command(cmdline, comm)


def read_at(fd: int, size: int, offset: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = os.pread(fd, size - len(data), offset + len(data))
        if not chunk:
            break
        data += chunk
    return bytes(data)


def snapshot(fd: int, limit: int) -> tuple[bytes, int, bool]:
    """Head and tail of a log as it is now, reading no more than `limit` bytes."""
    total = os.fstat(fd).st_size
    if total <= limit:
        return read_at(fd, total, 0), total, False
    head = read_at(fd, limit // 2, 0)
    tail = read_at(fd, limit - limit // 2, total - (limit - limit // 2))
    return join_cut(head, tail, total), total, True


def signal_child(pid: int, signum: int) -> None:
    """Signal `pid` only if the kernel confirms it is our unreaped child."""
    try:
        # Raises ChildProcessError for anything else. WNOWAIT reaps nothing.
        os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        os.kill(pid, signum)
    except (ChildProcessError, ProcessLookupError, PermissionError):
        pass


def encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def decode(text: str | None) -> Any:
    return None if text is None else base64.b64decode(text)


class Unsupported(Exception):
    pass


class Supervisor:
    def __init__(self, spec: dict[str, Any]) -> None:
        self.spec = spec
        self.capture = Capture(spec["max_output"])
        self.selector = selectors.DefaultSelector()
        self.process: subprocess.Popen | None = None
        self.command_start: int | None = None
        self.exit_code: int | None = None
        self.output: int | None = None
        self.signalled: set[int] = set()
        # (pid, start time) of every leftover seen, with its command line.
        self.seen: dict[tuple[int, int], str | None] = {}
        # Why the call was cancelled, once it is.
        self.cancelled: str | None = None
        # Keep mode only: the command writes to this file instead of a pipe.
        self.log: int | None = None
        self.log_path: bytes | None = None

    def prepare(self) -> None:
        """Become a subreaper and take control of signals, before any child exists."""
        self.libc = ctypes.CDLL(None, use_errno=True)
        if self.prctl(PR_SET_CHILD_SUBREAPER, 1) != 0:
            raise Unsupported(
                f"prctl(PR_SET_CHILD_SUBREAPER) was refused: {os.strerror(ctypes.get_errno())}"
            )
        wake_read, wake_write = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
        signal.set_wakeup_fd(wake_write, warn_on_full_buffer=False)
        # An inherited SIG_IGN for SIGCHLD would let the kernel reap behind our back.
        signal.signal(signal.SIGCHLD, lambda *_: None)
        for signum in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
            signal.signal(signum, self.on_stop_signal)
        signal.signal(signal.SIGQUIT, signal.SIG_DFL)
        signal.pthread_sigmask(signal.SIG_SETMASK, [])
        self.selector.register(wake_read, selectors.EVENT_READ, self.on_wake)
        # stdin carried the spec. From here on, its end of file means "cancel".
        os.set_blocking(0, False)
        self.selector.register(0, selectors.EVENT_READ, self.on_control)

    def prctl(self, option: int, value: int) -> int:
        zero = ctypes.c_ulong(0)
        return self.libc.prctl(option, ctypes.c_ulong(value), zero, zero, zero)

    def spawn(self) -> None:
        spec = self.spec
        supervisor = os.getpid()

        def die_with_supervisor() -> None:
            self.prctl(PR_SET_PDEATHSIG, signal.SIGKILL)
            if os.getppid() != supervisor:
                os._exit(127)

        if spec["keep"]:
            self.open_log()
        self.process = subprocess.Popen(
            [decode(word) for word in spec["argv"]],
            cwd=decode(spec["cwd"]),
            env={decode(name): decode(value) for name, value in spec["env"]},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE if self.log is None else self.log,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            close_fds=True,
            restore_signals=True,
            preexec_fn=die_with_supervisor,
        )
        stat = read_stat(self.process.pid)
        self.command_start = stat.start if stat else None
        if self.process.stdout:
            self.output = self.process.stdout.fileno()
            os.set_blocking(self.output, False)
            self.selector.register(self.output, selectors.EVENT_READ, self.on_output)

    def open_log(self) -> None:
        """A new private file: mode 0600, unpredictable name, no symlink followed."""
        folder = decode(self.spec["log_dir"]) or os.fsencode(tempfile.gettempdir())
        self.log, self.log_path = tempfile.mkstemp(prefix=b"heldpipe-", suffix=b".log", dir=folder)
        # Append, so that writers cannot overwrite each other.
        fcntl.fcntl(self.log, fcntl.F_SETFL, fcntl.fcntl(self.log, fcntl.F_GETFL) | os.O_APPEND)

    def remove_log(self) -> None:
        if self.log_path is not None:
            try:
                os.unlink(self.log_path)
            except OSError:
                pass
            self.log_path = None

    # Waiting

    def turn(self, timeout: float) -> None:
        """Wait up to `timeout` and handle what arrived, one bounded read each."""
        for key, _ in self.selector.select(max(0.0, timeout)):
            key.data(key.fd)
        # A fork of the caller can hold the control pipe open after the caller died.
        if os.getppid() != self.spec["parent"]:
            self.cancel("the caller is gone")

    def pump(self, seconds: float) -> None:
        """Keep draining for `seconds`."""
        end = time.monotonic() + seconds
        while True:
            self.turn(end - time.monotonic())
            if time.monotonic() >= end:
                return

    def on_wake(self, fd: int) -> None:
        try:
            os.read(fd, READ_SIZE)
        except BlockingIOError:
            pass

    def cancel(self, reason: str) -> None:
        if self.cancelled is None:
            self.cancelled = reason

    def on_stop_signal(self, signum: int, _frame: Any) -> None:
        self.cancel(f"the supervisor received {signal.Signals(signum).name}")

    def on_control(self, fd: int) -> None:
        try:
            data = os.read(fd, READ_SIZE)
        except BlockingIOError:
            return
        if not data:
            self.selector.unregister(fd)
            self.cancel("the caller closed the control pipe")

    def on_output(self, fd: int) -> None:
        try:
            data = os.read(fd, READ_SIZE)
        except BlockingIOError:
            return
        if data:
            self.capture.add(data)
        else:
            self.selector.unregister(fd)
            assert self.process and self.process.stdout
            self.process.stdout.close()
            self.output = None

    # Reaping

    def reaped(self, pid: int, status: int) -> None:
        assert self.process
        self.signalled.discard(pid)
        if pid == self.process.pid and self.exit_code is None:
            self.exit_code = os.waitstatus_to_exitcode(status)
            self.process.returncode = self.exit_code

    def reap(self) -> bool:
        """Collect dead children. False means there are no descendants at all."""
        for _ in range(REAPS_PER_TURN):
            try:
                pid, status = os.waitpid(-1, os.WNOHANG)
            except ChildProcessError:
                return False
            if pid == 0:
                break
            self.reaped(pid, status)
        return True

    def reap_command(self) -> None:
        assert self.process
        if self.exit_code is None:
            pid, status = os.waitpid(self.process.pid, os.WNOHANG)
            if pid:
                self.reaped(pid, status)

    # Phases

    def wait_for_command(self, deadline: float) -> None:
        while self.exit_code is None and self.cancelled is None:
            left = deadline - time.monotonic()
            if left <= 0:
                # A command that has exited is not a timeout, however late we look.
                self.reap_command()
                return
            self.turn(min(left, TICK))
            self.reap()

    def settle(self) -> None:
        """Give processes that are on their way out a moment to leave."""
        end = time.monotonic() + SETTLE
        while self.reap() and self.cancelled is None and time.monotonic() < end:
            self.turn(end - time.monotonic())

    def is_command(self, pid: int, stat: Stat) -> bool:
        assert self.process
        return pid == self.process.pid and stat.start == self.command_start

    def record(self) -> list[int]:
        """Note the live descendants. Returns the pids of the direct children."""
        table = read_table()
        me = os.getpid()
        for pid in descendants(table, me):
            stat = table[pid]
            key = (pid, stat.start)
            if stat.live and not self.is_command(pid, stat) and key not in self.seen:
                known = len(self.seen) < MAX_LEFTOVERS
                self.seen[key] = command_line(pid, stat.comm) if known else None
        return [pid for pid, stat in table.items() if stat.ppid == me]

    def kill_all(self) -> None:
        """SIGTERM, then SIGKILL. Orphans become direct children and are reached in turn."""
        if not self.reap():
            return
        self.record()
        grace = self.spec["kill_grace"]
        end = time.monotonic() + grace
        while grace and time.monotonic() < end:
            if not self.reap():
                return
            # Nothing is reaped between listing the children and signalling them.
            for pid in self.record():
                if pid not in self.signalled:
                    signal_child(pid, signal.SIGTERM)
                    signal_child(pid, signal.SIGCONT)
                    self.signalled.add(pid)
            self.pump(0.02)
        end = time.monotonic() + KILL_WAIT
        while time.monotonic() < end:
            if not self.reap():
                return
            for pid in self.record():
                signal_child(pid, signal.SIGKILL)
            self.pump(0.01)

    def survivors(self) -> dict[tuple[int, int], Stat]:
        if not self.reap():
            return {}
        table = read_table()
        return {
            (pid, table[pid].start): table[pid]
            for pid in descendants(table, os.getpid())
            if table[pid].live
        }

    def leftovers(self) -> tuple[list[list[Any]], int]:
        """The listed entries and the true count. Survivors are listed first."""
        alive = self.survivors()
        # The command is not a leftover, unless it could not be ended.
        for key in alive:
            if key not in self.seen:
                self.seen[key] = None
        entries = []
        for key in sorted(self.seen, key=lambda key: key not in alive)[:MAX_LEFTOVERS]:
            command = self.seen[key]
            if command is None:
                stat = alive.get(key)
                command = command_line(key[0], stat.comm if stat else b"?")
            entries.append([key[0], command, "survived" if key in alive else "killed"])
        return entries, len(self.seen)

    def keep(self) -> tuple[list[list[Any]], int]:
        """List what is left running, and leave it running."""
        alive = self.survivors()
        if self.reap():
            # A process changing parent during one scan of /proc can be missed.
            self.pump(0.02)
            alive.update(self.survivors())
        entries = [
            [pid, command_line(pid, stat.comm), "kept"]
            for (pid, _), stat in list(alive.items())[:MAX_LEFTOVERS]
        ]
        return entries, len(alive)

    def drain(self) -> None:
        """Read what is buffered. Never wait for end of file beyond DRAIN."""
        end = time.monotonic() + DRAIN
        while self.output is not None and time.monotonic() < end:
            self.turn(end - time.monotonic())

    def supervise(self) -> dict[str, Any]:
        started = time.monotonic()
        self.spawn()
        self.wait_for_command(started + self.spec["timeout"])
        timed_out = self.exit_code is None
        if not timed_out:
            self.settle()
        # A timeout or a cancel kills in keep mode too.
        keeping = self.log is not None and not timed_out and self.cancelled is None
        if keeping:
            entries, count = self.keep()
        else:
            self.kill_all()
            entries, count = self.leftovers()
        self.drain()
        if self.cancelled is not None:
            self.kill_all()
            self.remove_log()
            return error("stopped", f"{self.cancelled}; the command and its processes were ended")
        if self.log is None:
            output = self.capture.value()
            total, truncated = self.capture.total, self.capture.truncated
        else:
            output, total, truncated = snapshot(self.log, self.spec["max_output"])
        if not (keeping and count):
            self.remove_log()
        return {
            "exit_code": None if timed_out else self.exit_code,
            "timed_out": timed_out,
            "output": encode(output),
            "truncated": truncated,
            "total_bytes": total,
            "leftovers": entries,
            "leftover_count": count,
            "log_path": None if self.log_path is None else encode(self.log_path),
            "output_still_open": self.output is not None,
            "duration": time.monotonic() - started,
        }


def error(kind: str, message: str, **extra: Any) -> dict[str, Any]:
    return {"error": dict(kind=kind, message=message, **extra)}


def os_error(exc: OSError, spec: dict[str, Any], log_failed: bool) -> dict[str, Any]:
    name = None if exc.filename is None else os.fsencode(exc.filename)
    stage = "cwd" if name is not None and name == decode(spec["cwd"]) else "command"
    if log_failed:
        stage = "log_dir"
    return error(
        "oserror",
        exc.strerror or str(exc),
        errno=exc.errno,
        filename=None if name is None else encode(name),
        stage=stage,
    )


def answer(supervisor: Supervisor) -> dict[str, Any]:
    spec = supervisor.spec
    failure: BaseException
    try:
        supervisor.prepare()
        return supervisor.supervise()
    except Unsupported as exc:
        return error("unsupported", str(exc))
    except OSError as exc:
        if supervisor.process is None:
            log_failed = spec["keep"] and supervisor.log is None
            supervisor.remove_log()
            return os_error(exc, spec, log_failed)
        failure = exc
    except BaseException as exc:
        failure = exc
    # Our own failure: leave nothing running before reporting it.
    if supervisor.process is not None:
        supervisor.kill_all()
    supervisor.remove_log()
    return error("internal", f"{type(failure).__name__}: {failure}")


def read_spec() -> dict[str, Any] | None:
    data = bytearray()
    parent = os.getppid()
    while not data.endswith(b"\n"):
        if not select.select([0], [], [], TICK)[0]:
            if os.getppid() != parent:
                return None
            continue
        chunk = os.read(0, READ_SIZE)
        if not chunk:
            return None
        data += chunk
    return json.loads(data)


def send(reply: dict[str, Any], parent: int) -> bool:
    """Write the answer. False if there is nobody left to read it."""
    data = memoryview(json.dumps(reply).encode("ascii") + b"\n")
    os.set_blocking(1, False)
    try:
        while data and os.getppid() == parent:
            select.select([], [1], [], TICK)
            try:
                data = data[os.write(1, data) :]
            except BlockingIOError:
                pass
    except BrokenPipeError:
        pass
    return not data


def main() -> None:
    spec = read_spec()
    if spec is not None:
        supervisor = Supervisor(spec)
        if not send(answer(supervisor), spec["parent"]) and supervisor.log_path is not None:
            # Nobody will learn what was kept, so nothing is.
            supervisor.kill_all()
            supervisor.remove_log()
    sys.stderr.flush()
    os._exit(0)


if __name__ == "__main__":
    main()
