"""The path check that review post records with each review (#200)."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from magi_squad.anchors import path_check
from magi_squad.events import OUTCOME_FIELDS
from tests._support import PROJECT_ROOT
from tests.forge_support import ForgeFixture, ForgejoFixture, finding
from tests.integration.test_events import (
    forge_calls, read_events, wrap_git, without_commits,
)

GROUPS = ("fixed", "instructions", "ci")
PATH_KEYS = ("paths_fixed", "paths_instructions", "paths_ci",
             "paths_configured")
# One file of each group, as a PR adds it.
GROUP_FILES = {
    "fixed": ".gitattributes", "instructions": "AGENTS.md",
    "ci": ".github/workflows/ci.yml",
}
REGULAR, EXECUTABLE, LINK, SUBMODULE = "100644", "100755", "120000", "160000"
# The built-in patterns as the brief of #200 lists them, kept apart from
# the CLI's own list so that an entry missing there fails a test (REV-2).
BRIEF_PATTERNS = {
    "fixed": ("**/.gitattributes",),
    "instructions": (
        "**/AGENTS.md", "**/AGENTS.override.md", "**/CLAUDE.md",
        "**/CLAUDE.local.md", "**/.claude/**", "**/.codex/**",
        "**/.agents/**", "**/.mcp.json",
    ),
    "ci": (
        ".github/workflows/**", ".forgejo/workflows/**",
        ".gitea/workflows/**", "**/action.yml", "**/action.yaml",
    ),
}


def isolated_environment(home: Path) -> dict[str, str]:
    """The caller's environment without any Git variable, and with no
    system, global, or user Git configuration or attributes, as the forge
    fixtures run Git (REV-3)."""
    return {
        **{key: value for key, value in os.environ.items()
           if not key.startswith("GIT_")},
        "HOME": str(home), "XDG_CONFIG_HOME": str(home / "config"),
        "GIT_CONFIG_NOSYSTEM": "1", "GIT_ATTR_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }


class Repository:
    """A repository whose commits are built from entries, never checked
    out, so no file system refuses a name or folds its letter case."""

    def __init__(self) -> None:
        self.directory = tempfile.TemporaryDirectory()
        self.root = Path(self.directory.name) / "repository"
        self.root.mkdir()
        self.env = isolated_environment(Path(self.directory.name) / "home")
        self.blobs: dict[str, str] = {}
        self.commits: dict[str, str] = {}
        self.git("init", "-q")
        for key, value in (("user.name", "Fixture"),
                           ("user.email", "fixture@example.invalid"),
                           ("core.ignoreCase", "false")):
            self.git("config", key, value)

    def close(self) -> None:
        self.directory.cleanup()

    def git(self, *args: str, data: bytes | None = None,
            env: dict | None = None) -> str:
        result = subprocess.run(
            ["git", *args], cwd=self.root, input=data, capture_output=True,
            env={**self.env, **(env or {})}, timeout=90, shell=False,
        )
        if result.returncode:
            raise AssertionError(result.stderr.decode(errors="replace"))
        return result.stdout.decode(errors="replace").strip()

    def blob(self, content: str) -> str:
        if content not in self.blobs:
            self.blobs[content] = self.git(
                "hash-object", "-w", "--stdin", data=content.encode())
        return self.blobs[content]

    def commit(self, entries: dict) -> str:
        """A commit whose tree holds ``entries``: path to content, or to a
        (mode, content) pair. A submodule pointer's content is a commit."""
        key = repr(sorted(entries.items(), key=repr))
        if key in self.commits:
            return self.commits[key]
        index = {"GIT_INDEX_FILE": str(self.root / ".git/fixture-index")}
        self.git("read-tree", "--empty", env=index)
        records = b""
        for path, value in entries.items():
            mode, content = (value if isinstance(value, tuple)
                             else (REGULAR, value))
            name = path if isinstance(path, bytes) else path.encode()
            sha = content if mode == SUBMODULE else self.blob(content)
            records += f"{mode} {sha}\t".encode() + name + b"\0"
        if records:
            self.git("update-index", "-z", "--index-info", env=index,
                     data=records)
        tree = self.git("write-tree", env=index)
        self.commits[key] = self.git("commit-tree", tree, "-m", "fixture")
        return self.commits[key]


