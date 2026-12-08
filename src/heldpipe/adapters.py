"""The three runners `heldpipe demo` compares, each `(command, timeout)`."""

import subprocess

from ._api import Result, run


def subprocess_run(command: str, timeout: float) -> subprocess.CompletedProcess:
    return subprocess.run(command, shell=True, capture_output=True, timeout=timeout, check=False)


def popen_recipe(command: str, timeout: float) -> subprocess.CompletedProcess:
    """The recipe from the documentation of Popen.communicate."""
    with subprocess.Popen(
        command, shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        try:
            out, err = process.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            out, err = process.communicate()
    return subprocess.CompletedProcess(command, process.returncode, out, err)


def heldpipe_run(command: str, timeout: float) -> Result:
    return run(command, timeout=timeout)
