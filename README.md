<h1 align="center">heldpipe</h1>

<p align="center"><b>Your agent's shell tool always comes back, and tells you what it left running.</b></p>

<p align="center">
  <a href="LICENSE"><img alt="MIT license" src="https://img.shields.io/badge/license-MIT-blue"></a>
  <img alt="Python 3.10 to 3.14" src="https://img.shields.io/badge/python-3.10%20to%203.14-blue">
  <img alt="Linux" src="https://img.shields.io/badge/platform-linux-lightgrey">
  <img alt="No dependencies" src="https://img.shields.io/badge/dependencies-none-brightgreen">
  <img alt="187 tests" src="https://img.shields.io/badge/tests-187%20passing-brightgreen">
</p>

<p align="center"><img src="docs/demo.svg" alt="heldpipe demo: the standard library hangs or reports a timeout while heldpipe returns in 0.3 s and leaves nothing running" width="860"></p>

An agent runs `npm run dev &`. The shell exits, but the server keeps the output pipe open, so a
shell tool that reads to the end hangs, or times out a command that succeeded, and the server runs
on. Heldpipe runs the command so the call returns within a bound you set, keeps the output, stops
what was left behind (or keeps it, your choice) and lists it.

- **A library**: `heldpipe.run(command, timeout=60)`
- **A CLI**: `heldpipe run -- 'npm run dev & sleep 2; curl localhost:3000'`
- **A test for the tool you already have**: `heldpipe check` tells you which of eight cases it fails
- Linux, Python 3.10 or later, standard library only

## Try it in one line

```sh
curl -fLO https://github.com/GhilaniYassine/heldpipe/releases/download/v0.1.0/heldpipe.pyz && python3 heldpipe.pyz demo
```

That is the animation above, run live on your machine: a few seconds, and every process it starts
ends by itself.

## Use it in your agent

Replace the body of your shell tool:

```python
import heldpipe


def bash(command: str) -> str:
    """The shell tool of an agent loop: it always returns, and says what it cleaned up."""
    result = heldpipe.run(command, timeout=60)
    note = ""
    if result.timed_out:
        note = "\n[timed out after 60 s; the command was stopped]"
    elif result.leftover_count:
        note = f"\n[{result.leftover_count} background process(es) were still running and were stopped]"
    return result.output + note
```

```
>>> bash("sleep 30 & echo server started")
'server started\n\n[1 background process(es) were still running and were stopped]'
```

