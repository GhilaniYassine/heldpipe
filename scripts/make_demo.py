#!/usr/bin/env python3
"""Run heldpipe for real and draw what it printed as animated terminal SVGs.

    python3 scripts/make_demo.py            (writes docs/demo.svg and docs/check.svg)

Nothing in the pictures is typed by hand: every line is captured from a real run, and the
pauses are the real durations (shortened to at most 4 seconds). Needs Linux and the sources in
this checkout; it does not need heldpipe to be installed.
"""

import os
import subprocess
import sys
import tempfile
import time
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ENV = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "NO_COLOR": "1"}

CHAR_W, LINE_H, PAD_X, PAD_Y, FONT = 8.43, 21, 22, 56, 14
WIDTH = 900
BG, FG, DIM = "#0d1117", "#e6edf3", "#7d8590"
GREEN, RED, YELLOW, BLUE = "#3fb950", "#f85149", "#d29922", "#79c0ff"
TYPE_RATE = 0.045  # seconds per typed character
LINE_GAP = 0.09  # seconds between printed lines
HOLD = 5.0  # seconds the finished picture stays


def capture(argv: list[str], cwd: Path | None = None) -> tuple[list[str], float]:
    """Run `python3 -m heldpipe ...` and return its lines (stdout then stderr) and duration."""
    start = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-m", "heldpipe", *argv],
        capture_output=True,
        text=True,
        env=ENV,
        cwd=cwd,
        timeout=120,
    )
    took = time.monotonic() - start
    lines = (done.stdout + done.stderr).rstrip("\n").split("\n")
    return lines, took


def colour(line: str) -> list[tuple[str, str]]:
    """Split a line into (text, colour) pieces."""
    if line.startswith("heldpipe:"):
        return [(line, DIM)]
    for word, hue in (("FAIL", RED), ("pass", GREEN)):
        if line.endswith(word) and "  " in line:
            head = line[: -len(word)]
            return [(head, FG), (word, hue)]
    if line.startswith(("heldpipe passed", "1 of 8", "8 of 8")):
        return [(line, RED if line.startswith("1 of 8") else GREEN)]
    if line.startswith(("case ", "heldpipe check:", "timeout=1 s")):
        return [(line, DIM)]
    return [(line, FG)]


