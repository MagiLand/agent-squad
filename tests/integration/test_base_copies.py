"""Base copies of instruction files in the review worktree (#202)."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from magi_squad.initialization import MagiSquadError
from magi_squad.reviewer import base_copies, prepare
from tests._support import PROJECT_ROOT
from tests.forge_support import FINDING_BODY, ForgeFixture, ForgejoFixture
from tests.integration.test_path_check import isolated_environment, shape

REGULAR, EXECUTABLE, LINK, SUBMODULE = "100644", "100755", "120000", "160000"
SUBMODULE_COMMIT = "1" * 40


class Repository:
    """A repository whose commits are built from entries, with detached
    worktrees checked out from them on this machine's file system."""

    def __init__(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        top = Path(self.directory.name).resolve()
        self.root = top / "repository"
        self.root.mkdir()
        self.trees = top / "trees"
        self.env = isolated_environment(top / "home")
        self.git("init", "-q")
        for key, value in (("user.name", "Fixture"),
                           ("user.email", "fixture@example.invalid")):
            self.git("config", key, value)

    def close(self) -> None:
        self.directory.cleanup()

    def git(self, *args: str, data: bytes | None = None,
            env: dict | None = None, cwd: Path | None = None) -> str:
        result = subprocess.run(
            ["git", *args], cwd=cwd or self.root, input=data,
            capture_output=True, env={**self.env, **(env or {})},
            timeout=90, shell=False,
        )
        if result.returncode:
            raise AssertionError(result.stderr.decode(errors="replace"))
        return result.stdout.decode(errors="surrogateescape").rstrip("\n")

    def commit(self, entries: dict) -> str:
        """A commit whose tree holds ``entries``: path to content, or to a
        (mode, content) pair. A submodule pointer's content is a commit."""
        index = {"GIT_INDEX_FILE": str(self.root / ".git/fixture-index")}
        self.git("read-tree", "--empty", env=index)
        records = b""
        for path, value in entries.items():
            mode, content = (value if isinstance(value, tuple)
                             else (REGULAR, value))
            sha = content if mode == SUBMODULE else self.git(
                "hash-object", "-w", "--stdin", data=content.encode())
            records += f"{mode} {sha}\t".encode() + path.encode() + b"\0"
        if records:
            self.git("update-index", "-z", "--index-info", env=index,
                     data=records)
        tree = self.git("write-tree", env=index)
        return self.git("commit-tree", tree, "-m", "fixture")

    def worktree(self, head: str) -> Path:
        path = self.trees / f"tree-{len(list(self.trees.glob('*')))}" \
            if self.trees.exists() else self.trees / "tree-0"
        self.git("worktree", "add", "-q", "--detach", str(path), head)
        return path


def listing(tree: Path) -> dict[str, object]:
    """Every entry below ``tree`` but ``.git``: a file's text and mode, a
    link's target, or ``"folder"``."""
    found = {}
    for folder, folders, files in os.walk(tree):
        folders[:] = [name for name in folders if name != ".git"]
        for name in folders + files:
            path = Path(folder) / name
            key = str(path.relative_to(tree))
            if key == ".git":
                continue
            if path.is_symlink():
                found[key] = ("link", os.readlink(path))
            elif path.is_dir():
                found[key] = "folder"
            else:
                found[key] = (path.read_text(), oct(path.stat().st_mode
                                                    & 0o777))
    return found


class FunctionTests(unittest.TestCase):
    """Criteria marked "on the function", on a repository the test builds
    and checks out."""

    def setUp(self) -> None:
        self.repo = Repository()
        self.addCleanup(self.repo.close)
        # The functions read the process environment: give them the
        # fixture's, so no caller's Git configuration reaches them.
        isolated = patch.dict(os.environ, self.repo.env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)

    def prepared(self, base: dict, head: dict) -> tuple[Path, str, str]:
        """A worktree at the head of ``head`` prepared for ``base``; it
        is checked against a worktree at the base, and a second
        preparation changes nothing."""
        base_sha, head_sha = self.repo.commit(base), self.repo.commit(head)
        copies = base_copies(self.repo.root, base_sha, head_sha)
        self.assertEqual(copies.obstructed, ())
        tree = self.repo.worktree(head_sha)
        prepare(tree, base_sha, copies)
        result = listing(tree)
        prepare(tree, base_sha, copies)
        self.assertEqual(listing(tree), result)
        self.assertEqual(self.repo.git("rev-parse", "HEAD", cwd=tree),
                         head_sha)
        self.assertEqual(
            self.repo.git("diff", "--cached", "--quiet", cwd=tree), "")
        return tree, base_sha, head_sha

    def status(self, tree: Path) -> str:
        return self.repo.git("status", "--porcelain",
                             "--untracked-files=all", cwd=tree)

    def skipped(self, tree: Path) -> set[str]:
        return {entry[2:] for entry in self.repo.git(
            "ls-files", "-v", "-z", cwd=tree).split("\0")
            if entry[:1] == "S"}

    def test_a_link_to_a_changed_file_stays_and_a_replaced_link_returns(
        self,
    ) -> None:
        base = {"AGENTS.md": "base rules\n", "CLAUDE.md": (LINK, "AGENTS.md")}
        tree, _, _ = self.prepared(base, {**base, "AGENTS.md": "pr rules\n"})
        self.assertEqual(os.readlink(tree / "CLAUDE.md"), "AGENTS.md")
        self.assertEqual((tree / "AGENTS.md").read_text(), "base rules\n")
        self.assertEqual(self.status(tree), "")
        tree, _, _ = self.prepared(base, {**base, "CLAUDE.md": "a file\n"})
        self.assertEqual(os.readlink(tree / "CLAUDE.md"), "AGENTS.md")
        self.assertEqual(self.status(tree), "")
        self.assertEqual(self.skipped(tree), {"CLAUDE.md"})

    def test_a_file_and_a_folder_change_places(self) -> None:
        cases = (
            ({".claude/rules": "a file\n"},
             {".claude/rules/a.md": "in a folder\n"}),
            ({".claude/rules/a.md": "in a folder\n"},
             {".claude/rules": "a file\n"}),
            ({".claude/skills/review/SKILL.md": "skill\n"},
             {".claude/skills": (LINK, "../.agents/skills"),
              ".agents/skills/review/SKILL.md": "skill\n"}),
        )
        for base, head in cases:
            with self.subTest(base=base):
                tree, base_sha, _ = self.prepared(base, head)
                at_base = self.repo.worktree(base_sha)
                self.assertEqual(listing(tree), listing(at_base))
                # The base copies of files the head lacks are untracked.
                self.assertEqual(
                    self.status(tree).splitlines(),
                    [f"?? {path}" for path in base if path not in head],
                )
        self.assertFalse((tree / ".agents").exists())

    def test_a_name_with_a_space_and_a_letter_outside_ascii(self) -> None:
        name = ".claude/rules/naïve rule.md"
        tree, _, _ = self.prepared({name: "base\n"}, {name: "pr\n"})
        self.assertEqual((tree / name).read_text(), "base\n")
        self.assertEqual(self.status(tree), "")
        self.assertEqual(self.skipped(tree), {name})

    def test_a_rename_that_changes_the_letter_case(self) -> None:
        tree, _, _ = self.prepared({"AGENTS.md": "base\n"},
                                   {"agents.md": "pr\n"})
        names = os.listdir(tree)
        self.assertIn("AGENTS.md", names)
        self.assertNotIn("agents.md", names)
        self.assertEqual((tree / "AGENTS.md").read_text(), "base\n")

    def test_a_rename_that_changes_the_case_of_a_folder(self) -> None:
        tree, _, _ = self.prepared({"sub/AGENTS.md": "base\n"},
                                   {"SUB/AGENTS.md": "pr\n"})
        self.assertIn("sub", os.listdir(tree))
        self.assertNotIn("SUB", os.listdir(tree))
        self.assertEqual((tree / "sub/AGENTS.md").read_text(), "base\n")

    def test_a_folder_spelt_another_way_is_kept(self) -> None:
        # The PR puts a folder whose name differs from a base copy's, or
        # from a folder above it, only in letter case, with a file outside
        # the group. Where the file system ignores letter case, writing the
        # base's file would delete that folder or land in it (REV-6).
        cases = (
            ("AGENTS.md", "agents.md/notes.txt", "a folder is in the way"),
            ("sub/AGENTS.md", "SUB/notes.txt",
             "a folder spelt another way is in the way"),
        )
        for name, kept, message in cases:
            with self.subTest(name=name):
                base_sha = self.repo.commit({name: "base\n"})
                head_sha = self.repo.commit({kept: "keep me\n"})
                copies = base_copies(self.repo.root, base_sha, head_sha)
                self.assertEqual((copies.paths, copies.obstructed),
                                 ((name,), ()))
                tree = self.repo.worktree(head_sha)
                aliased = (tree / name).exists() or (
                    "/" in name and (tree / name).parent.exists())
                before = listing(tree)
                if aliased:
                    with self.assertRaisesRegex(MagiSquadError, message):
                        prepare(tree, base_sha, copies)
                    self.assertEqual(listing(tree), before)
                    self.assertEqual(self.status(tree), "")
                else:
                    prepare(tree, base_sha, copies)
                    self.assertEqual((tree / name).read_text(), "base\n")
                    self.assertEqual(self.status(tree), f"?? {name}")
                self.assertEqual((tree / kept).read_text(), "keep me\n")

    def test_a_submodule_pointer_is_never_replaced(self) -> None:
        base = {"README": "readme\n",
                ".claude/skills/shared": (SUBMODULE, SUBMODULE_COMMIT)}
        head = {**base, ".claude/skills/shared": (SUBMODULE, "2" * 40)}
        base_sha, head_sha = self.repo.commit(base), self.repo.commit(head)
        copies = base_copies(self.repo.root, base_sha, head_sha)
        self.assertEqual(copies.paths, ())
        tree = self.repo.worktree(head_sha)
        before = (listing(tree), self.status(tree), self.skipped(tree))
        prepare(tree, base_sha, copies)
        self.assertEqual(
            (listing(tree), self.status(tree), self.skipped(tree)), before)

    def test_a_sparse_checkout_keeps_the_hidden_paths(self) -> None:
        base = {"AGENTS.md": "base\n", "big/data.txt": "big\n",
                "README": "readme\n"}
        head = {**base, "AGENTS.md": "pr\n"}
        base_sha, head_sha = self.repo.commit(base), self.repo.commit(head)
        self.repo.git("checkout", "-q", "--detach", base_sha)
        self.repo.git("sparse-checkout", "set", "--no-cone", "/*", "!/big/")
        tree = self.repo.worktree(head_sha)
        self.assertFalse((tree / "big").exists())
        prepare(tree, base_sha, base_copies(self.repo.root, base_sha,
                                            head_sha))
        self.assertEqual(self.status(tree), "")
        self.assertIn("AGENTS.md", self.skipped(tree))
        self.assertEqual((tree / "AGENTS.md").read_text(), "base\n")
        self.assertFalse((tree / "big").exists())
        self.assertIn("sparse.expectfilesoutsideofpatterns=true",
                      self.repo.git("config", "--list", cwd=tree))
        self.assertNotIn("sparse.expectfilesoutsideofpatterns",
                         self.repo.git("config", "--list"))

    def test_a_sparse_checkout_without_worktree_configuration_fails(
        self,
    ) -> None:
        base = {"AGENTS.md": "base\n", "README": "readme\n"}
        head = {**base, "AGENTS.md": "pr\n"}
        base_sha, head_sha = self.repo.commit(base), self.repo.commit(head)
        tree = self.repo.worktree(head_sha)
        # Shared, not per worktree: git config --worktree would write here.
        self.repo.git("config", "core.sparseCheckout", "true")
        before = listing(tree)
        with self.assertRaises(MagiSquadError) as caught:
            prepare(tree, base_sha, base_copies(self.repo.root, base_sha,
                                                head_sha))
        self.assertIn("extensions.worktreeConfig", str(caught.exception))
        self.assertNotIn("sparse.expectfilesoutsideofpatterns",
                         self.repo.git("config", "--list"))
        self.assertEqual(listing(tree), before)
        self.assertEqual(self.status(tree), "")

    def test_an_inherited_index_file_is_not_used(self) -> None:
        base = {"AGENTS.md": "base\n", "README": "readme\n"}
        tree, _, _ = self.prepared(base, {**base, "AGENTS.md": "pr\n"})
        # The worktree is prepared; prepare it again with an alternate
        # index in the environment, after clearing its bit (REV-2).
        self.repo.git("update-index", "--no-skip-worktree", "AGENTS.md",
                      cwd=tree)
        other = self.repo.trees / "other-index"
        base_sha = self.repo.commit(base)
        head_sha = self.repo.git("rev-parse", "HEAD", cwd=tree)
        with patch.dict(os.environ, GIT_INDEX_FILE=str(other)):
            prepare(tree, base_sha, base_copies(self.repo.root, base_sha,
                                                head_sha))
        self.assertFalse(other.exists())
        self.assertEqual(self.skipped(tree), {"AGENTS.md"})
        self.assertEqual(self.status(tree), "")

    def test_obstructed_paths_are_found_and_nothing_is_touched(self) -> None:
        cases = (
            ({"pkg/AGENTS.md": "rules\n"}, {"pkg": "a file\n"}, "pkg"),
            ({"pkg/AGENTS.md": "rules\n"}, {"pkg": (LINK, "elsewhere")},
             "pkg"),
            ({"AGENTS.md": "rules\n"}, {"AGENTS.md/x.txt": "x\n"},
             "AGENTS.md/x.txt"),
            ({"vendor/lib/AGENTS.md": "rules\n"},
             {"vendor/lib": (SUBMODULE, SUBMODULE_COMMIT)}, "vendor/lib"),
        )
        for base, head, entry in cases:
            with self.subTest(head=head):
                base_sha = self.repo.commit({"README": "r\n", **base})
                head_sha = self.repo.commit({"README": "r\n", **head})
                copies = base_copies(self.repo.root, base_sha, head_sha)
                [(path, reason)] = copies.obstructed
                self.assertEqual(path, next(iter(base)))
                self.assertIn(entry, reason)
                tree = self.repo.worktree(head_sha)
                before = listing(tree)
                with self.assertRaises(MagiSquadError):
                    prepare(tree, base_sha, copies)
                self.assertEqual(listing(tree), before)
                self.assertEqual(self.status(tree), "")


# The base's instruction files, and what the PR of the first criterion
# makes of them.
BASE_FILES = {
    "AGENTS.md": "base rules\nsecond base line\n",
    "sub/agents.md": "base sub rules\n",
    "CLAUDE.md": "base claude\n",
    ".claude/hooks/check.sh": "#!/bin/sh\nexit 0\n",
    ".claude/settings.json": "{}\n",
    "docs/AGENTS.md": "docs rules\n",
}
PR_TEXT = {
    "AGENTS.md": "pr rules\nsecond pr line\nthird pr line\n",
    "sub/agents.md": "pr sub rules\n",
    ".codex/config.toml": 'developer_instructions = "pr"\n',
    ".agents/skills/new/SKILL.md": "---\nname: new\n---\nPR skill.\n",
}
HEAD_EXAMPLE = "value = 1\nsecond = 2\nthird = 3\n"
# The replaced paths that the head tracks.
HIDDEN = {"AGENTS.md", "sub/agents.md", ".claude/hooks/check.sh",
          ".codex/config.toml", ".agents/skills/new/SKILL.md"}
# The keys that reviewer launch --json and status --json returned for the
# PR of the first criterion at the base of this change, 19dafd3. To capture
# them again, unpack that commit's src/ with git archive and run
# PYTHONPATH=src:. python -m tests.integration.test_base_copies capture
# <its src folder>.
BASE_SHAPES = PROJECT_ROOT / "tests/fixtures/base_copies_base_shapes.json"
# Herdr calls that open a workspace, start an agent, or send a prompt.
STARTS = (["worktree", "open"], ["agent", "start"], ["agent", "prompt"])


def wrap_git(f: ForgeFixture) -> None:
    """Put a git first on the fixture's PATH that fails, while
    ``BASE_COPIES_FAIL`` is ``prepare``, every ``checkout-index``, and
    while it is ``list``, the diff that lists the replaced paths, which
    alone passes both ``--no-renames`` and ``--raw`` to launch."""
    real = shutil.which("git", path=f.env["PATH"])
    wrapper = f.bin / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'case "$BASE_COPIES_FAIL: $* " in\n'
        '  "prepare:"*" checkout-index "*|\\\n'
        '  "list:"*" --no-renames "*" --raw "*)\n'
        '    echo "injected failure" >&2; exit 1;;\n'
        "esac\n"
        f'exec "{real}" "$@"\n'
    )
    wrapper.chmod(0o755)


