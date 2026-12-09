# Heldpipe 0.1.0 design

This is the behaviour contract. Build to it and audit against it. Where the code cannot meet a line here, change this file in the same pull request and say why. It was written before any code ran; 0.1.0 was then built and tested against it (see `progress.md`).

Platform: Linux with `/proc`, CPython 3.10 or later, standard library only at runtime.

## 1. Flows

1. **See the bug.** Install, run `heldpipe demo`, read a table where the standard library hangs or reports a false timeout and heldpipe does not.
2. **Use the library.** Replace `subprocess.run` in a shell tool with `heldpipe.run`, hand `result.output` and the leftover list to the model.
3. **Use the CLI.** `heldpipe run -- '<command>'` from any language.
4. **Test your own tool.** `heldpipe check --python mod:fn` or `--cmd '...'`, in CI or by hand.

## 2. Library API

```python
import heldpipe

result = heldpipe.run(
    command,                 # str, or a sequence of str / bytes / PathLike
    *,
    timeout=120.0,           # seconds, finite and > 0. None is rejected
    leftovers="kill",        # "kill" or "keep"
    max_output=1_048_576,    # bytes kept, int >= 0
    kill_grace=1.0,          # seconds between SIGTERM and SIGKILL, 0 to 30
    cwd=None,                # str / PathLike, None means the caller's
    env=None,                # mapping, None means a copy of os.environ
    shell="/bin/sh",         # used only when command is a str
    log_dir=None,            # keep mode only (ValueError otherwise), an existing directory
)
```

A `str` runs as `[shell, "-c", command]`. A sequence runs directly with no shell. stdin is always `/dev/null`. stdout and stderr are one stream, in the order the kernel received the writes.

`run` creates no threads, installs no signal handlers and changes no process state in the caller. It is safe to call from many threads at once.

### Result

Frozen dataclasses.

| Field | Type | Meaning |
|---|---|---|
| `output` | `str` | `output_bytes` decoded as UTF-8 with `errors="replace"` |
| `output_bytes` | `bytes` | raw output after the cap, including the omission marker |
| `exit_code` | `int \| None` | the command process's status; `-N` if signal N ended it; `None` if it timed out |
| `timed_out` | `bool` | `True` only if the command process had not exited at the deadline |
| `truncated` | `bool` | bytes were dropped |
| `total_bytes` | `int` | bytes the command produced and heldpipe saw |
| `leftovers` | `tuple[Leftover, ...]` | at most 100 entries |
| `leftover_count` | `int` | the true number found |
| `log_path` | `str \| None` | set only when something was kept |
| `output_still_open` | `bool` | something heldpipe could not reach still held the output pipe when it stopped reading |
| `duration` | `float` | seconds from command start to result |

`ok` is a property: `exit_code == 0 and not timed_out`. Leftovers do not affect it. `to_dict()` returns the JSON shape in section 4.

`Leftover(pid: int, command: str, status: str)`. `command` is `shlex.join` of `/proc/<pid>/cmdline`, decoded with replacement, cut to 1000 characters. If cmdline is empty, use `[comm]`. `status` is one of:

- `killed`: it was running when the call stopped waiting, and it is gone.
- `kept`: left running on purpose.
- `survived`: heldpipe tried and could not end it.

A leftover is any live (not zombie) descendant of the supervisor, other than the command process itself, found when heldpipe stops waiting. On a timeout this includes foreground children. Descendants first seen during cleanup are added. A process that exits by itself within the 0.2 s settle window is not a leftover. The command process itself is listed only if cleanup could not end it, so that G7 holds for it too.

### Output cap

If the command produced more than `max_output` bytes, keep the first `max_output // 2` and the last `max_output - max_output // 2`, with `\n[heldpipe: N bytes omitted]\n` between them. A cut can split a UTF-8 character, which then shows as U+FFFD.

### Errors

