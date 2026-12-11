"""`events report` on stores that the tests write (#198)."""

from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import signal
import tempfile
import unittest
from unittest.mock import patch

from tests._support import add_src_to_path

add_src_to_path()

from agent_squad import events  # noqa: E402
from agent_squad.cli import main, parser  # noqa: E402

P1, P2 = "1111111111111111", "2222222222222222"
LAUNCH = {"reviewer_kind": "claude", "model": None, "effort": None,
          "reviewer_skill": "0123456789abcdef"}
PATHS = {"paths_fixed": False, "paths_instructions": True, "paths_ci": False,
         "paths_configured": None}
EMPTY_WORDS = {
    "replies": {"count": 0, "disposition": {}, "verification": {},
                "rejection": {}},
    "decisions": {"count": 0, "kind": {}, "recommendation": {},
                  "merge_instruction": {}},
    "stops": {"count": 0, "reason": {}},
}


def review(verdict: str = "approved", number: int = 1, blocking: int = 0,
           optional: int = 0, changed: int | None = None,
           **extra: object) -> dict:
    """A `review post` outcome as schema version 4 writes it."""
    return {
        "verdict": verdict, "blocking": blocking, "optional": optional,
        "pass": number, "resumed": False, "diff_lines": 10,
        "diff_lines_since_previous": None if changed is None else 4,
        "findings_on_changed_lines": changed, "closing_pass": False,
        "deferred": 0, "merge_hold": False, "hold_item": None, **PATHS,
        **extra,
    }


def review5(verdict: str, number: int, blocking: int, optional: int,
            changed: int | None, unchanged: int | None) -> dict:
    """A `review post` outcome as schema version 5 writes it (#228)."""
    outcome = review(verdict, number, blocking, optional, changed)
    return {
        key: value for name, item in outcome.items()
        for key, value in (
            ((name, item), ("findings_unchanged_since_first_pass", unchanged))
            if name == "findings_on_changed_lines" else ((name, item),)
        )
    }


def reply(disposition: str | None = None, verification: str | None = None,
          rejection: str | None = None) -> dict:
    return {"disposition": disposition, "verification": verification,
            "rejection": rejection}


def decision(kind: str | None = "answer",
             recommendation: str | None = "followed",
             merge_instruction: str | None = None,
             reused: bool = False) -> dict:
    return {"kind": kind, "merge_instruction": merge_instruction,
            "recommendation": recommendation, "budget": None,
            "task_amended": False, "reused": reused}


def stamp(when: datetime) -> str:
    return when.strftime("%Y-%m-%dT%H:%M:%S.") + (
        f"{when.microsecond // 1000:03d}Z")


class Store:
    """A store in a temporary state directory, written as the CLI does."""

    def __init__(self, test: unittest.TestCase) -> None:
        temporary = tempfile.TemporaryDirectory(prefix="agent-squad-report-")
        test.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "state"
        self.directory = self.state / "agent-squad/events"
        self.clock = datetime(2026, 12, 1, 9, tzinfo=timezone.utc)
        self.events: list[dict] = []

    def add(self, group: str, command: str | None, outcome: object,
            pr: int | None = 7, project: str | None = P1,
            time: str | None = None, **fields: object) -> dict:
        """Add an event a minute after the previous one, unless timed."""
        self.clock += timedelta(minutes=1)
        event = {
            "schema_version": 4, "id": "00000000-0000-4000-8000-000000000000",
            "time": time or stamp(self.clock), "tool_version": "0.9.0",
            "project": project, "forge": "github", "group": group,
            "command": command, "role": None, "pr": pr, "issue": None,
            "exit_code": 0, "duration_ms": 5, "outcome": outcome,
        }
        event.update(fields)
        self.events.append(event)
        return event

    def save(self) -> None:
        """Write each event to its month's file, in the order added."""
        self.directory.mkdir(parents=True, exist_ok=True)
        for event in self.events:
            name = f"events-{event['time'][:4]}-{event['time'][5:7]}.jsonl"
            with (self.directory / name).open("a") as stream:
                stream.write(json.dumps(event, separators=(",", ":")) + "\n")
        self.events = []

    def approved_pr(self, pr: int, passes: int,
                    project: str = P1) -> None:
        for number in range(1, passes + 1):
            self.add("review", "post", review(
                "approved" if number == passes else "changes_requested",
                number, blocking=0 if number == passes else 1), pr=pr,
                project=project)

    def run(self, *args: str,
            recording: bool = False) -> tuple[int, str, str]:
        """Run the command in-process; return the exit code and output."""
        out, err = io.StringIO(), io.StringIO()
        environ = {"XDG_STATE_HOME": str(self.state),
                   "AGENT_SQUAD_EVENTS": "on" if recording else "off"}
        with patch.dict(os.environ, environ), redirect_stdout(out), \
                redirect_stderr(err):
            try:
                code = main(["events", "report", *args])
            except SystemExit as stop:
                code = stop.code
        return code, out.getvalue(), err.getvalue()

    def report(self, *args: str) -> dict:
        code, out, err = self.run("--all-projects", "--json", *args)
        if code != 0:
            raise AssertionError(f"exit {code}: {err}")
        return json.loads(out)


