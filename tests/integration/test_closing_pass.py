"""The closing pass and its deferred findings (#197).

Every check runs against both fake forges with real Git and the CLI.
"""

import json
from pathlib import Path
import sys
import unittest

from tests.forge_support import (
    FINDING_BODY, ForgeFixture, ForgejoFixture, TASK, finding, is_write,
)
from agent_squad.conventions import DEFERRED_LINE

GENERAL = ("--finding", "none")
FOLLOW = ("--recommendation", "followed")
HOLD = {"merge-hold": "Item 6: REV-4 is deferred to a follow-up issue."}
QUOTE = "> Developer: finish it with a closing pass."
HEADER = "AGENT_SQUAD/0.5.0 DECISION finding="
# Characters str.splitlines() ends a line at, besides LF.
SEPARATORS = "\x0b\x0c\r\x1c\x1d\x1e\x85\u2028\u2029"


def record(kind: str, recommendation: str = "followed") -> str:
    return f"Decision record: kind={kind} recommendation={recommendation}"


def deferred(title: str = "Deferred finding", line: int = 1) -> dict:
    return {**finding("optional", title, line=line), "deferred": True}


def root_text(fid: str, entry: dict) -> str:
    """The root comment review post writes for a deferred entry."""
    return (
        f'[{fid}][optional][{entry["category"]}] {entry["title"]}\n\n'
        f"{DEFERRED_LINE}\n\n{entry['body']}"
    )


