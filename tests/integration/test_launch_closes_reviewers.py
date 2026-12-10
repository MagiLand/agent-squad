"""#216: ``reviewer launch`` closes the Reviewers of a PR's other heads.

Every test runs through the CLI against real Git and the fake Herdr, on
the fake forge that ``fixture`` names.
"""

import json
from pathlib import Path
import unittest

from agent_squad.herdr import reviewer_name
from agent_squad.reviewer import OWNER_FILE, recorded_head
from tests.forge_support import ForgeFixture, ForgejoFixture, finding
from tests.integration.test_base_copies import first_criterion_pr, wrap_git

SECOND = "value = 1\nsecond = 20\nthird = 3\n"
THIRD = "value = 1\nsecond = 20\nthird = 30\n"
FOURTH = "value = 1\nsecond = 200\nthird = 30\n"
LIVE = "error: reviewer launch refused: reviewer_live; use reviewer adopt" \
    " or reviewer close"


class LaunchClosesContract:
    fixture: type = ForgeFixture

    def setUp(self) -> None:
        self.f = self.fixture()
        self.addCleanup(self.f.close)

    def start(self) -> str:
        """Open the PR; return its first head."""
        self.f.initialize()
        head = self.f.candidate()
        self.f.create_pr()
        return head

    @property
    def root(self) -> Path:
        return self.f.repo / ".agent-squad/worktrees"

    def launch(self, expected: int = 0) -> dict:
        result = self.f.cli("reviewer", "launch", "--pr", "1",
                            expected=expected)
        if expected == 0:
            self.assert_heads(result)
        return result

    def assert_heads(self, result: dict) -> None:
        """A ``head`` is a commit that its entry's name stands for, or
        null, so that ``reviewer close --head`` with it can act on that
        entry's worktree only. Only a mismatch adds ``checked_out``, and
        that commit stands for another name."""
        for entry in result["closed"] + result["retained"]:
            if entry["head"] is not None:
                self.assertEqual(reviewer_name(1, entry["head"]),
                                 entry["name"])
        for entry in result["closed"]:
            self.assertIsNotNone(entry["head"])
            self.assertNotIn("checked_out", entry)
        for entry in result["retained"]:
            mismatch = entry["reason"].startswith("review path/HEAD mismatch")
            self.assertEqual("checked_out" in entry, mismatch)
            self.assertEqual(
                set(entry) - {"checked_out"},
                {"name", "head", "path", "reason"})
            if mismatch:
                self.assertNotEqual(reviewer_name(1, entry["checked_out"]),
                                    entry["name"])
            else:
                self.assertIsNotNone(entry["head"])

    def record(self, worktree: Path) -> Path:
        """The ownership record of a review worktree."""
        return Path(self.f.git("rev-parse", "--absolute-git-dir",
                               cwd=worktree).strip()) / OWNER_FILE

    def close(self, head: str | None = None, expected: int = 0) -> dict:
        return self.f.cli("reviewer", "close", "--pr", "1",
                          *(["--head", head] if head else []),
                          expected=expected)

    def mark(self) -> int:
        """Where the fake Herdr's record of calls ends now."""
        return len(self.f.herdr_model()["calls"])

    def closing_calls(self, since: int = 0) -> list:
        """The calls that close a workspace or remove a worktree. A call
        with ``--help`` only asks Herdr what a command accepts."""
        return [
            call for call in self.f.herdr_model()["calls"][since:]
            if call[:2] in (["workspace", "close"], ["worktree", "remove"])
            and "--help" not in call
        ]

    def registered(self) -> list[str]:
        """The names of the review worktrees that Git lists."""
        listing = self.f.git("worktree", "list", "--porcelain")
        return sorted(
            Path(line.split(" ", 1)[1]).name
            for line in listing.splitlines()
            if line.startswith("worktree ") and "/reviewer-pr" in line
        )

    def herdr(self) -> tuple[list[str], list[str]]:
        """The labels of the workspaces and the names of the agents."""
        model = self.f.herdr_model()
        return (sorted(w["label"] for w in model["workspaces"]),
                sorted(a["name"] for a in model["agents"]))

    def panes(self, name: str, count: int) -> None:
        model = self.f.herdr_model()
        next(w for w in model["workspaces"]
             if w["label"] == name)["pane_count"] = count
        self.f.save_herdr(model)

    def assert_whole(self, *names: str) -> None:
        """Exactly these Reviewers have a workspace, an agent, and a
        worktree."""
        wanted = sorted(names)
        self.assertEqual(self.herdr(), (wanted, wanted))
        self.assertEqual(self.registered(), wanted)

    def test_a_launch_at_a_new_head_closes_the_working_reviewer(self) -> None:
        head = self.start()
        first = self.launch()
        self.assertEqual((first["closed"], first["retained"]), ([], []))
        self.assertEqual(
            [a["agent_status"] for a in self.f.herdr_model()["agents"]],
            ["working"])
        self.f.push(SECOND)
        before = self.mark()
        second = self.launch()
        self.assert_whole(second["name"])
        self.assertEqual(second["retained"], [])
        self.assertEqual(len(second["closed"]), 1)
        entry = second["closed"][0]
        self.assertEqual((entry["name"], entry["head"]),
                         (first["name"], head))
        self.assertEqual(entry["removed"], first["worktree"])
        self.assertEqual(len(self.closing_calls(before)), 1)
        # The closing comes before Herdr opens the new worktree.
        calls = [call[:2] for call in self.f.herdr_model()["calls"][before:]
                 if "--help" not in call]
        self.assertLess(calls.index(["worktree", "remove"]),
                        calls.index(["worktree", "open"]))
        # Beside the name and the head, an entry has the keys that
        # ``reviewer close`` returns for a Reviewer with a workspace.
        by_hand = self.close()
        self.assertEqual(set(entry), {"name", "head", *by_hand})
        self.assertEqual(
            {key: entry[key] for key in ("workspace_id", "pane_id",
                                         "terminal_id")},
            {key: first[key] for key in ("workspace_id", "pane_id",
                                         "terminal_id")})

    def test_the_first_launch_lists_nothing_and_closes_nothing(self) -> None:
        self.start()
        result = self.launch()
        self.assertEqual((result["closed"], result["retained"]), ([], []))
        self.assertEqual(self.closing_calls(), [])
        # No inventory read for a closing either: the snapshots are those
        # of the launch itself (test_matching_paths_change_no_command
        # compares every Herdr call with the recorded run).
        self.assert_whole(result["name"])

    def test_two_other_heads_one_without_a_workspace_are_closed(self) -> None:
        head = self.start()
        self.f.cli("review-worktree", "create", "--pr", "1", "--head", head)
        second = self.f.push(SECOND)
        launched = self.launch()
        # The worktree without a workspace goes at the first launch that
        # finds it, with the keys ``reviewer close`` returns for one.
        self.assertEqual(
            [(e["name"], e["head"], sorted(e)) for e in launched["closed"]],
            [(f"reviewer-pr1-{head[:7]}", head,
              ["head", "name", "removed"])])
        third = self.f.push(THIRD)
        self.f.cli("review-worktree", "create", "--pr", "1", "--head", third)
        self.f.push(FOURTH)
        result = self.launch()
        names = sorted((launched["name"], f"reviewer-pr1-{third[:7]}"))
        self.assertEqual([e["name"] for e in result["closed"]], names)
        self.assertEqual(
            {e["name"]: e["head"] for e in result["closed"]},
            {launched["name"]: second, f"reviewer-pr1-{third[:7]}": third})
        self.assertEqual(result["retained"], [])
        self.assert_whole(result["name"])

    def test_a_reviewer_that_fails_a_check_is_left_until_it_passes(
        self,
    ) -> None:
        head = self.start()
        first = self.launch()
        self.panes(first["name"], 2)
        self.f.push(SECOND)
        before = self.mark()
        second = self.launch()
        self.assertEqual(second["closed"], [])
        self.assertEqual(len(second["retained"]), 1)
        entry = second["retained"][0]
        self.assertEqual(
            {key: entry[key] for key in ("name", "head", "path")},
            {"name": first["name"], "head": head,
             "path": first["worktree"]})
        self.assertEqual(set(entry), {"name", "head", "path", "reason"})
        self.assertIn("workspace identity or isolation cannot be verified",
                      entry["reason"])
        self.assertEqual(self.closing_calls(before), [])
        self.assert_whole(first["name"], second["name"])
        # ``reviewer close`` by hand refuses with the same reason.
        self.assertEqual(self.close(head, expected=3)["error"],
                         "error: " + entry["reason"])
        self.f.push(THIRD)
        third = self.launch()
        self.assertEqual(third["retained"], [entry])
        self.assertEqual([e["name"] for e in third["closed"]],
                         [second["name"]])
        self.assert_whole(first["name"], third["name"])
        self.panes(first["name"], 1)
        self.f.push(FOURTH)
        fourth = self.launch()
        self.assertEqual(fourth["retained"], [])
        self.assertEqual([e["name"] for e in fourth["closed"]],
                         sorted((first["name"], third["name"])))
        self.assert_whole(fourth["name"])

    def test_a_worktree_without_an_ownership_record_is_left(self) -> None:
        head = self.start()
        path = self.root / f"reviewer-pr1-{head[:7]}"
        self.f.git("worktree", "add", "--detach", str(path), head)
        self.f.push(SECOND)
        result = self.launch()
        self.assertEqual(result["closed"], [])
        self.assertEqual(len(result["retained"]), 1)
        entry = result["retained"][0]
        self.assertEqual(
            {key: entry[key] for key in ("name", "head", "path")},
            {"name": path.name, "head": head, "path": str(path)})
        self.assertIn("cannot prove squad ownership of", entry["reason"])
        self.assertEqual(self.registered(),
                         sorted((path.name, result["name"])))
        self.assertTrue((path / "example.py").exists())
        self.assertEqual(self.closing_calls(), [])

    def test_a_worktree_with_another_commit_checked_out_is_left(self) -> None:
        head = self.start()
        first = self.launch()
        second = self.f.push(SECOND)
        path = Path(first["worktree"])
        self.f.git("checkout", "-q", "--detach", second, cwd=path)
        self.f.push(THIRD)
        before = self.mark()
        result = self.launch()
        self.assertEqual(result["closed"], [])
        # The entry's head is the commit of the name, which the ownership
        # record still holds, and never the commit that is checked out.
        self.assertEqual(result["retained"], [{
            "name": first["name"], "head": head, "checked_out": second,
            "path": str(path),
            "reason": f"review path/HEAD mismatch: {path}",
        }])
        self.assertNotEqual(second, head)
        self.assertEqual(self.closing_calls(before), [])
        self.assert_whole(first["name"], result["name"])
        # Once the commit of the name is checked out again, the next
        # launch closes it.
        self.f.git("checkout", "-q", "--detach", head, cwd=path)
        self.f.push(FOURTH)
        later = self.launch()
        self.assertEqual(later["retained"], [])
        self.assertEqual([e["name"] for e in later["closed"]],
                         sorted((first["name"], result["name"])))

    def test_the_head_of_a_left_reviewer_closes_no_other_reviewer(
        self,
    ) -> None:
        # The first Reviewer's worktree has the head checked out that the
        # launch is for. With the checked-out commit as the entry's head,
        # the close by hand closed the new Reviewer.
        head = self.start()
        first = self.launch()
        second = self.f.push(SECOND)
        path = Path(first["worktree"])
        self.f.git("checkout", "-q", "--detach", second, cwd=path)
        result = self.launch()
        self.assertEqual(result["target"]["head"], second)
        self.assertEqual(result["closed"], [])
        self.assertEqual(result["retained"], [{
            "name": first["name"], "head": head, "checked_out": second,
            "path": str(path),
            "reason": f"review path/HEAD mismatch: {path}",
        }])
        self.assert_whole(first["name"], result["name"])
        entry = result["retained"][0]
        before = self.mark()
        self.assertIn(f"cannot prove squad ownership of {path}",
                      self.close(entry["head"], expected=3)["error"])
        self.assertEqual(self.closing_calls(before), [])
        self.assert_whole(first["name"], result["name"])
        # With the commit of the name checked out again, the same command
        # closes that Reviewer and no other.
        self.f.git("checkout", "-q", "--detach", head, cwd=path)
        closed = self.close(entry["head"])
        self.assertEqual(closed["removed"], str(path))
        self.assert_whole(result["name"])

    def test_a_record_that_does_not_fit_the_name_gives_no_head(self) -> None:
        head = self.start()
        first = self.launch()
        second = self.f.push(SECOND)
        path = Path(first["worktree"])
        self.f.git("checkout", "-q", "--detach", second, cwd=path)
        record = self.record(path)
        intact = record.read_text(encoding="utf-8")
        owner = json.loads(intact)
        self.assertEqual((owner["name"], owner["head"]),
                         (first["name"], head))
        self.assertEqual(recorded_head(1, path), head)
        other = f"reviewer-pr1-{second[:7]}"
        for case, content in {
            "another name": json.dumps({**owner, "name": other}),
            "no name": json.dumps({"head": head}),
            "the checked-out commit": json.dumps({**owner, "head": second}),
            "a short SHA": json.dumps({**owner, "head": head[:7]}),
            "a SHA with more after it":
                json.dumps({**owner, "head": head + " --force"}),
            "capital letters": json.dumps({**owner, "head": head.upper()}),
            "a number": json.dumps({**owner, "head": 7}),
            "no head": json.dumps({"name": first["name"]}),
            "a list": json.dumps([first["name"], head]),
            "not JSON": "{",
        }.items():
            with self.subTest(case):
                record.write_text(content, encoding="utf-8")
                self.assertIsNone(recorded_head(1, path))
        with self.subTest("not text"):
            record.write_bytes(b"\xff\xfe")
            self.assertIsNone(recorded_head(1, path))
        with self.subTest("the record of another pull request"):
            record.write_text(intact, encoding="utf-8")
            self.assertIsNone(recorded_head(2, path))
        with self.subTest("a symbolic link"):
            copy = self.f.root / "owner-copy.json"
            copy.write_text(intact, encoding="utf-8")
            record.unlink()
            record.symlink_to(copy)
            self.assertIsNone(recorded_head(1, path))
        with self.subTest("no record"):
            record.unlink()
            self.assertIsNone(recorded_head(1, path))
        with self.subTest("no Git worktree"):
            self.assertIsNone(recorded_head(1, self.f.root / first["name"]))
        # Through the CLI: without a usable record the entry names no
        # commit to close with, and keeps the checked-out one apart.
        self.f.push(THIRD)
        result = self.launch()
        self.assertEqual(result["retained"], [{
            "name": first["name"], "head": None, "checked_out": second,
            "path": str(path),
            "reason": f"review path/HEAD mismatch: {path}",
        }])

    def test_other_pull_requests_and_other_folders_are_not_selected(
        self,
    ) -> None:
        head = self.start()
        name = f"reviewer-pr1-{head[:7]}"
        for number in ("2", "11"):
            self.f.cli("review-worktree", "create", "--pr", number,
                       "--head", head)
        plain = self.root / name
        plain.mkdir()
        (plain / "note.txt").write_text("not a Git worktree\n")
        outside = self.f.root / "elsewhere" / name
        nested = self.root / "nested" / name
        for path in (outside, nested):
            path.parent.mkdir(parents=True)
            self.f.git("worktree", "add", "--detach", str(path), head)
        self.f.push(SECOND)
        listed = self.f.git("worktree", "list", "--porcelain")
        result = self.launch()
        self.assertEqual((result["closed"], result["retained"]), ([], []))
        self.assertEqual(self.closing_calls(), [])
        self.assertTrue((plain / "note.txt").exists())
        for path in (outside, nested,
                     self.root / f"reviewer-pr2-{head[:7]}",
                     self.root / f"reviewer-pr11-{head[:7]}"):
            with self.subTest(path=path.relative_to(self.f.root)):
                self.assertTrue((path / "example.py").exists())
                self.assertIn(f"worktree {path.resolve()}\n", listed)
        after = self.f.git("worktree", "list", "--porcelain")
        self.assertEqual(
            [line for line in listed.splitlines()
             if line.startswith("worktree ")],
            [line for line in after.splitlines()
             if line.startswith("worktree ")
             and not line.endswith("/" + result["name"])])

    def test_a_herdr_failure_leaves_the_reviewer_for_a_later_launch(
        self,
    ) -> None:
        head = self.start()
        first = self.launch()
        self.f.push(SECOND)
        self.f.herdr_settings(remove_failure=True)
        before = self.mark()
        second = self.launch()
        # The injected failure is what the launch met.
        self.assertEqual(
            self.closing_calls(before),
            [["worktree", "remove", "--workspace", first["workspace_id"],
              "--force"]])
        self.assertEqual(second["closed"], [])
        self.assertEqual(
            [(e["name"], e["head"], e["path"]) for e in second["retained"]],
            [(first["name"], head, first["worktree"])])
        self.assertIn("herdr worktree remove failed",
                      second["retained"][0]["reason"])
        self.assert_whole(first["name"], second["name"])
        self.f.herdr_settings(remove_failure=False)
        self.f.push(THIRD)
        third = self.launch()
        self.assertEqual(third["retained"], [])
        self.assertEqual([e["name"] for e in third["closed"]],
                         sorted((first["name"], second["name"])))
        self.assert_whole(third["name"])

    def test_a_failure_after_the_workspace_closed_says_so(self) -> None:
        head = self.start()
        first = self.launch()
        model = self.f.herdr_model()
        next(w for w in model["workspaces"]
             if w["label"] == first["name"])["worktree"] = None
        self.f.save_herdr(model)
        path = Path(first["worktree"])
        self.f.git("worktree", "lock", str(path))
        self.f.push(SECOND)
        before = self.mark()
        second = self.launch()
        self.assertEqual(
            self.closing_calls(before),
            [["workspace", "close", first["workspace_id"]]])
        self.assertEqual(second["closed"], [])
        self.assertEqual(
            [(e["name"], e["head"], e["path"]) for e in second["retained"]],
            [(first["name"], head, str(path))])
        reason = second["retained"][0]["reason"]
        self.assertTrue(reason.startswith(
            f"Herdr workspace {first['workspace_id']} closed; then "), reason)
        # The workspace and the agent are gone and the worktree is not.
        self.assertEqual(self.herdr(), ([second["name"]], [second["name"]]))
        self.assertEqual(self.registered(),
                         sorted((first["name"], second["name"])))
        self.f.push(THIRD)
        third = self.launch()
        self.assertEqual([e["name"] for e in third["retained"]],
                         [first["name"]])
        self.assertNotIn("Herdr workspace", third["retained"][0]["reason"])
        self.assertEqual([e["name"] for e in third["closed"]],
                         [second["name"]])
        self.f.git("worktree", "unlock", str(path))
        self.f.push(FOURTH)
        fourth = self.launch()
        self.assertEqual(fourth["retained"], [])
        entry = next(e for e in fourth["closed"]
                     if e["name"] == first["name"])
        self.assertEqual(entry, {"name": first["name"], "head": head,
                                 "removed": str(path)})
        self.assert_whole(fourth["name"])

    def test_a_refused_launch_closes_nothing(self) -> None:
        self.start()
        first = self.launch()
        self.f.review("changes_requested", [finding("blocking", line=2)])
        second = self.f.push(SECOND)
        before = self.mark()
        # A gate refuses: REV-1 has no reply.
        result = self.launch(expected=4)
        self.assertIn("unaddressed_findings", result["error"])
        self.assertEqual(self.closing_calls(before), [])
        self.assert_whole(first["name"])
        self.f.reply("REV-1", "Fixed.", disposition="fixed", sha=second)
        # No session holds the Implementer.
        self.f.herdr_settings(implementer=False)
        result = self.launch(expected=1)
        self.assertIn("no running Herdr session holds", result["error"])
        self.assertEqual(self.closing_calls(before), [])
        self.f.herdr_settings(implementer={})
        self.assert_whole(first["name"])
        # The review worktree for the current head is not clean.
        self.f.cli("review-worktree", "create", "--pr", "1", "--head",
                   second)
        stray = self.root / f"reviewer-pr1-{second[:7]}" / "stray.txt"
        stray.write_text("not clean\n")
        result = self.launch(expected=3)
        self.assertIn("review worktree is not clean", result["error"])
        self.assertNotIn("other heads", result["error"])
        self.assertEqual(self.closing_calls(before), [])
        self.assertEqual(self.herdr(), ([first["name"]], [first["name"]]))
        self.assertEqual(self.registered(), sorted(
            (first["name"], f"reviewer-pr1-{second[:7]}")))
        # Once nothing stops it, the same launch closes that Reviewer.
        stray.unlink()
        result = self.launch()
        self.assertEqual([e["name"] for e in result["closed"]],
                         [first["name"]])

    def test_a_failed_preparation_closes_nothing(self) -> None:
        first_criterion_pr(self.f)
        wrap_git(self.f)
        first = self.launch()
        self.f.push(SECOND)
        before = self.mark()
        self.f.env["BASE_COPIES_FAIL"] = "prepare"
        try:
            result = self.launch(expected=1)
        finally:
            del self.f.env["BASE_COPIES_FAIL"]
        self.assertIn("injected failure", result["error"])
        self.assertNotIn("other heads", result["error"])
        self.assertEqual(self.closing_calls(before), [])
        self.assertEqual(self.herdr(), ([first["name"]], [first["name"]]))
        self.assertIn(first["name"], self.registered())
        result = self.launch()
        self.assertEqual([e["name"] for e in result["closed"]],
                         [first["name"]])

    def test_a_failed_start_names_what_was_closed_and_left(self) -> None:
        self.start()
        self.f.herdr_settings(start_failure=True)
        alone = self.launch(expected=1)["error"]
        # With no Reviewer of another head, the line ends as it did before
        # this change.
        self.assertRegex(
            alone, r"; resources retained: \S+; workspace=w1 pane=w1:p1$")
        self.f.herdr_settings(start_failure=False)
        self.close()
        first = self.launch()
        self.panes(first["name"], 2)
        self.f.push(SECOND)
        second = self.launch()
        reason = second["retained"][0]["reason"]
        third = self.f.push(THIRD)
        self.f.herdr_settings(start_failure=True)
        error = self.launch(expected=1)["error"]
        today, _, added = error.partition("; closed Reviewers")
        self.assertEqual(
            today.replace(f"reviewer-pr1-{third[:7]}", "<name>"),
            alone.replace(first["name"], "<name>").replace("w1", "w4"))
        self.assertEqual(
            added, f" of other heads: {second['name']}; left Reviewers of"
            f" other heads: {first['name']} ({reason})")
        self.assertEqual(self.registered(), sorted(
            (first["name"], f"reviewer-pr1-{third[:7]}")))

    def test_a_blocked_start_names_the_left_reviewer_and_adopt_closes_nothing(
        self,
    ) -> None:
        self.start()
        first = self.launch()
        self.panes(first["name"], 2)
        third = self.f.push(SECOND)
        self.f.herdr_settings(start_not_ready=True)
        error = self.launch(expected=3)["error"]
        entry_reason = (
            "workspace identity or isolation cannot be verified; resources"
            f" retained or cleanup incomplete: {first['worktree']};"
            f" workspace={first['workspace_id']} pane={first['pane_id']}")
        self.assertTrue(error.endswith(
            f"; left Reviewers of other heads: {first['name']}"
            f" ({entry_reason})"), error)
        self.assertNotIn("closed Reviewers", error)
        name = f"reviewer-pr1-{third[:7]}"
        self.assertRegex(error, rf"; resources retained: \S+{name};"
                         r" workspace=w2 pane=w2:p1; left Reviewers")
        # The human answers; adopt returns its keys and closes nothing.
        model = self.f.herdr_model()
        for agent in model["agents"]:
            if agent["agent_status"] == "blocked":
                agent.update(agent_status="idle", launch_pending=False)
        for pane in model["panes"]:
            if pane.get("agent_status") == "blocked":
                pane["agent_status"] = "idle"
        model["settings"]["start_not_ready"] = False
        self.f.save_herdr(model)
        before = self.mark()
        adopted = self.f.cli("reviewer", "adopt", "--pr", "1")
        self.assertEqual(sorted(adopted), [
            "delivery", "kind", "name", "observed_state", "pane_id",
            "target", "terminal_id", "workspace_id", "worktree"])
        self.assertEqual(self.closing_calls(before), [])
        self.assert_whole(first["name"], name)

    def test_the_same_head_is_refused_and_closes_nothing(self) -> None:
        self.start()
        first = self.launch()
        self.panes(first["name"], 2)
        self.f.push(SECOND)
        second = self.launch()
        self.panes(first["name"], 1)
        before = self.mark()
        self.assertEqual(self.launch(expected=4)["error"], LIVE)
        self.assertEqual(self.closing_calls(before), [])
        self.assert_whole(first["name"], second["name"])
        self.close()
        again = self.launch()
        self.assertEqual(again["name"], second["name"])
        self.assertEqual([e["name"] for e in again["closed"]],
                         [first["name"]])
        self.assert_whole(second["name"])


class GitHubLaunchClosesTests(LaunchClosesContract, unittest.TestCase):
    pass


class ForgejoLaunchClosesTests(LaunchClosesContract, unittest.TestCase):
    fixture = ForgejoFixture


if __name__ == "__main__":
    unittest.main()
