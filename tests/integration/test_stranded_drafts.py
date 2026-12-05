"""Verdict rules that count the drafts `review post` submits (#187).

On the fake GitHub, whose ``prepare_review`` submits the Reviewer's pending
reviews as comments before it publishes, ``review post`` checks the §7.3
verdict rules against the pull request as it will be once those drafts are
submitted, ordered after every record of its read. When only the drafts make
the new review invalid, it refuses before any write and names them.
"""

from __future__ import annotations

import unittest

from tests.forge_support import REVIEW, ForgeFixture, finding

APPROVAL = (
    "error: approval requires all earlier blocking findings settled and no"
    " new blocking finding"
)
CHANGES = (
    "error: changes_requested requires a blocking finding or NOT FIXED"
    " during this pass"
)
COUNTED = (
    "; counting the stranded drafts this post would submit first: review"
    " IDs 50"
)
UNSUPPORTED = "error: --discard-draft is not supported on this forge"
BLOCKING = "REV-1 [blocking] Draft"
# A second head; the fixture's first head holds "value = 1".
FIX = "value = 10\nsecond = 2\nthird = 3\n"


def strand(
    f: ForgeFixture, head: str, verdict: str = "needs_human",
    findings: str = "none", *, author: str = "reviewer",
    header_head: str | None = None, tagged: bool = True,
) -> None:
    """Give the fake GitHub a pending review, review 50, at ``head``."""
    body = REVIEW.replace("## Findings\n\nnone", "## Findings\n\n" + findings)
    if tagged:
        body = (
            f"AGENT_SQUAD/0.5.0 REVIEW pr=1 head={header_head or head}"
            f" base={f.base} verdict={verdict}\n\n{body}"
        )
    model = f.read_model()
    model["prs"]["1"]["reviews"].append({
        "id": 50, "user": {"login": author}, "commit_id": head,
        "state": "PENDING", "submitted_at": None, "body": body,
    })
    f.save_model(model)


def draft_state(f: ForgeFixture) -> str:
    """The fake GitHub's state of review 50."""
    return next(r["state"] for r in f.read_model()["prs"]["1"]["reviews"]
                if r["id"] == 50)


def writes(f: ForgeFixture, start: int = 0) -> list[list[str]]:
    """The arguments of each forge write after the first ``start`` calls."""
    found = []
    for call in f.read_model()["calls"][start:]:
        arguments = call["arguments"]
        if arguments[0] != "api":
            continue
        method = arguments[arguments.index("--method") + 1]
        query = (
            arguments[1] == "graphql"
            and call["body"]["query"].startswith("query ")
        )
        if method != "GET" and not query:
            found.append(arguments)
    return found


