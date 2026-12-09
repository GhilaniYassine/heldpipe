#!/usr/bin/env python3
"""Build the release files: the wheel, the single-file heldpipe.pyz and SHA256SUMS.

    python3 scripts/build_release.py [--out DIR]      (default: dist/)

pip builds the wheel in an isolated environment and fetches setuptools for it, so
the first run needs network access. Nothing is published.
"""

import argparse
import hashlib
import shutil
import subprocess
import sys
import tempfile
import zipapp
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
MAIN = "import sys\n\nfrom heldpipe._cli import main\n\nsys.exit(main())\n"
SKIP = shutil.ignore_patterns("__pycache__", "*.pyc", "*.egg-info")


def build_wheel(work: Path, out: Path) -> Path:
    # Build from a copy, so no build/ or egg-info folder lands in the source tree.
    source = work / "source"
    shutil.copytree(ROOT / "src", source / "src", ignore=SKIP)
    for name in ("pyproject.toml", "README.md", "LICENSE"):
        shutil.copy(ROOT / name, source / name)
    subprocess.run(
        [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--quiet",
            "--no-deps",
            "--wheel-dir",
            str(work / "wheel"),
            str(source),
        ],
        check=True,
    )
    (wheel,) = (work / "wheel").glob("*.whl")
    return Path(shutil.copy(wheel, out / wheel.name))


def build_zipapp(work: Path, out: Path) -> Path:
    # The sources go in as .py files: the supervisor is read as text.
    app = work / "app"
    shutil.copytree(ROOT / "src" / "heldpipe", app / "heldpipe", ignore=SKIP)
    (app / "__main__.py").write_text(MAIN)
    target = out / "heldpipe.pyz"
    zipapp.create_archive(app, target, interpreter="/usr/bin/env python3", compressed=True)
    return target


def checksums(files: list[Path], out: Path) -> Path:
    lines = [f"{hashlib.sha256(path.read_bytes()).hexdigest()}  {path.name}\n" for path in files]
    target = out / "SHA256SUMS"
    target.write_text("".join(lines))
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=ROOT / "dist")
    out = parser.parse_args().out.resolve()
    out.mkdir(parents=True, exist_ok=True)
    # Only files this script makes are replaced.
    for old in (*out.glob("heldpipe-*.whl"), out / "heldpipe.pyz", out / "SHA256SUMS"):
        old.unlink(missing_ok=True)
    with tempfile.TemporaryDirectory() as work:
        built = [build_wheel(Path(work), out), build_zipapp(Path(work), out)]
    for path in (*built, checksums(built, out)):
        print(path)


if __name__ == "__main__":
    main()
