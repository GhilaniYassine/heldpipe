"""`check` and `demo`: cases, cells, verdicts and tables.

There is no process management here. Each case is one `heldpipe.run` of a judge,
so a hung or leaky runner is cleaned up by the same supervisor as any command.
"""

import json
import math
import os
import secrets
import shlex
import shutil
import sys
import threading
import time
from collections.abc import Callable, Iterator, Sequence
from dataclasses import asdict, dataclass
from typing import Any

from . import _api

# The judge's own supervisor waits this much longer than the runner's limit.
CELL_MARGIN = 5.0


class CouldNotJudge(Exception):
    pass


@dataclass(frozen=True)
class Case:
    name: str
    script: str  # {M} prints the marker, {L} and {K} are long sleep durations
    succeeds: bool = True
    judges_output: bool = True


CASES = (
    Case("background-child", "sleep {L} & {M}"),
    Case("stderr-only", "sleep {L} >/dev/null & {M}"),
    Case("double-fork-timeout", "{M}; (sleep {L} &); sleep {K}", succeeds=False),
    Case("setsid-child", "setsid sleep {L} & {M}"),
    Case("reads-stdin", "timeout --foreground {L} cat; {M}"),
    Case("ignores-sigterm", "{M}; trap '' TERM; sleep {L}", succeeds=False),
    # Capped at 32 MiB so that a runner which stores everything cannot exhaust memory.
    Case("output-flood", "{M}; {{ yes | head -c 33554432; sleep {L}; }} &", judges_output=False),
    Case("control", "{M}"),
)
DEMO_CASES = tuple(
    case
    for name in ("background-child", "setsid-child", "double-fork-timeout")
    for case in CASES
    if case.name == name
)
DEMO_RUNNERS = (
    ("subprocess.run", "heldpipe.adapters:subprocess_run"),
    ("Popen docs recipe", "heldpipe.adapters:popen_recipe"),
    ("heldpipe", "heldpipe.adapters:heldpipe_run"),
)


@dataclass(frozen=True)
class Runner:
    kind: str  # "python" or "cmd"
    target: str  # MODULE:FUNCTION, or the command template
    # Whether the cwd is on the import path (a user's module) or not (our adapters).
    from_cwd: bool = True


@dataclass(frozen=True)
class Verdict:
    name: str
    returned: bool
    seconds: float
    output: str
    left: int | None
    passed: bool


def limit_for(timeout: float) -> float:
    return timeout + 4


def expand_template(template: str, command: str, timeout: float) -> list[str]:
    """Split first, then substitute, so the command stays one argument."""
    words = shlex.split(template)
    return [
        word.replace("{timeout}", f"{timeout:g}").replace("{command}", command) for word in words
    ]


def parse_runner(python: str | None, cmd: str | None) -> Runner:
    if python is not None:
        module, _, function = python.partition(":")
        if not module or not function:
            raise ValueError("--python needs MODULE:FUNCTION")
        return Runner("python", python)
    assert cmd is not None
    words = shlex.split(cmd)
    if not any("{command}" in word for word in words):
        raise ValueError("--cmd needs {command} in the template")
    return Runner("cmd", cmd)


def marker() -> tuple[str, str]:
    """A marker and the command that prints it, without the marker in its text."""
    first, second = "hp" + secrets.token_hex(4), secrets.token_hex(6)
    return first + second, f"printf '%s%s\\n' {first} {second}"


def token(seconds: float) -> str:
    """A sleep duration nobody else on the machine is using."""
    return f"{math.ceil(seconds)}.{secrets.randbelow(10**9):09d}"


def build(case: Case, long: float) -> tuple[str, str, list[str]]:
    mark, print_mark = marker()
    first, second = token(long), token(long)
    command = case.script.format(M=print_mark, L=first, K=second)
    return command, mark, [first, second]


def judge(case: Case, seen: dict[str, Any]) -> Verdict:
    """The verdict on one observation."""
    returned = seen["returned"]
    failure = None
    if returned and case.succeeds:
        if seen["raised"]:
            failure = f"raised {seen['raised']}"
        elif seen["timed_out"]:
            failure = "timeout flagged"
        elif seen["exit"] is not None:
            failure = f"exit {seen['exit']}"
    if failure:
        output = failure
    elif not case.judges_output:
        output = "n/a"
    else:
        output = "kept" if returned and seen["marker"] else "lost"
    passed = returned and output in ("kept", "n/a") and seen["left"] == 0
    return Verdict(case.name, returned, seen["seconds"], output, seen["left"], passed)


def observe(
    runner: Runner,
    command: str,
    mark: str,
    tokens: list[str],
    timeout: float,
    *,
    watch: bool = False,
    cancel: int | None = None,
) -> dict[str, Any]:
    """Run one cell and return what the judge saw."""
    limit = limit_for(timeout)
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    nonce = secrets.token_hex(16)
    spec = {
        "kind": runner.kind,
        "target": runner.target
        if runner.kind == "python"
        else expand_template(runner.target, command, timeout),
        "command": command,
        "marker": mark,
        "tokens": tokens,
        "timeout": timeout,
        "limit": limit,
        "watch": watch,
        "nonce": nonce,
        "path_first": [os.getcwd()] if runner.from_cwd else [root],
        "path_last": [root] if runner.from_cwd else [],
    }
    started = time.monotonic()
    result = _api._run(
        [sys.executable, "-c", _api._source("_judge.py"), json.dumps(spec)],
        timeout=limit + CELL_MARGIN,
        kill_grace=0.5,
        max_output=65536,
        cancel=cancel,
    )
    for line in reversed(result.output.splitlines()):
        if line.startswith(nonce + " "):
            seen = json.loads(line[len(nonce) + 1 :])
            if seen["error"]:
                raise CouldNotJudge(seen["error"])
            return seen
    if result.timed_out:
        return dict(
            returned=False,
            seconds=time.monotonic() - started,
            marker=False,
            raised=None,
            message=None,
            timed_out=False,
            exit=None,
            left=None,
            seen=False,
        )
    raise CouldNotJudge(
        f"the runner ended the judge process (status {result.exit_code}): "
        f"{result.output.strip()[-300:]}"
    )