class PathCheckTests(unittest.TestCase):
    """Part 2 of #200, on the function that computes the path check."""

    def setUp(self) -> None:
        self.repo = Repository()
        self.addCleanup(self.repo.close)
        # The path check reads the process environment: give it the
        # fixture's, so no caller's GIT_DIR or configuration reaches it.
        isolated = patch.dict(os.environ, self.repo.env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)
        self.base_entries = {"README": "readme\n"}

    def check(self, base: dict, head: dict,
              patterns: tuple[str, ...] | None = None,
              root: Path | None = None) -> dict:
        return path_check(root or self.repo.root, self.repo.commit(base),
                          self.repo.commit(head), patterns)

    def groups(self, base: dict, head: dict) -> set[str]:
        result = self.check(base, head)
        self.assertIsNone(result["paths_configured"])
        return {group for group in GROUPS if result[f"paths_{group}"]}

    def added(self, path: str | bytes) -> set[str]:
        return self.groups(self.base_entries,
                           {**self.base_entries, path: "content\n"})

    def test_every_builtin_pattern_counts_for_its_group(self) -> None:
        for group, patterns in BRIEF_PATTERNS.items():
            for pattern in patterns:
                name = pattern.removeprefix("**/").replace("/**",
                                                           "/settings.json")
                paths = [name, name.swapcase()]
                if pattern.startswith("**/"):
                    paths += [f"pkg/deep/{name}", f"pkg/{name.swapcase()}"]
                for path in paths:
                    with self.subTest(pattern=pattern, path=path):
                        self.assertEqual(self.added(path), {group})

    def test_near_misses_count_for_no_group(self) -> None:
        for path in (
            ".github/workflowsX/ci.yml", "svc/.github/workflows/ci.yml",
            ".github/CODEOWNERS", "AGENTS.md.bak", ".claudex/settings.json",
            ".gitmodules", ".claude", "pkg/.claude", "README.md",
        ):
            with self.subTest(path=path):
                self.assertEqual(self.added(path), set())

    def test_every_kind_of_touching_counts(self) -> None:
        base = self.base_entries
        target = (LINK, "README")
        first = self.repo.commit(base)
        second = self.repo.commit({"other": "x\n"})
        for label, before, after, group in (
            ("deleted", {"AGENTS.md": "rules\n"}, {}, "instructions"),
            ("renamed away", {"AGENTS.md": "rules\n"},
             {"notes.md": "rules\n"}, "instructions"),
            ("renamed onto", {"notes.md": "rules\n"},
             {"AGENTS.md": "rules\n"}, "instructions"),
            ("mode only", {"AGENTS.md": "rules\n"},
             {"AGENTS.md": (EXECUTABLE, "rules\n")}, "instructions"),
            ("link added", {}, {"plain": target}, "fixed"),
            ("link deleted", {"plain": target}, {}, "fixed"),
            ("link pointed elsewhere", {"plain": target},
             {"plain": (LINK, "other")}, "fixed"),
            ("regular file replaced by a link", {"plain": "README"},
             {"plain": target}, "fixed"),
            ("link replaced by a regular file", {"plain": target},
             {"plain": "README"}, "fixed"),
            ("submodule added", {}, {"plain": (SUBMODULE, first)}, "fixed"),
            ("submodule changed", {"plain": (SUBMODULE, first)},
             {"plain": (SUBMODULE, second)}, "fixed"),
            ("submodule removed", {"plain": (SUBMODULE, first)}, {},
             "fixed"),
        ):
            with self.subTest(label):
                self.assertEqual(
                    self.groups({**base, **before}, {**base, **after}),
                    {group})

    def test_configured_patterns_are_read_as_git_globs(self) -> None:
        base = self.base_entries
        for patterns, path, expected in (
            (("docs/**",), "docs/guide.md", True),
            (("Docs/**",), "docs/guide.md", False),
            (("docs/**",), "DOCS/guide.md", False),
            (("docs",), "docs/deep/guide.md", True),
            (("docs/**",), "docs/deep/guide.md", True),
            (("*.md",), "guide.md", True),
            (("*.md",), "docs/guide.md", False),
            (("{a,b}.md",), "a.md", False),
            (("{a,b}.md",), "b.md", False),
            (("ci/*.yml",), b"ci/\xff\xfe.yml", True),
            (("nothing/**", "*.md"), "guide.md", True),
        ):
            with self.subTest(patterns=patterns, path=path):
                result = self.check(base, {**base, path: "x\n"}, patterns)
                self.assertIs(result["paths_configured"], expected)
        for patterns in (None, ()):
            with self.subTest(patterns=patterns):
                self.assertIsNone(self.check(
                    base, {**base, "guide.md": "x\n"},
                    patterns)["paths_configured"])

    def test_a_callers_git_variables_reach_neither_fixture_nor_check(
        self,
    ) -> None:
        sibling = Path(self.repo.directory.name) / "sibling"
        subprocess.run(["git", "init", "-q", str(sibling)], check=True,
                       env=self.repo.env)
        subprocess.run(["git", "-C", str(sibling), "config", "user.name",
                        "Sibling marker"], check=True, env=self.repo.env)
        caller = {"GIT_DIR": str(sibling / ".git"),
                  "GIT_WORK_TREE": str(sibling)}
        with patch.dict(os.environ, caller):
            repo = Repository()
            self.addCleanup(repo.close)
            base = repo.commit({"README": "x\n"})
            head = repo.commit({"README": "x\n", "AGENTS.md": "rules\n"})
            with patch.dict(os.environ, repo.env, clear=True):
                result = path_check(repo.root, base, head, None)
        self.assertEqual(result["paths_instructions"], True)
        self.assertEqual(subprocess.run(
            ["git", "-C", str(sibling), "config", "user.name"],
            capture_output=True, text=True, env=self.repo.env,
        ).stdout.strip(), "Sibling marker")

    def test_git_settings_do_not_change_the_result(self) -> None:
        repo = self.repo
        submodule = repo.commit({"inner": "x\n"})
        moved = repo.commit({"inner": "y\n"})
        base = repo.commit({
            "README": "readme\n", "AGENTS.md": "rules\n",
            "mod": (SUBMODULE, submodule),
        })
        # The head renames AGENTS.md, changes the submodule pointer, adds a
        # workflow, and changes README, which "Readme" does not match.
        head = repo.commit({
            "README": "changed\n", "guide.md": "rules\n",
            "mod": (SUBMODULE, moved),
            ".github/workflows/ci.yml": "on: push\n",
        })
        patterns = ("Readme",)
        expected = {
            "paths_fixed": True, "paths_instructions": True,
            "paths_ci": True, "paths_configured": False,
        }
        self.assertEqual(path_check(repo.root, base, head, patterns),
                         expected)
        folder = repo.root / "pkg/sub"
        folder.mkdir(parents=True)
        gitmodules = repo.root / ".gitmodules"
        plain = ("diff", "--name-only", base, head)
        for label, config, variables, root in (
            ("diff.relative in a subfolder", {"diff.relative": "true"}, {},
             folder),
            ("diff.ignoreSubmodules", {"diff.ignoreSubmodules": "all"}, {},
             None),
            (".gitmodules ignore", {}, {}, None),
            ("diff.renames", {"diff.renames": "copies"}, {}, None),
            *((variable, {}, {variable: "1"}, None) for variable in (
                "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS",
                "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS")),
        ):
            with self.subTest(label):
                for key, value in config.items():
                    repo.git("config", key, value)
                if label == ".gitmodules ignore":
                    gitmodules.write_text(
                        '[submodule "mod"]\n\tpath = mod\n\turl = ./mod\n'
                        "\tignore = all\n")
                    # The setting itself hides the pointer from a plain
                    # diff.
                    self.assertNotIn("mod", repo.git(*plain).split())
                try:
                    with patch.dict(os.environ, variables):
                        self.assertEqual(
                            path_check(root or repo.root, base, head,
                                       patterns), expected)
                finally:
                    for key in config:
                        repo.git("config", "--unset", key)
                    gitmodules.unlink(missing_ok=True)
        self.assertIn("mod", repo.git(*plain).split())