| Raised | When |
|---|---|
| `ValueError`, `TypeError` | bad argument, empty command, NUL byte in an argument |
| `FileNotFoundError`, `PermissionError`, other `OSError` | the command, shell or cwd cannot be used |
| `heldpipe.UnsupportedPlatformError` | not Linux, no `/proc`, `prctl` refused, no `sys.executable` |
| `heldpipe.SupervisorError` | the supervisor died or stopped answering |

Both heldpipe errors subclass `heldpipe.HeldpipeError`. A timeout never raises. Heldpipe never falls back to a weaker mode without saying so.

## 3. The supervisor

### Topology

```
caller  ──spec + cancel──▶  supervisor (subreaper, own session)
caller  ◀──one JSON line──  supervisor
                              └─ command (own session, stdin /dev/null)
                                   └─ descendants
                              orphans are re-parented to the supervisor
```

One supervisor per call. The caller process is never made a subreaper.

### Starting it

The caller reads `_supervisor.py` as text (`importlib.resources`) and runs `[sys.executable, "-I", "-S", "-c", source]` with `start_new_session=True`, `close_fds=True` and three pipes. This works from a wheel, a zipapp or a source tree, and a stray `json.py` in the cwd cannot be imported. The module imports nothing from heldpipe. A test keeps its size under 100 KiB (Linux limits one argument to 128 KiB). The caller uses no `preexec_fn`.

The spec is one JSON line on the supervisor's stdin. argv, env and cwd travel as base64 of `os.fsencode` bytes, so non-UTF-8 names survive and nothing depends on the supervisor's locale. The command gets exactly the env in the spec. The env never appears in an argv or a file.

At startup, before it spawns anything, the supervisor:

1. calls `prctl(PR_SET_CHILD_SUBREAPER, 1)` through `ctypes` and reports "unsupported" if it fails;
2. clears its signal mask;
3. sets `SIGCHLD`, `SIGINT`, `SIGTERM`, `SIGHUP` to its own handlers, written to a wakeup fd, and `SIGQUIT` to default. An inherited `SIG_IGN` for `SIGCHLD` would let the kernel reap children behind its back and break the signalling rule below.

The command is started with `start_new_session=True`, `close_fds=True`, `restore_signals=True`, and a `preexec_fn` that sets `PR_SET_PDEATHSIG` to `SIGKILL`. The supervisor is single-threaded, so `preexec_fn` is safe there. The command must see only fds 0, 1 and 2.

### Main loop

A `selectors` loop over the output pipe, the control pipe (its own stdin) and the signal wakeup fd. It wakes at least every 0.5 s.

- Reads are non-blocking and at most 64 KiB per turn. The clock is checked every turn, so a flood cannot postpone the deadline.
- Children are reaped with `waitpid(-1, WNOHANG)`, at most 1000 per turn.
- `ChildProcessError` from `waitpid` means there are no descendants at all. This is the authoritative "nothing left" test.

States:

1. **Running.** Until the command process exits, the deadline passes, or a cancel arrives. At the deadline, reap once first: a command that has exited is not a timeout.
2. **Settling** (after a normal exit). If there are no descendants, finish at once. Otherwise wait up to 0.2 s, ending early if they all exit.
3. **Cleanup** (kill mode, timeout, or cancel).
4. **Final drain.** Read what is buffered, for at most 0.2 s. If there is still no end of file, set `output_still_open`.
5. **Report.** Write one JSON line, exit.

The supervisor never waits for end of file as a condition for finishing.

### The signalling rule

**The supervisor signals only its own direct children that it has not yet reaped.** Linux cannot reuse such a pid, so no signal can reach an unrelated process. It never uses `killpg`, never `kill(-1)`, never matches by name. There is one `os.kill` in the code, and just before it the kernel is asked (`waitid` with `WNOWAIT`) whether the pid is an unreaped child.

Deeper descendants become direct children when their parents die, so a loop reaches all of them:

```
record the descendant tree from /proc/*/stat      # reading only, for the report
until kill_grace ends:                            # skipped if kill_grace == 0
    reap; stop if no children
    for each direct child not yet signalled: SIGTERM, SIGCONT
    drain output, wait about 20 ms
until 2.0 s more:
    reap; stop if no children
    for each direct child: SIGKILL
    drain output, wait about 10 ms
anything still there is "survived"
```

