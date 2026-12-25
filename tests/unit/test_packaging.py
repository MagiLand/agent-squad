from __future__ import annotations

import configparser
import tomllib
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
import zipfile
from email.parser import BytesParser
from importlib.util import find_spec

from tests._support import PROJECT_ROOT, add_src_to_path

add_src_to_path()

from magi_squad import __version__  # noqa: E402

# The command and its old name, which v1.0.0 keeps as an alias (#245).
COMMANDS = {"magi-squad": "magi_squad.cli:main",
            "agent-squad": "magi_squad.cli:main"}


class PackagingTests(unittest.TestCase):
    @unittest.skipUnless(find_spec("setuptools"), "build backend unavailable")
    def test_wheel_and_source_distribution_ship_both_skill_files(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("pyproject.toml", "README.md", "LICENSE"):
                shutil.copyfile(PROJECT_ROOT / name, root / name)
            shutil.copytree(PROJECT_ROOT / "src", root / "src")
            env = os.environ.copy()
            env.pop("PYTHONPATH", None)
            result = subprocess.run(
                [sys.executable, "-c", "from setuptools.build_meta import "
                 "build_wheel, build_sdist; build_wheel('dist'); "
                 "build_sdist('dist')"],
                cwd=root, env=env, shell=False, capture_output=True,
                text=True, timeout=60,
            )
            self.assertEqual(result.returncode, 0,
                             result.stdout + result.stderr)
            wheel = next((root / "dist").glob("*.whl"))
            source = next((root / "dist").glob("*.tar.gz"))
            with (
                zipfile.ZipFile(wheel) as built,
                tarfile.open(source) as archive,
            ):
                metadata = next(name for name in built.namelist()
                                if name.endswith(".dist-info/METADATA"))
                described = BytesParser().parsebytes(built.read(metadata))
                self.assertEqual(
                    [described[key] for key in ("Name", "Version", "Summary")],
                    ["magi-squad", __version__,
                     "Independent review for coding agents."])
                entry_points = configparser.ConfigParser()
                entry_points.read_string(built.read(metadata.replace(
                    "METADATA", "entry_points.txt")).decode())
                self.assertEqual(
                    dict(entry_points["console_scripts"]), COMMANDS)
                self.assertEqual(
                    {name.split("/")[0] for name in built.namelist()
                     if ".dist-info/" not in name}, {"magi_squad"})
                package_info = next(m for m in archive.getmembers()
                                    if m.name.count("/") == 1
                                    and m.name.endswith("/PKG-INFO"))
                described = BytesParser().parsebytes(
                    archive.extractfile(package_info).read())
                self.assertEqual(
                    [described[key] for key in ("Name", "Version", "Summary")],
                    ["magi-squad", __version__,
                     "Independent review for coding agents."])
                for name in ("squad-implementer", "squad-reviewer"):
                    path = f"magi_squad/skills/{name}/SKILL.md"
                    expected = (PROJECT_ROOT / "src" / path).read_bytes()
                    self.assertEqual(built.read(path), expected)
                    member = next(
                        m for m in archive.getmembers()
                        if m.name.endswith("/src/" + path)
                    )
                    self.assertEqual(archive.extractfile(
                        member).read(), expected)

    def test_package_metadata_uses_runtime_version_source(self) -> None:
        pyproject = tomllib.loads(
            (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8")
        )
        project = pyproject["project"]

        self.assertNotIn("version", project)
        self.assertEqual(project["dynamic"], ["version"])
        self.assertEqual(
            pyproject["tool"]["setuptools"]["dynamic"]["version"],
            {"attr": "magi_squad.__version__"},
        )
        self.assertEqual(project["dependencies"], [])

    def test_both_command_names_give_the_same_output(self) -> None:
        pyproject = tomllib.loads(
            (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(pyproject["project"]["scripts"], COMMANDS)
        with tempfile.TemporaryDirectory() as temporary:
            for name, target in COMMANDS.items():
                module, function = target.split(":")
                # What an installer writes for an entry point.
                (Path(temporary) / name).write_text(
                    f"import sys\nfrom {module} import {function}\n"
                    f"sys.exit({function}())\n")
            env = {**os.environ, "PYTHONPATH": str(PROJECT_ROOT / "src"),
                   "AGENT_SQUAD_EVENTS": "off"}
            for arguments, code, stream in (
                    (["--help"], 0, "stdout"), (["--version"], 0, "stdout"),
                    (["no-such-command"], 2, "stderr"),
                    (["pr", "merge", "--help"], 0, "stdout")):
                with self.subTest(arguments=arguments):
                    new, old = (subprocess.run(
                        [sys.executable, str(Path(temporary) / name),
                         *arguments], env=env, shell=False, text=True,
                        capture_output=True, timeout=60)
                        for name in ("magi-squad", "agent-squad"))
                    self.assertEqual(
                        (new.returncode, new.stdout, new.stderr),
                        (old.returncode, old.stdout, old.stderr))
                    self.assertEqual(new.returncode, code)
                    self.assertTrue(getattr(new, stream).startswith(
                        __version__ if arguments == ["--version"]
                        else "usage: magi-squad "))


if __name__ == "__main__":
    unittest.main()