def shape(value: object) -> object:
    """The keys of every object in ``value``, without the values."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [shape(item) for item in value]
    return None


# What the run of matching_run gave at the base of this change, 1a4c276,
# on each fake. To capture it again, check out that commit's src/ and run
# python -m tests.integration.test_path_check capture <its src folder>.
BASE_RUNS = PROJECT_ROOT / "tests/fixtures/path_check_base_runs.json"


def forge_name(f: ForgeFixture) -> str:
    return "forgejo" if isinstance(f, ForgejoFixture) else "github"


def matching_run(f: ForgeFixture, configured: bool,
                 source: Path | None = None) -> dict:
    """Run reviewer launch, an approving review post, status, and pr merge
    on a PR that adds a symbolic link and a file of each group, with
    ``*.py`` configured when ``configured``; return each output's keys and
    the forge and Herdr calls, with what differs between fixtures
    replaced. ``source`` runs another CLI's sources."""
    f.initialize()
    f.candidate()
    f.create_pr()
    if configured:
        path = f.repo / ".agent-squad/config.json"
        config = json.loads(path.read_text())
        config["review_before_merge_paths"] = ["*.py"]
        path.write_text(json.dumps(config))
    (f.worktree / "link").symlink_to("example.py")
    f.git("add", "link", cwd=f.worktree)
    for name in GROUP_FILES.values():
        target = f.worktree / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text("# fixture\n")
        f.git("add", name, cwd=f.worktree)
    f.git("commit", "-q", "-m", "test: add files", cwd=f.worktree)
    f.git("push", "-q", "origin", "HEAD", cwd=f.worktree)
    head = f.git("rev-parse", "HEAD", cwd=f.worktree)
    if source is not None:
        f.use_source(source)
    start = len(f.read_model()["calls"])
    herdr = len(f.herdr_model()["calls"])
    outputs = {}
    for args in (
        ("reviewer", "launch", "--pr", "1"),
        ("review", "post", "--as", "reviewer", "--pr", "1", "--head", head,
         "--base", f.base, "--verdict", "approved", "--summary", f.summary,
         "--verified-dispositions", f.verified, "--threads",
         f.write("threads.json", "[]")),
        ("status", "--pr", "1"),
        ("pr", "merge", "--as", "implementer", "--pr", "1"),
    ):
        merge = args[0] == "pr"
        result = f.run([sys.executable, "-m", f.package, *args, "--json"],
                       cwd=f.repo if merge else f.worktree)
        if (result.returncode, result.stderr) != (0, ""):
            raise AssertionError(f"{args}: {result.returncode}"
                                 f" {result.stderr}")
        output = json.loads(result.stdout)
        if merge and output.get("merged") is not True:
            raise AssertionError(f"not merged: {output}")
        outputs[" ".join(args[:2])] = shape(output)
    return {
        "outputs": outputs,
        # The fixture folder goes first, since its path can hold anything,
        # a full commit ID included; the short head ID goes last, so that
        # it cannot cut into a full commit ID (REV-5).
        "calls": [
            replaced(json.loads(without_commits(
                replaced(calls, {str(f.root): "<root>"}))),
                {head[:7]: "<short>"})
            for calls in (forge_calls(f, start),
                          f.herdr_model()["calls"][herdr:])
        ],
    }