Direct children are the `/proc/*/stat` entries whose ppid is the supervisor (parse after the last `)`). No reaping happens between reading that list and signalling it. Forget a pid from the "already signalled" set when it is reaped. `EPERM` and `ESRCH` are ignored; a process that cannot be signalled ends up `survived`.

One consequence to document: a grandchild whose parent ignores SIGTERM gets no SIGTERM of its own, only SIGKILL.

### Caller side

The caller writes the spec and reads the answer with non-blocking I/O in one selector loop, also collecting the supervisor's stderr (last 4 KiB, used in `SupervisorError`). It is done when it has a full line, and does not wait for end of file. It then hangs up and reaps the supervisor, so one that is still running (because something else wrote that line) cleans up instead of being killed. A line that is not a valid answer raises `SupervisorError`.

Backstop: with no answer after `timeout + kill_grace + 8` s, it kills the supervisor (its own unreaped child) and raises `SupervisorError`. It always waits on the supervisor so no zombie stays. It signals the supervisor through a pidfd where the system has one, so a caller that ignores SIGCHLD or reaps all children cannot make it hit a reused pid. A second `KeyboardInterrupt` during the cancel wait propagates at once; the supervisor still cleans up on its own.

### When things die

| Event | Result |
|---|---|
| Exception or `KeyboardInterrupt` in `run` | The caller closes the supervisor's stdin and stdout, waits up to `kill_grace + 3` s, re-raises. The supervisor sees end of file and cleans up |
| Caller killed, including SIGKILL | Control pipe reaches end of file; the supervisor cleans up. It also compares `getppid()` each turn, in case the caller had forked and a copy of the pipe lives on |
| Supervisor gets SIGTERM, SIGINT or SIGHUP | Treated as a cancel. The caller did not ask for it, so `run` raises `SupervisorError` naming the signal instead of returning a half-true result |
| Supervisor SIGKILLed (OOM, or the command runs `kill -9 $PPID`) | `SupervisorError`. The command process dies through `PR_SET_PDEATHSIG`. **Other descendants may keep running.** Heldpipe does not guess at pids afterwards |
| Supervisor stopped (`kill -STOP $PPID`) | The caller sends it SIGCONT once, at `timeout + kill_grace + 4` s, so it can finish its work before the backstop |
| Terminal Ctrl-C | Reaches the caller only (supervisor and command are in other sessions), which cancels |

A cancel always kills, also in keep mode, and removes the log: nobody would learn what was kept. Writing the result to a vanished caller (`EPIPE`) is ignored.

`PR_SET_PDEATHSIG` is deliberately not used on the supervisor: it fires when the creating thread exits, which would break threaded callers.

### Concurrency

Each call has its own supervisor, pipes and log, and touches only its own children, so concurrent calls cannot affect each other. Pipes are created close-on-exec, so one call's fds do not leak into another. A nested heldpipe works: what an inner `keep` leaves behind is re-parented to the outer supervisor and treated by the outer call's rule.

`asyncio` users can call `await asyncio.to_thread(heldpipe.run, ...)`. Cancelling that await does not stop the command; the timeout does. Say so in the README.

### Keep mode

- The supervisor creates the log with `tempfile.mkstemp(prefix="heldpipe-", suffix=".log", dir=log_dir)`: new file, mode 0600, unpredictable name. It sets `O_APPEND` on that fd and gives it to the command as stdout and stderr. There are no output pipes, so kept processes cannot block on one or die of SIGPIPE.
- Output for the result is read from the supervisor's own fd (size, then head and tail), so memory stays bounded. It is a snapshot; kept processes go on writing.
- After a normal exit and the settle window, descendants are listed as `kept` and the supervisor exits. They are re-parented away and heldpipe no longer tracks them.
- If nothing is kept, the log is deleted and `log_path` is `None`.
- **On timeout everything is killed**, in keep mode too. `keep` applies to what remains after the command has finished.
- Heldpipe never deletes a log that something was kept with. The system temporary directory is the default (`$TMPDIR`, else `/tmp`) and is usually cleared at reboot.
- If the caller is gone by the time the answer is written, kept processes are killed and the log removed, as for a cancel. A caller interrupted in the instant after it received the answer can still lose track of kept processes.

