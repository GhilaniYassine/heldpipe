"""The library side: check arguments, start a supervisor, read its answer."""

import base64
import functools
import json
import math
import os
import selectors
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from importlib import resources
from typing import Any

# Extra time, beyond timeout and kill_grace, before the caller gives up on the supervisor.
BACKSTOP = 7.5
# Earlier, the supervisor is sent SIGCONT once, in case the command stopped it.
NUDGE = 4.0
MAX_KILL_GRACE = 30

Command = str | Sequence[str | bytes | os.PathLike]


class HeldpipeError(Exception):
    """Base class of heldpipe's own errors."""


class UnsupportedPlatformError(HeldpipeError):
    """This system cannot give heldpipe's guarantees."""


class SupervisorError(HeldpipeError):
    """The supervisor died or stopped answering."""


@dataclass(frozen=True)
class Leftover:
    pid: int
    command: str
    status: str  # "killed", "kept" or "survived"


@dataclass(frozen=True)
class Result:
    output: str
    output_bytes: bytes
    exit_code: int | None
    timed_out: bool
    truncated: bool
    total_bytes: int
    leftovers: tuple[Leftover, ...]
    leftover_count: int
    log_path: str | None
    output_still_open: bool
    duration: float

    @property
    def ok(self) -> bool:
        return self.exit_code == 0 and not self.timed_out

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "schema": 1,
            "exit_code": self.exit_code,
            "timed_out": self.timed_out,
            "output": self.output,
            "truncated": self.truncated,
            "total_bytes": self.total_bytes,
            "leftovers": [asdict(leftover) for leftover in self.leftovers],
            "leftover_count": self.leftover_count,
            "log_path": self.log_path,
            "output_still_open": self.output_still_open,
            "duration_seconds": round(self.duration, 3),
        }
        if self.output.encode("utf-8") != self.output_bytes:
            data["output_base64"] = _encode(self.output_bytes)
        return data


def run(
    command: Command,
    *,
    timeout: float = 120.0,
    leftovers: str = "kill",
    max_output: int = 1_048_576,
    kill_grace: float = 1.0,
    cwd: str | os.PathLike | None = None,
    env: Mapping | None = None,
    shell: str | os.PathLike = "/bin/sh",
    log_dir: str | os.PathLike | None = None,
) -> Result:
    """Run `command` and return within a bound, whatever it leaves running.

    A str runs through `shell -c`; a sequence runs directly. stdin is /dev/null and
    stdout and stderr are one stream. A timeout does not raise.
    """
    return _run(
        command,
        timeout=timeout,
        leftovers=leftovers,
        max_output=max_output,
        kill_grace=kill_grace,
        cwd=cwd,
        env=env,
        shell=shell,
        log_dir=log_dir,
    )


class _Cancelled(BaseException):
    """The file descriptor given as `cancel` became readable."""


def _run(
    command: Command,
    *,
    timeout: float = 120.0,
    leftovers: str = "kill",
    max_output: int = 1_048_576,
    kill_grace: float = 1.0,
    cwd: str | os.PathLike | None = None,
    env: Mapping | None = None,
    shell: str | os.PathLike = "/bin/sh",
    log_dir: str | os.PathLike | None = None,
    cancel: int | None = None,
) -> Result:
    """`run`, which other threads can cancel by making `cancel` readable."""
    spec = _build_spec(
        command,
        timeout=timeout,
        leftovers=leftovers,
        max_output=max_output,
        kill_grace=kill_grace,
        cwd=cwd,
        env=env,
        shell=shell,
        log_dir=log_dir,
    )
    _check_platform()
    return _result(_supervise(spec, time.monotonic(), cancel))


def _result(line: bytes) -> Result:
    # The command runs as the same user and could write into the supervisor's pipe.
    try:
        return _parse(json.loads(line))
    except (ValueError, TypeError, KeyError, IndexError, AttributeError) as exc:
        raise SupervisorError("the supervisor sent an unreadable answer") from exc


def _encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _bytes(value: Any, what: str) -> bytes:
    if not isinstance(value, str | bytes | os.PathLike):
        raise TypeError(f"{what} must be str, bytes or PathLike, not {type(value).__name__}")
    data = os.fsencode(value)
    if b"\0" in data:
        raise ValueError(f"{what} contains a NUL byte")
    return data


