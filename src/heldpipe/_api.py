"""The library side: check arguments, start a supervisor, read its answer."""

import base64
import functools
import json
import math
import os
import selectors
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from importlib import resources
from typing import Any

# Extra time, beyond timeout and kill_grace, before the caller gives up on the supervisor.
BACKSTOP = 7.5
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
) -> Result:
    """Run `command` and return within a bound, whatever it leaves running.

    A str runs through `shell -c`; a sequence runs directly. stdin is /dev/null and
    stdout and stderr are one stream. A timeout does not raise.
    """
    spec = _build_spec(
        command,
        timeout=timeout,
        leftovers=leftovers,
        max_output=max_output,
        kill_grace=kill_grace,
        cwd=cwd,
        env=env,
        shell=shell,
    )
    _check_platform()
    reply = _supervise(spec, time.monotonic() + spec["timeout"] + spec["kill_grace"] + BACKSTOP)
    return _result(reply)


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
    if leftovers != "kill":
        raise ValueError('leftovers must be "kill"')
    return {
        "argv": [_encode(word) for word in argv],
        "env": [(_encode(name), _encode(value)) for name, value in _environment(env)],
        "cwd": None if cwd is None else _encode(_bytes(cwd, "cwd")),
        "timeout": timeout,
        "kill_grace": kill_grace,
        "max_output": max_output,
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


def _supervise(spec: dict[str, Any], deadline: float) -> dict[str, Any]:
    try:
        process = subprocess.Popen(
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
    with process:
        try:
            line = _exchange(process, json.dumps(spec).encode("ascii") + b"\n", deadline)
        except BaseException:
            process.kill()
            raise
        try:
            process.wait(timeout=1)
        except subprocess.TimeoutExpired:
            process.kill()
    try:
        return json.loads(line)
    except ValueError as exc:
        raise SupervisorError("the supervisor sent an unreadable answer") from exc


def _exchange(process: subprocess.Popen, request: bytes, deadline: float) -> bytes:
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
        answering = True
        while answering:
            left = deadline - time.monotonic()
            if left <= 0:
                raise SupervisorError("the supervisor did not answer in time")
            ready = [key.fileobj for key, _ in selector.select(min(left, 0.5))]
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


def _result(reply: dict[str, Any]) -> Result:
    if "error" in reply:
        raise _error(reply["error"])
    output = base64.b64decode(reply["output"])
    return Result(
        output=output.decode("utf-8", "replace"),
        output_bytes=output,
        exit_code=reply["exit_code"],
        timed_out=reply["timed_out"],
        truncated=reply["truncated"],
        total_bytes=reply["total_bytes"],
        leftovers=tuple(Leftover(*entry) for entry in reply["leftovers"]),
        leftover_count=reply["leftover_count"],
        log_path=reply["log_path"],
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