def first_criterion_pr(f: ForgeFixture) -> str:
    """Open the PR of the first criterion; return its head."""
    f.initialize()
    for path, text in BASE_FILES.items():
        target = f.repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    f.git("add", *BASE_FILES)
    f.git("commit", "-q", "-m", "test: add instruction files")
    f.git("push", "-q", "origin", "main")
    f.base = f.git("rev-parse", "HEAD")
    f.candidate()
    for path, text in PR_TEXT.items():
        target = f.worktree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    (f.worktree / ".claude/hooks/check.sh").chmod(0o755)
    f.git("rm", "-q", "CLAUDE.md", cwd=f.worktree)
    f.git("add", "-A", cwd=f.worktree)
    f.git("commit", "-q", "-m", "test: change instruction files",
          cwd=f.worktree)
    f.git("push", "-q", "origin", "HEAD", cwd=f.worktree)
    f.create_pr()
    return f.git("rev-parse", "HEAD", cwd=f.worktree)


def capture(source: Path) -> None:
    """Write BASE_SHAPES from the CLI at ``source``."""
    shapes = {}
    for fixture in (ForgeFixture, ForgejoFixture):
        f = fixture()
        try:
            first_criterion_pr(f)
            f.use_source(source)
            shapes[fixture.__name__] = {
                name: shape(f.cli(*args)) for name, args in (
                    ("launch", ("reviewer", "launch", "--pr", "1")),
                    ("status", ("status", "--pr", "1")),
                )
            }
        finally:
            f.close()
    BASE_SHAPES.write_text(json.dumps(shapes, indent=1, sort_keys=True)
                           + "\n")


