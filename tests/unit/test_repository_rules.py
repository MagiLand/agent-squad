"""Enforce the repository rules that need no judgment.

Each rule here used to be prose in AGENTS.md; a failing test names the rule
and the place that breaks it.
"""

import ast
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import tomllib
import unittest

from tests._support import PROJECT_ROOT

SUBPROCESS_CALLS = {"run", "Popen", "call", "check_call", "check_output"}
LOCAL_STATE = ("/.local/", "/.agent-squad/", "/.agent-squad-review/")
MAKE_TARGETS = ("test", "check", "smoke", "doctor", "lint", "venv")


def python_sources() -> list[Path]:
    """Every Python file of the repository, with or without an extension."""
    found = []
    for top in ("src", "scripts", "tests"):
        for path in sorted((PROJECT_ROOT / top).rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts:
                continue
            if path.suffix == ".py":
                found.append(path)
            elif not path.suffix:
                with path.open("rb") as handle:
                    if b"python" in handle.readline():
                        found.append(path)
    return found


def parse(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"), str(path))


def where(path: Path, node: ast.AST) -> str:
    return f"{path.relative_to(PROJECT_ROOT)}:{node.lineno}"


def shell_violations(tree: ast.Module, path: Path) -> list[str]:
    """Calls that run a command through a shell or as one string."""
    found = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        owner = func.value.id if (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)) else None
        name = func.attr if isinstance(func, ast.Attribute) else None
        if owner == "os" and name in {"system", "popen"}:
            found.append(f"{where(path, node)} os.{name}")
        if owner != "subprocess" or name not in SUBPROCESS_CALLS:
            continue
        for keyword in node.keywords:
            if keyword.arg == "shell" and not (
                    isinstance(keyword.value, ast.Constant)
                    and keyword.value.value is False):
                found.append(f"{where(path, node)} shell other than False")
        if node.args and isinstance(
                node.args[0], (ast.Constant, ast.JoinedStr, ast.BinOp)):
            found.append(f"{where(path, node)} command is not an array")
    return found


class SubprocessRuleTests(unittest.TestCase):
    def test_commands_are_argument_arrays_without_a_shell(self) -> None:
        found = []
        for path in python_sources():
            found.extend(shell_violations(parse(path), path))
        self.assertEqual(found, [], "Invoke subprocesses with argument "
                         "arrays and shell=False")

    def test_the_check_catches_each_form_it_forbids(self) -> None:
        path = PROJECT_ROOT / "example.py"
        cases = {
            "subprocess.run(['git'], shell=True)": "shell other than False",
            "subprocess.run(['git'], shell=flag)": "shell other than False",
            "subprocess.run('git status')": "command is not an array",
            "subprocess.Popen(f'git {x}')": "command is not an array",
            "subprocess.check_output('git ' + x)": "command is not an array",
            "os.system('git status')": "os.system",
        }
        for source, expected in cases.items():
            with self.subTest(source=source):
                found = shell_violations(ast.parse(source), path)
                self.assertEqual(len(found), 1, found)
                self.assertIn(expected, found[0])
        self.assertEqual(shell_violations(ast.parse(
            "subprocess.run(['git', x], shell=False)"), path), [])


class InterfaceRuleTests(unittest.TestCase):
    def test_public_functions_in_the_package_are_annotated(self) -> None:
        found = []
        for path in sorted((PROJECT_ROOT / "src/magi_squad").rglob("*.py")):
            for node in ast.walk(parse(path)):
                if not isinstance(
                        node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    continue
                if node.name.startswith("_"):
                    continue
                arguments = node.args
                missing = [
                    a.arg for a in (*arguments.posonlyargs, *arguments.args,
                                    *arguments.kwonlyargs)
                    if a.annotation is None and a.arg not in {"self", "cls"}
                ]
                if node.returns is None:
                    missing.append("return")
                if missing:
                    found.append(f"{where(path, node)} {node.name}: "
                                 + ", ".join(missing))
        self.assertEqual(found, [], "Annotate public interfaces")

    def test_the_package_has_no_runtime_dependency(self) -> None:
        # Adding one means changing this test, with the justification in
        # the pull request.
        project = tomllib.loads(
            (PROJECT_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertEqual(project["project"]["dependencies"], [])
        self.assertEqual(project["project"]["requires-python"], ">=3.11")


class TestLayoutRuleTests(unittest.TestCase):
    def test_tests_use_unittest_only(self) -> None:
        found = []
        for path in python_sources():
            for node in ast.walk(parse(path)):
                names = (
                    [a.name for a in node.names]
                    if isinstance(node, ast.Import)
                    else [node.module or ""]
                    if isinstance(node, ast.ImportFrom) else [])
                if any(n.split(".")[0] == "pytest" for n in names):
                    found.append(where(path, node))
        self.assertEqual(found, [], "Use unittest, not pytest")

    def test_test_modules_live_in_unit_or_integration(self) -> None:
        misplaced = [
            path.relative_to(PROJECT_ROOT).as_posix()
            for path in (PROJECT_ROOT / "tests").rglob("test_*.py")
            if path.parent.relative_to(PROJECT_ROOT).as_posix()
            not in {"tests/unit", "tests/integration"}
        ]
        self.assertEqual(misplaced, [])

    def test_test_classes_name_each_test_method_test_something(
        self,
    ) -> None:
        found = []
        for path in (PROJECT_ROOT / "tests").rglob("test_*.py"):
            for node in ast.walk(parse(path)):
                if isinstance(node, ast.FunctionDef) and (
                        node.name == "test" or node.name.startswith("test")
                        and not node.name.startswith("test_")):
                    found.append(f"{where(path, node)} {node.name}")
        self.assertEqual(found, [], "Name test methods test_<behavior>")


class LocalStateRuleTests(unittest.TestCase):
    def test_local_state_is_ignored(self) -> None:
        ignored = (PROJECT_ROOT / ".gitignore").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(
            [entry for entry in LOCAL_STATE if entry not in ignored], [])

    def test_no_local_state_is_tracked(self) -> None:
        listed = subprocess.run(
            ["git", "ls-files", "-z", "--", *(e.strip("/")
                                              for e in LOCAL_STATE)],
            cwd=PROJECT_ROOT, capture_output=True, shell=False,
        )
        if listed.returncode != 0:
            self.skipTest("not a Git checkout")
        self.assertEqual(listed.stdout, b"")

    def test_make_keeps_the_repository_commands(self) -> None:
        makefile = (PROJECT_ROOT / "Makefile").read_text(encoding="utf-8")
        targets = {line.split(":", 1)[0] for line in makefile.splitlines()
                   if line and not line[0].isspace() and ":" in line
                   and "=" not in line.split(":", 1)[0]}
        self.assertEqual(
            [t for t in MAKE_TARGETS if t not in targets], [])
        lint = makefile.split("\nlint:\n", 1)[1].split("\n\n")[0]
        for check in ("scripts/check-commit-subjects",
                      "tests.unit.test_ci_groups",
                      "tests.unit.test_repository_rules"):
            self.assertIn(check, lint)
        # A plain make runs the first target.
        rules = [line for line in makefile.splitlines()
                 if ":" in line and line[0].isalpha()
                 and "=" not in line.split(":", 1)[0]]
        self.assertEqual(rules[0], "test:")
        self.assertIn("check: lint", rules)
        self.assertIn("scripts/run-test-files --quick",
                      makefile.split("\ncheck: lint\n", 1)[1].split("\n\n")[0])


class CommitSubjectTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        # The user's Git configuration may sign commits or rename branches.
        self.env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                        GIT_CONFIG_NOSYSTEM="1")
        (self.root / "scripts").mkdir()
        shutil.copyfile(PROJECT_ROOT / "scripts/check-commit-subjects",
                        self.root / "scripts/check-commit-subjects")
        self.git("init", "-q", "-b", "main")
        self.commit("chore: start")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def git(self, *args: str) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid",
             *args],
            cwd=self.root, env=self.env, check=True, capture_output=True,
            text=True, shell=False,
        ).stdout

    def commit(self, subject: str) -> None:
        self.git("commit", "-q", "--allow-empty", "-m", subject)

    def check(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(self.root / "scripts/check-commit-subjects"),
             *args],
            cwd=self.root, env=self.env, capture_output=True, text=True,
            timeout=30, shell=False,
        )

    def test_typed_subjects_pass_and_merges_are_skipped(self) -> None:
        for subject in ("feat: add a read", "fix(forgejo): page to the end",
                        "docs: record issue 42", "test: cover paging",
                        "refactor: merge modules", "chore: pin a tool"):
            self.commit(subject)
        self.git("switch", "-q", "-c", "side")
        self.commit("fix: on a side branch")
        self.git("switch", "-q", "main")
        self.git("merge", "-q", "--no-ff", "-m", "Merge branch side", "side")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_untyped_or_unknown_subjects_fail_with_their_names(self) -> None:
        for subject in ("feat: fine", "Add paging", "feature: paging",
                        "fix:missing space", "Fix: capital type"):
            self.commit(subject)
        result = self.check()
        self.assertEqual(result.returncode, 1)
        for subject in ("Add paging", "feature: paging", "fix:missing space",
                        "Fix: capital type"):
            self.assertIn(subject, result.stderr)
        self.assertNotIn("feat: fine", result.stderr)

    def test_without_the_base_the_check_is_skipped(self) -> None:
        self.git("update-ref", "-d", "refs/remotes/origin/main")
        self.commit("not typed")
        result = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("skipped", result.stdout)
        self.assertEqual(self.check("main~1..main").returncode, 1)


if __name__ == "__main__":
    unittest.main()
