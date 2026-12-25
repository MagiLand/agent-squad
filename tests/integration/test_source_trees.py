"""The CLI of another commit's source tree in the test fixture (#245)."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
import venv

from tests._support import PROJECT_ROOT, SRC_ROOT, write_old_layout
from tests.forge_support import ForgeFixture

SCRIPT = PROJECT_ROOT / "scripts/measure-cli-processes"


class SourceTreeTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="magi-squad-trees-")
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()

    def tree(self, name: str) -> Path:
        tree = self.root / name
        shutil.copytree(SRC_ROOT / "magi_squad", tree / "src/magi_squad",
                        ignore=shutil.ignore_patterns("__pycache__"))
        return tree

    def interpreter(self) -> Path:
        """An interpreter in which the current package is installed."""
        environment = self.root / "environment"
        venv.create(environment, symlinks=True)
        packages = next(environment.glob("lib/python*/site-packages"))
        (packages / "installed.pth").write_text(f"{SRC_ROOT}\n")
        return environment / "bin/python"

    def measure(self, baseline: Path,
                candidate: Path) -> subprocess.CompletedProcess[str]:
        env = {key: value for key, value in os.environ.items()
               if key != "PYTHONPATH"}
        return subprocess.run(
            [str(self.interpreter()), str(SCRIPT), str(baseline),
             str(candidate), str(self.root / "output")],
            env=env, text=True, capture_output=True, timeout=300,
            shell=False)

    def test_each_tree_is_measured_although_a_copy_is_installed(self) -> None:
        baseline = self.tree("baseline")
        write_old_layout(baseline / "src")
        # A process that only the baseline starts, once in each command.
        main = baseline / "src/agent_squad/__main__.py"
        main.write_text("import subprocess\n"
                        "subprocess.run(['true', 'baseline-only'])\n"
                        + main.read_text())
        result = self.measure(baseline, self.tree("candidate"))
        self.assertEqual(result.returncode, 0, result.stderr)
        results = json.loads(
            (self.root / "output/counts.json").read_text())["results"]
        self.assertEqual(len(results["baseline"]), 3)
        for old, new in zip(results["baseline"], results["candidate"],
                            strict=True):
            with self.subTest(command=old["command"]):
                self.assertEqual(old["command"], new["command"])
                self.assertEqual(
                    old["counts"]["direct"].pop("true baseline-only"), 1)
                self.assertEqual(old["counts"], new["counts"])

    def test_an_installed_copy_never_replaces_a_tree(self) -> None:
        # Python splits its search path at the colon.
        divided = self.tree("divided:path")
        result = self.measure(divided, divided)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(
            f"Python does not load magi_squad from {divided / 'src'}",
            result.stderr)
        self.assertFalse((self.root / "output/counts.json").exists())

    def test_a_tree_without_the_package_is_refused(self) -> None:
        source = self.root / "src"
        (source / "magi_squad").mkdir(parents=True)
        (source / "magi_squad/README.md").write_text("Not a package.\n")
        with ForgeFixture() as fixture:
            with self.assertRaisesRegex(
                    ValueError, "no package magi_squad or agent_squad in"):
                fixture.use_source(source)
            self.assertEqual(fixture.package, "magi_squad")


if __name__ == "__main__":
    unittest.main()
