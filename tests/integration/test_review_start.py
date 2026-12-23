"""The configuration field `review_start` and an early start (#235).

Every check runs through the CLI on both fake forges, and `reviewer launch`
with the fake Herdr.
"""

import json
import sys
import unittest

from tests.forge_support import ForgeFixture, ForgejoFixture
from tests.integration.test_ci_checks import check_run, forgejo_status

ABSENT = object()


class ReviewStartContract:
    fixture: type = ForgeFixture

    def setUp(self) -> None:
        self.f = self.fixture()
        self.addCleanup(self.f.close)
        self.f.initialize()
        self.path = self.f.repo / ".agent-squad/config.json"

    def configure(self, value: object) -> None:
        """Set review_start, or remove it for ABSENT."""
        config = json.loads(self.path.read_text())
        config.pop("review_start", None)
        if value is not ABSENT:
            config["review_start"] = value
        self.path.write_text(json.dumps(config))

    def open_pr(self) -> None:
        self.head = self.f.candidate()
        self.f.create_pr()

    def seed(self, summary: str) -> None:
        """Give the PR's head one check with the result ``summary``."""
        model = self.f.read_model()
        model.setdefault("checks", {})[self.head] = self.check(summary)
        self.f.save_model(model)

    def check(self, summary: str) -> object:
        raise NotImplementedError

    def test_a_wrong_value_is_refused_with_the_two_values(self) -> None:
        for value in ("sometimes", "", None, 1, True):
            with self.subTest(value=value):
                self.configure(value)
                result = self.f.run([sys.executable, "-m", "agent_squad",
                                     "issue", "view", "--issue", "1"])
                self.assertEqual(
                    (result.returncode, result.stdout, result.stderr),
                    (1, "", "error: review_start must be checks_passed or "
                            "checks_not_failed; run agent-squad init\n"))

    def test_init_leaves_a_configured_value_alone(self) -> None:
        self.assertNotIn("review_start", json.loads(self.path.read_text()))
        for value in ("checks_passed", "checks_not_failed"):
            with self.subTest(value=value):
                self.configure(value)
                before = self.path.read_text()
                again = self.f.cli(
                    "init", "--implementer-account", "developer",
                    "--reviewer-account", "reviewer")
                self.assertFalse(again["created"])
                self.assertEqual(self.path.read_text(), before)

    def test_status_reports_the_value_and_reads_it_nowhere_else(self) -> None:
        self.open_pr()
        for reviewed in (False, True):
            if reviewed:
                self.f.review("approved")
            for summary in ("pending", "failed"):
                self.seed(summary)
                states = []
                for value, reported in (
                    (ABSENT, "checks_passed"),
                    ("checks_passed", "checks_passed"),
                    ("checks_not_failed", "checks_not_failed"),
                ):
                    with self.subTest(reviewed=reviewed, summary=summary,
                                      value=value):
                        self.configure(value)
                        state = self.f.status()
                        self.assertEqual(state.pop("review_start"), reported)
                        self.assertEqual(state["ci"]["summary"], summary)
                        self.assertEqual(
                            state["next_action"],
                            "approved" if reviewed else "launch_review")
                        states.append(state)
                # Not only the next action, the gates and the approval: every
                # other key is the same with each value.
                self.assertEqual(states[1:], states[:1] * 2)

    def test_an_early_start_keeps_its_approval_when_checks_pass(self) -> None:
        self.open_pr()
        self.configure("checks_not_failed")
        self.seed("pending")
        self.f.cli("reviewer", "launch", "--pr", "1")
        self.f.review("approved")
        for summary in ("pending", "passed"):
            with self.subTest(summary=summary):
                self.seed(summary)
                state = self.f.status()
                self.assertEqual(state["ci"]["summary"], summary)
                self.assertEqual(state["ci"]["head"], self.head)
                self.assertTrue(state["approval"]["approved"])
                self.assertEqual(state["next_action"], "approved")
                self.assertEqual(state["budget"]["used"], 1)


class GitHubReviewStartTests(ReviewStartContract, unittest.TestCase):
    def check(self, summary: str) -> object:
        row = {
            "passed": check_run("test"),
            "failed": check_run("test", "failure"),
            "pending": check_run("test", None, status="in_progress"),
        }[summary]
        return {"check_runs": [row]}


class ForgejoReviewStartTests(ReviewStartContract, unittest.TestCase):
    fixture = ForgejoFixture

    def check(self, summary: str) -> object:
        state = {"passed": "success", "failed": "failure",
                 "pending": "pending"}[summary]
        return [forgejo_status("Tests / unit (pull_request)", state)]


if __name__ == "__main__":
    unittest.main()
