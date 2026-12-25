"""Several named Implementers in one repository, and the owner of an issue
and of a pull request (#128)."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
import fcntl
import json
import os
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

from tests._support import PROJECT_ROOT
from tests.forge_support import ForgeFixture, ForgejoFixture, is_write
from magi_squad import merging, owners
from magi_squad.forge import make_forge
from magi_squad.initialization import (
    MagiSquadError, load_initialized_repository,
)
from tests.integration.test_events import without_commits
from tests.integration.test_path_check import replaced

# The Herdr calls of each command with one Implementer at the base of this
# change, ff12960. To capture them again, check out that commit's src/ and
# run python -m tests.integration.test_implementers capture <its src folder>.
BASE_CALLS = PROJECT_ROOT / "tests/fixtures/implementer_base_calls.json"


def one_name_run(f: ForgeFixture) -> Iterator[tuple[str, tuple, int]]:
    """Each command that calls Herdr, as its label, its arguments, and its
    exit status, in an order in which each of them does its work."""
    head = f.git("rev-parse", "HEAD", cwd=f.worktree)
    at_head = ("--pr", "1", "--head", head)
    yield "launch", ("reviewer", "launch", "--pr", "1"), 0
    yield "adopt", ("reviewer", "adopt", "--pr", "1"), 0
    yield "status", ("status", "--pr", "1"), 0
    f.cli("stop", "post", "--as", "reviewer", *at_head, "--reason", "scope",
          "--body", f.write("stop.md", "Scripted stop."))
    yield "handoff stopped", (
        "handoff", "stopped", *at_head, "--reason", "scope"), 0
    f.decision(kind="continuation")
    yield "close", ("reviewer", "close", "--pr", "1"), 0
    yield "launch again", ("reviewer", "launch", "--pr", "1"), 0
    f.review("approved")
    yield "handoff review-result", (
        "handoff", "review-result", *at_head, "--verdict", "approved"), 0
    yield "doctor", ("doctor",), 0
    # The Reviewer's step fails once, so that pr cleanup has work to do.
    f.herdr_settings(snapshot_failure=True)
    yield "merge", ("pr", "merge", "--as", "implementer", "--pr", "1"), 3
    f.herdr_settings(snapshot_failure=False)
    yield "cleanup", ("pr", "cleanup", "--as", "implementer", "--pr", "1"), 0


def one_name_calls(f: ForgeFixture) -> dict[str, list]:
    """The Herdr calls of each command, with what differs between fixtures
    replaced."""
    head = f.git("rev-parse", "HEAD", cwd=f.worktree)
    calls = {}
    for label, args, expected in one_name_run(f):
        start = len(f.herdr_model()["calls"])
        result = f.run([sys.executable, "-m", f.package, *args, "--json"],
                       cwd=f.repo)
        if result.returncode != expected:
            raise AssertionError(
                f"{args}: {result.returncode} {result.stdout}{result.stderr}")
        calls[label] = replaced(json.loads(without_commits(replaced(
            f.herdr_model()["calls"][start:], {str(f.root): "<root>"}))),
            {head[:7]: "<short>"})
    return calls


def capture(source: Path) -> None:
    """Write BASE_CALLS from the CLI at ``source``."""
    with ForgeFixture() as f:
        f.initialize()
        # Before pr create, whose ownership record that CLI must accept.
        f.use_source(source)
        f.candidate()
        f.create_pr()
        calls = one_name_calls(f)
    BASE_CALLS.write_text(json.dumps(calls, indent=1) + "\n")


RECORD = "agent-squad-implementation.json"
HERDR_CHANGES = (
    ["worktree", "open"], ["worktree", "remove"], ["agent", "start"],
    ["agent", "prompt"], ["workspace", "close"],
)


class Fixture:
    """A repository with several Implementers. ``fixture`` names the fake
    forge; issues 1 to 4 are open."""

    fixture: type = ForgeFixture
    names: tuple[str, ...] = ("one", "two")

    def setUp(self) -> None:
        self.f = self.fixture()
        self.addCleanup(self.f.close)
        self.f.initialize()
        model = self.f.read_model()
        for number in (2, 3, 4):
            model["issues"][str(number)] = {
                **model["issues"]["1"], "id": number, "number": number}
        self.f.save_model(model)
        self.root = self.f.repo / ".agent-squad/worktrees"
        self.configure(*self.names)

    def configure(self, *names: str) -> None:
        """Name the Implementers, all of which run in one session."""
        path = self.f.repo / ".agent-squad/config.json"
        config = json.loads(path.read_text())
        config["implementer"].pop("agent_name", None)
        config["implementer"]["agent_names"] = list(names)
        path.write_text(json.dumps(config))
        self.running(*names)

    def running(self, *names: str) -> None:
        self.f.herdr_settings(implementers=[
            {"name": name, "cwd": str(self.f.repo)} for name in names])

    def start(self, issue: int, *options: str, expected: int = 0,
              branch: str | None = None) -> dict:
        return self.f.cli(
            "issue", "start", "--as", "implementer", "--issue", str(issue),
            "--branch", branch or f"issue-{issue}", *options,
            expected=expected, cwd=self.f.repo)

    def reassign(self, issue: int, to: str, expected: int = 0) -> dict:
        return self.f.cli(
            "issue", "reassign", "--as", "implementer", "--issue",
            str(issue), "--to", to, expected=expected, cwd=self.f.repo)

    def push(self, issue: int) -> str:
        """Commit and push in the issue worktree; the full head SHA."""
        worktree = self.root / f"issue-{issue}"
        (worktree / f"file-{issue}.py").write_text("value = 1\n")
        self.f.git("add", ".", cwd=worktree)
        self.f.git("commit", "-q", "-m", "test: add a file", cwd=worktree)
        self.f.git("push", "-q", "origin", "HEAD", cwd=worktree)
        return self.f.git("rev-parse", "HEAD", cwd=worktree)

    def create(self, issue: int, expected: int = 0) -> dict:
        f = self.f
        return f.cli("pr", "create", "--as", "implementer", "--issue",
                     str(issue), "--task", f.task, "--report", f.report,
                     expected=expected, cwd=self.root / f"issue-{issue}")

    def record(self, issue: int) -> Path:
        worktree = self.root / f"issue-{issue}"
        return Path(self.f.git(
            "rev-parse", "--absolute-git-dir", cwd=worktree)) / RECORD

    def read(self, issue: int) -> dict:
        return json.loads(self.record(issue).read_text())

    def edit(self, number: int, *absent: str, **values: object) -> None:
        owner = {**self.read(number), **values}
        for name in absent:
            del owner[name]
        self.record(number).write_text(json.dumps(owner))

    def version_1(self, issue: int) -> None:
        """The record as the version before #128 wrote it."""
        self.edit(issue, "implementer", schema_version=1)

    def reported(self, *issues: int) -> list[str | None]:
        return [self.f.cli("issue", "view", "--issue", str(n),
                           cwd=self.f.repo)["implementer"] for n in issues]

    def herdr_calls(self) -> list:
        return self.f.herdr_model()["calls"]

    def writes(self) -> list:
        return [c for c in self.f.read_model()["calls"] if is_write(c)]

    def prompts(self, start: int) -> list[list[str]]:
        return [c[2:] for c in self.herdr_calls()[start:]
                if c[:2] == ["agent", "prompt"] and "--help" not in c]

    def everything(self) -> object:
        """What a refused command must leave as it was."""
        f = self.f
        return (
            f.git("worktree", "list", "--porcelain"),
            f.git("for-each-ref", "refs/heads"),
            f.git("ls-remote", "origin"),
            sorted(str(p) for p in self.root.glob("*")),
            {str(p): p.read_bytes() for p in
             (f.repo / ".git/worktrees").glob(f"*/{RECORD}")},
            self.writes(),
            [c for c in self.herdr_calls()
             if c[:2] in HERDR_CHANGES and "--help" not in c],
        )