The note tells the model what happened, so it does not wait for a server that is no longer there.
To let a dev server live on, use `leftovers="keep"` (see [Keeping a server running](#keeping-a-server-running)).

## Install

The one-line download at the top needs no install. To install the library and the `heldpipe` command:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install "git+https://github.com/GhilaniYassine/heldpipe@v0.1.0"
heldpipe demo
```

The build fetches `setuptools` from your package index once. Heldpipe itself has no dependencies.
It is not on PyPI, so `pip install heldpipe` does not work.

The release also has a wheel and `SHA256SUMS`. To check the single file you downloaded:

```sh
curl -fLO https://github.com/GhilaniYassine/heldpipe/releases/download/v0.1.0/SHA256SUMS
sha256sum --check --ignore-missing SHA256SUMS
```

## The bug

An agent runs `npm run dev &`, or anything else that leaves a process behind. The shell exits, but
the background process inherited stdout and stderr, so the pipe never reaches end of file. With
Python's standard library the call then **either hangs, or reports a successful command as a
timeout, and the background process survives.**

Copy, paste, run. It needs only Python, and every `sleep` ends by itself:

```sh
cat > repro.py <<'EOF'
import subprocess
import time

COMMAND = "sleep 4 & echo hi"  # the shell exits at once; sleep keeps the pipe


def attempt(name, call):
    start = time.monotonic()
    try:
        result = repr(call())
    except subprocess.TimeoutExpired:
        result = "raised TimeoutExpired"
    print(f"{name:<20} {time.monotonic() - start:.1f} s  {result}")


def run(**options):
    return subprocess.run(COMMAND, shell=True, capture_output=True, **options).stdout


def docs_recipe():
    process = subprocess.Popen(COMMAND, shell=True, stdout=subprocess.PIPE)
    try:
        return process.communicate(timeout=1)[0]
    except subprocess.TimeoutExpired:
        process.kill()
        return process.communicate()[0]


attempt("run()", run)
attempt("run(timeout=1)", lambda: run(timeout=1))
attempt("Popen docs recipe", docs_recipe)
EOF
python3 repro.py
```

```
run()                4.0 s  b'hi\n'
run(timeout=1)       1.0 s  raised TimeoutExpired
Popen docs recipe    4.0 s  b'hi\n'
```

The shell had exited 0 at once in all three. The same command through heldpipe is in
[Library](#library) below.

## demo

`heldpipe demo` runs three cases through `subprocess.run`, the recipe from the Python
documentation, and heldpipe, side by side. `returned` is how long the call took, anything still
blocked after 5 s counts as a hang, and `left` is how many of the case's own processes were still
alive half a second later.

## run

```
heldpipe run [--timeout S] [--leftovers kill|keep] [--kill-grace S]
             [--max-output BYTES] [--cwd DIR] [--log-dir DIR] [--json] -- COMMAND [ARG...]
```

One argument after `--` is a shell string (`/bin/sh -c`). Two or more are run directly, with no
shell. The command's output goes to stdout byte for byte; heldpipe's notes go to stderr, and a
clean success prints none.

```
$ heldpipe run --timeout 30 -- 'sleep 10 & echo done'
done
heldpipe: command exited 0; 1 process was still running and was killed
heldpipe:   killed    758232  sleep 10

$ heldpipe run --timeout 2 -- 'echo start; sleep 30'
start
heldpipe: command timed out after 2 s and was stopped; 1 process killed
heldpipe:   killed    758236  sleep 30
$ echo $?
124

$ heldpipe run -- printf '%s\n' 'a  b' '$HOME'
a  b
$HOME

$ heldpipe run --max-output 20 -- 'seq 1000'
1
2
3
4
5

[heldpipe: 3873 bytes omitted]

999
1000
heldpipe: output cut: kept 20 of 3893 bytes

$ heldpipe run -- nope --flag
heldpipe: error: no such command: nope
$ echo $?
127
```

With `--json`, stdout is one object and stderr stays empty:

```
$ heldpipe run --json -- 'sleep 10 & echo done'
{"schema": 1, "exit_code": 0, "timed_out": false, "output": "done\n", "truncated": false, "total_bytes": 5, "leftovers": [{"pid": 758250, "command": "sleep 10", "status": "killed"}], "leftover_count": 1, "log_path": null, "output_still_open": false, "duration_seconds": 0.241}
```

`output_base64` is added when the output was not valid UTF-8. If the command cannot be run, the
object is `{"schema": 1, "error": {"type": ..., "message": ...}}`. Usage errors are plain text.

### Exit status

| Status | Meaning |
|---|---|
| 0 to 255 | the command's own status |
| 128+N | signal N ended the command |
| 124 | timed out |
| 125 | heldpipe failed: usage, unsupported system, supervisor error, bad `--cwd` or `--log-dir` |
| 126 | command found but not runnable |
| 127 | command not found |
| 130, 143, 129 | heldpipe itself got SIGINT, SIGTERM or SIGHUP, and cleaned up first |

Leftovers never change the status. A command can exit 124 or 125 by itself; `--json` tells the
difference (`timed_out`, `exit_code`).

### Keeping a server running

`--leftovers keep` leaves what is still running after the command finished, with its output going
to a private log file (mode 0600) instead of a pipe, so it neither blocks nor dies of SIGPIPE.

```
$ heldpipe run --leftovers keep -- 'python3 -m http.server 8765 --bind 127.0.0.1 & sleep 1; echo up'
up
heldpipe: command exited 0; 1 process was left running
heldpipe:   kept      758261  python3 -m http.server 8765 --bind 127.0.0.1
heldpipe:   log: /tmp/heldpipe-lupm2pw_.log
```

Heldpipe stops tracking kept processes: ending them, and deleting the log, is up to you. A timeout
still kills everything, in keep mode too.

## Library

```python
import heldpipe

result = heldpipe.run("sleep 10 & echo done", timeout=30)

print(repr(result.output))
print(result.exit_code, result.timed_out, result.ok)
for item in result.leftovers:
    print(item.status, item.command)
print(f"{result.duration:.1f} s")
```

```
'done\n'
0 False True
killed sleep 10
0.2 s
```

```python
heldpipe.run(
    command,               # str (through the shell) or a sequence of str / bytes / PathLike
    timeout=120.0,         # seconds, finite and above 0. None is rejected
    leftovers="kill",      # or "keep"
    max_output=1_048_576,  # bytes kept
    kill_grace=1.0,        # seconds between SIGTERM and SIGKILL, 0 to 30
    cwd=None,
    env=None,              # None copies os.environ
    shell="/bin/sh",       # for a str command
    log_dir=None,          # keep mode only; default is $TMPDIR or /tmp
)
```

Everything after `command` is keyword only. stdin is `/dev/null`; stdout and stderr are one stream.

| `Result` field | Meaning |
|---|---|
| `output`, `output_bytes` | the output, decoded with replacement, and raw |
| `exit_code` | the command's status, `-N` for signal N, `None` if it timed out |
| `timed_out` | the command had not exited at the deadline |
| `truncated`, `total_bytes` | whether bytes were dropped, and how many there were |
| `leftovers` | up to 100 of `Leftover(pid, command, status)`; status is `killed`, `kept` or `survived` |
| `leftover_count` | the true number |
| `log_path` | the log, when something was kept |
| `output_still_open` | something out of reach still held the pipe when reading stopped |
| `duration` | seconds |
| `ok` | `exit_code == 0 and not timed_out` |

Over `max_output`, the first and last halves are kept with `[heldpipe: N bytes omitted]` between.

A timeout does not raise. These do:

| Raised | When |
|---|---|
| `ValueError`, `TypeError` | bad argument |
| `FileNotFoundError`, `PermissionError`, other `OSError` | command, shell, cwd or log directory unusable |
| `heldpipe.UnsupportedPlatformError` | not Linux, no `/proc`, or `prctl` refused |
| `heldpipe.SupervisorError` | the supervisor died, was told to stop, or stopped answering |

The last two subclass `heldpipe.HeldpipeError`. Heldpipe never falls back to a weaker mode.

`run` creates no threads, installs no signal handlers and leaves the caller's process settings
alone, so it can be called from many threads. From `asyncio`, use
`await asyncio.to_thread(heldpipe.run, command)`. **Cancelling that await does not stop the
command; the timeout does.**

## check: test your own shell tool

`check` gives a runner eight commands that leave something behind, and judges it from outside:
did the call come back, did the output come with it, is anything still running? It does not take
the runner's word for it.

```
heldpipe check (--python MODULE:FUNCTION | --cmd TEMPLATE) [--timeout S] [--json]
```

<p align="center"><img src="docs/check.svg" alt="heldpipe check: a plain subprocess.run tool passes 1 of 8 cases; the same tool built on heldpipe passes 8 of 8" width="860"></p>

- `--python` calls `FUNCTION(command, timeout=S)`. It may be `async`, and may return `str`,
  `bytes`, or an object with `output`, or `stdout` and `stderr`. The current folder is on the
  import path, and heldpipe must be installed where the module can be imported (or use the `.pyz`).
- `--cmd` is any program in any language. `{command}` is replaced by the shell command, as one
  argument; `{timeout}` is optional.

Say `mytool.py` is:

```python
import subprocess


def run_shell(command, timeout):
    return subprocess.run(command, shell=True, capture_output=True, timeout=timeout)
```

```
$ heldpipe check --python mytool:run_shell
heldpipe check: mytool:run_shell  (timeout 2 s, limit 6 s)

case                  returned      output                  left  result
background-child      2.0 s         raised TimeoutExpired      1  FAIL
stderr-only           2.0 s         raised TimeoutExpired      1  FAIL
double-fork-timeout   2.0 s         kept                       2  FAIL
setsid-child          2.0 s         raised TimeoutExpired      1  FAIL
reads-stdin           2.0 s         raised TimeoutExpired      1  FAIL
ignores-sigterm       2.0 s         kept                       1  FAIL
output-flood          2.0 s         raised TimeoutExpired      1  FAIL
control               0.0 s         kept                       0  pass

1 of 8 passed
$ echo $?
1
```

Changing the body to `return heldpipe.run(command, timeout=timeout)`:

```
$ heldpipe check --python fixed:run_shell
heldpipe check: fixed:run_shell  (timeout 2 s, limit 6 s)

case                  returned      output                  left  result
background-child      0.3 s         kept                       0  pass
stderr-only           0.3 s         kept                       0  pass
double-fork-timeout   2.1 s         kept                       0  pass
setsid-child          0.3 s         kept                       0  pass
reads-stdin           0.0 s         kept                       0  pass
ignores-sigterm       3.1 s         kept                       0  pass
output-flood          0.3 s         n/a                        0  pass
control               0.0 s         kept                       0  pass

8 of 8 passed
$ echo $?
0
```

A runner that only waits for end of file, as a harness might:

```
$ heldpipe check --cmd 'bash -c {command}'
heldpipe check: bash -c {command}  (timeout 2 s, limit 6 s)

case                  returned      output                  left  result
background-child      > 6.0 s       lost                       1  FAIL
stderr-only           > 6.0 s       lost                       1  FAIL
double-fork-timeout   > 6.0 s       lost                       2  FAIL
setsid-child          > 6.0 s       lost                       1  FAIL
reads-stdin           > 6.0 s       lost                       1  FAIL
ignores-sigterm       > 6.0 s       lost                       1  FAIL
output-flood          > 6.0 s       n/a                        1  FAIL
control               0.0 s         kept                       0  pass

1 of 8 passed
$ echo $?
1
```

If heldpipe cannot see the command's processes or get its output back, it refuses to judge rather
than report a clean result:

```
$ heldpipe check --cmd 'echo {command}'
heldpipe: error: cannot judge: the command's output did not come back. The runner must give it as str, bytes, or an object with output, stdout or stderr.
$ echo $?
125
```

Exit 0 if all eight pass, 1 if any fails, 125 if it cannot judge. The cases:

| Case | Command (`L`, `K`: long sleeps) | What it catches |
|---|---|---|
| `background-child` | `sleep L & echo` | a child holding the pipes |
| `stderr-only` | `sleep L >/dev/null & echo` | stderr alone is enough |
| `double-fork-timeout` | `echo; (sleep L &); sleep K` | orphans surviving a timeout |
| `setsid-child` | `setsid sleep L & echo` | escaping the process group |
| `reads-stdin` | `timeout --foreground L cat; echo` | stdin left open |
| `ignores-sigterm` | `echo; trap '' TERM; sleep L` | needing SIGKILL |
| `output-flood` | `echo; { yes \| head -c 33554432; sleep L; } &` | a loud background child |
| `control` | `echo` | the runner works at all |

Every process the cases start ends by itself within about 20 seconds with the default timeout, and
each case runs under a heldpipe supervisor that removes what the runner left. `check` does not
measure the runner's memory, and it needs `sh`, `setsid` and `timeout`.

## What is guaranteed

On a machine that is scheduling processes and is not out of memory or disk, with `T` = timeout and
`G` = kill_grace:

1. `run` returns or raises within `T + G + 8` s.
2. If the command exited and left nothing, there is no extra wait.
3. If it left something: the result comes within `0.2 + G + 2.2` s of the exit (kill mode), or
   0.2 s plus overhead (keep mode).
4. On a timeout, within `T + G + 2.2` s plus startup.
5. Memory grows with `max_output`, not with how much the command prints.
6. A command that exited before the deadline is never reported as timed out.
7. In kill mode, when `run` returns, every descendant is gone or listed as `survived` (or counted,
   past 100).
8. Heldpipe signals only processes it is the unreaped parent of. No `killpg`, no matching by name.

How: each call starts a small supervisor process that makes itself a child subreaper, so orphans,
`setsid` and double forks come back to it. It ends its direct children with SIGTERM, then SIGKILL,
and their children become direct children in turn. The details are in
[docs/design.md](docs/design.md).

If your program is interrupted (Ctrl-C, an exception) or killed, even with SIGKILL, the supervisor
cleans up.

## Limits

- **Linux only.** No Windows, no macOS.
- **Not a sandbox or a security boundary.** A command runs as you. It can signal or stop its own
  supervisor, or write into the supervisor's pipes.
- What another service starts for the command is not its descendant and escapes: systemd, Docker,
  cron, `at`, an already running tmux server, ssh to another host.
- Processes of another user (`sudo`) or in uninterruptible sleep may not die. They are listed as
  `survived`.
- A fork bomb is not contained.
- If the supervisor itself is SIGKILLed (the OOM killer, or `kill -9 $PPID`), the command process
  dies with it but **other descendants may keep running**. `run` raises `SupervisorError`.
- The default kills helpers you might want, such as an ssh control master or a background
  `git gc`. They are listed; use `keep` to spare them.
- A grandchild whose parent ignores SIGTERM gets no SIGTERM of its own, only SIGKILL.
- A killed program loses output still in its own buffers, so partial output can be short.
- Merged output only. No stdin, no PTY, no persistent shell.
- Each call starts a Python process. On the test machine, `run("true")` took:

```
subprocess.run  0.4 ms
heldpipe.run    23.9 ms
```

  In the official `python:3.x-slim` images, running as a non-root user, it took 140 to 180 ms: the
  images ship no compiled standard library and that user cannot create it, so each supervisor
  recompiles it. Running `python -m compileall -q /usr/local/lib/python3.*` as root while building
  your image avoids that (about 30 ms on 3.13).

- If your process is PID 1 or a child subreaper, kept processes come back to it and you must reap
  them.
- A second Ctrl-C while `run` is cancelling returns to you at once; the supervisor finishes the
  cleanup on its own.

Keep mode differs from kill mode:

- The log grows without limit. A kept `yes` will fill the disk.
- A script that does `echo x > /dev/stderr` truncates the log, because stderr is a file.
- Many programs buffer in blocks when writing to a file, so the log can stay empty for a while.
- A program interrupted in the instant after it received the answer can lose track of what was
  kept.

## Platform support

| | |
|---|---|
| Tested | CPython 3.10 to 3.14 on Linux 6.8, x86_64, `/bin/sh` = dash (the fixtures also with bash). 3.12 to 3.14 in Debian containers |
| Expected, not tested | other Linux kernels, architectures and distributions |
| Not supported | macOS, Windows (`UnsupportedPlatformError`) |

## When to use something else

Heldpipe is not the first tool in this area and claims no novelty. From their pages, read on
2026-12-08 and 09; none of them was run here:

- [uppercut-subprocess-runner](https://pypi.org/project/uppercut-subprocess-runner/): timeout, a
  bounded drain, process-group kill and an output cap, on **macOS, Linux and Windows**, with
  cancellation and separate streams. Use it if you need those platforms. Its page describes group
  kill, not a subreaper, a list of leftovers, a keep mode or a test for other runners.
- [noorphan](https://pypi.org/project/noorphan/) and [anakin2](https://pypi.org/project/anakin2/):
  command wrappers that use a Linux subreaper to end orphans, without capturing output.
- coreutils `timeout`: enough when nothing reads the command's output through a pipe. It does not
  stop a reader from waiting after the command exits.
- Your own `start_new_session=True`, `killpg` and a bounded read: fine if no child calls `setsid`.
  Run `heldpipe check` against it either way.

## Development

No install is needed to run the tests; run from the repository root:

```sh
python3 -m unittest                       # everything, about 5 minutes
python3 -m unittest discover -s tests/unit -t .
```

The end-to-end tests build the release files and install them in fresh virtual environments, which
needs access to the package index. The tests start real processes and signal only those: each test
marks its environment and fails if anything with that mark survives.

When changing the kill logic, run it first where a stray signal cannot reach your session (needs
unprivileged user namespaces):

```sh
unshare --user --map-current-user --pid --fork --mount-proc sh -c 'python3 -m unittest; exit $?'
```

Lint and types (development tools only):

```sh
python3 -m venv .venv && .venv/bin/pip install ruff mypy
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/mypy
```

The pictures in `docs/` are made from real runs: `python3 scripts/make_demo.py` redraws them.

Release files in `dist/` (wheel, `heldpipe.pyz`, `SHA256SUMS`); nothing is published:

```sh
python3 scripts/build_release.py
```

## License

[MIT](LICENSE)