class StrandedDraftTests(unittest.TestCase):
    def fresh(self) -> tuple[ForgeFixture, str]:
        """A fake GitHub with a pull request; and its head."""
        f = ForgeFixture()
        self.addCleanup(f.close)
        f.initialize()
        head = f.candidate()
        f.create_pr()
        return f, head

    def refused(self, f: ForgeFixture, verdict: str, expected: int,
                threads: list[dict] | None = None,
                discard_draft: int | None = None) -> str:
        """Run a ``review post`` that must change nothing; its message."""
        before = f.status()
        start = len(f.read_model()["calls"])
        error = f.review(verdict, threads, expected=expected,
                         discard_draft=discard_draft)["error"]
        self.assertEqual(writes(f, start), [])
        self.assertEqual(f.status(), before)
        return error

    def test_an_approval_a_blocking_draft_makes_invalid_is_refused(
        self,
    ) -> None:
        for earlier in (False, True):
            with self.subTest(draft_at_an_earlier_head=earlier):
                f, head = self.fresh()
                if earlier:
                    f.push(FIX)
                strand(f, head, "changes_requested", BLOCKING)
                self.assertEqual(self.refused(f, "approved", 4),
                                 APPROVAL + COUNTED)
                self.assertEqual(draft_state(f), "PENDING")
                self.assertEqual(f.status()["reviews"], [])
                # GitHub refuses --discard-draft before it would submit the
                # draft, so that refusal stands (REV-1).
                self.assertEqual(
                    self.refused(f, "approved", 1, discard_draft=50),
                    UNSUPPORTED)
                self.assertEqual(draft_state(f), "PENDING")

    def test_changes_requested_after_not_fixed_and_a_draft_is_refused(
        self,
    ) -> None:
        # Once submitted, the draft is the latest review, so the NOT FIXED
        # verification before it is no longer in this pass.
        f, _ = self.fresh()
        first = f.review("changes_requested", [finding()])["review_id"]
        fixed = f.push(FIX)
        f.reply("REV-1", "Fixed.", disposition="fixed", sha=fixed)
        f.reply("REV-1", "Still wrong.", verification="not-fixed")
        strand(f, fixed)
        self.assertEqual(self.refused(f, "changes_requested", 1),
                         CHANGES + COUNTED)
        self.assertEqual(
            self.refused(f, "changes_requested", 1, discard_draft=50),
            UNSUPPORTED)
        self.assertEqual(draft_state(f), "PENDING")
        model = f.read_model()
        model["prs"]["1"]["reviews"] = [
            r for r in model["prs"]["1"]["reviews"] if r["id"] != 50]
        f.save_model(model)
        posted = f.review("changes_requested")["review_id"]
        self.assertEqual(
            [(r["id"], r["verdict"]) for r in f.status()["reviews"]],
            [(first, "changes_requested"), (posted, "changes_requested")])

    def test_an_approval_after_a_draft_that_does_not_count_is_posted(
        self,
    ) -> None:
        def earlier_finding(f: ForgeFixture, head: str) -> str:
            # REV-1 of review 1, settled, listed again by the draft.
            f.review("changes_requested", [finding()])
            fixed = f.push(FIX)
            f.reply("REV-1", "Fixed.", disposition="fixed", sha=fixed)
            f.reply("REV-1", "Checked.", verification="fixed")
            strand(f, fixed, "changes_requested", BLOCKING)
            return fixed

        def other_head(f: ForgeFixture, head: str) -> str:
            second = f.push(FIX)
            strand(f, second, "changes_requested", BLOCKING,
                   header_head=head)
            return second

        cases = {
            "tagged draft without findings":
                lambda f, head: strand(f, head),
            "untagged draft": lambda f, head: strand(
                f, head, findings=BLOCKING, tagged=False),
            "another account's tagged draft": lambda f, head: strand(
                f, head, "changes_requested", BLOCKING, author="other"),
            "header names another head than its commit": other_head,
            "lists a finding ID an earlier review lists": earlier_finding,
        }
        for name, arrange in cases.items():
            with self.subTest(name):
                f, head = self.fresh()
                arrange(f, head)
                start = len(f.read_model()["calls"])
                posted = f.review("approved")["review_id"]
                state = f.status()
                self.assertEqual(
                    (state["reviews"][-1]["id"],
                     state["reviews"][-1]["verdict"]), (posted, "approved"))
                self.assertTrue(state["approval"]["approved"])
                # Only the valid tagged draft counts, before the approval.
                counted = name == "tagged draft without findings"
                self.assertEqual(
                    [r["id"] for r in state["reviews"]][-2:] == [50, posted],
                    counted)
                self.assertEqual(
                    50 in [r["id"] for r in state["reviews"]], counted)
                own = name != "another account's tagged draft"
                self.assertEqual(draft_state(f),
                                 "COMMENTED" if own else "PENDING")
                paths = [arguments[1] for arguments in writes(f, start)]
                submitted = [p.endswith("/reviews/50/events") for p in paths]
                self.assertEqual(submitted.count(True), int(own))
                review = paths.index(next(
                    p for p in paths if p.endswith("/pulls/1/reviews")))
                self.assertEqual(submitted[:review], [own] if own else [])

    def test_a_refusal_the_drafts_do_not_cause_keeps_its_message(
        self,
    ) -> None:
        f, _ = self.fresh()
        self.assertEqual(self.refused(f, "changes_requested", 1), CHANGES)
        f.review("changes_requested", [finding()])
        self.assertEqual(self.refused(f, "approved", 4), APPROVAL)
        # With a blocking draft pending, each rule fails on the read too.
        f, head = self.fresh()
        strand(f, head, "changes_requested", BLOCKING)
        self.assertEqual(self.refused(f, "approved", 4, [finding()]),
                         APPROVAL)
        self.assertEqual(self.refused(f, "changes_requested", 1), CHANGES)
        self.assertEqual(draft_state(f), "PENDING")

    def test_a_deferred_finding_in_a_draft_requires_the_hold(self) -> None:
        # The draft's deferred finding is visible only once submitted, so
        # only the projected read requires the hold (#197).
        f, head = self.fresh()
        entry = (
            "[REV-1][optional][spec] Draft\n\n"
            "Deferred by the closing pass.\n\nOutside the fixes."
        )
        strand(f, head, "approved", "REV-1 [optional] Draft")
        model = f.read_model()
        draft = next(r for r in model["prs"]["1"]["reviews"]
                     if r["id"] == 50)
        draft["body"] += "\n\n## Unanchored findings\n\n" + entry + "\n"
        f.save_model(model)
        self.assertEqual(f.status()["findings"], [])
        self.assertEqual(
            self.refused(f, "approved", 4),
            "error: a review needs --merge-hold while a deferred finding is"
            " not verified as fixed; deferred findings are not verified as"
            " fixed: REV-1" + COUNTED)
        self.assertEqual(draft_state(f), "PENDING")
        posted = f.review(
            "approved",
            sections={"merge-hold": "Item 6: REV-1 is deferred."},
        )["review_id"]
        state = f.status()
        self.assertEqual(draft_state(f), "COMMENTED")
        self.assertEqual([r["id"] for r in state["reviews"]], [50, posted])
        self.assertEqual(
            [(x["finding"], x["deferred"]) for x in state["findings"]],
            [("REV-1", True)])
        self.assertIsNotNone(state["merge_hold"])


if __name__ == "__main__":
    unittest.main()