class LifecycleContract(Fixture):
    """From the start of an issue to the end of its merge."""

    def test_two_owners_from_start_to_merge(self) -> None:
        f = self.f
        base = f.git("rev-parse", "origin/main")
        heads = {}
        for issue, name in ((1, "one"), (2, "two")):
            worktree = self.root / f"issue-{issue}"
            herdr = len(self.herdr_calls())
            writes = self.writes()
            self.assertEqual(self.start(issue, "--to", name), {
                "issue": issue, "implementer": name,
                "branch": f"issue-{issue}", "worktree": str(worktree),
                "base": base, "accepted_unfinished": [],
                "blockers_shown": True,
            })
            self.assertEqual(len(self.herdr_calls()), herdr)
            self.assertEqual(self.writes(), writes)
            started = {
                "schema_version": 2, "path": str(worktree),
                "common": str(f.repo / ".git"), "branch": f"issue-{issue}",
                "issue": issue, "pr": None, "implementer": name,
            }
            self.assertEqual(self.read(issue), started)
            self.assertEqual(
                f.git("symbolic-ref", "HEAD", cwd=worktree),
                f"refs/heads/issue-{issue}")
            self.assertEqual(f.git("rev-parse", "HEAD", cwd=worktree), base)
            self.assertNotEqual(f.run(
                ["git", "rev-parse", "--verify", "@{upstream}"],
                cwd=worktree).returncode, 0)
            heads[issue] = self.push(issue)
            number = self.create(issue)["number"]
            self.assertEqual(number, issue)
            self.assertEqual(self.read(issue), {**started, "pr": number})
        for pr, name in ((1, "one"), (2, "two")):
            head = heads[pr]
            start = len(self.herdr_calls())
            f.cli("reviewer", "launch", "--pr", str(pr))
            f.cli("reviewer", "adopt", "--pr", str(pr))
            line = (f"/squad-reviewer pr={pr} head={head} base={base}"
                    f" implementer={name}")
            reviewer = f"reviewer-pr{pr}-{head[:7]}"
            self.assertEqual(self.prompts(start), [[reviewer, line]] * 2)
            f.cli("stop", "post", "--as", "reviewer", "--pr", str(pr),
                  "--head", head, "--reason", "scope", "--body",
                  f.write("stop.md", "Stop."))
            f.cli("review", "post", "--as", "reviewer", "--pr", str(pr),
                  "--head", head, "--base", base, "--verdict",
                  "needs_human", "--summary", f.summary,
                  "--verified-dispositions", f.verified, "--threads",
                  f.write("threads.json", "[]"))
            self.assertEqual(
                f.cli("status", "--pr", str(pr))["implementer"], name)
            handoffs = (
                ("review-result", "--verdict", "needs_human"),
                ("stopped", "--reason", "scope"),
            )
            other = "two" if name == "one" else "one"
            for owner in (name, other):
                if owner == other:
                    result = self.reassign(pr, other)
                    self.assertEqual(result["other_unfinished"], [{
                        "issue": 3 - pr, "pr": 3 - pr,
                        "worktree": str(self.root / f"issue-{3 - pr}")}])
                start = len(self.herdr_calls())
                for command in handoffs:
                    result = f.cli("handoff", command[0], "--pr", str(pr),
                                   "--head", head, *command[1:])
                    self.assertEqual(result["target_agent"], owner)
                self.assertEqual(
                    [target for target, _ in self.prompts(start)],
                    [owner] * 2)
            self.reassign(pr, name)
        f.worktree = self.root / "issue-1"
        f.decision(kind="continuation")
        f.review("approved")
        # Issue 3 has started and has no pull request when the cleanup of
        # PR 1 runs again after its own worktree is gone.
        self.start(3, "--to", "one", "--accept-unfinished")
        f.herdr_settings(snapshot_failure=True)
        merge = ("pr", "merge", "--as", "implementer", "--pr", "1")
        f.cli(*merge, expected=3, cwd=f.repo)
        self.assertFalse((self.root / "issue-1").exists())
        f.herdr_settings(snapshot_failure=False)
        third = self.read(3)
        cleanup = ("pr", "cleanup", "--as", "implementer", "--pr", "1")
        for absent, values in (
            (("pr",), {}), (("implementer",), {"schema_version": 1}),
        ):
            with self.subTest(blocking=(absent, values)):
                self.edit(3, *absent, **values)
                # Exit 3 with a JSON result, which cli() does not return.
                result = f.run([sys.executable, "-m", "magi_squad", *cleanup,
                                "--json"], cwd=f.repo)
                self.assertEqual(result.returncode, 3, result.stderr)
                step = json.loads(result.stdout)["cleanup"][-1]
                self.assertFalse(step["ok"])
                self.assertIn(str(self.record(3)), step["detail"])
                # pr create refuses both before any forge write.
                self.push_once(3)
                before = self.everything()
                self.assertIn("record is not valid",
                              self.create(3, expected=3)["error"])
                self.assertEqual(self.everything(), before)
                self.record(3).write_text(json.dumps(third))
        self.assertEqual(f.cli(*cleanup, cwd=f.repo)["exit_code"], 0)
        self.assertEqual(self.read(3), third)

    def push_once(self, issue: int) -> None:
        if not self.f.git("ls-remote", "--heads", "origin",
                          f"issue-{issue}"):
            self.push(issue)

    def test_a_version_1_record_merges_after_the_upgrade(self) -> None:
        """pr merge, and pr cleanup after the forge merged the PR itself,
        do not need the owner."""
        f = self.f
        for issue, (names, command) in enumerate((
            (("one",), "merge"), (("one", "two"), "merge"),
            (("one",), "cleanup"), (("one", "two"), "cleanup"),
        ), 1):
            with self.subTest(names=names, command=command):
                self.configure(*names)
                self.start(issue, "--to", "one")
                head = self.push(issue)
                self.create(issue)
                self.version_1(issue)
                self.assertEqual(
                    f.cli("status", "--pr", str(issue))["implementer"],
                    "one" if len(names) == 1 else None)
                f.cli("review", "post", "--as", "reviewer", "--pr",
                      str(issue), "--head", head, "--base",
                      f.git("merge-base", head, "origin/main"), "--verdict",
                      "approved", "--summary", f.summary,
                      "--verified-dispositions", f.verified, "--threads",
                      f.write("threads.json", "[]"))
                if command == "cleanup":
                    with patch.dict(os.environ, f.env, clear=True):
                        repository = load_initialized_repository(f.repo)
                        make_forge(repository, "implementer").merge(
                            issue, head, "merge")
                result = f.cli("pr", command, "--as", "implementer", "--pr",
                               str(issue), cwd=f.repo)
                self.assertTrue(all(s["ok"] for s in result["cleanup"]))
                self.assertIs(result["merged_outside_pr_merge"],
                              command == "cleanup")
                self.assertFalse((self.root / f"issue-{issue}").exists())

    def test_the_forge_does_not_show_the_blockers(self) -> None:
        self.f.settings(dependencies_denied=["developer"])
        self.assertIs(
            self.start(1, "--to", "one")["blockers_shown"], False)
        result = self.f.run([
            sys.executable, "-m", "magi_squad", "issue", "start", "--as",
            "implementer", "--issue", "2", "--branch", "issue-2", "--to",
            "two"])
        self.assertIn("The forge did not show which issues block it.\n",
                      result.stdout)

    def test_an_error_shows_the_control_characters_of_the_forge(
        self,
    ) -> None:
        """REV-2 of PR #251: a blocker's repository is the forge's text."""
        model = self.f.read_model()
        model["foreign_issues"] = {self.bell_reference: {
            "id": 90, "number": 9, "title": "Elsewhere", "state": "open"}}
        model["issues"]["1"]["blocked_by"] = [self.bell_reference]
        self.f.save_model(model)
        for options in ((), ("--json",)):
            result = self.f.run([
                sys.executable, "-m", "magi_squad", "issue", "start", "--as",
                "implementer", "--issue", "1", "--branch", "issue-1", "--to",
                "one", *options])
            self.assertEqual(result.returncode, 4, result.stderr)
            self.assertIn("Other\\x07/repo#9", result.stderr)
            self.assertNotIn("\x07", result.stderr + result.stdout)