Known differences from kill mode, all to be written in the README:

- The log grows without limit. A kept `yes` will fill the disk.
- A script doing `echo x > /dev/stderr` truncates the log, because stderr is a file.
- Many programs buffer output in blocks when writing to a file, so the log can look empty for a while. Heldpipe does not change the env to hide this.

### Non-UTF-8 output

Bytes stay bytes from the pipe to `output_bytes` (base64 inside the supervisor's JSON). Only `output` is decoded, with replacement. The CLI writes raw bytes.

## 4. CLI

`heldpipe` and `python -m heldpipe` are the same. `--version` and `--help` exist.

### run

```
heldpipe run [--timeout S] [--leftovers kill|keep] [--kill-grace S]
             [--max-output BYTES] [--cwd DIR] [--log-dir DIR] [--json] -- COMMAND [ARG...]
```

Exactly one argument after `--` is a shell string. Two or more are an argv. `--` is required.

The command's output goes to stdout, byte for byte. Heldpipe's own notes go to stderr, each line starting `heldpipe: `. A clean success prints no notes. Non-printable characters in leftover command lines are replaced with `?`, so a process cannot inject terminal escapes into the report.

| Exit | Meaning |
|---|---|
| 0 to 255 | the command's own status |
| 128+N | signal N ended the command |
| 124 | timed out |
| 125 | heldpipe failed: usage error, unsupported platform, supervisor error |
| 126 | command found but not runnable |
| 127 | command not found |
| 130, 143, 129 | heldpipe itself got SIGINT, SIGTERM, SIGHUP, after cleaning up |

A signal that heldpipe inherited as ignored (nohup, a background job) stays ignored. Leftovers never change the exit status. argparse's default exit 2 is overridden with 125. A command can also exit 124 or 125 itself; `--json` tells them apart.

Interface text:

```
heldpipe: command exited 0; 1 process was still running and was killed
heldpipe:   killed    48213  sleep 10
heldpipe: command timed out after 30 s and was stopped; 2 processes killed
heldpipe: output cut: kept 1048576 of 33554432 bytes
heldpipe: command exited 0; 1 process was left running
heldpipe:   kept      48213  python3 -m http.server
heldpipe:   log: /tmp/heldpipe-k3j9.log
heldpipe: 1 process could not be killed
heldpipe: error: no such command: nope
```

With `--json`, stdout is one object and stderr stays empty:

```json
{"schema": 1, "exit_code": 0, "timed_out": false, "output": "done\n",
 "truncated": false, "total_bytes": 5,
 "leftovers": [{"pid": 48213, "command": "sleep 10", "status": "killed"}],
 "leftover_count": 1, "log_path": null, "output_still_open": false,
 "duration_seconds": 0.21}
```

`output_base64` is added only when decoding to `output` lost information. A failure to run gives `{"schema": 1, "error": {"type": "...", "message": "..."}}` with the exit status above. Usage errors are plain text on stderr.

### check

```
heldpipe check (--python MODULE:FUNCTION | --cmd TEMPLATE) [--timeout S] [--json]
```

See section 6. Exit 0 all pass, 1 any case fails, 125 could not judge.

### demo

`heldpipe demo` takes no options. It runs three cases (`background-child`, `setsid-child`, `double-fork-timeout`) through three runners with `timeout=1`:

- `subprocess.run(timeout=1)`
- the recipe from the Python docs: `communicate(timeout)`, `kill()`, `communicate()`
- `heldpipe.run(timeout=1)`

All nine run at once from threads, so it takes a few seconds. It prints `running 9 cases, a few seconds...` and then the table. Every number is measured in that run. Exit 0 if heldpipe passed its three, 1 if not, 125 if a case could not be judged. A standard-library failure is expected and does not affect the status.

## 5. Time and resource guarantees

They assume a machine that is scheduling processes and is not out of memory or disk. `T` is `timeout`, `G` is `kill_grace`.

| # | Guarantee |
|---|---|
| G1 | `run` returns or raises within `T + G + 8` s of being called |
| G2 | Command exited and no descendants: no settle wait, only process overhead |
| G3 | Command exited, descendants remain, kill mode: result within `0.2 + G + 2.2` s of the exit. In keep mode, within 0.2 s plus overhead |
| G4 | Timeout: result within `T + G + 2.2` s plus startup |
| G5 | Memory in caller and supervisor grows with `max_output`, not with how much the command prints |
| G6 | `timed_out` is never `True` for a command that exited before the deadline |
| G7 | In kill mode, when `run` returns, every descendant is gone or listed as `survived` (or counted, past 100) |
| G8 | Heldpipe signals only processes it is the unreaped parent of |

G1 to G4 get tests with generous slack. G8 is checked by reading the code: every `kill` call has to be traceable to the rule.

## 6. The check contract

`check` asks one question of a foreign runner: when a command leaves something behind, does the call come back, with the output, with nothing left? It believes what it can observe and not what the runner says.

### Giving it a runner

- `--python module:function`: called as `function(command: str, timeout=float)`. A coroutine result is awaited with `asyncio.run`. It may return `str`, `bytes`, `None`, or an object with `output`, or `stdout` and `stderr`. Install heldpipe in the environment that can import the module; the cwd is on the import path.
- `--cmd 'my-runner --timeout {timeout} -- {command}'`: the template is split with `shlex`, then placeholders are replaced inside each argument, so the command stays one argument and no shell re-parses it. `{command}` is required, `{timeout}` optional.

### One isolated cell per case

`check` does no process management of its own. For each case it calls `heldpipe.run` on a **judge** (`_judge.py`, run as source like the supervisor):

```
check → heldpipe supervisor → judge → runner → case command
```

The judge starts the runner, times it, looks at the process table, prints one verdict line marked with a random nonce, and exits. The supervisor then kills everything still alive. So a hung runner, a leaky runner and Ctrl-C during `check` are all cleaned by the same code as `run`. The outer call's timeout is `limit + 5` s; if it fires, the case is "did not return" and its `left` is unknown (`?` in the table, `null` in JSON), which fails the case. If the judge ends without a verdict for another reason (the runner killed or exited its process), `check` cannot judge and exits 125.

The judge gives the runner a stdin that is an open pipe nobody writes to, as an agent harness would. A `--cmd` runner is started in its own session, so a group kill inside it cannot hit the judge. For `--python` it points its own fds 1 and 2 at `/dev/null` and reports on a private non-inheritable fd. The function runs in the main thread (so `signal` based runners work) and a watchdog thread reports and calls `os._exit` at the limit.

### What counts

- **Returned.** `--python`: the call returned or raised within `limit`. `--cmd`: the runner exited **and** both its stdout and stderr reached end of file within `limit`, which is what a harness waits for.
- **Output kept.** The case marker appears in what came back. The marker is built by `printf` from two pieces, so it never appears in the command text and an error message quoting the command cannot fake it. For a raised exception, only its `output`, `stdout` and `stderr` attributes are searched.
- **No false failure.** In cases where the command succeeds, raising, a truthy `timed_out`, a non-zero `exit_code` or `returncode`, or a non-zero runner exit with `--cmd`, fails the case.
- **Left running.** 0.5 s after the return (or at the limit), the judge scans every `/proc/<pid>/cmdline` for the case's tokens. A match needs a program name of `sleep`, `setsid` or `timeout` and one argument equal to a token. Tokens are random fractional sleep durations such as `20.381947205`. This does not rely on the runner passing its environment through, and it does not count the runner or its own long-lived shell.

The judge searches what a `--cmd` runner prints as it arrives and stores none of it. It only reports what it observed; the verdict is made by the `check` process.

### Preflight: refuse to judge blind

Before the cases, the runner gets `sleep 1.<token>; <print marker>`. The judge must see that `sleep` in `/proc` while it runs, and get the marker back. If not (the runner uses a container or remote host, or does not return plain output), `check` prints why and exits 125. A blind observer would otherwise report zero leftovers for everything.

### The eight cases

`timeout` defaults to 2 s, `limit = timeout + 4`, long sleeps last `limit + 14` s (20 s by default). Every fixture process ends by itself, so even one that escapes the cell is gone within that time. `check` never signals anything outside its cells. `M` prints the marker, `L` and `K` are two long tokens.

| Case | Command | Command succeeds | Output judged |
|---|---|---|---|
| `background-child` | `sleep L & M` | yes | yes |
| `stderr-only` | `sleep L >/dev/null & M` | yes | yes |
| `double-fork-timeout` | `M; (sleep L &); sleep K` | no, times out | yes |
| `setsid-child` | `setsid sleep L & M` | yes | yes |
| `reads-stdin` | `timeout --foreground L cat; M` | yes | yes |
| `ignores-sigterm` | `M; trap '' TERM; sleep L` | no, times out | yes |
| `output-flood` | `M; { yes \| head -c 33554432; sleep L; } &` | yes | no |
| `control` | `M` | yes | yes |

The flood is capped at 32 MiB so a runner that stores everything cannot exhaust the machine. Its output is not judged because runners may rightly keep only the tail. `check` does not measure the runner's memory. A missing `setsid`, `timeout` or `sh` makes `check` exit 125.

### Report

```
heldpipe check: my_tool:run_shell  (timeout 2 s, limit 6 s)

case                  returned      output               left  result
background-child      2.0 s         raised TimeoutExpired   1  FAIL
stderr-only           2.0 s         raised TimeoutExpired   1  FAIL
double-fork-timeout   2.0 s         kept                    1  FAIL
setsid-child          2.0 s         raised TimeoutExpired   1  FAIL
reads-stdin           2.0 s         raised TimeoutExpired   1  FAIL
ignores-sigterm       2.0 s         kept                    0  pass
output-flood          2.0 s         raised TimeoutExpired   1  FAIL
control               0.0 s         kept                    0  pass

2 of 8 passed
```

(Illustrative, not measured.) A hang reads `> 6.0 s` under `returned`. Output values are `kept`, `lost`, `n/a`, `raised <Type>`, `timeout flagged`, `exit <N>`. `--json` gives `{"schema": 1, "runner": "...", "timeout": 2.0, "limit": 6.0, "cases": [{"name", "returned", "seconds", "output", "left", "passed"}], "passed": 2, "total": 8}`.

`demo` uses the same engine with adapters in `heldpipe.adapters`: `subprocess_run`, `popen_recipe`, `heldpipe_run`.

## 7. Honest limits

Put these in the README in plain words.

- Linux only. Windows and macOS are not supported.
- Not a sandbox and not a security boundary. A command can signal or stop its own supervisor.
- Anything started by another service is not a descendant and escapes: systemd, Docker, cron, `at`, an already running tmux server, ssh to a host.
- Processes under another user (`sudo`) or stuck in uninterruptible sleep may not die. They show as `survived`.
- A fork bomb is not contained.
- If the supervisor is SIGKILLed, descendants can be left behind.
- The default kills helpers you may want, such as an ssh control master or a background `git gc`. They are listed; use `keep` to spare them.
- Killed programs lose output still sitting in their own buffers, so partial output on timeout can be short.
- Merged output only, no stdin, no PTY, no persistent shell.
- One Python process start per call.
- If the caller is PID 1 or itself a subreaper, kept processes come back to it and it has to reap them.

## 8. Style

Plain monospace text. No colour, spinners or motion in 0.1.0. Messages are lower case, start with what happened, and carry pids and numbers. The mockup in `mockup/index.html` shows the three commands with illustrative figures.
