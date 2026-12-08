"""One cell of `heldpipe check`: start a runner, watch it from outside, report what happened.

Run as `python -c <source> <spec>` under a heldpipe supervisor, which kills whatever
is still alive when the judge exits. The judge reports observations, not verdicts.
It imports nothing from heldpipe.
"""

import sys

# Nothing may be imported from the cwd by accident.
sys.path[:] = [entry for entry in sys.path if entry]

import asyncio
import importlib
import inspect
import json
import os
import selectors
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any

PROGRAMS = (b"sleep", b"setsid", b"timeout")
AFTER_RETURN = 0.5


def matches(cmdline: bytes, tokens: set[bytes]) -> bool:
    """Is this one of the case's own sleeps? The runner and its shells are not counted."""
    words = cmdline.split(b"\0")
    return os.path.basename(words[0]) in PROGRAMS and any(word in tokens for word in words[1:])


def running(tokens: set[bytes]) -> int:
    count = 0
    for name in os.listdir("/proc"):
        if not name.isdigit():
            continue
        try:
            with open(f"/proc/{name}/cmdline", "rb") as handle:
                count += matches(handle.read(), tokens)
        except OSError:
            pass
    return count


def texts(value: Any) -> list[bytes]:
    """The output carried by a return value or an exception."""
    candidates: list[Any]
    if isinstance(value, str | bytes | bytearray):
        candidates = [value]
    else:
        candidates = [getattr(value, name, None) for name in ("output", "stdout", "stderr")]
    return [
        item.encode("utf-8", "replace") if isinstance(item, str) else bytes(item)
        for item in candidates
        if isinstance(item, str | bytes | bytearray)
    ]


def claims(value: Any) -> dict[str, Any]:
    """What a return value says about the command's success."""
    status = None
    for name in ("exit_code", "returncode"):
        code = getattr(value, name, None)
        if isinstance(code, int) and code != 0:
            status = code
            break
    return {"timed_out": bool(getattr(value, "timed_out", False)), "exit": status}


class Cell:
    def __init__(self, spec: dict[str, Any], report_fd: int) -> None:
        self.spec = spec
        self.report_fd = report_fd
        self.tokens = {token.encode() for token in spec["tokens"]}
        self.marker = spec["marker"].encode()
        self.seen = False
        self.lock = threading.Lock()

    def watch(self) -> None:
        if self.spec["watch"] and not self.seen:
            self.seen = running(self.tokens) > 0

    def report(self, **observed: Any) -> None:
        """Print the one verdict line and leave. Whoever gets here first wins."""
        self.lock.acquire()
        base = dict(
            returned=False,
            seconds=self.spec["limit"],
            marker=False,
            raised=None,
            message=None,
            timed_out=False,
            exit=None,
            left=0,
            error=None,
        )
        base.update(observed, seen=self.seen)
        data = f"\n{self.spec['nonce']} {json.dumps(base)}\n".encode()
        while data:
            data = data[os.write(self.report_fd, data) :]
        os._exit(0)

    def left_after_return(self) -> int:
        time.sleep(AFTER_RETURN)
        return running(self.tokens)

    # --python

    def load(self) -> Callable[..., Any]:
        module_name, _, path = self.spec["target"].partition(":")
        target = importlib.import_module(module_name)
        for name in path.split("."):
            target = getattr(target, name)
        if not callable(target):
            raise TypeError(f"{self.spec['target']} is not callable")
        return target

    def call_python(self) -> None:
        try:
            function = self.load()
        except BaseException as exc:
            self.report(error=f"cannot load {self.spec['target']}: {type(exc).__name__}: {exc}")
        returned = threading.Event()
        started = time.monotonic()

        def watchdog() -> None:
            while not returned.wait(0.05):
                self.watch()
                if time.monotonic() - started >= self.spec["limit"]:
                    self.report(left=running(self.tokens))

        threading.Thread(target=watchdog, daemon=True).start()
        value: Any = None
        raised: BaseException | None = None
        # In the main thread, so that runners built on signals work.
        try:
            value = function(self.spec["command"], timeout=self.spec["timeout"])
            if inspect.isawaitable(value):
                value = asyncio.run(self.finish(value))
        except BaseException as exc:
            raised = exc
        seconds = time.monotonic() - started
        returned.set()
        source = value if raised is None else raised
        # An exception's own text may quote the command, so only its output counts.
        observed: dict[str, Any] = dict(marker=any(self.marker in text for text in texts(source)))
        if raised is None:
            observed.update(claims(value))
        else:
            observed.update(raised=type(raised).__name__, message=str(raised)[:300])
        self.report(
            returned=seconds <= self.spec["limit"],
            seconds=seconds,
            left=self.left_after_return(),
            **observed,
        )

    @staticmethod
    async def finish(awaitable: Any) -> Any:
        return await awaitable

    # --cmd

    def call_command(self) -> None:
        started = time.monotonic()
        try:
            runner = subprocess.Popen(
                self.spec["target"],
                # An open pipe nobody writes to, as an agent harness would give.
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                # A group kill inside the runner must not hit the judge.
                start_new_session=True,
            )
        except OSError as exc:
            self.report(error=f"cannot start the runner: {exc}")
        found = False
        returned = False
        with selectors.DefaultSelector() as selector:
            for stream in (runner.stdout, runner.stderr):
                assert stream
                selector.register(stream, selectors.EVENT_READ, bytearray())
            while time.monotonic() - started < self.spec["limit"]:
                if not selector.get_map() and runner.poll() is not None:
                    returned = True
                    break
                if selector.get_map():
                    for key, _ in selector.select(0.05):
                        chunk = os.read(key.fd, 65536)
                        if not chunk:
                            selector.unregister(key.fileobj)
                            continue
                        # Search as it arrives; keep only enough to join a split marker.
                        window = key.data + chunk
                        found = found or self.marker in window
                        key.data[:] = window[-len(self.marker) :]
                else:
                    time.sleep(0.01)
                self.watch()
        seconds = time.monotonic() - started
        status = runner.returncode if returned else None
        self.report(
            returned=returned,
            seconds=seconds,
            marker=found,
            exit=status or None,
            left=self.left_after_return() if returned else running(self.tokens),
        )


def main() -> None:
    spec = json.loads(sys.argv[1])
    sys.path[:0] = spec["path_first"]
    sys.path.extend(spec["path_last"])
    if spec["kind"] == "cmd":
        Cell(spec, 1).call_command()
        return
    # The runner's own printing must not mix with the verdict.
    report_fd = os.dup(1)
    devnull = os.open(os.devnull, os.O_WRONLY)
    os.dup2(devnull, 1)
    os.dup2(devnull, 2)
    read_end, _write_end = os.pipe()
    os.dup2(read_end, 0)
    Cell(spec, report_fd).call_python()


if __name__ == "__main__":
    main()