class GitHubLifecycleTests(LifecycleContract, unittest.TestCase):
    # GitHub names the repository in a URL.
    bell_reference = "Other%07/repo#9"


class ForgejoLifecycleTests(LifecycleContract, unittest.TestCase):
    fixture = ForgejoFixture
    bell_reference = "Other\x07/repo#9"


class OneNameTests(unittest.TestCase):
    def test_herdr_calls_are_those_of_the_base(self) -> None:
        expected = json.loads(BASE_CALLS.read_text())
        for fields in ({"agent_name": "implementer"},
                       {"agent_names": ["implementer"]}):
            with self.subTest(fields=fields), ForgeFixture() as f:
                f.initialize()
                f.candidate()
                f.create_pr()
                path = f.repo / ".agent-squad/config.json"
                config = json.loads(path.read_text())
                del config["implementer"]["agent_name"]
                config["implementer"].update(fields)
                path.write_text(json.dumps(config))
                self.assertEqual(one_name_calls(f), expected)


class StartTests(Fixture, unittest.TestCase):
    """The refusals and faults of ``issue start``."""

    def refused(self, *args: object, expected: int, says: tuple[str, ...],
                **options: object) -> None:
        before = self.everything()
        error = self.start(*args, expected=expected, **options)["error"]
        for text in says:
            self.assertIn(text, error)
        self.assertEqual(self.everything(), before)

    def test_each_refusal_creates_nothing(self) -> None:
        f = self.f
        f.git("branch", "local")
        # Git now expands @{-1} to "local".
        f.git("switch", "-q", "local")
        f.git("switch", "-q", "main")
        f.git("push", "-q", "origin", "main:refs/heads/remote")
        # REV-6 of PR #251: Python's split() divides at this space.
        f.git("push", "-q", "origin", "main:refs/heads/a\u00a0b")
        model = f.read_model()
        model["issues"]["4"] = {
            **model["issues"]["1"], "id": 4, "number": 4, "state": "closed"}
        model["issues"]["5"] = {
            **model["issues"]["1"], "id": 5, "number": 5,
            "pull_request": {"url": "https://example.invalid/pulls/5"}}
        # Issue 4 blocks issue 3 too, but it is closed.
        model["issues"]["3"]["blocked_by"] = ["1", "2", "4"]
        f.save_model(model)
        (self.root / "issue-1").mkdir(parents=True)
        (self.root / "issue-1/keep").write_text("keep")
        accept = "--accept-unfinished"
        for label, issue, options, branch, expected, says in (
            ("no name", 2, (), None, 1, ("--to is required", "one, two")),
            ("another name", 2, ("--to", "three"), None, 1,
             ("--to 'three' names no configured", "one, two")),
            ("closed", 4, ("--to", "one"), None, 1, ("#4 is not open",)),
            ("pull request", 5, ("--to", "one"), None, 1,
             ("#5 is a pull request",)),
            ("unknown", 99, ("--to", "one"), None, 1, ("404",)),
            ("invalid", 2, ("--to", "one"), "a..b", 1,
             ("not a valid branch name",)),
            ("expanded", 2, ("--to", "one"), "@{-1}", 1,
             ("not a valid branch name",)),
            ("base", 2, ("--to", "one"), "main", 1, ("the base branch",)),
            ("local", 2, ("--to", "one"), "local", 1,
             ("branch local exists already",)),
            ("remote", 2, ("--to", "one"), "remote", 1,
             ("branch remote exists already on origin",)),
            ("remote with a space", 2, ("--to", "one"), "a\u00a0b", 1,
             ("exists already on origin",)),
            ("path", 1, ("--to", "one"), None, 1,
             (str(self.root / "issue-1"), "not a registered worktree")),
            ("blocked", 3, ("--to", "one"), None, 4,
             ("blocked by open issues: MagiLand/trial#1,"
              " MagiLand/trial#2",)),
        ):
            for extra in ((), (accept,)):
                with self.subTest(label, extra=extra):
                    self.refused(issue, *options, *extra, branch=branch,
                                 expected=expected, says=says)
        self.assertEqual((self.root / "issue-1/keep").read_text(), "keep")

    def test_both_commands_require_the_implementer_role(self) -> None:
        """REV-3 of PR #251."""
        self.start(1, "--to", "one")
        for command in (
            ("issue", "start", "--issue", "2", "--branch", "issue-2",
             "--to", "two"),
            ("issue", "reassign", "--issue", "1", "--to", "two"),
        ):
            for role in ((), ("--as", "reviewer")):
                with self.subTest(command=command[1], role=role):
                    before = self.everything()
                    result = self.f.run([
                        sys.executable, "-m", "magi_squad", *command, *role])
                    self.assertEqual(result.returncode, 2, result.stderr)
                    self.assertIn("--as", result.stderr)
                    self.assertEqual(self.everything(), before)

    def test_the_forge_answers_with_another_issue(self) -> None:
        """REV-8 of PR #251."""
        model = self.f.read_model()
        model["issues"]["1"]["number"] = 44
        self.f.save_model(model)
        self.refused(1, "--to", "one", expected=1, says=(
            "the forge answered with issue #44 for issue #1",))

    def test_a_started_issue_is_refused(self) -> None:
        path = self.root / "issue-1"
        self.start(1, "--to", "one")
        for branch in ("issue-1", "another"):
            for extra in ((), ("--accept-unfinished",)):
                self.refused(
                    1, "--to", "two", *extra, branch=branch, expected=1,
                    says=(f"#1 has started: its worktree is {path}",))
        self.record(1).unlink()
        self.refused(1, "--to", "two", expected=1, says=(
            str(path), "issue reassign --as implementer --issue 1 --to"))

    def test_an_unfinished_issue_needs_the_option(self) -> None:
        f = self.f
        self.start(1, "--to", "one")
        path = self.root / "issue-1"
        self.refused(2, "--to", "one", expected=4, says=(
            "'one' owns unfinished issues", f"#1 (no PR, {path})",
            "--accept-unfinished"))
        self.push(1)
        self.create(1)
        says = (f"#1 (PR #1, {path})",)
        self.refused(2, "--to", "one", expected=4, says=says)
        # Neither a detached HEAD nor a commit that is not pushed ends it.
        f.git("commit", "-q", "--allow-empty", "-m", "test: local", cwd=path)
        f.git("switch", "-q", "--detach", cwd=path)
        self.refused(2, "--to", "one", expected=4, says=says)
        self.assertEqual(self.reported(1), ["one"])
        self.assertEqual(f.cli("status", "--pr", "1")["implementer"], "one")
        # With one name every valid record is that Implementer's.
        self.configure("renamed")
        self.refused(2, expected=4, says=says)
        self.version_1(1)
        self.refused(2, expected=4, says=says)
        self.configure("one", "two")
        # Version 1 has no owner among several, and a record that is not
        # valid counts for nobody.
        self.start(2, "--to", "two")
        f.git("switch", "-q", "issue-1", cwd=path)
        self.reassign(1, "one")
        accepted = {"issue": 1, "pr": 1, "worktree": str(path)}
        self.assertEqual(
            self.start(3, "--to", "one", "--accept-unfinished")[
                "accepted_unfinished"], [accepted])

    def test_an_issue_that_is_given_up_is_cleared_with_git(self) -> None:
        self.start(1, "--to", "one")
        record = self.record(1)
        self.f.git("worktree", "remove", str(self.root / "issue-1"))
        self.assertFalse(record.exists())
        self.refused(1, "--to", "one", expected=1,
                     says=("branch issue-1 exists already",))
        self.start(1, "--to", "one", branch="again")

    def in_process(self, **patches: object) -> str:
        """Start issue 1 in this process with parts of the module replaced;
        the error's class name and text."""
        with patch.dict(os.environ, self.f.env, clear=True), \
                patch.multiple(owners, **patches):
            repository = load_initialized_repository(self.f.repo)
            with self.assertRaises(MagiSquadError) as raised:
                owners.start_issue(
                    repository, make_forge(repository, "implementer"), 1,
                    "issue-1", "one")
        return f"{type(raised.exception).__name__}: {raised.exception}"

    def test_the_directory_appears_after_the_checks(self) -> None:
        path = self.root / "issue-1"
        fetched = []

        def fetch_then_lose(root: Path, *args: str) -> str:
            if args[0] == "fetch":
                # The last call before the directory is created.
                fetched.append(args)
                path.mkdir(parents=True)
                (path / "keep").write_text("another start's")
            return git_output(root, *args)

        git_output = owners.git_output
        error = self.in_process(git_output=fetch_then_lose)
        self.assertEqual(len(fetched), 1)
        self.assertRegex(error, "^MagiSquadError: .*issue-1 exists already")
        self.assertEqual([p.name for p in path.iterdir()], ["keep"])
        self.assertEqual(self.f.git("branch", "--list", "issue-1"), "")
        self.assertEqual(
            self.f.git("worktree", "list", "--porcelain").count("worktree "),
            1)

    def hook(self, script: str) -> None:
        path = self.f.repo / ".git/hooks/post-checkout"
        path.parent.mkdir(exist_ok=True)
        path.write_text("#!/bin/sh\n" + script)
        path.chmod(0o755)

    def test_the_record_cannot_be_written(self) -> None:
        self.hook('chmod a-w "$(git rev-parse --absolute-git-dir)"\n')
        path = self.root / "issue-1"
        error = self.start(1, "--to", "one", expected=3)["error"]
        admin = self.record(1).parent
        admin.chmod(0o755)
        for text in (str(path), "Permission denied",
                     "issue reassign --as implementer --issue 1 --to one"):
            self.assertIn(text, error)
        self.assertEqual(
            self.f.git("symbolic-ref", "--short", "HEAD", cwd=path),
            "issue-1")
        self.assertEqual(
            [p.name for p in admin.iterdir() if "agent-squad" in p.name], [])
        self.reassign(1, "one")
        self.assertEqual((self.read(1)["implementer"], self.read(1)["pr"]),
                         ("one", None))

    def test_another_command_wrote_the_record_first(self) -> None:
        """REV-1 of PR #251: issue start replaces no record."""
        def add_then_lose(*args: object) -> None:
            add_worktree(*args)
            self.reassign(1, "two")

        add_worktree = owners.add_worktree
        error = self.in_process(add_worktree=add_then_lose)
        self.assertRegex(error, "^RetainedError: .*another command has"
                         " written one")
        self.assertEqual(self.read(1)["implementer"], "two")

    def test_git_cannot_create_the_worktree(self) -> None:
        self.f.git("branch", "taken")
        error = self.start(1, "--to", "one", branch="taken/issue-1",
                           expected=1)["error"]
        self.assertIn("git worktree add failed: ", error)
        self.assertIn("refs/heads/taken", error)
        self.assertFalse((self.root / "issue-1").exists())
        # Git reports a failure and has still made the worktree.
        self.hook("exit 1\n")
        error = self.start(1, "--to", "one", expected=3)["error"]
        self.assertIn("is registered without an ownership record", error)
        self.assertIn("issue reassign --as implementer --issue 1 --to one",
                      error)
        self.reassign(1, "one")
        self.assertEqual(self.reported(1), ["one"])


