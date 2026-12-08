"""`events report` run in a fixture repository, on each fake forge (#198)."""

import json
from pathlib import Path
import shutil
import unittest

from tests.forge_support import ForgeFixture, ForgejoFixture, finding
from agent_squad.events import PATH_KEYS, SCHEMA_VERSION, project_id
from agent_squad.initialization import Configuration


def configured_project(f: ForgeFixture) -> str:
    """The project identifier of the fixture's configuration."""
    text = (f.repo / ".agent-squad/config.json").read_text()
    return project_id(Configuration.from_dict(json.loads(text)).forge)


def read_events(store: Path) -> list[dict]:
    return [
        json.loads(line)
        for path in sorted(store.glob("events-*.jsonl"))
        for line in path.read_text().splitlines()
    ]


class LoopReportTests:
    """The report of a two-pass loop, on the fake forge ``fixture`` names."""

    fixture = ForgeFixture

    def test_a_two_pass_loop_reports_one_complete_approved_row(self) -> None:
        f = self.fixture()
        self.addCleanup(f.close)
        f.initialize()
        f.candidate()
        f.create_pr()
        f.cli("reviewer", "launch", "--pr", "1")
        f.review("changes_requested", [finding()])
        fix = f.push("value = 1\nsecond = 20\nthird = 3\n")
        f.reply("REV-1", "Scripted fix.", disposition="fixed", sha=fix)
        f.reply("REV-1", "Scripted check.", verification="fixed")
        f.review("approved")
        store = Path(f.env["XDG_STATE_HOME"]) / "agent-squad/events"
        stored = read_events(store)
        launch = next(e["outcome"] for e in stored
                      if e["command"] == "launch")
        posted = [e for e in stored
                  if (e["group"], e["command"]) == ("review", "post")]
        calls = f.read_model()["calls"]
        herdr = f.herdr_model()
        # The records the run must leave unchanged hold the loop's calls.
        self.assertTrue(calls)
        self.assertTrue(herdr["calls"])
        self.assertIsNotNone(launch)
        result = f.cli("events", "report")
        self.assertEqual(f.read_model()["calls"], calls)
        self.assertEqual(f.herdr_model(), herdr)
        project = configured_project(f)
        self.assertEqual(result["scope"], {"project": project, "since": None,
                                           "until": None})
        self.assertEqual(result["store"]["events"], len(stored))
        [row] = result["pull_requests"]
        self.assertEqual(
            {key: row[key] for key in ("project", "pr", "complete",
                                       "approved", "passes",
                                       "first_approval")},
            {"project": project, "pr": 1, "complete": True,
             "approved": True, "passes": 2, "first_approval": 2})
        self.assertEqual(len(posted), 2)
        self.assertEqual(row["reviews"], [
            {"time": event["time"], "tool_version": event["tool_version"],
             "reviewer": launch,
             "outcome": {key: value for key, value in event["outcome"].items()
                         if key not in PATH_KEYS}}
            for event in posted
        ])
        self.assertTrue(all(key in posted[0]["outcome"] for key in PATH_KEYS))
        self.assertEqual(row["replies"], {
            "count": 2, "disposition": {"fixed": 1},
            "verification": {"fixed": 1}, "rejection": {}})
        own = [e for e in read_events(store) if e["group"] == "events"][-1]
        self.assertEqual(
            {key: own[key] for key in ("schema_version", "project", "forge",
                                       "group", "command", "role", "pr",
                                       "issue", "outcome")},
            {"schema_version": stored[-1]["schema_version"],
             "project": project, "forge": stored[-1]["forge"],
             "group": "events", "command": "report", "role": None,
             "pr": None, "issue": None, "outcome": None})


class GitHubLoopReportTests(LoopReportTests, unittest.TestCase):
    fixture = ForgeFixture


class ForgejoLoopReportTests(LoopReportTests, unittest.TestCase):
    fixture = ForgejoFixture


class ScopeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = ForgeFixture()
        self.addCleanup(self.f.close)
        self.store = Path(self.f.env["XDG_STATE_HOME"]) / (
            "agent-squad/events")

    def test_the_configured_repository_or_every_project(self) -> None:
        f = self.f
        f.initialize()
        project = configured_project(f)
        other = "f" * 16
        lines = [
            {"schema_version": SCHEMA_VERSION, "time": time,
             "project": owner, "group": "review", "command": "post",
             "pr": pr, "outcome": {
                 "verdict": "approved", "blocking": 0, "optional": 0,
                 "pass": 1, "findings_on_changed_lines": None}}
            for time, owner, pr in (
                ("2026-01-01T00:00:00.000Z", other, 3),
                ("2026-01-01T00:00:01.000Z", project, 12),
                ("2026-01-01T00:00:02.000Z", other, 2),
                ("2026-01-01T00:00:03.000Z", project, 4),
            )
        ]
        (self.store / "events-2026-01.jsonl").write_text(
            "".join(json.dumps(line) + "\n" for line in lines))
        mine = f.cli("events", "report")
        self.assertEqual(
            [(r["project"], r["pr"]) for r in mine["pull_requests"]],
            [(project, 4), (project, 12)])
        self.assertEqual(mine["scope"]["project"], project)
        every = f.cli("events", "report", "--all-projects")
        self.assertEqual(
            [(r["project"], r["pr"]) for r in every["pull_requests"]],
            sorted([(project, 4), (project, 12), (other, 2), (other, 3)]))
        self.assertIsNone(every["scope"]["project"])
        # Found by its command, whatever month the host clock is in (REV-4).
        own = [e for e in read_events(self.store)
               if e["group"] == "events"][-1]
        self.assertEqual(
            (own["group"], own["command"], own["project"], own["forge"],
             own["outcome"]),
            ("events", "report", None, None, None))
        # A configuration that cannot be loaded ends the command as it ends
        # the repository commands, unless --all-projects reads none.
        shutil.copyfile(f.repo / ".agent-squad/config.json",
                        f.root / "config.json")
        (f.repo / ".agent-squad/config.json").write_text("{}")
        result = f.cli("events", "report", expected=1)
        self.assertIn("agent-squad init", result["error"])
        f.cli("events", "report", "--all-projects")

    def test_outside_a_repository(self) -> None:
        f = self.f
        outside = f.root / "outside"
        outside.mkdir()
        result = f.cli("events", "report", expected=1, cwd=outside)
        self.assertTrue(result["error"].startswith("error: "))
        self.assertEqual(
            f.cli("events", "report", "--all-projects", cwd=outside)["store"],
            {"files": 1, "events": 1, "skipped_lines": 0})
        self.assertEqual(
            [(e["group"], e["command"], e["exit_code"], e["project"])
             for e in read_events(self.store)],
            [("events", "report", 1, None), ("events", "report", 0, None)])


if __name__ == "__main__":
    unittest.main()