class Scene:
    """Rows of text, each with a time at which it appears."""

    def __init__(self) -> None:
        self.rows: list[tuple[float, list[tuple[str, str]], float]] = []
        self.clock = 0.4

    def command(self, text: str) -> None:
        typed = len(text) * TYPE_RATE
        # The prompt shows at once; the command is revealed by a clip that grows.
        self.rows.append((self.clock, [("$ ", GREEN), (text, FG)], typed))
        self.clock += typed + 0.5

    def wait(self, seconds: float) -> None:
        self.clock += seconds

    def output(self, lines: list[str]) -> None:
        for line in lines:
            self.rows.append((self.clock, colour(line), 0.0))
            self.clock += LINE_GAP

    def blank(self) -> None:
        self.rows.append((self.clock, [("", FG)], 0.0))
        self.clock += LINE_GAP

    def svg(self, title: str) -> str:
        total = self.clock + HOLD
        height = PAD_Y + len(self.rows) * LINE_H + 24
        css = [
            "text{font-family:'DejaVu Sans Mono','SF Mono',Menlo,Consolas,monospace;"
            f"font-size:{FONT}px;white-space:pre}}",
            # Without animation the finished picture shows: only the keyframes start blank.
            f".row{{animation-duration:{total:.2f}s;animation-iteration-count:infinite;"
            "animation-timing-function:step-end}",
            "@media (prefers-reduced-motion:reduce){*{animation:none!important}}",
        ]
        body = []
        for index, (at, pieces, typed) in enumerate(self.rows):
            y = PAD_Y + index * LINE_H
            start = at / total * 100
            css.append(
                f"@keyframes r{index}{{0%{{opacity:0}}{start:.3f}%{{opacity:1}}100%{{opacity:1}}}}"
            )
            css.append(f".r{index}{{animation-name:r{index}}}")
            x = PAD_X
            spans = []
            for text, hue in pieces:
                spans.append(f'<tspan fill="{hue}">{escape(text)}</tspan>')
                x += len(text) * CHAR_W
            line = f'<text class="row r{index}" x="{PAD_X}" y="{y}">{"".join(spans)}</text>'
            if typed:
                # Typing: reveal the line left to right with a clip rectangle.
                end = (at + typed) / total * 100
                width = len("".join(t for t, _ in pieces)) * CHAR_W + 4
                css.append(
                    f"@keyframes c{index}{{0%{{width:0}}{start:.3f}%{{width:0}}"
                    f"{end:.3f}%{{width:{width:.0f}px}}100%{{width:{width:.0f}px}}}}"
                )
                css.append(f"#k{index} rect{{animation:c{index} {total:.2f}s infinite linear}}")
                body.append(
                    f'<clipPath id="k{index}"><rect x="{PAD_X}" y="{y - FONT - 2}" '
                    f'width="{width:.0f}" height="{LINE_H}"/></clipPath>'
                )
                line = line.replace(
                    '<text class="row', f'<text clip-path="url(#k{index})" class="row'
                )
            body.append(line)
        chrome = (
            f'<rect width="{WIDTH}" height="{height}" rx="10" fill="{BG}"/>'
            f'<rect width="{WIDTH}" height="34" rx="10" fill="#161b22"/>'
            f'<rect y="24" width="{WIDTH}" height="10" fill="#161b22"/>'
            '<circle cx="20" cy="17" r="6" fill="#ff5f57"/>'
            '<circle cx="40" cy="17" r="6" fill="#febc2e"/>'
            '<circle cx="60" cy="17" r="6" fill="#28c840"/>'
            f'<text x="{WIDTH / 2}" y="22" text-anchor="middle" fill="{DIM}" '
            f'style="font-size:12px">{escape(title)}</text>'
        )
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{height}" '
            f'viewBox="0 0 {WIDTH} {height}" role="img" aria-label="{escape(title)}">'
            f"<style>{''.join(css)}</style>{chrome}{''.join(body)}</svg>\n"
        )


def pause(real: float) -> float:
    return min(real, 4.0)


def demo_scene() -> Scene:
    scene = Scene()
    scene.command("heldpipe demo")
    lines, took = capture(["demo"])
    scene.output(lines[:1])
    scene.wait(pause(took))
    scene.output(lines[1:])
    scene.wait(1.2)
    scene.blank()
    scene.command("heldpipe run --timeout 30 -- 'sleep 10 & echo done'")
    lines, took = capture(["run", "--timeout", "30", "--", "sleep 10 & echo done"])
    scene.wait(pause(took))
    scene.output(lines)
    return scene


def check_scene() -> Scene:
    scene = Scene()
    with tempfile.TemporaryDirectory() as work:
        folder = Path(work)
        (folder / "mytool.py").write_text(
            "import subprocess\n\n\ndef run_shell(command, timeout):\n"
            "    return subprocess.run(command, shell=True, capture_output=True, timeout=timeout)\n"
        )
        (folder / "fixed.py").write_text(
            "import heldpipe\n\n\ndef run_shell(command, timeout):\n"
            "    return heldpipe.run(command, timeout=timeout)\n"
        )
        for module in ("mytool", "fixed"):
            scene.command(f"heldpipe check --python {module}:run_shell")
            lines, took = capture(["check", "--python", f"{module}:run_shell"], cwd=folder)
            scene.output(lines[:3])
            scene.wait(pause(took) / 2)
            scene.output(lines[3:])
            scene.blank()
    return scene


def main() -> None:
    out = ROOT / "docs"
    out.mkdir(exist_ok=True)
    (out / "demo.svg").write_text(demo_scene().svg("heldpipe demo"))
    (out / "check.svg").write_text(check_scene().svg("heldpipe check"))
    print(out / "demo.svg")
    print(out / "check.svg")


if __name__ == "__main__":
    main()