def _number(value: Any, what: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise TypeError(f"{what} must be a number, not {type(value).__name__}")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise ValueError(f"{what} must be finite")
    return number


def _argv(command: Command, shell: Any) -> list[bytes]:
    if isinstance(command, str):
        if not command:
            raise ValueError("command is empty")
        shell_path = _bytes(shell, "shell")
        if not shell_path:
            raise ValueError("shell is empty")
        return [shell_path, b"-c", _bytes(command, "command")]
    if isinstance(command, bytes | bytearray) or not isinstance(command, Sequence):
        raise TypeError("command must be a str or a sequence of arguments")
    argv = [_bytes(word, "command argument") for word in command]
    if not argv or not argv[0]:
        raise ValueError("command is empty")
    return argv


def _environment(env: Mapping | None) -> list[tuple[bytes, bytes]]:
    if env is None:
        return list(os.environb.items())
    if not isinstance(env, Mapping):
        raise TypeError("env must be a mapping")
    pairs = []
    for name, value in env.items():
        key = _bytes(name, "environment name")
        if not key or b"=" in key:
            raise ValueError(f"illegal environment variable name: {name!r}")
        pairs.append((key, _bytes(value, "environment value")))
    return pairs


def _build_spec(
    command: Command,
    *,
    timeout: float,
    leftovers: str,
    max_output: int,
    kill_grace: float,
    cwd: Any,
    env: Mapping | None,
    shell: Any,
    log_dir: Any = None,
) -> dict[str, Any]:
    argv = _argv(command, shell)
    timeout = _number(timeout, "timeout")
    if timeout <= 0:
        raise ValueError("timeout must be greater than 0")
    kill_grace = _number(kill_grace, "kill_grace")
    if not 0 <= kill_grace <= MAX_KILL_GRACE:
        raise ValueError(f"kill_grace must be between 0 and {MAX_KILL_GRACE}")
    if isinstance(max_output, bool) or not isinstance(max_output, int):
        raise TypeError("max_output must be an int")
    if max_output < 0:
        raise ValueError("max_output must be 0 or more")
    if leftovers not in ("kill", "keep"):
        raise ValueError('leftovers must be "kill" or "keep"')
    if log_dir is not None:
        if leftovers != "keep":
            raise ValueError('log_dir is only used with leftovers="keep"')
        log_dir = os.path.abspath(_bytes(log_dir, "log_dir"))
    return {
        "argv": [_encode(word) for word in argv],
        "env": [(_encode(name), _encode(value)) for name, value in _environment(env)],
        "cwd": None if cwd is None else _encode(_bytes(cwd, "cwd")),
        "timeout": timeout,
        "kill_grace": kill_grace,
        "max_output": max_output,
        "parent": os.getpid(),
        "keep": leftovers == "keep",
        "log_dir": None if log_dir is None else _encode(log_dir),
    }


def _check_platform() -> None:
    if not sys.platform.startswith("linux"):
        raise UnsupportedPlatformError(f"heldpipe needs Linux, not {sys.platform}")
    if not os.path.exists("/proc/self/stat"):
        raise UnsupportedPlatformError("heldpipe needs /proc")
    if not sys.executable:
        raise UnsupportedPlatformError("sys.executable is empty; cannot start the supervisor")


@functools.cache
def _source(name: str) -> str:
    """A module of this package as text, from a source tree, a wheel or a zipapp."""
    return resources.files(__package__).joinpath(name).read_text(encoding="utf-8")


class _Supervisor:
    """The supervisor process. It is only ever signalled through this class."""

    def __init__(self) -> None:
        try:
            self.process = subprocess.Popen(
                [sys.executable, "-I", "-S", "-c", _source("_supervisor.py")],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                start_new_session=True,
                close_fds=True,
                bufsize=0,
            )
        except OSError as exc:
            raise SupervisorError(f"could not start the supervisor: {exc}") from exc
        # A pidfd cannot hit another process, even if the caller reaps behind our back.
        try:
            self.pidfd: int | None = os.pidfd_open(self.process.pid)
        except (AttributeError, OSError):
            self.pidfd = None

    def signal(self, signum: int) -> None:
        try:
            if self.pidfd is not None and hasattr(signal, "pidfd_send_signal"):
                signal.pidfd_send_signal(self.pidfd, signum)
            else:
                self.process.send_signal(signum)  # does nothing once reaped
        except (ProcessLookupError, PermissionError):
            pass

    def wait(self, timeout: float) -> None:
        """Reap the supervisor, killing it if it does not end within `timeout`."""
        try:
            self.process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.kill()

    def kill(self) -> None:
        self.signal(signal.SIGKILL)
        self.process.wait()

    def cancel(self, patience: float) -> None:
        """Hang up, and give the supervisor time to end what the command started."""
        assert self.process.stdin and self.process.stdout
        self.process.stdin.close()
        self.process.stdout.close()
        self.signal(signal.SIGCONT)
        self.wait(patience)

    def close(self) -> None:
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            assert stream
            stream.close()
        if self.pidfd is not None:
            os.close(self.pidfd)


def _supervise(spec: dict[str, Any], started: float, cancel: int | None) -> bytes:
    allowed = spec["timeout"] + spec["kill_grace"]
    supervisor = _Supervisor()
    try:
        line = _exchange(
            supervisor.process,
            json.dumps(spec).encode("ascii") + b"\n",
            deadline=started + allowed + BACKSTOP,
            nudge_at=started + allowed + NUDGE,
            nudge=lambda: supervisor.signal(signal.SIGCONT),
            cancel=cancel,
        )
        # It exits on its own now. If something else wrote that line, hanging up makes
        # it clean up instead of being killed with the command's processes still alive.
        supervisor.cancel(patience=spec["kill_grace"] + 3)
    except SupervisorError:
        supervisor.kill()
        raise
    except BaseException:
        # Interrupted, KeyboardInterrupt included: cancel, then let it propagate.
        supervisor.cancel(patience=spec["kill_grace"] + 3)
        raise
    finally:
        supervisor.close()
    return line


def _exchange(
    process: subprocess.Popen,
    request: bytes,
    *,
    deadline: float,
    nudge_at: float,
    nudge: Callable[[], None],
    cancel: int | None = None,
) -> bytes:
    """Send the spec and read one line, without ever blocking past `deadline`."""
    assert process.stdin and process.stdout and process.stderr
    pending = memoryview(request)
    answer = bytearray()
    complaints = bytearray()
    with selectors.DefaultSelector() as selector:
        for stream, events in (
            (process.stdin, selectors.EVENT_WRITE),
            (process.stdout, selectors.EVENT_READ),
            (process.stderr, selectors.EVENT_READ),
        ):
            os.set_blocking(stream.fileno(), False)
            selector.register(stream, events)
        if cancel is not None:
            selector.register(cancel, selectors.EVENT_READ)
        answering = True
        nudged = False
        while answering:
            if not nudged and time.monotonic() >= nudge_at:
                nudge()
                nudged = True
            left = deadline - time.monotonic()
            if left <= 0:
                raise SupervisorError("the supervisor did not answer in time")
            ready = [key.fileobj for key, _ in selector.select(min(left, 0.5))]
            if cancel in ready:
                raise _Cancelled
            if process.stdin in ready:
                try:
                    pending = pending[os.write(process.stdin.fileno(), pending[:65536]) :]
                except BrokenPipeError:
                    pending = pending[:0]
                if not pending:
                    # stdin stays open: it is the supervisor's control pipe.
                    selector.unregister(process.stdin)
            if process.stderr in ready:
                if not _collect_complaints(process, complaints):
                    selector.unregister(process.stderr)
            if process.stdout in ready:
                chunk = os.read(process.stdout.fileno(), 65536)
                answer += chunk
                if b"\n" in chunk:
                    return bytes(answer)
                answering = bool(chunk)
            elif process.poll() is not None:
                # Gone, and something else holds its stdout open.
                answering = False
    _collect_complaints(process, complaints)
    try:
        status = process.wait(timeout=1)
    except subprocess.TimeoutExpired:
        status = None
    detail = complaints.decode("utf-8", "replace").strip()
    raise SupervisorError(
        f"the supervisor ended without an answer (status {status})"
        + (f": {detail}" if detail else "")
    )


def _collect_complaints(process: subprocess.Popen, complaints: bytearray) -> bool:
    """Keep the last 4 KiB of the supervisor's stderr. False at end of file."""
    assert process.stderr
    try:
        chunk = os.read(process.stderr.fileno(), 65536)
    except BlockingIOError:
        return True
    complaints += chunk
    del complaints[:-4096]
    return bool(chunk)


def _parse(reply: dict[str, Any]) -> Result:
    if "error" in reply:
        raise _error(reply["error"])
    output = base64.b64decode(reply["output"])
    log_path = reply["log_path"]
    if log_path is not None:
        log_path = os.fsdecode(base64.b64decode(log_path))
    return Result(
        output=output.decode("utf-8", "replace"),
        output_bytes=output,
        exit_code=reply["exit_code"],
        timed_out=reply["timed_out"],
        truncated=reply["truncated"],
        total_bytes=reply["total_bytes"],
        leftovers=tuple(Leftover(*entry) for entry in reply["leftovers"]),
        leftover_count=reply["leftover_count"],
        log_path=log_path,
        output_still_open=reply["output_still_open"],
        duration=reply["duration"],
    )


def _error(error: dict[str, Any]) -> Exception:
    if error["kind"] == "unsupported":
        return UnsupportedPlatformError(error["message"])
    if error["kind"] != "oserror" or error["errno"] is None:
        return SupervisorError(error["message"])
    filename = error["filename"]
    if filename is not None:
        filename = os.fsdecode(base64.b64decode(filename))
    # OSError picks the subclass (FileNotFoundError, ...) from errno.
    exc = OSError(error["errno"], error["message"], filename)
    exc.heldpipe_stage = error["stage"]  # type: ignore[attr-defined]
    return exc