class ReportTests(unittest.TestCase):
    def setUp(self) -> None:
        self.store = Store(self)

    def row(self, result: dict, pr: int, project: str = P1) -> dict:
        [found] = [r for r in result["pull_requests"]
                   if (r["project"], r["pr"]) == (project, pr)]
        return found

    def test_the_command_takes_exactly_its_four_options(self) -> None:
        command = events.subcommands(
            events.subcommands(parser())["events"])["report"]
        self.assertEqual(
            {option for action in command._actions
             for option in action.option_strings},
            {"-h", "--help", "--all-projects", "--since", "--until",
             "--json"})

    def test_since_and_until_split_the_store_at_the_start_of_a_day(
        self,
    ) -> None:
        store = self.store
        store.add("review", "post", review("changes_requested", 1, 1),
                  time="2026-12-01T23:59:59.999Z")
        store.add("review", "post", review("approved", 2, changed=0),
                  time="2026-12-02T00:00:00.000Z")
        store.save()
        since = store.report("--since", "2026-12-02")
        self.assertEqual(
            [r["outcome"]["pass"] for r in self.row(since, 7)["reviews"]],
            [2])
        # Its first pass lies before --since.
        self.assertFalse(self.row(since, 7)["complete"])
        self.assertEqual(since["scope"], {"project": None,
                                          "since": "2026-12-02",
                                          "until": None})
        until = store.report("--until", "2026-12-02")
        self.assertEqual(
            [r["outcome"]["pass"] for r in self.row(until, 7)["reviews"]],
            [1])
        self.assertEqual(store.report("--since", "2026-12-02", "--until",
                                      "2026-12-02")["pull_requests"], [])
        self.assertEqual(store.report("--since", "2026-12-03", "--until",
                                      "2026-12-01")["pull_requests"], [])
        for value in ("2026-12-1", "2026-02-30", "2026-13-01", "0000-01-01",
                      "20261202", "2026-12-02T00:00:00Z", "", " 2026-12-02",
                      "２026-12-02", "2026/12/02"):
            for option in ("--since", "--until"):
                with self.subTest(value=value, option=option):
                    code, out, err = store.run("--all-projects", option,
                                               value)
                    self.assertEqual((code, out), (2, ""))
                    self.assertIn("YYYY-MM-DD", err)

    def test_a_review_counts_once_from_its_earliest_event(self) -> None:
        store = self.store
        later = store.add("review", "post",
                          review("changes_requested", 1, 2, resumed=True),
                          time="2026-12-01T10:05:00.000Z")
        first = store.add("review", "post", review("changes_requested", 1, 2),
                          time="2026-12-01T10:00:00.000Z")
        store.add("review", "post",
                  review("changes_requested", 1, 2, resumed=True),
                  time="2026-12-01T10:09:00.000Z")
        # A reused Task amendment counts nowhere, not even as a row.
        store.add("decision", "post", decision("task-amendment",
                                               reused=True))
        store.add("decision", "post", decision("task-amendment",
                                               reused=True), pr=8)
        store.save()
        result = store.report()
        self.assertNotEqual(later["outcome"], first["outcome"])
        [only] = self.row(result, 7)["reviews"]
        self.assertEqual(
            (only["time"], only["outcome"]),
            (first["time"], {k: v for k, v in first["outcome"].items()
                             if k not in PATHS}))
        self.assertEqual([r["pr"] for r in result["pull_requests"]], [7])
        self.assertEqual(self.row(result, 7)["decisions"],
                         EMPTY_WORDS["decisions"])
        self.assertEqual(result["totals"]["decisions"],
                         EMPTY_WORDS["decisions"])
        self.assertEqual(result["totals"]["reviews"]["first_pass"],
                         {"reviews": 1, "blocking": 2, "optional": 0})

    def test_line_order_decides_between_events_of_one_time(self) -> None:
        store = self.store
        same = "2026-12-01T10:00:00.000Z"
        first, second, after = (
            {**LAUNCH, "reviewer_skill": skill}
            for skill in ("aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb",
                          "cccccccccccccccc"))
        store.add("reviewer", "launch", first, time=same)
        store.add("reviewer", "launch", second, time=same)
        kept = store.add("review", "post", review("changes_requested", 1, 1),
                         time=same)
        store.add("review", "post",
                  review("changes_requested", 1, 1, resumed=True), time=same)
        store.add("reviewer", "launch", after, time=same)
        store.save()
        [only] = self.row(store.report(), 7)["reviews"]
        self.assertEqual(
            (only["reviewer"], only["outcome"]),
            (second, {k: v for k, v in kept["outcome"].items()
                      if k not in PATHS}))

    def test_the_reviewer_of_a_review_is_its_latest_earlier_launch(
        self,
    ) -> None:
        store = self.store
        first, latest, after = (
            {**LAUNCH, "reviewer_skill": skill}
            for skill in ("aaaaaaaaaaaaaaaa", "bbbbbbbbbbbbbbbb",
                          "cccccccccccccccc"))
        store.add("reviewer", "launch", first, pr=1)
        store.add("reviewer", "launch", latest, pr=1)
        store.add("review", "post", review(), pr=1)
        store.add("reviewer", "launch", after, pr=1)
        store.add("review", "post", review(), pr=2)
        store.add("reviewer", "launch", LAUNCH, pr=4)
        store.add("reviewer", "launch", LAUNCH, pr=3, project=P2)
        store.add("review", "post", review(), pr=3)
        # A launch refused before Herdr started a Reviewer starts no pass.
        store.add("reviewer", "launch", None, pr=5)
        store.add("review", "post", review(), pr=5)
        store.add("reviewer", "launch", LAUNCH, pr=6,
                  time="2026-11-30T23:59:59.999Z")
        store.add("review", "post", review(), pr=6)
        store.save()
        result = store.report()
        reviewers = {
            pr: [r["reviewer"] for r in self.row(result, pr)["reviews"]]
            for pr in (1, 2, 3, 5, 6)
        }
        self.assertEqual(reviewers, {1: [latest], 2: [None], 3: [None],
                                     5: [None], 6: [LAUNCH]})
        # A launch outside the scope does not exist for the report.
        self.assertEqual(
            [r["reviewer"] for r in self.row(
                store.report("--since", "2026-12-01"), 6)["reviews"]],
            [None])
        # A launch alone names no row.
        self.assertNotIn(4, [r["pr"] for r in result["pull_requests"]])

    def test_complete_approved_and_the_first_approval(self) -> None:
        store = self.store
        for number in (2, 3):
            store.add("review", "post", review("approved", number), pr=1)
        for number in (1, 3):
            store.add("review", "post", review("approved", number), pr=2)
        store.add("thread", "reply", reply("fixed"), pr=3)
        store.add("review", "post", review("changes_requested", 1, 1), pr=4)
        store.add("review", "post", review("approved", 2, optional=1), pr=4)
        store.add("review", "post", review("approved", 3), pr=4)
        # An approval that a later pass does not repeat.
        store.add("review", "post", review("approved", 1), pr=5)
        store.add("review", "post", review("changes_requested", 2, 1), pr=5)
        store.save()
        result = store.report()
        self.assertEqual(
            [(r["pr"], r["complete"], r["approved"], r["passes"],
              r["first_approval"]) for r in result["pull_requests"]],
            [(1, False, True, 3, 2), (2, False, True, 3, 1),
             (3, False, False, None, None), (4, True, True, 3, 2),
             (5, True, False, 2, 1)])
        self.assertEqual(self.row(result, 3)["reviews"], [])
        figures = result["totals"]["pull_requests"]
        self.assertEqual(
            (figures["approved"], figures["passes"],
             figures["approved_before_last_pass"]),
            (1, {"3": 1}, 1))

    def test_the_totals_of_one_store(self) -> None:
        store = self.store
        # Complete and approved at pass 2.
        store.add("review", "post", review("changes_requested", 1, 2, 1))
        store.add("thread", "reply", reply("fixed"))
        store.add("thread", "reply",
                  reply("rejected", rejection="not-pursued"))
        store.add("thread", "reply", reply(verification="fixed"))
        store.add("review", "post", review("approved", 2, 0, 1, changed=1))
        store.add("decision", "post", decision("hold-release"))
        # Complete and approved at pass 1.
        store.add("review", "post", review("approved", 1), pr=8)
        # Not complete: its record starts at pass 2, which is not measured.
        store.add("review", "post", review("changes_requested", 2, 1),
                  pr=9)
        # Complete, and its last pass is not an approval.
        store.add("review", "post", review("changes_requested", 1, 1),
                  project=P2, pr=1)
        store.add("review", "post",
                  review("changes_requested", 2, 1, 1, changed=2),
                  project=P2, pr=1)
        store.add("stop", "post", {"reason": "budget"}, project=P2, pr=1)
        store.add("decision", "post", decision("future-kind", "none"),
                  project=P2, pr=1)
        store.add("decision", "post",
                  decision(None, None, merge_instruction="record"),
                  project=P2, pr=1)
        store.save()
        expected = {
            "pull_requests": {
                "recorded": 4, "complete": 3, "approved": 2,
                "passes": {"1": 1, "2": 1}, "mean_passes": 1.5,
                "approved_before_last_pass": 0,
            },
            "reviews": {
                "first_pass": {"reviews": 3, "blocking": 3, "optional": 1},
                "later_passes": {
                    "reviews": 3, "blocking": 2, "optional": 2,
                    "measured_reviews": 2, "measured_findings": 3,
                    "findings_on_changed_lines": 3,
                    "first_pass_measured_reviews": 0,
                    "first_pass_measured_findings": 0,
                    "first_pass_measured_on_changed_lines": 0,
                    "findings_unchanged_since_first_pass": 0,
                },
            },
            "replies": {"count": 3,
                        "disposition": {"fixed": 1, "rejected": 1},
                        "verification": {"fixed": 1},
                        "rejection": {"not-pursued": 1}},
            "decisions": {"count": 3,
                          "kind": {"future-kind": 1, "hold-release": 1},
                          "recommendation": {"followed": 1, "none": 1},
                          "merge_instruction": {"record": 1}},
            "stops": {"count": 1, "reason": {"budget": 1}},
        }
        result = store.report()
        # json.dumps keeps the order of the keys, which assertEqual ignores.
        self.assertEqual(json.dumps(result["totals"]), json.dumps(expected))
        self.assertEqual(
            [(r["project"], r["pr"]) for r in result["pull_requests"]],
            [(P1, 7), (P1, 8), (P1, 9), (P2, 1)])
        self.assertEqual(list(result), ["store", "scope", "pull_requests",
                                        "totals"])
        self.assertEqual(list(self.row(result, 7)), [
            "project", "pr", "complete", "approved", "passes",
            "first_approval", "reviews", "replies", "decisions", "stops"])
        self.assertEqual(list(self.row(result, 7)["reviews"][0]),
                         ["time", "tool_version", "reviewer", "outcome"])
        code, out, _ = store.run("--all-projects")
        self.assertEqual(out.split("\n")[:4], [
            "Pull requests: 4 recorded, 3 complete, 2 approved.",
            "Approved by pass 1: 1 of 2. By pass 2: 2 of 2.",
            "Five or more passes: 0 of 2. Mean: 1.50 passes.",
            "Later passes: reviews 3, findings 4; on lines changed since the"
            " previous reviewed head: 3 of 3 measured; unchanged since the"
            " first pass: 0 of 0 measured.",
        ])

    def test_the_first_pass_measure_over_versions_4_and_5(self) -> None:
        # #228: a version 4 outcome has no findings_unchanged_since_first_pass
        # and is measured only for the three keys before it; a version 5 one
        # whose key is null is not measured for the four new keys either.
        store = self.store
        v5 = {"schema_version": 5}
        stored = [
            store.add("review", "post",
                      review5("changes_requested", 1, 2, 0, None, None),
                      **v5),
            # Three findings: one on a changed line, one unchanged since
            # the first pass, and one between the two.
            store.add("review", "post",
                      review5("changes_requested", 2, 1, 2, 1, 1), **v5),
            # The branch was rewritten after the first pass.
            store.add("review", "post",
                      review5("approved", 3, 0, 1, 0, None), **v5),
        ]
        store.add("review", "post", review("changes_requested", 1, 1),
                  pr=8)
        old = store.add("review", "post", review("approved", 2, 1, 0, 1),
                        pr=8)
        store.add("review", "post",
                  review5("changes_requested", 1, 1, 0, None, None),
                  project=P2, pr=9, **v5)
        # A previous reviewed head that is not an ancestor of head.
        store.add("review", "post",
                  review5("changes_requested", 2, 1, 0, None, None),
                  project=P2, pr=9, **v5)
        store.add("review", "post",
                  review5("changes_requested", 3, 2, 1, 2, 0),
                  project=P2, pr=9, **v5)
        store.save()
        result = store.report()
        expected = {
            "pull_requests": {
                "recorded": 3, "complete": 3, "approved": 2,
                "passes": {"2": 1, "3": 1}, "mean_passes": 2.5,
                "approved_before_last_pass": 0,
            },
            "reviews": {
                "first_pass": {"reviews": 3, "blocking": 4, "optional": 0},
                "later_passes": {
                    "reviews": 5, "blocking": 5, "optional": 4,
                    "measured_reviews": 4, "measured_findings": 8,
                    "findings_on_changed_lines": 4,
                    "first_pass_measured_reviews": 2,
                    "first_pass_measured_findings": 6,
                    "first_pass_measured_on_changed_lines": 3,
                    "findings_unchanged_since_first_pass": 1,
                },
            },
            **EMPTY_WORDS,
        }
        # json.dumps keeps the order of the keys, which assertEqual ignores.
        self.assertEqual(json.dumps(result["totals"]), json.dumps(expected))
        # A row keeps each stored outcome, with the key or without it, less
        # the four paths_* keys.
        self.assertEqual(
            [r["outcome"] for r in self.row(result, 7)["reviews"]],
            [{k: v for k, v in event["outcome"].items() if k not in PATHS}
             for event in stored])
        self.assertEqual(list(self.row(result, 7)["reviews"][1]["outcome"]), [
            "verdict", "blocking", "optional", "pass", "resumed",
            "diff_lines", "diff_lines_since_previous",
            "findings_on_changed_lines",
            "findings_unchanged_since_first_pass", "closing_pass",
            "deferred", "merge_hold", "hold_item"])
        self.assertEqual(
            self.row(result, 8)["reviews"][1]["outcome"],
            {k: v for k, v in old["outcome"].items() if k not in PATHS})
        self.assertNotIn("findings_unchanged_since_first_pass",
                         self.row(result, 8)["reviews"][1]["outcome"])
        line = ("Later passes: reviews 5, findings 9; on lines changed since"
                " the previous reviewed head: 4 of 8 measured; unchanged"
                " since the first pass: 1 of 6 measured.")
        code, out, err = store.run("--all-projects")
        self.assertEqual((code, err), (0, ""))
        lines = out.split("\n", 4)
        self.assertEqual(lines[3], line)
        self.assertEqual(json.loads(lines[4]), result)
        code, out, err = store.run("--all-projects", "--json")
        self.assertEqual((code, err, json.loads(out)), (0, "", result))

    def test_a_first_pass_count_that_is_no_number_is_not_measured(
        self,
    ) -> None:
        # #228 part 6: only a number measures the review. An event that the
        # recorder did not write keeps its stored value in its row.
        store = self.store
        stored = []
        for pr, value in ((7, "1"), (8, True), (9, 2)):
            store.add("review", "post", review5("approved", 1, 0, 0, None,
                                                None), pr=pr,
                      schema_version=5)
            stored.append(store.add(
                "review", "post", review5("approved", 2, 1, 2, 1, value),
                pr=pr, schema_version=5))
        store.save()
        result = store.report()
        later = result["totals"]["reviews"]["later_passes"]
        self.assertEqual(
            [later[key] for key in (
                "measured_reviews", "measured_findings",
                "findings_on_changed_lines", "first_pass_measured_reviews",
                "first_pass_measured_findings",
                "first_pass_measured_on_changed_lines",
                "findings_unchanged_since_first_pass")],
            [3, 9, 3, 1, 3, 1, 2])
        self.assertEqual(
            [self.row(result, pr)["reviews"][1]["outcome"]
             for pr in (7, 8, 9)],
            [{k: v for k, v in event["outcome"].items() if k not in PATHS}
             for event in stored])

    def test_the_mean_is_rounded_half_to_even(self) -> None:
        for shape, mean, lines in (
            ({2: 5, 1: 3}, 1.62, [
                "Pull requests: 8 recorded, 8 complete, 8 approved.",
                "Approved by pass 1: 3 of 8. By pass 2: 8 of 8.",
                "Five or more passes: 0 of 8. Mean: 1.62 passes."]),
            ({5: 13, 4: 27}, 4.32, [
                "Pull requests: 40 recorded, 40 complete, 40 approved.",
                "Approved by pass 1: 0 of 40. By pass 2: 0 of 40.",
                "Five or more passes: 13 of 40. Mean: 4.32 passes."]),
            ({}, None, [
                "Pull requests: 1 recorded, 1 complete, 0 approved.",
                "Approved by pass 1: 0 of 0. By pass 2: 0 of 0.",
                "Five or more passes: 0 of 0. Mean: none."]),
        ):
            with self.subTest(mean=mean):
                store = Store(self)
                prs = iter(range(1, 100))
                for passes, count in shape.items():
                    for _ in range(count):
                        store.approved_pr(next(prs), passes)
                if not shape:
                    store.add("review", "post",
                              review("changes_requested", 1, 1))
                store.save()
                result = store.report()
                self.assertEqual(
                    result["totals"]["pull_requests"]["mean_passes"], mean)
                code, out, _ = store.run("--all-projects")
                self.assertEqual(out.split("\n")[:3], lines)

    def test_events_without_an_outcome_and_keys_not_documented(self) -> None:
        store = self.store
        old = store.add("review", "post", None, pr=9, schema_version=1)
        del old["outcome"]
        store.add("review", "post", None, pr=9)
        store.add("thread", "reply", None, pr=9)
        store.add("status", None, None, pr=9)
        store.add("reviewer", "launch", {**LAUNCH, "later_key": "x"})
        store.add("review", "post", review(later_key=3))
        store.save()
        result = store.report()
        self.assertEqual(result["store"],
                         {"files": 1, "events": 6, "skipped_lines": 0})
        self.assertEqual([r["pr"] for r in result["pull_requests"]], [7])
        [only] = self.row(result, 7)["reviews"]
        self.assertEqual(only["outcome"]["later_key"], 3)
        self.assertEqual(list(only["outcome"])[-1], "later_key")
        self.assertEqual(only["reviewer"], {**LAUNCH, "later_key": "x"})
        self.assertEqual(result["totals"]["replies"]["count"], 0)

    def test_a_row_leaves_out_the_path_check(self) -> None:
        store = self.store
        stored = store.add("review", "post", review(
            paths_fixed=True, paths_ci=True, paths_configured=False))
        store.save()
        [only] = self.row(store.report(), 7)["reviews"]
        self.assertEqual(only["outcome"], {
            key: value for key, value in stored["outcome"].items()
            if key not in PATHS})
        self.assertEqual(list(only["outcome"]), [
            "verdict", "blocking", "optional", "pass", "resumed",
            "diff_lines", "diff_lines_since_previous",
            "findings_on_changed_lines", "closing_pass", "deferred",
            "merge_hold", "hold_item"])
        for args in (("--json",), ()):
            with self.subTest(args=args):
                code, out, err = store.run("--all-projects", *args)
                self.assertEqual((code, err), (0, ""))
                self.assertIn('"verdict"', out)
                self.assertNotIn("paths_", out)

    def test_lines_that_are_not_events_are_skipped_and_counted(self) -> None:
        store = self.store
        store.add("review", "post", review())
        store.save()
        with (store.directory / "events-2026-12.jsonl").open("ab") as stream:
            stream.write(b"\nnot json\n[1]\n{\"time\": 5}\n\xff\n"
                         + b"[" * 100000 + b"\n")
            # Python's decoder accepts these; JSON does not (REV-1).
            for constant in ("NaN", "Infinity", "-Infinity"):
                stream.write(b'{"time": "2026-12-01T09:59:00.000Z", "x": '
                             + constant.encode() + b"}\n")
            stream.write('{"time": "2026-12-01T09:59:00.000Z"}'
                         .encode("utf-16-le") + b"\n")
            stream.write(b"{\"time\": \"2026-12-01T09:5")
        result = store.report()
        self.assertEqual(result["store"],
                         {"files": 1, "events": 1, "skipped_lines": 10})
        self.assertTrue(self.row(result, 7)["approved"])

    def test_a_missing_store_prints_zeros(self) -> None:
        store = self.store
        empty = {
            "store": {"files": 0, "events": 0, "skipped_lines": 0},
            "scope": {"project": None, "since": None, "until": None},
            "pull_requests": [],
            "totals": {
                "pull_requests": {
                    "recorded": 0, "complete": 0, "approved": 0,
                    "passes": {}, "mean_passes": None,
                    "approved_before_last_pass": 0,
                },
                "reviews": {
                    "first_pass": {"reviews": 0, "blocking": 0,
                                   "optional": 0},
                    "later_passes": {
                        "reviews": 0, "blocking": 0, "optional": 0,
                        "measured_reviews": 0, "measured_findings": 0,
                        "findings_on_changed_lines": 0,
                        "first_pass_measured_reviews": 0,
                        "first_pass_measured_findings": 0,
                        "first_pass_measured_on_changed_lines": 0,
                        "findings_unchanged_since_first_pass": 0,
                    },
                },
                **EMPTY_WORDS,
            },
        }
        self.assertEqual(json.dumps(store.report()), json.dumps(empty))
        self.assertFalse(store.state.exists())
        for made in ("state", "state/agent-squad", "state/agent-squad/events"):
            with self.subTest(made=made):
                (store.root / made).mkdir()
                self.assertEqual(store.report(), empty)
        for name in ("events-2026-1.jsonl", "events-2026-12.jsonl.bak",
                     "events-26-12.jsonl", "notes.txt", "events-2026-12"):
            (store.directory / name).write_text("{\"time\": \"x\"}\n")
        self.assertEqual(store.report(), empty)
        self.assertEqual(sorted(os.listdir(store.directory)), sorted((
            "events-2026-1.jsonl", "events-2026-12.jsonl.bak",
            "events-26-12.jsonl", "notes.txt", "events-2026-12")))

    def test_a_store_that_cannot_be_read_ends_the_command(self) -> None:
        def make_link(store: Store, part: str) -> Path:
            target = store.root / "elsewhere"
            (store.root / part).rename(target)
            (store.root / part).symlink_to(target)
            return store.root / part

        def make_directory(store: Store, part: str) -> Path:
            (store.root / part).mkdir()
            return store.root / part

        def make_fifo(store: Store, part: str) -> Path:
            os.mkfifo(store.root / part)
            return store.root / part

        cases = (
            ("state/agent-squad", make_link),
            ("state/agent-squad/events", make_link),
            ("state/agent-squad/events/events-2026-12.jsonl", make_link),
            ("state/agent-squad/events/events-2026-11.jsonl", make_directory),
            ("state/agent-squad/events/events-2026-11.jsonl", make_fifo),
        )
        for part, make in cases:
            with self.subTest(part=part, make=make.__name__):
                store = Store(self)
                store.add("review", "post", review())
                store.save()
                path = make(store, part)

                def blocked(*_: object) -> None:
                    raise AssertionError("the command blocked")
                previous = signal.signal(signal.SIGALRM, blocked)
                signal.alarm(10)
                try:
                    code, out, err = store.run("--all-projects")
                finally:
                    signal.alarm(0)
                    signal.signal(signal.SIGALRM, previous)
                self.assertEqual((code, out), (1, ""))
                self.assertTrue(err.startswith("error: "), err)
                self.assertEqual(err.count("\n"), 1)
                self.assertIn(str(path), err)

    def test_the_two_forms_of_output(self) -> None:
        store = self.store
        store.approved_pr(7, 2)
        store.save()
        code, out, err = store.run("--all-projects", "--json")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(out.count("\n"), 1)
        self.assertTrue(out.endswith("}\n"))
        result = json.loads(out)
        code, out, err = store.run("--all-projects")
        self.assertEqual((code, err), (0, ""))
        lines = out.split("\n", 4)
        self.assertEqual(lines[:4], [
            "Pull requests: 1 recorded, 1 complete, 1 approved.",
            "Approved by pass 1: 0 of 1. By pass 2: 1 of 1.",
            "Five or more passes: 0 of 1. Mean: 2.00 passes.",
            "Later passes: reviews 1, findings 0; on lines changed since the"
            " previous reviewed head: 0 of 0 measured; unchanged since the"
            " first pass: 0 of 0 measured.",
        ])
        self.assertEqual(lines[4], json.dumps(result, indent=2) + "\n")

    def test_the_run_records_itself_after_reading(self) -> None:
        store = self.store
        store.approved_pr(7, 1)
        store.save()
        before = len(Path(store.directory / "events-2026-12.jsonl")
                     .read_text().splitlines())
        for run in range(2):
            with self.subTest(run=run):
                code, out, _ = store.run("--all-projects", "--json",
                                         recording=True)
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)["store"]["events"],
                                 before + run)
        written = [
            json.loads(line)
            for name in sorted(os.listdir(store.directory))
            for line in (store.directory / name).read_text().splitlines()
        ]
        self.assertEqual(len(written), before + 2)
        # Found by its command, whatever month the host clock is in (REV-4).
        mine = [event for event in written if event["group"] == "events"]
        self.assertEqual(len(mine), 2)
        own = mine[-1]
        self.assertEqual(
            {key: own[key] for key in ("schema_version", "project", "forge",
                                       "group", "command", "role", "pr",
                                       "issue", "exit_code", "outcome")},
            {"schema_version": events.SCHEMA_VERSION, "project": None,
             "forge": None, "group": "events", "command": "report",
             "role": None, "pr": None, "issue": None, "exit_code": 0,
             "outcome": None})
        self.assertEqual(list(own), list(events.FIELDS))

    def test_recording_off_creates_nothing(self) -> None:
        store = self.store
        code, out, _ = store.run("--all-projects")
        self.assertEqual(code, 0)
        self.assertFalse(store.state.exists())
        code, out, _ = store.run("--all-projects", recording=True)
        self.assertEqual(code, 0)
        self.assertEqual(len(os.listdir(store.directory)), 1)


if __name__ == "__main__":
    unittest.main()