class LaunchContract:
    """The criteria shown through the CLI, on the fake forge that
    ``fixture`` names, with the fake Herdr."""

    fixture: type = ForgeFixture

    def setUp(self) -> None:
        self.f = self.fixture()
        self.addCleanup(self.f.close)
        self.head = first_criterion_pr(self.f)
        self.path = (self.f.repo / ".agent-squad/worktrees"
                     / f"reviewer-pr1-{self.head[:7]}")
        wrap_git(self.f)

    def launch(self, expected: int = 0, fail: str | None = None) -> dict:
        if fail is not None:
            self.f.env["BASE_COPIES_FAIL"] = fail
        try:
            return self.f.cli("reviewer", "launch", "--pr", "1",
                              expected=expected)
        finally:
            self.f.env.pop("BASE_COPIES_FAIL", None)

    def starts(self) -> list:
        """The Herdr calls so far that open, start, or prompt."""
        return [c for c in self.f.herdr_model()["calls"]
                if c[:2] in STARTS and "--help" not in c]

    def retain(self) -> None:
        """A launch that fails after the worktree's creation."""
        self.f.herdr_settings(snapshot_failure=True)
        self.assertIn(str(self.path), self.launch(expected=1)["error"])
        self.f.herdr_settings(snapshot_failure=False)

    def tree_git(self, *args: str) -> str:
        return self.f.git(*args, cwd=self.path)

    def assert_prepared(self) -> None:
        tree = self.path
        self.assertEqual(self.tree_git("rev-parse", "HEAD"), self.head)
        for path in ("AGENTS.md", "sub/agents.md", "CLAUDE.md"):
            self.assertEqual((tree / path).read_text(), BASE_FILES[path])
        self.assertEqual(
            (tree / ".claude/hooks/check.sh").stat().st_mode & 0o111, 0)
        self.assertFalse((tree / ".codex").exists())
        self.assertFalse((tree / ".agents").exists())
        self.assertEqual((tree / "example.py").read_text(), HEAD_EXAMPLE)
        self.assertEqual(
            self.tree_git("status", "--porcelain", "--untracked-files=all"),
            "?? CLAUDE.md")
        self.tree_git("diff", "--cached", "--quiet")
        self.assertEqual(
            {entry[2:] for entry in self.tree_git(
                "ls-files", "-v", "-z").split("\0") if entry[:1] == "S"},
            HIDDEN)

    def test_a_launch_puts_the_base_copies_in_place(self) -> None:
        result = self.launch()
        self.assertEqual(result["worktree"], str(self.path))
        self.assertFalse(result["reused"])
        self.assert_prepared()

    def test_a_pr_without_instruction_files_is_checked_out_as_today(
        self,
    ) -> None:
        f = self.f
        f.git("reset", "-q", "--hard", f.base, cwd=f.worktree)
        head = f.commit("value = 2\n")
        f.git("push", "-q", "--force", "origin", "HEAD", cwd=f.worktree)
        path = self.path.with_name(f"reviewer-pr1-{head[:7]}")
        self.assertEqual(self.launch()["worktree"], str(path))
        self.assertEqual(f.git("status", "--porcelain",
                               "--untracked-files=all", cwd=path), "")
        self.assertNotIn("\nS ", "\n" + f.git("ls-files", "-v", cwd=path))

    def test_an_obstructed_path_refuses_before_anything_exists(
        self,
    ) -> None:
        f = self.f
        f.git("reset", "-q", "--hard", f.base, cwd=f.worktree)
        f.git("mv", ".claude", "elsewhere", cwd=f.worktree)
        (f.worktree / ".claude").symlink_to("elsewhere")
        f.git("add", ".claude", cwd=f.worktree)
        f.git("commit", "-q", "-m", "test: link .claude", cwd=f.worktree)
        f.git("push", "-q", "--force", "origin", "HEAD", cwd=f.worktree)
        head = f.git("rev-parse", "HEAD", cwd=f.worktree)
        error = self.launch(expected=4)["error"]
        self.assertTrue(error.startswith("error: reviewer launch refused:"),
                        error)
        self.assertIn(".claude/settings.json (.claude is ", error)
        self.assertEqual(list(self.path.parent.glob("reviewer-*")), [])
        self.assertFalse(
            self.path.with_name(f"reviewer-pr1-{head[:7]}").exists())
        self.assertEqual(self.starts(), [])

    def test_a_retained_worktree_is_prepared_and_reused(self) -> None:
        self.retain()
        self.assert_prepared()
        self.assertEqual(self.starts(), [])
        self.assertTrue(self.launch()["reused"])
        self.assert_prepared()

    def test_a_worktree_that_differs_only_at_replaced_paths_is_reused(
        self,
    ) -> None:
        self.retain()
        self.tree_git("update-index", "--no-skip-worktree", "AGENTS.md")
        (self.path / "CLAUDE.md").unlink()
        self.assertTrue(self.launch()["reused"])
        self.assert_prepared()

    def test_staged_replaced_paths_are_set_back_to_the_head(self) -> None:
        self.retain()
        self.tree_git("update-index", "--no-skip-worktree", "AGENTS.md")
        (self.path / "AGENTS.md").write_text("staged\n")
        self.tree_git("add", "AGENTS.md", "CLAUDE.md")
        self.assertEqual(
            sorted(self.tree_git("status", "--porcelain").splitlines()),
            ["A  CLAUDE.md", "M  AGENTS.md"])
        self.assertTrue(self.launch()["reused"])
        self.assert_prepared()

    def test_other_changes_keep_a_retained_worktree_from_reuse(self) -> None:
        changes = {
            "untracked": lambda: (self.path / "new.txt").write_text("x\n"),
            "changed": lambda: (self.path / "example.py").write_text("x\n"),
            "hidden": lambda: self.tree_git(
                "update-index", "--skip-worktree", "docs/AGENTS.md"),
        }
        for name, change in changes.items():
            with self.subTest(change=name):
                self.retain()
                change()
                before = len(self.starts())
                self.assertIn("review worktree is not clean",
                              self.launch(expected=3)["error"])
                self.assertEqual(len(self.starts()), before)
                self.f.cli("reviewer", "close", "--pr", "1")
                self.assertFalse(self.path.exists())
        self.launch()
        self.assert_prepared()

    def test_a_failed_preparation_retains_the_worktree_and_starts_nothing(
        self,
    ) -> None:
        error = self.launch(expected=1, fail="prepare")["error"]
        self.assertIn("injected failure", error)
        self.assertIn("resources retained:", error)
        self.assertIn(str(self.path), error)
        self.assertEqual(self.starts(), [])
        self.assertTrue(self.launch()["reused"])
        self.assert_prepared()

    def test_a_failed_listing_creates_nothing(self) -> None:
        self.assertIn("injected failure",
                      self.launch(expected=1, fail="list")["error"])
        self.assertFalse(self.path.exists())
        self.assertEqual(self.starts(), [])

    def test_the_loop_works_in_a_prepared_worktree(self) -> None:
        f = self.f
        self.launch()
        implementer = f.worktree
        # Every command of the loop runs in the prepared review worktree
        # (REV-1).
        f.worktree = self.path
        self.assertEqual(f.status()["target"]["head"], self.head)
        thread = {"severity": "blocking", "category": "tests",
                  "title": "Instruction finding", "path": "AGENTS.md",
                  "line": 3, "body": FINDING_BODY}
        f.review("changes_requested", [thread], head=self.head)
        f.cli("handoff", "review-result", "--pr", "1", "--head", self.head,
              "--verdict", "changes_requested")
        status = f.status()
        self.assertEqual(status["next_action"], "address_findings")
        self.assertEqual(
            [(item["finding"], item["anchor"]["path"], item["anchor"]["line"])
             for item in status["findings"]],
            [("REV-1", "AGENTS.md", 3)])
        self.assertEqual(
            [entry["command"][:3] for entry in f.history[-4:]],
            [["magi-squad", "status", "--pr"],
             ["magi-squad", "review", "post"],
             ["magi-squad", "handoff", "review-result"],
             ["magi-squad", "status", "--pr"]])
        self.assert_prepared()
        # reviewer close too, from the worktree that it removes (REV-1).
        f.cli("reviewer", "close", "--pr", "1")
        self.assertEqual(f.history[-1]["command"][:3],
                         ["magi-squad", "reviewer", "close"])
        self.assertFalse(self.path.exists())
        f.worktree = implementer

    def test_review_worktree_create_refuses_a_prepared_worktree(self) -> None:
        f = self.f
        self.retain()
        args = ("--pr", "1", "--head", self.head)
        self.assertIn("review worktree is not clean",
                      f.cli("review-worktree", "create", *args,
                            expected=3)["error"])
        f.cli("review-worktree", "remove", *args)
        self.assertFalse(self.path.exists())
        self.assertFalse(f.cli("review-worktree", "create", *args)["reused"])
        for path in PR_TEXT:
            self.assertEqual((self.path / path).read_text(), PR_TEXT[path])
        self.assertFalse((self.path / "CLAUDE.md").exists())
        self.assertEqual(
            self.tree_git("status", "--porcelain", "--untracked-files=all"),
            "")

    def test_pr_cleanup_removes_a_prepared_worktree(self) -> None:
        f = self.f
        self.retain()
        with patch.dict(os.environ, f.env, clear=True):
            from magi_squad.forge import make_forge
            from magi_squad.initialization import (
                load_initialized_repository,
            )
            repository = load_initialized_repository(f.repo)
            make_forge(repository, "implementer").merge(1, self.head, "merge")
        f.cli("pr", "cleanup", "--as", "implementer", "--pr", "1",
              cwd=f.repo)
        self.assertFalse(self.path.exists())

    def test_launch_and_status_keep_their_keys(self) -> None:
        f = self.f
        expected = json.loads(BASE_SHAPES.read_text())[
            type(f).__name__]
        # #216 added two keys to the output of ``reviewer launch``. Both
        # lists are empty here: the PR has no Reviewer of another head.
        expected["launch"].update(closed=[], retained=[])
        # #235 added one key to the output of ``status``.
        expected["status"]["review_start"] = shape("checks_passed")
        # #236 added another, null without its configuration object.
        expected["status"]["local_ci"] = shape(None)
        # #128 added the owner.
        expected["status"]["implementer"] = shape("implementer")
        for name, args in (("launch", ("reviewer", "launch")),
                           ("status", ("status",))):
            result = f.run([sys.executable, "-m", "magi_squad", *args,
                            "--pr", "1", "--json"], cwd=f.worktree)
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual(shape(json.loads(result.stdout)),
                             expected[name], name)


class GitHubLaunchTests(LaunchContract, unittest.TestCase):
    pass


class ForgejoLaunchTests(LaunchContract, unittest.TestCase):
    fixture = ForgejoFixture


if __name__ == "__main__":
    if sys.argv[1:2] == ["capture"]:
        capture(Path(sys.argv[2]).resolve())
    else:
        unittest.main()