def replaced(value: object, replacements: dict[str, str]) -> object:
    """``value`` with each key of ``replacements`` replaced in every string
    it holds, so no serialization has escaped it yet (REV-5)."""
    if isinstance(value, dict):
        return {replaced(key, replacements): replaced(item, replacements)
                for key, item in value.items()}
    if isinstance(value, list):
        return [replaced(item, replacements) for item in value]
    if isinstance(value, str):
        for old, new in replacements.items():
            value = value.replace(old, new)
    return value


def capture(source: Path) -> None:
    """Write BASE_RUNS from the CLI at ``source``, which predates the
    configuration field, so the run configures no pattern."""
    runs = {}
    for fixture in (ForgeFixture, ForgejoFixture):
        f = fixture()
        try:
            runs[forge_name(f)] = matching_run(f, False, source)
        finally:
            f.close()
    BASE_RUNS.write_text(json.dumps(runs, indent=1, sort_keys=True) + "\n")


class ReviewPostContract:
    """Parts 1, 3 and 4 of #200 through the CLI, on the fake forge that
    ``fixture`` names."""

    fixture: type = ForgeFixture
    # Settings that make a review's thread roots fail to post.
    root_failure: dict = {}

    def fresh(self) -> ForgeFixture:
        f = self.fixture()
        self.addCleanup(f.close)
        f.initialize()
        f.candidate()
        f.create_pr()
        return f

    def setUp(self) -> None:
        self.f = self.fresh()

    def outcome(self, f: ForgeFixture | None = None,
                exit_code: int = 0) -> dict:
        """The latest review post event's outcome, checking its form."""
        f = f or self.f
        event = [
            event for event in read_events(
                Path(f.env["XDG_STATE_HOME"]) / "agent-squad/events")
            if (event["group"], event["command"]) == ("review", "post")
        ][-1]
        self.assertEqual(event["schema_version"], 6)
        self.assertEqual(event["exit_code"], exit_code)
        self.assertEqual(list(event["outcome"]),
                         list(OUTCOME_FIELDS["review", "post"]))
        return event["outcome"]

    def paths(self, f: ForgeFixture | None = None) -> tuple:
        outcome = self.outcome(f)
        return tuple(outcome[key] for key in PATH_KEYS)

    def configure(self, patterns: object = None,
                  f: ForgeFixture | None = None) -> None:
        """Set review_before_merge_paths, or remove it for None."""
        path = (f or self.f).repo / ".agent-squad/config.json"
        config = json.loads(path.read_text())
        config.pop("review_before_merge_paths", None)
        if patterns is not None:
            config["review_before_merge_paths"] = patterns
        path.write_text(json.dumps(config))

    def add(self, *paths: str, reset: bool = False,
            f: ForgeFixture | None = None) -> str:
        """Commit one file at each path and push; with ``reset``, on the
        base instead of the PR's head. Return the new head."""
        f = f or self.f
        if reset:
            f.git("reset", "-q", "--hard", f.base, cwd=f.worktree)
        for path in paths:
            target = f.worktree / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("# fixture\n")
            f.git("add", path, cwd=f.worktree)
        f.git("commit", "-q", "--allow-empty", "-m", "test: add files",
              cwd=f.worktree)
        f.git("push", "-q", "--force", "origin", "HEAD", cwd=f.worktree)
        return f.git("rev-parse", "HEAD", cwd=f.worktree)

    def test_a_review_records_its_hold_and_the_item_it_names(self) -> None:
        f = self.f
        for text, expected in (
            ("Item 3: The PR changes the merge rule.", (True, 3)),
            ("Task: The Task requires the Developer's review.",
             (True, "task")),
            ("Item 7: No such item.", (True, None)),
            ("item 3: Another letter case.", (True, None)),
            ("The Developer should look at this.", (True, None)),
            ("\n\n   Item 3: First.\nItem 5: Second.\n", (True, 3)),
            (None, (False, None)),
        ):
            with self.subTest(text=text):
                f.review("approved", sections=(
                    {"merge-hold": text} if text is not None else None))
                outcome = self.outcome()
                self.assertEqual(
                    (outcome["merge_hold"], outcome["hold_item"]), expected)

    def test_each_group_and_no_group(self) -> None:
        f = self.f
        f.review("approved")
        self.assertEqual(self.paths(), (False, False, False, None))
        for group, path in GROUP_FILES.items():
            with self.subTest(group=group):
                self.add(path, reset=True)
                f.review("approved")
                self.assertEqual(
                    self.paths()[:3], tuple(g == group for g in GROUPS))

    def test_configured_patterns(self) -> None:
        f = self.f
        for patterns, expected in (
            (["*.py"], True), (["docs/**", "example.py"], True),
            (["docs/**"], False), (["EXAMPLE.py"], False), ([], None),
            (None, None),
        ):
            with self.subTest(patterns=patterns):
                self.configure(patterns)
                f.review("approved")
                self.assertEqual(self.paths(), (False, False, False,
                                                expected))

    def test_a_resumption_records_the_same_six_values(self) -> None:
        f = self.f
        self.configure(["*.py"])
        self.add(GROUP_FILES["ci"])
        f.settings(**self.root_failure, fail_roots=["REV-1"])
        hold = {"merge-hold": "Item 4: The PR adds a workflow."}
        f.review("changes_requested", [finding()], sections=hold,
                 expected=1)
        published = self.outcome(exit_code=1)
        f.settings(fail_roots=[])
        ident = f.status()["reviews"][0]["id"]
        f.review("changes_requested", [finding()], sections=hold,
                 resume=ident)
        resumed = self.outcome()
        keys = ("merge_hold", "hold_item", *PATH_KEYS)
        self.assertEqual(
            [published[key] for key in keys],
            [True, 4, False, False, True, True])
        self.assertEqual([resumed[key] for key in keys],
                         [published[key] for key in keys])
        self.assertEqual((published["resumed"], resumed["resumed"]),
                         (False, True))

    def test_a_failed_path_check_loses_only_its_four_values(self) -> None:
        f = self.f
        log = wrap_git(f)
        self.configure(["*.py"])
        self.add(GROUP_FILES["instructions"])
        f.review("changes_requested", [finding()],
                 sections={"merge-hold": "Item 3: Instructions."})
        ident = f.status()["reviews"][0]["id"]
        f.review("changes_requested", [finding()], resume=ident,
                 sections={"merge-hold": "Item 3: Instructions."})
        arguments = f.history[-1]["command"][1:]

        def run(**env: str) -> tuple:
            saved = dict(f.env)
            f.env.update(env)
            log.write_text("")
            start = len(f.read_model()["calls"])
            try:
                result = f.run(
                    [sys.executable, "-m", "magi_squad", *arguments,
                     "--json"], cwd=f.worktree)
            finally:
                f.env = saved
            return (result.returncode, result.stdout, result.stderr,
                    forge_calls(f, start))

        disabled = run(AGENT_SQUAD_EVENTS="off")
        # With recording off, no Git command of the path check runs.
        self.assertNotIn("--no-renames", log.read_text())
        self.assertEqual(run(), disabled)
        checks = [line for line in log.read_text().splitlines()
                  if "--no-renames" in line]
        # Five diffs, on local objects only: the raw one, one for each
        # group's patterns, and one for the configured patterns.
        self.assertEqual(len(checks), 5)
        self.assertTrue(all(line.endswith(" [local]") for line in checks))
        usual = self.outcome()
        self.assertEqual([usual[key] for key in PATH_KEYS],
                         [False, True, False, True])
        self.assertEqual(run(OUTCOME_PATHS_FAIL="1"), disabled)
        self.assertIn("--no-renames", log.read_text())
        self.assertEqual(self.outcome(),
                         {**usual, **dict.fromkeys(PATH_KEYS)})
        self.assertEqual(disabled[0], 0)

    def test_matching_paths_change_no_command(self) -> None:
        # A PR that touches every group and a configured pattern gives the
        # keys, the forge calls, and the Herdr calls that the same run gave
        # at the base of this change (REV-1). The fixture's folder holds a
        # non-ASCII character, a quote, and a full commit ID, which the
        # replacement of the folder must survive (REV-5).
        outer = tempfile.TemporaryDirectory()
        self.addCleanup(outer.cleanup)
        awkward = (Path(outer.name).resolve()
                   / 'café "q" 1a4c276b034973bab76fbe81c84e698dd2f1182b')
        awkward.mkdir()
        with patch.object(tempfile, "tempdir", str(awkward)):
            f = self.fixture()
        self.addCleanup(f.close)
        self.assertTrue(str(f.root).startswith(str(awkward)))
        result = matching_run(f, configured=True)
        self.assertEqual(self.paths(f), (True, True, True, True))
        expected = json.loads(BASE_RUNS.read_text())[forge_name(f)]
        # #216 added two keys to the output of ``reviewer launch``. Both
        # lists are empty here, and the forge and Herdr calls are still
        # those of the recorded run.
        expected["outputs"]["reviewer launch"].update(closed=[], retained=[])
        # #235 added one key to the output of ``status``.
        expected["outputs"]["status --pr"]["review_start"] = shape(
            "checks_passed")
        # #236 added another, null without its configuration object.
        expected["outputs"]["status --pr"]["local_ci"] = shape(None)
        # #128 added the owner.
        expected["outputs"]["status --pr"]["implementer"] = shape(
            "implementer")
        self.assertEqual(result, expected)

    def test_no_event_holds_a_path_a_pattern_or_the_hold_text(self) -> None:
        f = self.f
        markers = ("MarkerFolderQ7", "MarkerPatternQ7", "MarkerHoldQ7")
        self.configure([f"{markers[0]}/**", f"{markers[1]}/**"])
        self.add(f"{markers[0]}/AGENTS.md")
        f.review("approved",
                 sections={"merge-hold": f"Item 3: {markers[2]} text."})
        self.assertEqual(self.paths(), (False, True, False, True))
        text = "".join(
            path.read_text() for path in (
                Path(f.env["XDG_STATE_HOME"]) / "agent-squad/events"
            ).glob("events-*.jsonl"))
        for marker in (*markers, "AGENTS", ".md", "text."):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, text)