def preflight(runner: Runner, timeout: float) -> None:
    """Refuse to judge a runner whose processes or output cannot be observed."""
    missing = [name for name in ("sh", "setsid", "timeout") if shutil.which(name) is None]
    if missing:
        raise CouldNotJudge(f"not installed: {', '.join(missing)}")
    mark, print_mark = marker()
    nap = f"1.{secrets.randbelow(10**9):09d}"
    timeout = max(timeout, 5.0)
    seen = observe(runner, f"sleep {nap}; {print_mark}", mark, [nap], timeout, watch=True)
    if not seen["returned"]:
        raise CouldNotJudge(
            f"the runner did not return from a 1 s command within {limit_for(timeout):g} s"
        )
    if not seen["marker"]:
        said = ""
        if seen["raised"]:
            said = f" It raised {seen['raised']}: {seen['message']}"
        elif seen["exit"] is not None:
            said = f" It ended with status {seen['exit']}."
        raise CouldNotJudge(
            "the command's output did not come back. The runner must give it as str, bytes, "
            "or an object with output, stdout or stderr." + said
        )
    if not seen["seen"]:
        raise CouldNotJudge(
            "the command's processes never appeared in /proc, so leftovers cannot be counted. "
            "Does the runner use a container or another host?"
        )


def check(runner: Runner, timeout: float) -> Iterator[Verdict]:
    long = limit_for(timeout) + 14
    for case in CASES:
        command, mark, tokens = build(case, long)
        yield judge(case, observe(runner, command, mark, tokens, timeout))


def demo(on_ready: Callable[[], None] = lambda: None) -> list[tuple[str, Verdict]]:
    """Three cases through three runners, all at once."""
    if shutil.which("setsid") is None:
        raise CouldNotJudge("not installed: setsid")
    timeout = 1.0
    jobs = [(case, label, target) for case in DEMO_CASES for label, target in DEMO_RUNNERS]
    results: list[Any] = [None] * len(jobs)
    cancel_read, cancel_write = os.pipe()
    # Events, not join(): on CPython 3.10 an interrupted join can call a live thread done.
    finished = [threading.Event() for _ in jobs]
    started: list[threading.Event] = []

    def work(index: int, case: Case, label: str, target: str) -> None:
        try:
            command, mark, tokens = build(case, limit_for(timeout) + 14)
            runner = Runner("python", target, from_cwd=False)
            seen = observe(runner, command, mark, tokens, timeout, cancel=cancel_read)
            results[index] = (label, judge(case, seen))
        except BaseException as exc:
            results[index] = exc
        finally:
            finished[index].set()

    try:
        for index, job in enumerate(jobs):
            threading.Thread(target=work, args=(index, *job)).start()
            started.append(finished[index])
        on_ready()
        for event in started:
            event.wait()
    finally:
        # Interrupted: tell every call still running to cancel, and wait for that.
        os.write(cancel_write, b"x")
        for event in started:
            event.wait()
        os.close(cancel_read)
        os.close(cancel_write)
    for result in results:
        if isinstance(result, BaseException):
            raise CouldNotJudge(f"{type(result).__name__}: {result}")
    return results


# Tables

CHECK_HEADER = f"{'case':<22}{'returned':<14}{'output':<24}{'left':>4}  result"
DEMO_HEADER = f"{'case':<22}{'runner':<23}{'returned':<11}{'output':<24}{'left':>4}  result"


def returned_text(verdict: Verdict, limit: float) -> str:
    return f"{verdict.seconds:.1f} s" if verdict.returned else f"> {limit:.1f} s"


def cells(verdict: Verdict) -> tuple[str, str]:
    left = "?" if verdict.left is None else str(verdict.left)
    return f"{verdict.output:<23} {left:>4}", "pass" if verdict.passed else "FAIL"


def check_row(verdict: Verdict, limit: float) -> str:
    middle, result = cells(verdict)
    return f"{verdict.name:<22}{returned_text(verdict, limit):<14}{middle}  {result}"


def demo_row(label: str, verdict: Verdict, limit: float) -> str:
    middle, result = cells(verdict)
    return f"{verdict.name:<22}{label:<23}{returned_text(verdict, limit):<11}{middle}  {result}"


def check_json(runner: Runner, timeout: float, verdicts: Sequence[Verdict]) -> dict[str, Any]:
    rows = [asdict(verdict) for verdict in verdicts]
    for row in rows:
        row["seconds"] = round(row["seconds"], 3)
    return {
        "schema": 1,
        "runner": runner.target,
        "timeout": timeout,
        "limit": limit_for(timeout),
        "cases": rows,
        "passed": sum(verdict.passed for verdict in verdicts),
        "total": len(verdicts),
    }
