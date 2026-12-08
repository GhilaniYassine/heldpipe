"""Run a shell command so the call returns, and see what was left running."""

from ._api import (
    HeldpipeError,
    Leftover,
    Result,
    SupervisorError,
    UnsupportedPlatformError,
    run,
)

__version__ = "0.1.0"

__all__ = [
    "HeldpipeError",
    "Leftover",
    "Result",
    "SupervisorError",
    "UnsupportedPlatformError",
    "__version__",
    "run",
]
