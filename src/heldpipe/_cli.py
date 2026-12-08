"""The `heldpipe` command."""

import argparse
import errno
import json
import os
import signal
import sys
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import NoReturn

from . import __version__
from ._api import HeldpipeError, Result, run

EXIT_TIMEOUT = 124
EXIT_FAILURE = 125
EXIT_NOT_RUNNABLE = 126
EXIT_NOT_FOUND = 127
SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)
# Spawn errors that mean "found, but cannot be run".
NOT_RUNNABLE = (errno.EACCES, errno.EPERM, errno.ENOEXEC, errno.EISDIR, errno.ETXTBSY, errno.E2BIG)


class Interrupted(BaseException):
    """heldpipe itself was told to stop."""

    def __init__(self, signum: int) -> None:
        super().__init__(signum)
        self.signum = signum


class Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        self.print_usage(sys.stderr)
        self.exit(EXIT_FAILURE, f"heldpipe: error: {printable(message)}\n")


def build_parser() -> Parser:
    parser = Parser(
        prog="heldpipe",
        description="Run a shell command so the call returns, and see what was left running.",
        allow_abbrev=False,
    )
    parser.add_argument("--version", action="version", version=f"heldpipe {__version__}")
    commands = parser.add_subparsers(dest="action", required=True, parser_class=Parser)

    runner = commands.add_parser(
        "run",
        help="run one command",
        usage="heldpipe run [options] -- COMMAND [ARG...]",
        description="One argument after -- is a shell string; two or more are run directly.",
        allow_abbrev=False,
    )
    runner.add_argument("--timeout", type=float, default=120.0, metavar="S", help="default 120")
    runner.add_argument("--leftovers", choices=("kill", "keep"), default="kill")
    runner.add_argument("--kill-grace", type=float, default=1.0, metavar="S", help="default 1")
    runner.add_argument("--max-output", type=int, default=1_048_576, metavar="BYTES")
    runner.add_argument("--cwd", metavar="DIR")
    runner.add_argument("--log-dir", metavar="DIR", help="with --leftovers keep")
    runner.add_argument("--json", action="store_true", help="print one JSON object")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    words = list(sys.argv[1:] if argv is None else argv)
    command = None
    if "--" in words:
        split = words.index("--")
        words, command = words[:split], words[split + 1 :]
    parser = build_parser()
    args = parser.parse_args(words)
    if not command:
        parser.error('"--" and a command are required: heldpipe run -- COMMAND')
    try:
        with stop_signals():
            return run_command(args, command)
    except Interrupted as stop:
        return 128 + stop.signum


@contextmanager
def stop_signals() -> Iterator[None]:
    """Turn SIGINT, SIGTERM and SIGHUP into an exception, so that run() cancels."""

    def stop(signum: int, _frame: object) -> None:
        # Once is enough; a second signal must not cut the cleanup short.
        for other in SIGNALS:
            signal.signal(other, signal.SIG_IGN)
        raise Interrupted(signum)

    previous = {signum: signal.getsignal(signum) for signum in SIGNALS}
    for signum, handler in previous.items():
        # Respect nohup and background shells, which ignore on purpose.
        if handler != signal.SIG_IGN:
            signal.signal(signum, stop)
    try:
        yield
    finally:
        for signum, handler in previous.items():
            signal.signal(signum, handler)


def run_command(args: argparse.Namespace, command: list[str]) -> int:
    try:
        result = run(
            command[0] if len(command) == 1 else command,
            timeout=args.timeout,
            leftovers=args.leftovers,
            kill_grace=args.kill_grace,
            max_output=args.max_output,
            cwd=args.cwd,
            log_dir=args.log_dir,
        )
    except (ValueError, TypeError) as exc:
        note(f"error: {exc}")
        return EXIT_FAILURE
    except (OSError, HeldpipeError) as exc:
        return report_failure(exc, args.json)
    except Exception as exc:
        return report_failure(HeldpipeError(f"{type(exc).__name__}: {exc}"), args.json)
    if args.json:
        write_stdout(json.dumps(result.to_dict()).encode("ascii") + b"\n")
    else:
        write_stdout(result.output_bytes)
        for line in notes(result, args.timeout, args.max_output):
            note(line)
    return exit_status(result)