class OwnerTests(Fixture, unittest.TestCase):
    """Commands that need the owner of an issue or a pull request."""

    def setUp(self) -> None:
        super().setUp()
        self.start(1, "--to", "one")
        self.head = self.push(1)
        self.create(1)
        f = self.f
        f.worktree = self.root / "issue-1"
        f.review("needs_human")
        f.cli("stop", "post", "--as", "reviewer", "--pr", "1", "--head",
              self.head, "--reason", "scope", "--body",
              f.write("stop.md", "Stop."))
        self.handoffs = (
            ("handoff", "review-result", "--pr", "1", "--head", self.head,
             "--verdict", "needs_human"),
            ("handoff", "stopped", "--pr", "1", "--head", self.head,
             "--reason", "scope"),
        )
        self.reviewers = (
            ("reviewer", "launch", "--pr", "1"),
            ("reviewer", "adopt", "--pr", "1"),
        )

    def refused(self, commands: tuple, expected: int, *says: str) -> None:
        for command in commands:
            with self.subTest(command=command[:2], says=says):
                before = self.everything()
                error = self.f.cli(*command, expected=expected)["error"]
                for text in says:
                    self.assertIn(text, error)
                self.assertEqual(self.everything(), before)

    def refused_create(self, expected: int, *says: str) -> None:
        before = self.everything()
        error = self.create(1, expected=expected)["error"]
        for text in says:
            self.assertIn(text, error)
        self.assertEqual(self.everything(), before)

    def view(self) -> tuple[str | None, str | None]:
        return (self.f.cli("status", "--pr", "1")["implementer"],
                *self.reported(1))

    def test_without_an_owner_nothing_is_sent_or_created(self) -> None:
        f = self.f
        self.f.decision(kind="continuation", body="Go on.")
        four = (*self.reviewers, *self.handoffs)
        record, original = self.record(1), self.record(1).read_text()
        command = "issue reassign --as implementer --issue 1 --to"
        self.assertEqual(self.view(), ("one", "one"))
        self.version_1(1)
        self.refused(four, 1, "is version 1", command, str(record))
        self.refused_create(1, "is version 1", command, str(record))
        self.assertEqual(self.view(), (None, None))
        record.write_text(original)
        self.edit(1, implementer="gone")
        self.refused(four, 1, "names 'gone'", command)
        self.refused_create(1, "names 'gone'", command)
        self.assertEqual(self.view(), (None, None))
        self.edit(1, implementer="one", pr=7)
        self.refused(four, 1, "PR #1 has no owner: no ownership record")
        record.write_text(original)
        self.start(2, "--to", "two")
        # A second record that names the PR, whether or not it is valid.
        self.edit(2, pr=1)
        self.refused(four, 1, "several ownership records name it",
                     str(record), str(self.record(2)))
        self.assertEqual(self.view(), (None, "one"))
        f.git("worktree", "remove", "--force", str(self.root / "issue-2"))
        # A record that counts and is not valid is an error of its own.
        for absent, values in (
            (("implementer",), {}), ((), {"schema_version": 3}),
            ((), {"schema_version": 1}), ((), {"path": str(f.repo)}),
            ((), {"common": "/elsewhere"}), ((), {"issue": 2}),
            ((), {"extra": 1}), ((), {"implementer": None}),
        ):
            with self.subTest(absent=absent, values=values):
                record.write_text(original)
                self.edit(1, *absent, **values)
                self.refused(four, 3, "record is not valid", str(record))
                self.refused_create(3, "record is not valid", str(record))
                self.assertEqual(self.view(), (None, None))
        # With one name nobody reads the record.
        self.configure("one")
        self.assertEqual(self.view(), ("one", "one"))

    def test_the_owner_must_run_in_the_session(self) -> None:
        self.f.decision(kind="continuation", body="Go on.")
        says = "'one' does not run in the Herdr session fixture"
        self.running("two")
        self.refused((*self.reviewers, *self.handoffs), 1, says)
        # An agent of that name that belongs to another repository.
        self.f.herdr_settings(implementers=[
            {"name": "one", "cwd": str(self.f.root)},
            {"name": "two", "cwd": str(self.f.repo)}])
        self.refused((*self.reviewers, *self.handoffs), 1, says)
        self.running("one")
        self.assertEqual(self.f.cli(*self.reviewers[0])["observed_state"],
                         "working")

    def test_pr_create_needs_the_owner(self) -> None:
        self.start(2, "--to", "two")
        self.push(2)
        record, original = self.record(2), self.record(2).read_text()
        command = "issue reassign --as implementer --issue 2 --to"
        for change, expected, says in (
            (lambda: record.unlink(), 1, ("no ownership record", command)),
            (lambda: self.edit(2, "implementer", schema_version=1, pr=9), 1,
             ("is version 1", command)),
            (lambda: self.edit(2, implementer="gone"), 1,
             ("names 'gone'", command)),
            (lambda: self.edit(2, "pr"), 3, ("not valid", str(record))),
            (lambda: record.write_text("{"), 3, ("not valid", str(record))),
        ):
            with self.subTest(says=says):
                record.write_text(original)
                change()
                before = self.everything()
                error = self.create(2, expected=expected)["error"]
                for text in says:
                    self.assertIn(text, error)
                self.assertEqual(self.everything(), before)
                self.assertEqual(self.reported(2), [None])
        record.write_text(original)
        self.create(2)
        self.assertEqual(self.read(2)["pr"], 2)

    def test_pr_create_with_one_name_writes_version_2(self) -> None:
        """A worktree that Git made, as before issue start."""
        f = self.f
        self.configure("only")
        self.assertEqual(self.reported(2), [None])
        f.git("worktree", "add", "-b", "issue-2", str(self.root / "issue-2"))
        self.assertEqual(self.reported(2), ["only"])
        self.push(2)
        self.create(2)
        self.assertEqual(self.read(2), {
            "schema_version": 2, "path": str(self.root / "issue-2"),
            "common": str(f.repo / ".git"), "branch": "issue-2", "issue": 2,
            "pr": 2, "implementer": "only"})

    def test_reassign(self) -> None:
        f = self.f
        herdr, forge = len(self.herdr_calls()), len(f.read_model()["calls"])
        record, original = self.record(1), self.read(1)
        path = str(self.root / "issue-1")
        result = {"issue": 1, "implementer": "two", "previous": "one",
                  "changed": True, "pr": 1, "worktree": path,
                  "other_unfinished": []}
        self.assertEqual(self.reassign(1, "two"), result)
        self.assertEqual(self.read(1), {**original, "implementer": "two"})
        # The same name again changes nothing, not even the file.
        before = record.stat()
        self.assertEqual(self.reassign(1, "two"),
                         {**result, "previous": "two", "changed": False})
        self.assertEqual(record.stat(), before)
        # Version 1 becomes version 2, and the PR number stays.
        self.version_1(1)
        self.assertEqual(self.reassign(1, "one"), {
            **result, "implementer": "one", "previous": None})
        self.assertEqual(self.read(1), original)
        # A record that names another branch than the one checked out.
        f.git("switch", "-q", "-c", "other", cwd=self.root / "issue-1")
        self.reassign(1, "two")
        self.assertEqual(self.read(1), {**original, "implementer": "two"})
        # No record: the checked-out branch, and no PR.
        record.unlink()
        self.assertEqual(self.reassign(1, "one"), {
            **result, "implementer": "one", "previous": None, "pr": None})
        self.assertEqual(
            self.read(1), {**original, "branch": "other", "pr": None})
        # With one configured name it still corrects the record.
        self.configure("sole")
        self.assertEqual(self.reassign(1, "sole")["previous"], "one")
        self.assertEqual(self.read(1)["implementer"], "sole")
        self.assertEqual(len(self.herdr_calls()), herdr)
        self.assertEqual(len(f.read_model()["calls"]), forge)

    def test_reassign_refusals(self) -> None:
        worktree = self.root / "issue-1"
        record, original = self.record(1), self.record(1).read_text()

        def refuse(issue: int, to: str, expected: int, says: str) -> None:
            before = self.everything()
            self.assertIn(
                says, self.reassign(issue, to, expected=expected)["error"])
            self.assertEqual(self.everything(), before)

        refuse(1, "three", 1, "names no configured Implementer")
        refuse(2, "two", 1, "no worktree is registered at")
        for content in ("{", "[]", original.replace('"issue": 1', '"issue": 2')
                        ):
            record.write_text(content)
            refuse(1, "two", 3, "record is not valid")
        record.unlink()
        record.symlink_to(self.f.repo / "example.py")
        refuse(1, "two", 3, "not a regular file")
        record.unlink()
        record.write_text(original)
        self.f.git("switch", "-q", "--detach", cwd=worktree)
        refuse(1, "two", 1, "no branch is checked out")

    def test_reassign_during_pr_create_keeps_the_new_owner(self) -> None:
        """pr create reads the record again when it writes the number."""
        from magi_squad.merging import (
            implementation_identity, record_implementation,
        )
        self.start(2, "--to", "two")
        with patch.dict(os.environ, self.f.env, clear=True):
            repository = load_initialized_repository(self.root / "issue-2")
            record, identity = implementation_identity(
                repository, 2, "issue-2")
            self.reassign(2, "one")
            record_implementation(repository, record, identity, 8)
            self.assertEqual(
                self.read(2), {**identity, "pr": 8, "implementer": "one"})
            with self.assertRaisesRegex(MagiSquadError, "PR #9 created"):
                record_implementation(repository, record, identity, 9)
            self.assertEqual(self.read(2)["pr"], 8)

    def test_overlapping_writers_keep_both_updates(self) -> None:
        """REV-1 of PR #251: the PR's number and the new owner both stay,
        whichever command writes first."""
        self.start(2, "--to", "two")
        original = self.record(2).read_text()
        with patch.dict(os.environ, self.f.env, clear=True):
            repository = load_initialized_repository(self.root / "issue-2")
            record, identity = merging.implementation_identity(
                repository, 2, "issue-2")

            def create() -> None:
                merging.record_implementation(
                    repository, record, identity, 8)

            def reassign() -> None:
                owners.reassign_issue(repository, 2, "one")

            for first, second in ((create, reassign), (reassign, create)):
                with self.subTest(first=first.__name__):
                    record.write_text(original)
                    self.overlap(first, second)
                    self.assertEqual(self.read(2), {
                        **identity, "pr": 8, "implementer": "one"})

    def overlap(self, first: Callable, second: Callable) -> None:
        """Start ``second`` when ``first`` is about to replace the record,
        and let ``first`` go on once ``second`` asks for the lock."""
        main = threading.get_ident()
        asked = threading.Event()
        flock, write = fcntl.flock, merging.write_implementation
        started = []

        def observed(descriptor: int, operation: int) -> None:
            if threading.get_ident() != main:
                asked.set()
            flock(descriptor, operation)

        def paused(record: Path, owner: dict) -> None:
            if threading.get_ident() == main:
                started.append(pool.submit(second))
                self.assertTrue(asked.wait(30), "no lock was asked for")
            write(record, owner)

        with ThreadPoolExecutor(1) as pool, \
                patch.object(fcntl, "flock", observed), \
                patch.object(merging, "write_implementation", paused), \
                patch.object(owners, "write_implementation", paused):
            first()
            started[0].result(30)

    def test_a_repeated_pr_create_names_the_damaged_record(self) -> None:
        """REV-11 of PR #251: also when the branch has a PR, and with one
        name."""
        for names in (("one",), ("one", "two")):
            with self.subTest(names=names):
                self.configure(*names)
                self.refused_create(1, "a PR already exists")
                original = self.record(1).read_text()
                self.edit(1, "pr")
                self.refused_create(3, "not valid", str(self.record(1)))
                self.record(1).write_text(original)
                self.edit(1, branch="other")
                self.refused_create(3, "ownership differs")
                self.record(1).write_text(original)