class ClosingPassTests(unittest.TestCase):
    def each_fake(self, check) -> None:
        for fixture in (ForgeFixture, ForgejoFixture):
            with self.subTest(forge=fixture.__name__):
                f = fixture()
                self.addCleanup(f.close)
                f.initialize()
                f.candidate()
                f.create_pr()
                check(f)

    # Helpers -------------------------------------------------------------

    def head(self, f: ForgeFixture) -> str:
        return f.git("rev-parse", "HEAD", cwd=f.worktree)

    def post(self, f: ForgeFixture, *options: str, body: str = QUOTE,
             expected: int = 0) -> dict:
        return f.cli(
            "decision", "post", "--as", "implementer", "--pr", "1",
            *options, "--body", f.write("decision.md", body),
            expected=expected,
        )

    def stop(self, f: ForgeFixture, reason: str = "budget") -> None:
        f.cli(
            "stop", "post", "--as", "reviewer", "--pr", "1",
            "--head", self.head(f), "--reason", reason,
            "--body", f.write("stop.md", "Scripted stop."),
        )

    def settle(self, f: ForgeFixture, fid: str) -> None:
        """Reject a finding and accept the rejection."""
        f.reply(fid, "Scripted rejection.", disposition="rejected")
        f.reply(fid, "Scripted check.", verification="rejection-accepted")

    def budget_stop(self, f: ForgeFixture) -> None:
        """Three changes_requested reviews, then a budget stop.

        REV-1 and REV-2 are settled; REV-3 stays open, as after the review
        that used up the budget.
        """
        for line, fid in ((1, "REV-1"), (2, "REV-2"), (3, "REV-3")):
            f.review("changes_requested", [finding(line=line)])
            if fid != "REV-3":
                self.settle(f, fid)
        self.stop(f)
        state = f.status()
        self.assertEqual(state["next_action"], "stopped")
        self.assertEqual(state["budget"]["used"], 3)

    def closing_pass(self, f: ForgeFixture, budget: int) -> dict:
        return self.post(f, *GENERAL, "--kind", "closing-pass",
                         "--budget", str(budget), *FOLLOW)

    def calls(self, f: ForgeFixture) -> int:
        return len(f.read_model()["calls"])

    def refused(self, f: ForgeFixture, run, message: str, code: int,
                *, no_call: bool = False) -> dict:
        """A refusal without a forge write, or without any forge call."""
        before = f.read_model()
        error = run(code)
        self.assertIn(message, error["error"])
        after = f.read_model()
        added = after["calls"][len(before["calls"]):]
        self.assertEqual([c for c in added if is_write(c)], [])
        if no_call:
            self.assertEqual(added, [])
        self.assertEqual(after["prs"], before["prs"])
        return error

    def finding_of(self, state: dict, fid: str) -> dict:
        return next(f for f in state["findings"] if f["finding"] == fid)

    # 1. Recording the choice ---------------------------------------------

    def test_a_closing_pass_continues_a_budget_stop(self) -> None:
        self.each_fake(self.check_recorded)

    def check_recorded(self, f: ForgeFixture) -> None:
        self.budget_stop(f)
        self.assertIsNone(f.status()["closing_pass"])
        posted = self.closing_pass(f, 5)
        conversation = f.read_model()["prs"]["1"]["conversation"]
        self.assertEqual(conversation[-1]["body"], (
            f"{HEADER}none budget=5\n\n{record('closing-pass')}\n\n{QUOTE}"))
        state = f.status()
        decision = state["decisions"][-1]
        self.assertEqual(decision["id"], posted["decision"]["id"])
        self.assertEqual((decision["kind"], decision["recommendation"]),
                         ("closing-pass", "followed"))
        self.assertEqual(state["general_decisions"][-1]["id"],
                         decision["id"])
        self.assertEqual(state["closing_pass"], {
            key: decision[key] for key in ("id", "author", "created_at")})
        self.assertFalse(state["gates"]["stopped"])
        self.assertNotEqual(state["next_action"], "stopped")
        self.assertEqual(state["budget"]["effective"], 5)
        self.assertEqual(state["budget"]["remaining"], 2)
        self.assertEqual(state["diagnostics"], [])
        # The human-readable output names the closing pass.
        text = f.run(
            [sys.executable, "-m", "agent_squad", "status", "--pr", "1"],
            cwd=f.worktree,
        ).stdout
        self.assertIn(
            f'Closing pass in force: decision {decision["id"]} by'
            f' {decision["author"]} at {decision["created_at"]}', text)

    def test_a_closing_pass_gives_the_gates_of_a_continuation(self) -> None:
        self.each_fake(self.check_same_gates)

    def check_same_gates(self, f: ForgeFixture) -> None:
        self.budget_stop(f)
        self.closing_pass(f, 5)
        closing = f.status()
        # The same PR and budget with the record line of a continuation.
        model = f.read_model()
        row = model["prs"]["1"]["conversation"][-1]
        row["body"] = row["body"].replace(
            record("closing-pass"), record("continuation"))
        f.save_model(model)
        continued = f.status()
        self.assertEqual(continued["decisions"][-1]["kind"], "continuation")
        self.assertIsNone(continued["closing_pass"])
        for key in ("next_action", "reasons", "gates", "budget", "approval",
                    "merge_hold", "merge_instruction"):
            with self.subTest(key=key):
                self.assertEqual(closing[key], continued[key])

    def test_each_closing_pass_refusal(self) -> None:
        self.each_fake(self.check_refusals)

    def check_refusals(self, f: ForgeFixture) -> None:
        f.review("changes_requested", [finding()])
        task = ("--task", f.write("amended.md", TASK))
        for options, message in (
            ((*GENERAL, "--kind", "closing-pass", *FOLLOW),
             "kind closing-pass requires budget= (--budget)"),
            ((*GENERAL, "--kind", "closing-pass", "--budget", "5", *task,
              *FOLLOW),
             "a Task amendment is kind task-amendment, not closing-pass"),
            (("--finding", "REV-1", "--kind", "closing-pass", "--budget",
              "5", *FOLLOW),
             "a decision on REV-1 is kind finding, not closing-pass"),
        ):
            with self.subTest(options=options):
                self.refused(
                    f, lambda code: self.post(f, *options, expected=code),
                    message, 1, no_call=True)
        closing = (*GENERAL, "--kind", "closing-pass", "--budget", "5",
                   *FOLLOW)
        self.refused(f, lambda code: self.post(f, *closing, expected=code),
                     "the PR is not stopped", 4)
        self.stop(f, "judgement")
        self.refused(f, lambda code: self.post(f, *closing, expected=code),
                     "the latest STOPPED has reason=judgement", 4)
        self.post(f, *GENERAL, "--kind", "continuation", *FOLLOW)
        # A continuation lifts the stop; a closing pass needs a stop again.
        self.refused(f, lambda code: self.post(f, *closing, expected=code),
                     "the PR is not stopped", 4)
        f.review("changes_requested", [finding(line=3)])
        f.review("changes_requested", [finding(line=1)])
        self.stop(f)
        self.assertEqual(f.status()["budget"]["used"], 3)
        low = (*GENERAL, "--kind", "closing-pass", "--budget", "3", *FOLLOW)
        self.refused(f, lambda code: self.post(f, *low, expected=code),
                     "decision budget must exceed the used review count", 4)
        self.closing_pass(f, 4)
        self.assertIsNotNone(f.status()["closing_pass"])

    def test_a_budget_stop_names_both_kinds_that_continue_it(self) -> None:
        self.each_fake(self.check_stopped_refusals)

    def check_stopped_refusals(self, f: ForgeFixture) -> None:
        f.review("changes_requested", [finding()])
        for reason, kinds in (
            ("budget", "continuation or closing-pass"),
            ("judgement", "continuation"),
        ):
            self.stop(f, reason)
            for options, kind in (
                ((*GENERAL, "--kind", "budget", "--budget", "5", *FOLLOW),
                 "budget"),
                ((*GENERAL, "--kind", "answer", *FOLLOW), "answer"),
            ):
                with self.subTest(reason=reason, kind=kind):
                    error = self.refused(
                        f, lambda code: self.post(f, *options,
                                                  expected=code),
                        "the PR is stopped: the decision that continues it"
                        f" is kind {kinds}, not {kind}", 4)
                    if reason != "budget":
                        self.assertNotIn("closing-pass", error["error"])
            self.post(f, *GENERAL, "--kind", "continuation", *FOLLOW)

    def test_contradicting_closing_pass_records_are_unknown(self) -> None:
        self.each_fake(self.check_malformed)

    def check_malformed(self, f: ForgeFixture) -> None:
        f.review("changes_requested", [finding()])
        for _ in range(3):
            self.post(f, *GENERAL, "--kind", "answer", *FOLLOW)
        model = f.read_model()
        rows = model["prs"]["1"]["conversation"][-3:]
        line = record("closing-pass")
        rows[0]["body"] = f"{HEADER}none\n\n{line}\n\nNo budget."
        rows[1]["body"] = f"{HEADER}REV-1 budget=4\n\n{line}\n\nA finding."
        rows[2]["body"] = (f"{HEADER}none budget=5\n\n{line}\n\nA Task."
                           f"\n\n{TASK.strip()}")
        f.save_model(model)
        state = f.status()
        self.assertEqual(
            [(d["kind"], d["recommendation"])
             for d in state["decisions"][-3:]], [("unknown", "unknown")] * 3)
        diagnostics = [d for d in state["diagnostics"]
                       if d["kind"] == "malformed_decision_record"]
        self.assertEqual([d["id"] for d in diagnostics],
                         [row["id"] for row in rows])
        self.assertEqual([d["detail"] for d in diagnostics], [
            "kind closing-pass requires budget= (--budget)",
            "a decision on REV-1 is kind finding, not closing-pass",
            "a Task amendment is kind task-amendment, not closing-pass",
        ])
        self.assertIsNone(state["closing_pass"])

    # 2. When a closing pass is in force ----------------------------------

    def test_how_long_a_closing_pass_stays_in_force(self) -> None:
        self.each_fake(self.check_duration)

    def check_duration(self, f: ForgeFixture) -> None:
        self.assertIsNone(f.status()["closing_pass"])
        self.budget_stop(f)
        posted = self.closing_pass(f, 5)["decision"]
        expected = {key: posted[key] for key in ("id", "author",
                                                 "created_at")}

        def in_force() -> None:
            self.assertEqual(f.status()["closing_pass"], expected)

        in_force()
        f.review("changes_requested", [finding(line=2)], sections=HOLD)
        in_force()
        for options in (
            (*GENERAL, "--kind", "budget", "--budget", "7", *FOLLOW),
            (*GENERAL, "--kind", "answer", *FOLLOW),
            (*GENERAL, "--merge-instruction", "record"),
            (*GENERAL, "--merge-instruction", "withdraw"),
            (*GENERAL, "--kind", "hold-release", *FOLLOW),
            (*GENERAL, "--kind", "task-approval", *FOLLOW),
        ):
            with self.subTest(options=options):
                self.post(f, *options)
                in_force()
        # A newer stop with any reason ends it; a continuation does not
        # bring it back.
        self.stop(f, "judgement")
        self.assertIsNone(f.status()["closing_pass"])
        self.post(f, *GENERAL, "--kind", "continuation", *FOLLOW)
        self.assertIsNone(f.status()["closing_pass"])
        self.stop(f)
        posted = self.closing_pass(f, 8)["decision"]
        self.assertEqual(f.status()["closing_pass"]["id"], posted["id"])
        # A newer Task amendment ends it.
        self.post(f, *GENERAL, "--kind", "task-amendment", "--task",
                  f.write("amended.md", TASK.replace("Exercise", "Amend")),
                  "--recommendation", "changed")
        self.assertIsNone(f.status()["closing_pass"])

    # 3. Deferred findings ------------------------------------------------

    def test_a_closing_pass_review_publishes_a_deferred_finding(
        self,
    ) -> None:
        self.each_fake(self.check_deferred)

    def check_deferred(self, f: ForgeFixture) -> None:
        self.budget_stop(f)
        self.closing_pass(f, 5)
        self.settle(f, "REV-3")
        entries = [deferred(), finding("optional", "Plain", line=2)]
        f.review("approved", entries, sections=HOLD)
        state = f.status()
        roots = {
            c["body"].split("]")[0][1:]: c["body"]
            for c in f.read_model()["prs"]["1"]["comments"]
            if c.get("in_reply_to_id") is None
        }
        self.assertEqual(roots["REV-4"], root_text("REV-4", entries[0]))
        self.assertEqual(roots["REV-5"], (
            "[REV-5][optional][tests] Plain\n\n" + FINDING_BODY))
        self.assertEqual(
            [(f_["finding"], f_["deferred"]) for f_ in state["findings"]],
            [("REV-1", False), ("REV-2", False), ("REV-3", False),
             ("REV-4", True), ("REV-5", False)])
        self.assertEqual(state["reviews"][-1]["findings"], [
            {"finding": "REV-4", "severity": "optional",
             "title": "Deferred finding"},
            {"finding": "REV-5", "severity": "optional", "title": "Plain"},
        ])
        self.assertIn(
            "## Findings\n\nREV-4 [optional] Deferred finding\n"
            "REV-5 [optional] Plain\n", state["reviews"][-1]["body"])
        text = f.run(
            [sys.executable, "-m", "agent_squad", "status", "--pr", "1"],
            cwd=f.worktree,
        ).stdout
        self.assertIn("Deferred findings: REV-4\n", text)

    def test_each_deferred_entry_refusal(self) -> None:
        self.each_fake(self.check_entry_refusals)

    def check_entry_refusals(self, f: ForgeFixture) -> None:
        f.review("changes_requested", [finding()])
        for entry, message in (
            ({**deferred(), "deferred": "true"},
             "thread.deferred must be a boolean"),
            ({**deferred(), "deferred": 1},
             "thread.deferred must be a boolean"),
            ({**deferred(), "deferred": None},
             "thread.deferred must be a boolean"),
            ({**finding(), "deferred": True},
             "a deferred finding is optional"),
            ({**finding("optional"),
              "body": DEFERRED_LINE + "\n\n" + FINDING_BODY},
             f'must not open with the line "{DEFERRED_LINE}'),
            ({**deferred(), "body": "\n  **" + DEFERRED_LINE + "**\n\n"
              + FINDING_BODY}, "must not open with the line"),
            ({**finding("optional"), "body": "`Deferred by the closing"
              " pass. Really.`\n\n" + FINDING_BODY},
             "must not open with the line"),
            ({**deferred(), "body": "*\u00a0" + DEFERRED_LINE + "\n\n"
              + FINDING_BODY}, "must not open with the line"),
        ):
            with self.subTest(entry=entry):
                self.refused(
                    f, lambda code: f.review(
                        "changes_requested", [finding(line=2), entry],
                        sections=HOLD, expected=code),
                    message, 1, no_call=True)
        # Without a closing pass in force, after the PR is read.
        error = self.refused(
            f, lambda code: f.review("approved", [deferred()],
                                     sections=HOLD, expected=code),
            "a deferred finding requires a closing pass in force", 4)
        self.assertEqual(f.status()["budget"]["used"], 1)
        self.assertNotIn("--merge-hold", error["error"])

    def test_ordinary_markdown_in_a_finding_body_is_kept(self) -> None:
        self.each_fake(self.check_ordinary_markdown)

    def check_ordinary_markdown(self, f: ForgeFixture) -> None:
        # Without a closing pass, a heading and an open fence in a body are
        # published as before, inline and body first.
        body = (FINDING_BODY + "\n\n## Technical detail\n\nMore.\n\n"
                "```python\nvalue = 1")
        entry = {**finding(), "body": body}
        f.review("changes_requested", [entry])
        state = f.status()
        self.assertEqual(len(state["reviews"]), 1)
        item = self.finding_of(state, "REV-1")
        self.assertTrue(item["root"]["body"].endswith(body))
        self.assertFalse(item["deferred"])
        fixed = f.push("value = 10\nsecond = 2\nthird = 3\n")
        f.reply("REV-1", "Fixed.", disposition="fixed", sha=fixed)
        f.settings(reject_batch=True, fail_roots=["REV-2"])
        later = {**finding(line=2), "body": body}
        f.review("changes_requested", [later], expected=1)
        f.settings(fail_roots=[])
        state = f.status()
        self.assertEqual(len(state["reviews"]), 2)
        item = self.finding_of(state, "REV-2")
        self.assertIsNone(item["root"])
        self.assertTrue(item["unanchored_body"].endswith(body))

    def test_roots_posted_after_body_first_keep_their_text(self) -> None:
        self.each_fake(self.check_read_back)

    def check_read_back(self, f: ForgeFixture) -> None:
        # review post posts each root from the entry it reads back after
        # publishing the body, with the root text unchanged (REV-1 of
        # PR #204).
        second = {**finding("optional", "Second", line=2), "body": (
            FINDING_BODY + "\n\nLine" + "".join(
                f" a{c}b" for c in SEPARATORS))}
        first = {**finding(line=1), "body": (
            FINDING_BODY + "\n\n```text\n[REV-2][optional][tests] Second"
            "\n```\n\nProse after the quotation.")}
        f.settings(reject_batch=True)
        f.review("changes_requested", [first, second])
        roots = {
            c["body"].split("]")[0][1:]: c["body"]
            for c in f.read_model()["prs"]["1"]["comments"]
            if c.get("in_reply_to_id") is None
        }
        self.assertEqual(roots, {
            "REV-1": "[REV-1][blocking][tests] Fixture finding\n\n"
            + first["body"],
            "REV-2": "[REV-2][optional][tests] Second\n\n" + second["body"],
        })
        state = f.status()
        self.assertEqual([x["root"]["body"] for x in state["findings"]],
                         [roots["REV-1"], roots["REV-2"]])

    def test_recovered_roots_match_their_entries(self) -> None:
        self.each_fake(self.check_recovery)

    def check_recovery(self, f: ForgeFixture) -> None:
        # Carriage returns before a line feed, which the forge adapters
        # read as one line feed, never make a recovered root differ from
        # its entry; a quoted finding line reserves no ID (REV-1 of
        # PR #204).
        first = {**finding(line=1), "body": (
            FINDING_BODY + "\r\n\r\nOne.\r\r\nTwo.\r\r\r\n\r\n## Example"
            "\n\n[REV-199][optional][tests] Quoted\n\nThree.")}
        second = {**finding("optional", "Second", line=2), "body": (
            FINDING_BODY + "\n\nFour.\r\r\nFive.")}
        entries = [first, second]
        f.settings(reject_batch=True, fail_roots=["REV-1", "REV-2"])
        f.review("changes_requested", entries, expected=1)
        f.settings(fail_roots=[])
        expected = {
            "REV-1": "[REV-1][blocking][tests] Fixture finding\n\n"
            + FINDING_BODY + "\n\nOne.\nTwo.\n\n## Example\n\n"
            "[REV-199][optional][tests] Quoted\n\nThree.",
            "REV-2": "[REV-2][optional][tests] Second\n\n"
            + FINDING_BODY + "\n\nFour.\nFive.",
        }
        state = f.status()
        self.assertEqual(
            {x["finding"]: x["unanchored_body"] for x in state["findings"]},
            expected)
        f.cli("thread", "open", "--as", "implementer", "--pr", "1",
              "--finding", "REV-1", "--path", "example.py", "--line", "1")
        f.review("changes_requested", entries,
                 resume=state["reviews"][-1]["id"])
        state = f.status()
        self.assertEqual(
            {x["finding"]: x["root"]["body"] for x in state["findings"]},
            expected)
        self.assertNotIn("unauthorized", json.dumps(state["diagnostics"]))
        fixed = f.push("value = 10\nsecond = 2\nthird = 3\n")
        f.reply("REV-1", "Fixed.", disposition="fixed", sha=fixed)
        f.reply("REV-2", "Polish.", disposition="rejected", not_pursued=True)
        f.review("changes_requested", [finding(line=2)])
        self.assertEqual(
            [x["finding"] for x in f.status()["findings"]],
            ["REV-1", "REV-2", "REV-3"])

    def test_a_body_first_deferred_finding_keeps_its_line(self) -> None:
        self.each_fake(self.check_body_first)

    def check_body_first(self, f: ForgeFixture) -> None:
        self.budget_stop(f)
        self.closing_pass(f, 5)
        self.settle(f, "REV-3")
        # A fence left open, a heading, fenced quotations of finding lines,
        # and prose after them stay in their entries (REV-1 of PR #204).
        # An earlier review's finding line, quoted, is not an entry start.
        earlier = self.finding_of(f.status(), "REV-1")["root"]["body"]
        first = {**deferred("First", line=1), "body": (
            FINDING_BODY + "\n\n```text\n" + earlier.partition("\n")[0]
            + "\n```\n\nProse after the quotation.\n\n```\nleft open")}
        second = {**deferred("Second", line=2), "body": (
            FINDING_BODY + "\n\n## Merge hold\n\nNot a section.\n\n"
            "```text\n" + root_text("REV-4", first).partition("\n")[0]
            + "\n```\n\nProse after the example.\n\nLine"
            + "".join(f" a{c}b" for c in SEPARATORS))}
        # A fenced quotation of a later finding's line, too.
        first["body"] += (
            "\n\n```text\n" + root_text("REV-5", second).partition("\n")[0]
            + "\n```\n\nLast prose.")
        entries = [first, second]
        f.settings(reject_batch=True, fail_roots=["REV-4", "REV-5"])
        f.review("approved", entries, sections=HOLD, expected=1)
        f.settings(fail_roots=[])
        state = f.status()
        review = state["reviews"][-1]
        self.assertEqual(review["verdict"], "approved")
        self.assertEqual(state["merge_hold"]["text"], HOLD["merge-hold"])
        self.assertEqual(
            [x["unanchored_body"] for x in state["findings"][-2:]],
            [root_text("REV-4", first), root_text("REV-5", second)])
        self.assertTrue(review["body"].endswith(
            "## Unanchored findings\n\n"
            "<!-- agent-squad entry=REV-4 key=1 -->\n"
            + root_text("REV-4", entries[0])
            + "\n\n<!-- agent-squad entry=REV-5 key=1 -->\n"
            + root_text("REV-5", entries[1])
            + "\n\n<!-- agent-squad end key=1 -->"))
        for fid in ("REV-4", "REV-5"):
            item = self.finding_of(state, fid)
            self.assertIsNone(item["root"])
            self.assertTrue(item["deferred"])
        f.cli("thread", "open", "--as", "implementer", "--pr", "1",
              "--finding", "REV-4", "--path", "example.py", "--line", "1")
        f.review("approved", entries, sections=HOLD, resume=review["id"])
        state = f.status()
        roots = {
            c["body"].split("]")[0][1:]: c["body"]
            for c in f.read_model()["prs"]["1"]["comments"]
            if c.get("in_reply_to_id") is None
        }
        for fid, entry in (("REV-4", entries[0]), ("REV-5", entries[1])):
            with self.subTest(fid=fid):
                self.assertEqual(roots[fid], root_text(fid, entry))
                item = self.finding_of(state, fid)
                self.assertIsNotNone(item["root"])
                self.assertTrue(item["deferred"])
        self.assertEqual(state["budget"]["used"], 4)

    def test_a_comment_recovered_before_markers_stays_associated(
        self,
    ) -> None:
        self.each_fake(self.check_upgrade)

    def check_upgrade(self, f: ForgeFixture) -> None:
        # A section that 0.9.0 wrote has no entry markers. It is read as
        # 0.9.0 read it, so the root 0.9.0 copied from it, here cut short
        # at a quoted finding line and with U+2028 as a line feed, and its
        # reply stay with the finding (REV-1 of PR #204).
        first = {**finding(line=1), "body": (
            FINDING_BODY + "\n\nOne\u2028two.\n\n```text\n"
            "[REV-9][optional][tests] Quoted\n```\n\nProse after it.")}
        second = {**finding(title="Second finding", line=2)}
        f.settings(reject_batch=True, fail_roots=["REV-1", "REV-2"])
        f.review("changes_requested", [first, second], expected=1)
        f.settings(fail_roots=[])
        model = f.read_model()
        review = model["prs"]["1"]["reviews"][-1]
        roots = [
            f'[{fid}][blocking][tests] {entry["title"]}\n\n{entry["body"]}'
            for fid, entry in (("REV-1", first), ("REV-2", second))
        ]
        review["body"] = (
            review["body"].partition("\n\n## Unanchored findings\n")[0]
            + "\n\n## Unanchored findings\n\n" + "\n\n".join(roots)
        )
        f.save_model(model)
        # What 0.9.0's reader returns for that section, frozen from a run
        # of tag v0.9.0.
        recovered = (
            "[REV-1][blocking][tests] Fixture finding\n\n" + FINDING_BODY
            + "\n\nOne\ntwo.\n\n```text"
        )
        state = f.status()
        self.assertEqual(
            self.finding_of(state, "REV-1")["unanchored_body"], recovered)
        f.cli("thread", "open", "--as", "implementer", "--pr", "1",
              "--finding", "REV-1", "--path", "example.py", "--line", "1")
        fixed = f.push("value = 10\nsecond = 2\nthird = 3\n")
        f.reply("REV-1", "Fixed.", disposition="fixed", sha=fixed)
        state = f.status()
        item = self.finding_of(state, "REV-1")
        self.assertEqual(item["root"]["body"], recovered)
        self.assertEqual([r["body"].partition("\n")[0]
                          for r in item["replies"]],
                         [f"DISPOSITION fixed {fixed}"])
        self.assertNotIn("unauthorized", json.dumps(state["diagnostics"]))

    # 4. The merge hold ---------------------------------------------------

    def test_a_deferred_finding_needs_a_hold_until_verified_fixed(
        self,
    ) -> None:
        self.each_fake(self.check_hold)

    def check_hold(self, f: ForgeFixture) -> None:
        self.budget_stop(f)
        budget = 5
        self.closing_pass(f, budget)
        self.settle(f, "REV-3")
        # The review's own deferred entry needs the hold.
        self.refused(
            f, lambda code: f.review("approved", [deferred()],
                                     expected=code),
            "a review needs --merge-hold while a deferred finding is not"
            " verified as fixed; this review defers a finding", 4)
        f.review("approved", [deferred()], sections=HOLD)

        def without_hold(reason: str) -> None:
            """Refused with a closing pass in force and without one."""
            nonlocal budget
            for closing in (True, False):
                with self.subTest(reason=reason, closing=closing):
                    if not closing:
                        self.stop(f)
                        self.assertIsNone(f.status()["closing_pass"])
                    self.refused(
                        f, lambda code: f.review("approved", expected=code),
                        "deferred findings are not verified as fixed:"
                        " REV-4", 4)
            budget = f.status()["budget"]["used"] + 2
            self.closing_pass(f, budget)

        without_hold("no verification")
        f.review("approved", sections=HOLD)
        f.reply("REV-4", "Tracked.", disposition="rejected", deferred_to=1)
        f.reply("REV-4", "Issue 1 states it.",
                verification="rejection-accepted")
        without_hold("rejection accepted")
        first = f.push("value = 1\nsecond = 2\nthird = 4\n")
        f.reply("REV-4", "Fixed as instructed.", disposition="fixed",
                sha=first)
        f.reply("REV-4", "Still wrong.", verification="not-fixed")
        without_hold("not fixed")
        f.review("changes_requested", sections=HOLD)
        second = f.push("value = 1\nsecond = 2\nthird = 5\n")
        f.reply("REV-4", "Fixed again.", disposition="fixed", sha=second)
        f.reply("REV-4", "Checked.", verification="fixed")
        # Every deferred finding verified as fixed: no hold is needed.
        f.review("approved")
        state = f.status()
        self.assertIsNone(state["merge_hold"])
        self.assertEqual(state["reviews"][-1]["verdict"], "approved")

    def test_a_resumed_deferred_entry_needs_the_reviews_hold(self) -> None:
        self.each_fake(self.check_resume_hold)

    def check_resume_hold(self, f: ForgeFixture) -> None:
        self.budget_stop(f)
        self.closing_pass(f, 5)
        self.settle(f, "REV-3")
        # A ## Merge hold heading inside an entry is not the review's hold
        # (REV-1 of PR #204).
        plain = {**finding("optional", "Plain", line=1),
                 "body": FINDING_BODY + "\n\n## Merge hold\n\nItem 6: no."}
        f.settings(reject_batch=True, fail_roots=["REV-4"])
        f.review("approved", [plain], expected=1)
        f.settings(fail_roots=[])
        state = f.status()
        ident = state["reviews"][-1]["id"]
        self.assertIsNone(state["merge_hold"])
        self.refused(
            f, lambda code: f.review(
                "approved", [{**plain, "deferred": True}], resume=ident,
                expected=code),
            f"review {ident} has no ## Merge hold section", 4)
        # Without a deferred entry the resumption is unchanged.
        f.review("approved", [plain], resume=ident)
        self.assertFalse(self.finding_of(f.status(), "REV-4")["deferred"])

    def test_a_held_closing_pass_approval_never_merges_unreleased(
        self,
    ) -> None:
        self.each_fake(self.check_merge)

    def check_merge(self, f: ForgeFixture) -> None:
        self.post(f, *GENERAL, "--merge-instruction", "record",
                  body="> Start #1.")
        self.budget_stop(f)
        self.closing_pass(f, 5)
        self.post(f, *GENERAL, "--merge-instruction", "record",
                  body="> Start #1.")
        self.settle(f, "REV-3")
        f.review("approved", [deferred()], sections=HOLD)
        state = f.status()
        self.assertIsNotNone(state["merge_instruction"])
        self.assertIsNotNone(state["merge_hold"])
        self.assertEqual(state["next_action"], "address_findings")
        merge = ("pr", "merge", "--as", "implementer", "--pr", "1")
        refused = f.cli(*merge, cwd=f.repo, expected=4)
        self.assertIn("unaddressed_findings: REV-4", refused["error"])
        issue = f.cli("issue", "create", "--as", "implementer", "--title",
                      "Deferred finding REV-4", "--body",
                      f.write("issue.md", "The deferred finding."),
                      "--from-issue", "1", "--from-pr", "1")
        f.reply("REV-4", "Tracked.", disposition="rejected",
                deferred_to=issue["issue"])
        state = f.status()
        self.assertEqual(state["next_action"], "approved")
        for options, message in (
            ((), "explicit --accept-merge-hold required"),
            (("--accept-merge-hold",),
             "requires a hold-release decision newer than that review"),
        ):
            with self.subTest(options=options):
                before = f.read_model()
                error = f.cli(*merge, *options, cwd=f.repo, expected=4)
                self.assertIn(message, error["error"])
                after = f.read_model()
                self.assertEqual(
                    [c for c in after["calls"][len(before["calls"]):]
                     if is_write(c)], [])
        self.post(f, *GENERAL, "--kind", "hold-release", *FOLLOW,
                  body="> Hold released, merge it.")
        self.assertEqual(f.status()["next_action"], "approved")
        merged = f.cli(*merge, "--accept-merge-hold", cwd=f.repo)
        self.assertTrue(merged["merged"])

    # 5. thread reply ------------------------------------------------------

    def test_a_deferred_finding_is_rejected_only_to_an_issue(self) -> None:
        self.each_fake(self.check_reply)

    def check_reply(self, f: ForgeFixture) -> None:
        self.budget_stop(f)
        self.closing_pass(f, 5)
        self.settle(f, "REV-3")
        f.review("approved", [deferred(), finding("optional", "Plain",
                                                  line=2)], sections=HOLD)
        for options in ({"not_pursued": True}, {}):
            with self.subTest(options=options):
                self.refused(
                    f, lambda code: f.reply(
                        "REV-4", "Not worth it.", disposition="rejected",
                        expected=code, **options),
                    "REV-4 is a deferred finding: its rejection requires"
                    " --deferred-to <issue>", 1)
        # An ordinary optional finding keeps --not-pursued.
        f.reply("REV-5", "Polish.", disposition="rejected", not_pursued=True)
        issue = f.cli("issue", "create", "--as", "implementer", "--title",
                      "Deferred finding REV-4", "--body",
                      f.write("issue.md", "The deferred finding."),
                      "--from-issue", "1", "--from-pr", "1")
        f.reply("REV-4", "Tracked there.", disposition="rejected",
                deferred_to=issue["issue"])
        reply = self.finding_of(f.status(), "REV-4")["latest_disposition"]
        self.assertEqual(reply["value"], "rejected")
        self.assertIn(f'Deferred to #{issue["issue"]}: Tracked there.',
                      reply["body"])
        sha = f.push("value = 1\nsecond = 2\nthird = 4\n")
        f.reply("REV-4", "Fixed on the Developer's instruction.",
                disposition="fixed", sha=sha)
        reply = self.finding_of(f.status(), "REV-4")["latest_disposition"]
        self.assertEqual((reply["value"], reply["sha"]), ("fixed", sha))

    # 8. The event store --------------------------------------------------

    def test_review_outcomes_count_deferred_findings(self) -> None:
        self.each_fake(self.check_events)

    def check_events(self, f: ForgeFixture) -> None:
        store = Path(f.env["XDG_STATE_HOME"]) / "agent-squad/events"

        def last(group: str, command: str) -> dict:
            event = [
                json.loads(line)
                for path in sorted(store.glob("events-*.jsonl"))
                for line in path.read_text().splitlines()
            ][-1]
            self.assertEqual(event["schema_version"], 5)
            self.assertEqual((event["group"], event["command"]),
                             (group, command))
            return event["outcome"]

        f.review("changes_requested", [finding(line=1)])
        outcome = last("review", "post")
        self.assertEqual(list(outcome)[-8:-6], ["closing_pass", "deferred"])
        self.assertEqual((outcome["closing_pass"], outcome["deferred"]),
                         (False, 0))
        self.settle(f, "REV-1")
        f.review("changes_requested", [finding(line=2)])
        self.settle(f, "REV-2")
        f.review("changes_requested", [finding(line=3)])
        self.stop(f)
        self.closing_pass(f, 5)
        self.assertEqual(last("decision", "post")["kind"], "closing-pass")
        self.settle(f, "REV-3")
        f.review("approved", [deferred("A", 1), deferred("B", 2),
                              finding("optional", "C", line=3)],
                 sections=HOLD)
        outcome = last("review", "post")
        self.assertEqual((outcome["closing_pass"], outcome["deferred"]),
                         (True, 2))
        self.stop(f, "judgement")
        f.review("approved", sections=HOLD)
        outcome = last("review", "post")
        self.assertEqual((outcome["closing_pass"], outcome["deferred"]),
                         (False, 0))


if __name__ == "__main__":
    unittest.main()
