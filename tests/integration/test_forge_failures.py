"""A forge call that ends without an HTTP status or with a 5xx status
names the forge and the call (#180), on each fake through the CLI."""

from __future__ import annotations

import unittest
from unittest.mock import patch

from tests._support import assert_parts_in_order
from tests.forge_support import ForgeFixture, ForgejoFixture, finding

from agent_squad.forge import FAILURE_ADVICE, ForgeUnavailable
from agent_squad.github import GitHub
from agent_squad.initialization import load_initialized_repository

LOST = "unexpected end of JSON input"
REPLY = "The cited code already handles this case."


class GitHubForgeFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = ForgeFixture()
        self.addCleanup(self.f.close)
        self.f.initialize()
        self.f.candidate()
        self.f.create_pr()
        self.f.review("changes_requested", [
            finding(), finding("optional", "Optional finding", line=3)])
        model = self.f.read_model()
        root = next(c["id"] for c in model["prs"]["1"]["comments"]
                    if c["in_reply_to_id"] is None
                    and c["body"].startswith("[REV-1]"))
        self.replies = f"/repos/MagiLand/trial/pulls/1/comments/{root}/replies"

    def reply(self) -> str:
        return self.f.reply(
            "REV-1", REPLY, disposition="rejected", expected=1)["error"]

    def calls_to(self, endpoint: str, start: int) -> list[dict]:
        return [c for c in self.f.read_model()["calls"][start:]
                if c["arguments"][1:2] == [endpoint]]

    def test_write_without_status_names_the_call_and_is_sent_once(self):
        f = self.f
        f.settings(call_failures={f"POST {self.replies}": LOST})
        before = f.read_model()
        error = self.reply()
        assert_parts_in_order(self, error, (
            "error: GitHub", "POST", self.replies, "a write",
            "without an HTTP status", LOST, FAILURE_ADVICE,
        ))
        self.assertEqual(len(error.splitlines()), 1)
        # Sent once and never repeated; the fake wrote nothing.
        self.assertEqual(
            len(self.calls_to(self.replies, len(before["calls"]))), 1)
        self.assertEqual(f.read_model()["prs"], before["prs"])

    def test_read_without_status_names_the_graphql_query(self) -> None:
        f = self.f
        f.settings(call_failures={"graphql SquadSnapshot": LOST})
        start = len(f.read_model()["calls"])
        error = self.reply()
        assert_parts_in_order(self, error, (
            "error: GitHub", "GraphQL query SquadSnapshot", "a read",
            "without an HTTP status", LOST, FAILURE_ADVICE,
        ))
        self.assertEqual(self.calls_to(self.replies, start), [])

    def test_5xx_answer_names_its_status(self) -> None:
        f = self.f
        f.settings(call_failures={f"POST {self.replies}": "gh: HTTP 502"})
        assert_parts_in_order(self, self.reply(), (
            "error: GitHub", "POST", self.replies, "a write", "HTTP 502",
            "gh: HTTP 502", FAILURE_ADVICE,
        ))

    def test_status_is_kept_on_the_error(self) -> None:
        f = self.f
        for text, status in ((LOST, None), ("gh: HTTP 502", 502),
                             ("gh: Service Unavailable (HTTP 503)", 503)):
            with self.subTest(text=text):
                f.settings(call_failures={f"POST {self.replies}": text})
                with patch.dict("os.environ", f.env, clear=True):
                    forge = GitHub(
                        load_initialized_repository(f.worktree),
                        "implementer",
                    )
                    with self.assertRaises(ForgeUnavailable) as caught:
                        forge.api(self.replies, method="POST",
                                  body={"body": "x"})
                self.assertEqual(caught.exception.status, status)

    def test_token_in_the_forge_text_is_redacted(self) -> None:
        f = self.f
        f.settings(call_failures={
            f"POST {self.replies}": "Post failed for fake-token-developer",
        })
        error = self.reply()
        self.assertNotIn("fake-token-developer", error)
        assert_parts_in_order(self, error, (
            "error: GitHub", "a write", "Post failed for [redacted]",
            FAILURE_ADVICE,
        ))

    def test_4xx_answer_keeps_its_message(self) -> None:
        self.f.settings(call_failures={
            f"POST {self.replies}": "gh: Not Found (HTTP 404)",
        })
        self.assertEqual(self.reply(), "error: gh: Not Found (HTTP 404)")

    def test_graphql_errors_keep_their_message(self) -> None:
        f = self.f
        refused = f.cli("status", "--pr", "99", expected=1)
        self.assertEqual(
            refused["error"], "error: gh: Could not resolve to a"
            " PullRequest with the number of 99.")
        f.settings(resolve_errors=True)
        refused = f.cli("thread", "resolve", "--as", "reviewer", "--pr",
                        "1", "--finding", "REV-2", expected=1)
        self.assertEqual(
            refused["error"],
            "error: gh: Resource not accessible by integration")


class ForgejoForgeFailureTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = ForgejoFixture()
        self.addCleanup(self.f.close)
        self.f.initialize()
        self.f.candidate()
        self.f.create_pr()
        self.f.review("changes_requested", [finding()])
        review = self.f.read_model()["prs"]["1"]["reviews"][-1]["id"]
        self.replies = (
            f"/repos/MagiLand/trial/pulls/1/reviews/{review}/comments")

    def reply(self, failure: object) -> str:
        self.f.settings(call_failures={f"POST {self.replies}": failure})
        return self.f.reply(
            "REV-1", REPLY, disposition="rejected", expected=1)["error"]

    def posts(self, start: int) -> list[dict]:
        return [c for c in self.f.read_model()["calls"][start:]
                if c["method"] == "POST" and c["path"].endswith(self.replies)]

    def test_dropped_connection_names_the_call_and_is_sent_once(self):
        f = self.f
        before = f.read_model()
        error = self.reply("drop")
        assert_parts_in_order(self, error, (
            "error: Forgejo", "POST", self.replies, "a write",
            "without an HTTP status", "request failed or timed out",
            FAILURE_ADVICE,
        ))
        self.assertEqual(len(self.posts(len(before["calls"]))), 1)
        self.assertEqual(f.read_model()["prs"], before["prs"])

    def test_503_with_a_message_names_status_and_message(self) -> None:
        start = len(self.f.read_model()["calls"])
        error = self.reply({"status": 503, "message": "Service Unavailable"})
        assert_parts_in_order(self, error, (
            "error: Forgejo", "POST", self.replies, "a write", "HTTP 503",
            "Service Unavailable", FAILURE_ADVICE,
        ))
        self.assertEqual(len(self.posts(start)), 1)

    def test_5xx_without_a_message_has_no_text_part(self) -> None:
        error = self.reply({"status": 502})
        assert_parts_in_order(self, error, (
            "error: Forgejo", "POST", self.replies, "a write", "HTTP 502",
            FAILURE_ADVICE,
        ))
        self.assertNotIn("HTTP 502:", error)

    def test_4xx_answer_keeps_its_message(self) -> None:
        self.assertEqual(
            self.reply({"status": 404, "message": "Not Found"}),
            "error: Not Found")
        self.assertEqual(self.reply({"status": 422}), "error: HTTP 422")


if __name__ == "__main__":
    unittest.main()