class DoctorTests(Fixture, unittest.TestCase):
    def rows(self, expected: int = 0) -> tuple[str, list[tuple[str, str]]]:
        """The severity of the session row, and the identity rows."""
        found = self.f.cli("doctor", expected=expected)["diagnostics"]
        return (
            next(d["severity"] for d in found
                 if d["check"] == "Herdr Implementer session"),
            [(d["severity"], d["detail"]) for d in found
             if d["check"] == "Implementer identity"],
        )

    def test_one_identity_row_for_each_name(self) -> None:
        f = self.f
        # The order of the configuration, not of the alphabet.
        self.configure("two", "one")
        self.assertEqual(
            self.rows(), ("pass", [("pass", "two"), ("pass", "one")]))
        missing = [("warn", f"Implementer {name!r} is not available")
                   for name in ("two", "one")]
        self.running("one")
        self.assertEqual(
            self.rows(), ("pass", [missing[0], ("pass", "one")]))
        self.running()
        self.assertEqual(self.rows(), ("warn", missing))
        here = str(f.repo)
        f.herdr_settings(implementers=[
            {"name": "two", "cwd": str(f.root)}, {"name": "one",
                                                  "cwd": here}])
        self.assertEqual(self.rows(), ("pass", [
            ("warn", f"Implementer 'two' does not work in {here}"),
            ("pass", "one")]))
        f.herdr_settings(implementers=[
            {"name": "two", "cwd": here, "kind": "claude"},
            {"name": "one", "cwd": here}])
        session, (wrong, right) = self.rows(expected=1)
        self.assertEqual((session, wrong[0], right[0]),
                         ("pass", "fail", "pass"))
        # REV-4 of PR #251: a row for each name, whatever could be read.
        self.running("two", "one")
        f.env["FAKE_HERDR_CLAUDE_INTEGRATION"] = "outdated"
        self.assertEqual(self.rows(expected=1), ("pass", [
            ("warn", f"Implementer {name!r} was not checked, because a"
             " Herdr discovery failed") for name in ("two", "one")]))
        del f.env["FAKE_HERDR_CLAUDE_INTEGRATION"]
        f.herdr_settings(unreadable_agents=["two"])
        session, (unread, read) = self.rows(expected=1)
        self.assertEqual((session, unread[0], read),
                         ("pass", "fail", ("pass", "one")))
        self.assertRegex(unread[1], "^Implementer 'two': .*unreachable")
        f.herdr_settings(unreadable_agents=[])
        self.running("two")
        f.herdr_session("twin", implementers=[{"name": "one", "cwd": here}])
        self.assertEqual(self.rows(expected=1)[0], "fail")


if __name__ == "__main__":
    if sys.argv[1:2] == ["capture"]:
        capture(Path(sys.argv[2]).resolve())
    else:
        unittest.main()
