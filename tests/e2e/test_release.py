"""Build the release files and use them the way a stranger would.

These need pip to reach the package index once (to fetch setuptools for the build).
Nothing from the source tree is on the import path of the installed copies.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile

from tests import ROOT
from tests.support import ProcessTestCase


def clean_env():
    return {name: value for name, value in os.environ.items() if name != "PYTHONPATH"}


def command(words, **options):
    options.setdefault("timeout", 300)
    return subprocess.run(
        words, capture_output=True, text=True, env=clean_env(), check=False, **options
    )


def must(words, **options):
    done = command(words, **options)
    if done.returncode:
        raise AssertionError(f"{words} failed:\n{done.stdout}{done.stderr}")
    return done


def new_venv(folder):
    must([sys.executable, "-m", "venv", folder])
    return os.path.join(folder, "bin")


def setUpModule():
    global DIST, VENV, WORK
    work = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(work.cleanup)
    WORK = work.name
    DIST = os.path.join(WORK, "dist")
    must([sys.executable, os.path.join(ROOT, "scripts", "build_release.py"), "--out", DIST])
    VENV = new_venv(os.path.join(WORK, "venv"))
    must([os.path.join(VENV, "pip"), "install", "--no-index", wheel()])


def wheel():
    (name,) = [name for name in os.listdir(DIST) if name.endswith(".whl")]
    return os.path.join(DIST, name)


class EmptyFolderCase(ProcessTestCase):
    def setUp(self):
        super().setUp()
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = folder.name

    def use(self, *words, status=0):
        done = command([*self.program, *words], cwd=self.folder)
        self.assertEqual(done.returncode, status, done.stdout + done.stderr)
        return done


class ReleaseFilesTest(unittest.TestCase):
    def test_names_and_checksums(self):
        files = sorted(os.listdir(DIST))
        self.assertEqual(files, ["SHA256SUMS", "heldpipe-0.1.0-py3-none-any.whl", "heldpipe.pyz"])
        with open(os.path.join(DIST, "SHA256SUMS")) as handle:
            sums = dict(reversed(line.split()) for line in handle)
        self.assertEqual(sorted(sums), files[1:])
        for name, digest in sums.items():
            with open(os.path.join(DIST, name), "rb") as handle:
                self.assertEqual(hashlib.sha256(handle.read()).hexdigest(), digest)

    def test_contents(self):
        needed = {
            f"heldpipe/{name}"
            for name in os.listdir(os.path.join(ROOT, "src", "heldpipe"))
            if name.endswith((".py", ".typed"))
        }
        for name in os.listdir(DIST):
            if name == "SHA256SUMS":
                continue
            with zipfile.ZipFile(os.path.join(DIST, name)) as archive:
                inside = set(archive.namelist())
            self.assertLessEqual(needed, inside, name)
            self.assertFalse([item for item in inside if item.startswith("tests")])
            self.assertFalse([item for item in inside if item.endswith(".pyc")])
        with zipfile.ZipFile(wheel()) as archive:
            metadata = archive.read("heldpipe-0.1.0.dist-info/METADATA").decode()
        self.assertNotIn("Requires-Dist", metadata)


class Usage:
    """The same behaviour from every way of installing."""

    def test_demo(self):
        done = self.use("demo")
        self.assertIn("heldpipe passed 3 of 3", done.stdout)

    def test_run(self):
        done = self.use("run", "--", "sleep 10 & echo done")
        self.assertEqual(done.stdout, "done\n")
        self.assertIn("1 process was still running and was killed", done.stderr)
        self.assertEqual(self.use("--version").stdout, "heldpipe 0.1.0\n")

    def test_check_a_command_runner(self):
        inner = " ".join(self.program)
        done = self.use(
            "check", "--json", "--cmd", f"{inner} run --timeout {{timeout}} -- {{command}}"
        )
        self.assertEqual(json.loads(done.stdout)["passed"], 8, done.stdout)

    def test_check_a_python_function_from_the_current_folder(self):
        with open(os.path.join(self.folder, "mytool.py"), "w") as handle:
            handle.write(
                "import subprocess\n"
                "def run_shell(command, timeout):\n"
                "    return subprocess.run(command, shell=True, capture_output=True,\n"
                "                          timeout=timeout)\n"
            )
        done = self.use("check", "--python", "mytool:run_shell", status=1)
        self.assertIn("raised TimeoutExpired", done.stdout)


class InstalledWheelTest(Usage, EmptyFolderCase):
    @property
    def program(self):
        return [os.path.join(VENV, "heldpipe")]

    def test_library_and_python_m(self):
        done = must(
            [
                os.path.join(VENV, "python"),
                "-c",
                "import heldpipe; r = heldpipe.run('sleep 10 & echo done');"
                " print(r.output, r.leftovers[0].command, heldpipe.__file__)",
            ],
            cwd=self.folder,
        )
        self.assertTrue(done.stdout.startswith("done\n sleep 10 "), done.stdout)
        self.assertIn(os.path.dirname(VENV), done.stdout)
        must([os.path.join(VENV, "python"), "-m", "heldpipe", "run", "--", "true"], cwd=self.folder)


class ZipappTest(Usage, EmptyFolderCase):
    @property
    def program(self):
        return [sys.executable, os.path.join(DIST, "heldpipe.pyz")]

    def test_the_file_alone_is_enough(self):
        shutil.copy(os.path.join(DIST, "heldpipe.pyz"), self.folder)
        done = must(["./heldpipe.pyz", "run", "--", "echo standalone"], cwd=self.folder)
        self.assertEqual(done.stdout, "standalone\n")


class GitInstallTest(EmptyFolderCase):
    def test_pip_install_from_git(self):
        """What `pip install git+https://...@v0.1.0` does, from the committed HEAD."""
        venv = new_venv(os.path.join(self.folder, "venv"))
        must([os.path.join(venv, "pip"), "install", f"git+file://{ROOT}"], cwd=self.folder)
        self.program = [os.path.join(venv, "heldpipe")]
        self.assertEqual(self.use("run", "--", "echo from git").stdout, "from git\n")
        self.assertIn("heldpipe passed 3 of 3", self.use("demo").stdout)