def exit_status(result: Result) -> int:
    if result.timed_out or result.exit_code is None:
        return EXIT_TIMEOUT
    if result.exit_code < 0:
        return 128 - result.exit_code
    return result.exit_code


def failure(exc: Exception) -> tuple[int, str]:
    """Exit status and message for a command that could not be run."""
    if not isinstance(exc, OSError):
        return EXIT_FAILURE, str(exc)
    stage = getattr(exc, "heldpipe_stage", None)
    if stage == "command":
        if exc.errno == errno.ENOENT:
            return EXIT_NOT_FOUND, f"no such command: {exc.filename}"
        if exc.errno in NOT_RUNNABLE:
            return EXIT_NOT_RUNNABLE, f"cannot run {exc.filename}: {exc.strerror}"
    what = {"cwd": "cannot use --cwd", "log_dir": "cannot create the log in"}.get(stage or "")
    if what:
        where = os.path.dirname(exc.filename) if stage == "log_dir" else exc.filename
        return EXIT_FAILURE, f"{what} {where}: {exc.strerror}"
    return EXIT_FAILURE, str(exc)


def report_failure(exc: Exception, as_json: bool) -> int:
    status, message = failure(exc)
    if as_json:
        error = {"type": type(exc).__name__, "message": message}
        write_stdout(json.dumps({"schema": 1, "error": error}).encode("ascii") + b"\n")
    else:
        note(f"error: {message}")
    return status


def notes(result: Result, timeout: float, max_output: int) -> list[str]:
    """What heldpipe says about a run. A clean success says nothing."""
    survived = sum(item.status == "survived" for item in result.leftovers)
    count = result.leftover_count - survived
    kept = any(item.status == "kept" for item in result.leftovers)
    lines = []
    if result.timed_out:
        line = f"command timed out after {timeout:g} s and was stopped"
        if count:
            line += f"; {processes(count)} killed"
        lines.append(line)
    elif result.leftover_count:
        status = result.exit_code or 0
        if status < 0:
            line = f"command was ended by {signal_name(-status)}"
        else:
            line = f"command exited {status}"
        if count:
            verb = "was" if count == 1 else "were"
            fate = "left running" if kept else f"still running and {verb} killed"
            line += f"; {processes(count)} {verb} {fate}"
        lines.append(line)
    for item in result.leftovers:
        lines.append(f"  {item.status:<10}{item.pid}  {item.command}")
    hidden = result.leftover_count - len(result.leftovers)
    if hidden:
        lines.append(f"  and {hidden} more")
    if survived:
        lines.append(f"{processes(survived)} could not be killed")
    if result.log_path:
        lines.append(f"  log: {result.log_path}")
    if result.truncated:
        lines.append(f"output cut: kept {max_output} of {result.total_bytes} bytes")
    if result.output_still_open:
        lines.append("something still holds the output open; stopped reading")
    return lines


def processes(count: int) -> str:
    return f"{count} process" if count == 1 else f"{count} processes"


def signal_name(signum: int) -> str:
    try:
        return signal.Signals(signum).name
    except ValueError:
        return f"signal {signum}"


def printable(text: str) -> str:
    """No process name or path may send escape codes to the terminal."""
    return "".join(char if char.isprintable() else "?" for char in text)


def note(line: str) -> None:
    try:
        print(f"heldpipe: {printable(line)}", file=sys.stderr, flush=True)
    except OSError:
        pass


def write_stdout(data: bytes) -> None:
    try:
        sys.stdout.flush()
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()
    except BrokenPipeError:
        # The reader left, as with `| head`. Keep the interpreter quiet at exit.
        devnull = os.open(os.devnull, os.O_WRONLY)
        os.dup2(devnull, sys.stdout.fileno())
        os.close(devnull)