class ConfigurationContract:
    """Part 1 of #200 through the CLI, on the fake forge that ``fixture``
    names."""

    fixture: type = ForgeFixture

    def setUp(self) -> None:
        self.f = self.fixture()
        self.addCleanup(self.f.close)
        self.f.initialize()
        self.path = self.f.repo / ".agent-squad/config.json"

    def configure(self, value: object) -> None:
        config = json.loads(self.path.read_text())
        config["review_before_merge_paths"] = value
        self.path.write_text(json.dumps(config))

    def test_a_wrong_value_is_refused_by_every_load(self) -> None:
        f = self.f
        for value, detail in (
            ("docs/**", "must be an array"),
            ([1], "must be a non-empty string"),
            ([""], "must be a non-empty string"),
            (["docs/**", "a\u0000b"], "must not contain null bytes"),
            (["/docs/**"], "read from the top of the repository"),
            (["docs/**", "./docs/**"], "read from the top of the repository"),
        ):
            with self.subTest(value=value):
                self.configure(value)
                result = f.run([sys.executable, "-m", "magi_squad", "issue",
                                "view", "--issue", "1"])
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, "")
                self.assertRegex(result.stderr,
                                 r"^error: review_before_merge_paths")
                self.assertIn(detail, result.stderr)
                rows = [d for d in f.cli("doctor", expected=1)["diagnostics"]
                        if d["check"] == "repository and configuration"]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["severity"], "fail")
                self.assertIn("review_before_merge_paths", rows[0]["detail"])
                self.assertIn(detail, rows[0]["detail"])

    def test_a_valid_value_loads_and_init_keeps_it(self) -> None:
        f = self.f
        for value in (["docs/**", "*.md", "{a,b}.md", "src/**/*.py"], []):
            with self.subTest(value=value):
                self.configure(value)
                before = self.path.read_text()
                f.cli("issue", "view", "--issue", "1")
                again = f.cli("init", "--implementer-account", "developer",
                              "--reviewer-account", "reviewer")
                self.assertFalse(again["created"])
                self.assertEqual(
                    again["differences"]["review_before_merge_paths"],
                    {"configured": value, "default": None})
                self.assertEqual(self.path.read_text(), before)


class GitHubConfigurationTests(ConfigurationContract, unittest.TestCase):
    pass


class ForgejoConfigurationTests(ConfigurationContract, unittest.TestCase):
    fixture = ForgejoFixture


class GitHubReviewPostTests(ReviewPostContract, unittest.TestCase):
    root_failure = {"reject_batch": True}


class ForgejoReviewPostTests(ReviewPostContract, unittest.TestCase):
    fixture = ForgejoFixture


if __name__ == "__main__":
    if sys.argv[1:2] == ["capture"]:
        capture(Path(sys.argv[2]).resolve())
    else:
        unittest.main()
