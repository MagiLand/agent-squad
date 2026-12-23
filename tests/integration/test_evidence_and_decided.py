"""The dispositions `evidence` and `decided` (#225).

Every check runs against both fake forges with real Git and the CLI, and
`reviewer launch` with the fake Herdr.
"""

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import unittest

from tests.forge_support import (
    ForgeFixture, ForgejoFixture, TASK, finding, is_write,
)

GATE = "same_head_requires_no_fix"
AMENDED = TASK.replace("Exercise", "Amend")
OLDER = "2026-01-01T00:00:00Z"
DECISION = "AGENT_SQUAD/0.5.0 DECISION finding="


class EvidenceAndDecidedTests(unittest.TestCase):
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

    def finding_of(self, state: dict, fid: str) -> dict:
        return next(f for f in state["findings"] if f["finding"] == fid)

    def decide(self, f: ForgeFixture, **options: object) -> int:
        return f.decision(**options)["decision"]["id"]

    def refused_without_write(self, f: ForgeFixture, message: str,
                              run) -> str:
        """A refusal after the PR is read and before any forge write."""
        before = f.read_model()
        error = run()["error"]
        self.assertIn(message, error)
        after = f.read_model()
        added = after["calls"][len(before["calls"]):]
        self.assertNotEqual(added, [])
        self.assertEqual([c for c in added if is_write(c)], [])
        self.assertEqual(after["prs"], before["prs"])
        return error

    def comment(self, f: ForgeFixture, body: str, *,
                login: str = "developer", created_at: str | None = None,
                ) -> int:
        """Write a conversation comment straight into the fake's model."""
        model = f.read_model()
        model["next_id"] += 1
        ident = model["next_id"]
        now = datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(
            seconds=ident)
        model["prs"]["1"].setdefault("conversation", []).append({
            "id": ident, "body": body, "user": {"login": login},
            "created_at": created_at or now.isoformat().replace(
                "+00:00", "Z"),
        })
        f.save_model(model)
        return ident

    def unusable_ids(self, f: ForgeFixture) -> dict[int, str]:
        """Open REV-1 and REV-2 and give each ID that may not answer REV-1,
        with the words of the refusal that name its fault."""
        amendment = self.decide(f, task=AMENDED)
        f.review("changes_requested",
                 [finding(line=1), finding(title="Second", line=2)])
        root = self.finding_of(f.status(), "REV-1")["root"]["id"]
        no_decision = "names no valid DECISION comment on this PR"
        return {
            999999: no_decision,
            root: no_decision,
            self.comment(f, "Ordinary prose."): no_decision,
            self.comment(f, DECISION + "REV-1 now\n\nMalformed header."):
                no_decision,
            self.comment(f, DECISION + "REV-1\n\nNot allowed.",
                         login="stranger"): no_decision,
            self.decide(f, fid="REV-2"): "is on REV-2, not REV-1",
            self.decide(f): "is a general decision that is not a Task"
                            " amendment",
            self.decide(f, merge_instruction="record"):
                "is a general decision that is not a Task amendment",
            amendment: "is not newer than the review that raised REV-1",
            self.comment(f, DECISION + "REV-1\n\nToo early.",
                         created_at=OLDER):
                "is not newer than the review that raised REV-1",
        }

    # 1. Evidence ---------------------------------------------------------

    def test_supplied_evidence_settles_a_finding_at_the_same_head(
        self,
    ) -> None:
        self.each_fake(self.check_evidence)

    def check_evidence(self, f: ForgeFixture) -> None:
        f.review("changes_requested", [finding()])
        f.reply("REV-1", "The report records the run.",
                disposition="evidence")
        state = f.status()
        item = self.finding_of(state, "REV-1")
        self.assertEqual(item["replies"][-1]["body"],
                         "DISPOSITION evidence\n\nThe report records the run.")
        self.assertEqual(item["latest_disposition"]["value"], "evidence")
        self.assertEqual([g for g, on in state["gates"].items() if on], [])
        self.assertEqual(state["next_action"], "launch_review")
        f.cli("reviewer", "launch", "--pr", "1")
        f.reply("REV-1", "Read the run.", verification="evidence-accepted")
        item = self.finding_of(f.status(), "REV-1")
        self.assertEqual(item["replies"][-1]["body"],
                         "VERIFIED evidence accepted\n\nRead the run.")
        self.assertEqual(item["latest_verification"]["value"],
                         "VERIFIED evidence accepted")
        self.assertTrue(item["settled"])
        f.review("approved")
        self.assertEqual(f.status()["next_action"], "approved")

    def test_evidence_that_does_not_hold_needs_a_new_answer(self) -> None:
        self.each_fake(self.check_not_fixed)

    def check_not_fixed(self, f: ForgeFixture) -> None:
        f.review("changes_requested", [finding()])
        f.reply("REV-1", "See the report.", disposition="evidence")
        f.reply("REV-1", "No such run.", verification="not-fixed")
        state = f.status()
        self.assertFalse(self.finding_of(state, "REV-1")["settled"])
        self.assertEqual(state["unaddressed_findings"], ["REV-1"])
        f.review("approved", expected=4)

    # 2. A Developer decision ---------------------------------------------

    def test_a_decision_settles_a_finding_at_the_same_head(self) -> None:
        self.each_fake(lambda f: self.check_decided(f, fid="REV-1"))

    def test_a_task_amendment_settles_a_finding_at_the_same_head(
        self,
    ) -> None:
        self.each_fake(lambda f: self.check_decided(f, task=AMENDED))

    def check_decided(self, f: ForgeFixture, **options: object) -> None:
        f.review("changes_requested", [finding()])
        cited = self.decide(f, **options)
        f.reply("REV-1", "It is not fixed in this PR.",
                disposition="decided", decision=cited)
        state = f.status()
        item = self.finding_of(state, "REV-1")
        self.assertEqual(
            item["replies"][-1]["body"],
            f"DISPOSITION decided {cited}\n\nIt is not fixed in this PR.")
        self.assertEqual(
            (item["latest_disposition"]["value"],
             item["latest_disposition"]["decision"]), ("decided", cited))
        # A decision alone settles nothing.
        self.assertFalse(item["settled"])
        self.assertEqual(state["diagnostics"], [])
        self.assertFalse(state["gates"][GATE])
        self.assertEqual(state["next_action"], "launch_review")
        f.cli("reviewer", "launch", "--pr", "1")
        f.reply("REV-1", "It complies.", verification="decision-applied")
        item = self.finding_of(f.status(), "REV-1")
        self.assertEqual(item["replies"][-1]["body"],
                         "VERIFIED decision applied\n\nIt complies.")
        self.assertEqual(item["latest_verification"]["value"],
                         "VERIFIED decision applied")
        self.assertTrue(item["settled"])
        f.review("approved")
        self.assertEqual(f.status()["next_action"], "approved")

    def test_an_id_that_does_not_qualify_is_refused(self) -> None:
        self.each_fake(self.check_refused_ids)

    def check_refused_ids(self, f: ForgeFixture) -> None:
        for ident, message in self.unusable_ids(f).items():
            with self.subTest(ident=ident, message=message):
                error = self.refused_without_write(
                    f, message,
                    lambda: f.reply("REV-1", "Decided.", expected=1,
                                    disposition="decided", decision=ident))
                self.assertIn(str(ident), error)

    def test_status_ignores_a_line_whose_id_does_not_qualify(self) -> None:
        self.each_fake(self.check_ignored_ids)

    def check_ignored_ids(self, f: ForgeFixture) -> None:
        unusable = self.unusable_ids(f)
        posted = f.reply("REV-1", "Ordinary prose.")["evidence"]["id"]
        for ident, message in unusable.items():
            with self.subTest(ident=ident, message=message):
                model = f.read_model()
                row = next(c for c in model["prs"]["1"]["comments"]
                           if c["id"] == posted)
                row["body"] = f"DISPOSITION decided {ident}\n\nDecided."
                f.save_model(model)
                state = f.status()
                item = self.finding_of(state, "REV-1")
                self.assertIsNone(item["latest_disposition"])
                self.assertIn("REV-1", state["unaddressed_findings"])
                self.assertTrue(state["gates"]["unaddressed_findings"])
                [diagnostic] = [d for d in state["diagnostics"]
                                if d["kind"] == "invalid_disposition"]
                self.assertEqual(diagnostic["id"], row["id"])
                self.assertIn(message, diagnostic["detail"])
                self.assertIn(str(ident), diagnostic["detail"])

    # 3. Refusals before any forge call -----------------------------------

    def test_refusals_make_no_forge_call(self) -> None:
        self.each_fake(self.check_no_call)

    def check_no_call(self, f: ForgeFixture) -> None:
        f.review("changes_requested", [finding()])
        needs = "--decision requires --disposition decided"
        number = "positive decimal integer without leading zeros"
        role = "--disposition requires --as implementer"
        verifier = "--verification requires --as reviewer"
        sha = f.git("rev-parse", "HEAD", cwd=f.worktree)
        for who, options, body, expected, error in (
            ("implementer", {"disposition": "decided"}, "x", 2,
             "--disposition decided requires --decision <id>"),
            ("implementer", {"disposition": "fixed", "sha": sha,
                             "decision": 5}, "x", 2, needs),
            ("implementer", {"disposition": "rejected", "decision": 5}, "x",
             2, needs),
            ("implementer", {"disposition": "evidence", "decision": 5}, "x",
             2, needs),
            ("implementer", {"disposition": "needs-human", "decision": 5},
             "x", 2, needs),
            ("implementer", {"decision": 5}, "x", 2, needs),
            ("implementer", {"disposition": "decided", "decision": "0"}, "x",
             2, number),
            ("implementer", {"disposition": "decided", "decision": "07"},
             "x", 2, number),
            ("implementer", {"disposition": "decided", "decision": "abc"},
             "x", 2, number),
            ("reviewer", {"disposition": "evidence"}, "x", 2, role),
            ("reviewer", {"disposition": "decided", "decision": 5}, "x", 2,
             role),
            ("implementer", {"verification": "evidence-accepted"}, "x", 2,
             verifier),
            ("implementer", {"verification": "decision-applied"}, "x", 2,
             verifier),
            ("implementer", {"disposition": "evidence"}, "", 1,
             "--disposition evidence requires a --body"),
            ("implementer", {"disposition": "evidence"}, " \n\t\n", 1,
             "--disposition evidence requires a --body"),
        ):
            with self.subTest(who=who, options=options, body=body):
                before = f.read_model()
                result = f.reply("REV-1", body, who, expected=expected,
                                 **options)
                self.assertIn(error, result["error"])
                self.assertEqual(f.read_model(), before)

    # 4. A review of the same head ----------------------------------------

    def refused_launch(self, f: ForgeFixture, *gates: str) -> None:
        self.assertEqual(
            {g for g, on in f.status()["gates"].items() if on}, set(gates))
        error = f.cli("reviewer", "launch", "--pr", "1", expected=4)
        for gate in gates:
            self.assertIn(gate, error["error"])

    def test_every_open_finding_needs_an_answer_without_a_fix(self) -> None:
        self.each_fake(self.check_gate)

    def check_gate(self, f: ForgeFixture) -> None:
        f.review("changes_requested", [
            finding(line=1), finding(title="Second", line=2),
            finding(title="Third", line=3),
        ])
        f.reply("REV-3", "The test covers it.", disposition="rejected")
        f.reply("REV-1", "See the report.", disposition="evidence")
        self.refused_launch(f, GATE, "unaddressed_findings")
        f.reply("REV-2", "A choice.", disposition="needs-human")
        self.refused_launch(f, GATE, "needs_decision")
        cited = self.decide(f, fid="REV-2")
        self.refused_launch(f, GATE)
        f.reply("REV-2", "Decided.", disposition="decided", decision=cited)
        state = f.status()
        self.assertFalse(state["gates"][GATE])
        self.assertNotIn("same_head_requires_rejections", json.dumps(state))
        self.assertEqual(state["next_action"], "launch_review")
        f.cli("reviewer", "launch", "--pr", "1")

    def test_a_task_amendment_still_lets_the_launch_go_ahead(self) -> None:
        self.each_fake(self.check_amendment)

    def check_amendment(self, f: ForgeFixture) -> None:
        f.review("changes_requested",
                 [finding(line=1), finding(title="Second", line=2)])
        f.reply("REV-1", "See the report.", disposition="evidence")
        self.refused_launch(f, GATE, "unaddressed_findings")
        f.reply("REV-2", "A choice.", disposition="needs-human")
        self.refused_launch(f, GATE, "needs_decision")
        self.decide(f, fid="REV-2")
        self.refused_launch(f, GATE)
        self.assertEqual(f.status()["next_action"], "push")
        self.decide(f, task=AMENDED)
        state = f.status()
        self.assertTrue(state["gates"][GATE])
        self.assertTrue(state["gates"]["task_amended"])
        self.assertEqual(state["next_action"], "launch_review")
        f.cli("reviewer", "launch", "--pr", "1")

    # 5. Optional and deferred findings -----------------------------------

    def test_optional_and_deferred_findings_accept_both(self) -> None:
        self.each_fake(self.check_optional)

    def check_optional(self, f: ForgeFixture) -> None:
        f.review("changes_requested", [
            finding(line=1), finding("optional", "Second", line=2)])
        f.cli(
            "stop", "post", "--as", "reviewer", "--pr", "1", "--head",
            f.git("rev-parse", "HEAD", cwd=f.worktree), "--reason", "budget",
            "--body", f.write("stop.md", "Scripted stop."))
        self.decide(f, kind="closing-pass", budget=5)
        f.reply("REV-1", "The test covers it.", disposition="rejected")
        f.reply("REV-1", "Checked.", verification="rejection-accepted")
        f.review(
            "approved",
            [{**finding("optional", "Deferred", line=3), "deferred": True}],
            sections={"merge-hold": "Item 6: REV-3 is deferred."})
        for fid in ("REV-2", "REV-3"):
            with self.subTest(fid=fid):
                self.assertIn(fid, f.status()["unaddressed_findings"])
                f.reply(fid, "See the report.", disposition="evidence")
                cited = self.decide(f, fid=fid)
                f.reply(fid, "Decided.", disposition="decided",
                        decision=cited)
                bodies = [r["body"] for r in self.finding_of(
                    f.status(), fid)["replies"]]
                self.assertEqual(bodies, [
                    "DISPOSITION evidence\n\nSee the report.",
                    f"DISPOSITION decided {cited}\n\nDecided."])
                self.assertNotIn(fid, f.status()["unaddressed_findings"])
        self.assertTrue(self.finding_of(f.status(), "REV-3")["deferred"])
        self.refused_without_write(
            f, "REV-3 is a deferred finding: its rejection requires"
            " --deferred-to <issue>",
            lambda: f.reply("REV-3", "No.", disposition="rejected",
                            expected=1))
        # A deferred finding still needs the hold until it is verified as
        # fixed, whatever other verification it has.
        f.reply("REV-3", "It complies.", verification="decision-applied")
        self.assertTrue(self.finding_of(f.status(), "REV-3")["settled"])
        self.refused_without_write(
            f, "deferred findings are not verified as fixed: REV-3",
            lambda: f.review("approved", expected=4))

    # 6. Events -----------------------------------------------------------

    def test_events_record_and_count_the_new_words(self) -> None:
        self.each_fake(self.check_events)

    def check_events(self, f: ForgeFixture) -> None:
        store = Path(f.env["XDG_STATE_HOME"]) / "agent-squad/events"
        f.review("changes_requested",
                 [finding(line=1), finding(title="Second", line=2)])
        cited = self.decide(f, fid="REV-2")
        for fid, options in (
            ("REV-1", {"disposition": "evidence"}),
            ("REV-2", {"disposition": "decided", "decision": cited}),
            ("REV-1", {"verification": "evidence-accepted"}),
            ("REV-2", {"verification": "decision-applied"}),
        ):
            with self.subTest(options=options):
                f.reply(fid, "Scripted reply.", **options)
                event = [
                    json.loads(line)
                    for path in sorted(store.glob("events-*.jsonl"))
                    for line in path.read_text().splitlines()
                ][-1]
                self.assertEqual(event["schema_version"], 6)
                self.assertEqual(event["outcome"], {
                    "disposition": options.get("disposition"),
                    "verification": options.get("verification"),
                    "rejection": None,
                })
                self.assertNotIn(f'"decision": {cited}', json.dumps(event))
        [row] = f.cli("events", "report")["pull_requests"]
        self.assertEqual(row["replies"], {
            "count": 4,
            "disposition": {"evidence": 1, "decided": 1},
            "verification": {"evidence-accepted": 1, "decision-applied": 1},
            "rejection": {},
        })


if __name__ == "__main__":
    unittest.main()
