"""Each CLI process appends one content-free event to its store (#148)."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import unittest
from unittest.mock import patch

from tests.forge_support import (
    REVIEW, TASK, ForgeFixture, ForgejoFixture, finding, plumbing_commit,
)
from agent_squad import commands
from agent_squad.anchors import (
    changed_line_count, changed_lines, commentable_lines, parse_diff,
)
from agent_squad.cli import parser
from agent_squad.initialization import AgentSquadError
from agent_squad.events import FIELDS, OUTCOME_FIELDS, subcommands
from agent_squad.skills import packaged_skill


def month() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m")


class EventStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.f = ForgeFixture()
        self.addCleanup(self.f.close)
        self.store = self.f.root / "state/agent-squad/events"

    def run_cli(self, *args: str,
                **env: str) -> subprocess.CompletedProcess[str]:
        saved = dict(self.f.env)
        self.f.env.update(env)
        try:
            return self.f.run([sys.executable, "-m", "agent_squad", *args],
                              cwd=self.f.worktree)
        finally:
            self.f.env = saved

    def events(self) -> list[dict]:
        return [
            json.loads(line)
            for path in sorted(self.store.glob("events-*.jsonl"))
            for line in path.read_text().splitlines()
        ]

    def project(self) -> str:
        forge = json.loads(
            (self.f.repo / ".agent-squad/config.json").read_text())["forge"]
        text = "\n".join((forge["kind"], forge.get("base_url", ""),
                          forge["owner"], forge["repo"]))
        return hashlib.sha256(text.encode()).hexdigest()[:16]

    def test_success_failure_and_refusal_each_append_one_event(self) -> None:
        self.f.initialize()
        self.f.candidate()
        self.f.create_pr()
        pr = 1  # The fixtures' first PR.
        project = self.project()
        for args, exit_code, fields in (
            (("issue", "view", "--issue", "1"), 0,
             {"group": "issue", "command": "view", "issue": 1, "pr": None,
              "role": None}),
            (("issue", "view", "--issue", "404"), 1,
             {"group": "issue", "command": "view", "issue": 404}),
            (("pr", "merge", "--as", "implementer", "--pr", str(pr)), 4,
             {"group": "pr", "command": "merge", "role": "implementer",
              "pr": pr, "issue": None}),
        ):
            with self.subTest(args=args):
                before = len(self.events())
                result = self.run_cli(*args)
                self.assertEqual(result.returncode, exit_code, result.stderr)
                written = self.events()
                self.assertEqual(len(written), before + 1)
                event = written[-1]
                self.assertEqual(list(event), list(FIELDS))
                self.assertEqual(
                    {k: event[k] for k in fields}, fields)
                self.assertEqual(
                    (event["exit_code"], event["project"], event["forge"]),
                    (exit_code, project, "github"),
                )
        # init records the configuration it wrote.
        self.assertEqual(
            [(e["group"], e["command"], e["exit_code"], e["project"])
             for e in self.events()[:2]],
            [("init", None, 0, project), ("pr", "create", 0, project)],
        )

    def test_usage_errors_are_recorded_and_help_is_not(self) -> None:
        for args in (("--help",), ("--version",), ("pr", "--help"),
                     ("pr", "merge", "--help")):
            with self.subTest(args=args):
                self.assertEqual(self.run_cli(*args).returncode, 0)
        self.assertFalse(self.store.exists())
        result = self.run_cli("pr", "merge", "--pr", "1")
        self.assertEqual(result.returncode, 2)
        [event] = self.events()
        self.assertEqual(
            {k: event[k] for k in ("group", "command", "role", "pr",
                                   "issue", "exit_code", "project")},
            {"group": "pr", "command": "merge", "role": None, "pr": None,
             "issue": None, "exit_code": 2, "project": None},
        )

    def test_disabled_recording_appends_nothing(self) -> None:
        self.f.env["AGENT_SQUAD_EVENTS"] = "off"
        self.f.initialize()
        for args in (("issue", "view", "--issue", "1"),
                     ("issue", "view", "--issue", "404"), ("MARKER",)):
            self.run_cli(*args)
        self.assertFalse((self.f.root / "state").exists())

    def test_an_unwritable_store_leaves_every_run_unchanged(self) -> None:
        self.f.initialize()
        elsewhere = self.f.root / "elsewhere"
        elsewhere.mkdir()
        target = elsewhere / "target.jsonl"
        target.write_text("")
        blocked = self.f.root / "blocked"
        blocked.write_text("")
        name = f"events-{month()}.jsonl"

        def linked_directory() -> None:
            self.store.parent.mkdir(parents=True)
            self.store.symlink_to(elsewhere, target_is_directory=True)

        def linked_owner() -> None:
            self.store.parent.parent.mkdir(parents=True)
            self.store.parent.symlink_to(elsewhere, target_is_directory=True)

        def linked_file() -> None:
            self.store.mkdir(parents=True)
            (self.store / name).symlink_to(target)

        def fifo() -> None:
            self.store.mkdir(parents=True)
            os.mkfifo(self.store / name)

        breakages = {
            "state directory is a file": (lambda: None,
                                          {"XDG_STATE_HOME": str(blocked)}),
            "events directory is a link": (linked_directory, {}),
            "agent-squad directory is a link": (linked_owner, {}),
            "month file is a link": (linked_file, {}),
            "month file is a FIFO": (fifo, {}),
        }
        commands = (("issue", "view", "--issue", "1"),
                    ("issue", "view", "--issue", "404"),
                    ("pr", "merge", "--pr", "1"))
        expected = {
            args: self.run_cli(*args, AGENT_SQUAD_EVENTS="off")
            for args in commands
        }
        for label, (prepare, env) in breakages.items():
            with self.subTest(breakage=label):
                shutil.rmtree(self.f.root / "state", ignore_errors=True)
                prepare()
                for args in commands:
                    actual = self.run_cli(*args, **env)
                    self.assertEqual(
                        (actual.returncode, actual.stdout, actual.stderr),
                        (expected[args].returncode, expected[args].stdout,
                         expected[args].stderr),
                    )
                self.assertEqual(sorted(elsewhere.iterdir()), [target])
                self.assertEqual(target.read_text(), "")
                self.assertEqual(blocked.read_text(), "")
        self.assertEqual(month(), name[7:14], "the month changed mid-test")

    def test_store_modes_and_one_file_per_month(self) -> None:
        self.f.initialize()
        self.run_cli("issue", "view", "--issue", "1")
        files = list(self.store.iterdir())
        self.assertEqual([path.name for path in files],
                         [f"events-{month()}.jsonl"])
        self.assertEqual(len(files[0].read_text().splitlines()), 2)
        for path, mode in ((self.store.parent, 0o700), (self.store, 0o700),
                           (files[0], 0o600)):
            with self.subTest(path=path):
                self.assertEqual(stat.S_IMODE(path.lstat().st_mode), mode)

    def test_doctor_reports_the_store_and_never_fails_on_it(self) -> None:
        def row(result: dict) -> dict:
            [match] = [d for d in result["diagnostics"]
                       if d["check"] == "event store"]
            return match

        unconfigured = self.f.cli("doctor", expected=1)
        self.assertEqual(
            [d["check"] for d in unconfigured["diagnostics"]],
            ["repository and configuration", "event store"],
        )
        self.f.initialize()
        result = self.f.cli("doctor")
        self.assertTrue(result["ok"])
        self.assertEqual(row(result)["severity"], "pass")
        self.assertEqual(row(result)["detail"], f"writable: {self.store}")
        blocked = self.f.root / "blocked"
        blocked.write_text("")
        self.f.env["XDG_STATE_HOME"] = str(blocked)
        result = self.f.cli("doctor")
        self.assertTrue(result["ok"])
        self.assertEqual(row(result)["severity"], "warn")
        self.assertTrue(row(result)["detail"].startswith(
            f"not writable: {blocked}/agent-squad/events: "))
        self.f.env["AGENT_SQUAD_EVENTS"] = "off"
        result = self.f.cli("doctor")
        self.assertTrue(result["ok"])
        self.assertEqual(
            (row(result)["severity"], row(result)["detail"]),
            ("pass", "recording disabled by AGENT_SQUAD_EVENTS=off"),
        )

    def test_events_hold_no_argument_text(self) -> None:
        markers = {
            "account": "MarkerAccountQ7", "branch": "MarkerBranchQ7",
            "title": "MarkerTitleQ7", "path": "MarkerPathQ7",
            "word": "MarkerWordQ7", "role": "MarkerRoleQ7",
            "finding": "REV-424242", "directory": "MarkerDirectoryQ7",
            "secret": "MarkerSecretQ7", "profile": "MarkerProfileQ7",
            "shaped": "MarkerShapedQ7",
        }
        body = self.f.write(markers["path"] + ".md", "Marker body.\n")
        self.run_cli("init", "--implementer-account", markers["account"],
                     "--reviewer-account", "reviewer",
                     "--base-branch", markers["branch"])
        self.f.initialize()
        # Only the model and the effort level of start_args are recorded.
        path = self.f.repo / ".agent-squad/config.json"
        config = json.loads(path.read_text())
        config["reviewer"].update(kind="codex", start_args=[
            "--add-dir", str(self.f.root / markers["directory"]),
            "-c", f'api_key="{markers["secret"]}"',
            "-c", f"model_provider={markers['secret']}",
            "-p", markers["profile"], "-m", "gpt-6.2-sol",
            # The value of another option, shaped like a -c model form.
            # (Codex refuses a value that looks like an option.)
            "--enable", f"model={markers['shaped']}",
            "-c", "model_reasoning_effort=high",
        ])
        path.write_text(json.dumps(config))
        head = self.f.candidate()
        self.f.create_pr()
        pr = "1"
        self.run_cli("reviewer", "launch", "--pr", pr)
        self.f.review("changes_requested", [finding(), finding(
            "optional", markers["title"], line=3)])
        self.f.reply("REV-1", markers["word"], disposition="rejected")
        self.f.reply("REV-2", markers["word"], disposition="rejected",
                     deferred_to=1)
        self.f.decision(budget=4, body=markers["word"])
        self.run_cli("stop", "post", "--as", "reviewer", "--pr", pr,
                     "--head", head, "--reason", "scope", "--body", body)
        for args in (
            ("issue", "create", "--as", "implementer", "--title",
             markers["title"], "--body", body),
            ("issue", "comment", "--as", "implementer", "--issue", "1",
             "--body", body),
            ("review-worktree", "create", "--pr", pr, "--head", head),
            ("thread", "reply", "--as", "implementer", "--pr", pr,
             "--finding", markers["finding"], "--body", body),
            (markers["word"],), ("pr", markers["word"]),
            ("pr", "head", "--as", markers["role"], "--pr", pr),
            ("pr", "head", "--pr", markers["word"]),
        ):
            self.run_cli(*args)
        text = "".join(path.read_text()
                       for path in self.store.glob("events-*.jsonl"))
        for label, marker in {**markers, "head": head, "base": self.f.base,
                              "root": str(self.f.root),
                              "any finding": "REV-"}.items():
            with self.subTest(marker=label):
                self.assertNotIn(marker, text)
        groups = subcommands(parser())
        written = self.events()
        self.assertEqual(len(written), 17)
        self.assertEqual(
            [e["command"] for e in written if e["outcome"] is not None],
            ["launch", "post", "reply", "reply", "post", "post"])
        launch = next(e for e in written if e["command"] == "launch")
        self.assertEqual(
            (launch["outcome"]["model"], launch["outcome"]["effort"]),
            ("gpt-6.2-sol", "high"))
        for event in written:
            with self.subTest(event=event):
                self.assertIn(event["group"], [*groups, None])
                if event["group"] is not None:
                    self.assertIn(
                        event["command"],
                        [*subcommands(groups[event["group"]]), None])
                self.assertIn(event["role"], ("implementer", "reviewer", None))
                self.assertIn(event["forge"], ("github", "forgejo", None))
                for key in ("pr", "issue"):
                    self.assertIn(type(event[key]), (int, type(None)))
                for value in (event["outcome"] or {}).values():
                    self.assertIn(type(value), (int, bool, str, type(None)))


# Logs each file open of the installed Reviewer skill, from every process
# that imports it, to SKILL_OPENS_LOG.
SKILL_OPENS_HOOK = '''
import os
import sys

_LOG = os.environ.get("SKILL_OPENS_LOG")


def _opened(event, args):
    if event == "open" and _LOG and isinstance(args[0], (str, bytes)):
        name = os.fsdecode(args[0])
        if name.endswith("squad-reviewer/SKILL.md"):
            with open(_LOG, "a") as stream:
                stream.write(name + "\\n")


sys.addaudithook(_opened)
'''


def read_events(store: Path) -> list[dict]:
    return [
        json.loads(line)
        for path in sorted(store.glob("events-*.jsonl"))
        for line in path.read_text().splitlines()
    ]


def digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()[:16]


def wrap_git(f: ForgeFixture) -> Path:
    """Log every ``git`` invocation of the fixture; return the log.

    ``OUTCOME_GIT_FAIL`` in the environment fails each ``--numstat`` diff,
    and ``OUTCOME_PATHS_FAIL`` each diff of the path check, which alone
    passes ``--no-renames`` (#200).
    ``OUTCOME_GIT_DENY_FETCH`` names a number n and refuses every fetch
    after the first n the log holds, so a test empties the log before the
    run it measures.
    A line ends with `` [local]`` when the process ran
    with ``GIT_NO_LAZY_FETCH=1`` and an empty ``GIT_ALLOW_PROTOCOL``.
    ``OUTCOME_FAIL_COMMIT`` and ``OUTCOME_FAIL_WORD`` fail with exit 128,
    as Git fails on a missing object, each such process whose arguments
    hold the word and then the commit (#228).
    """
    log = f.root / "git.log"
    log.write_text("")
    real = shutil.which("git", path=f.env["PATH"])
    wrapper = f.bin / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = fetch ] && [ -n "$OUTCOME_GIT_DENY_FETCH" ] \\\n'
        '    && [ "$(grep -c "^fetch " "$OUTCOME_GIT_LOG")" \\\n'
        '        -ge "$OUTCOME_GIT_DENY_FETCH" ]; then\n'
        '  printf "refused %s\\n" "$*" >> "$OUTCOME_GIT_LOG"\n'
        '  echo "injected fetch refusal" >&2\n'
        "  exit 1\n"
        "fi\n"
        "mark=\n"
        'if [ "$GIT_NO_LAZY_FETCH" = 1 ] \\\n'
        '    && [ "${GIT_ALLOW_PROTOCOL+set}$GIT_ALLOW_PROTOCOL" = set ]\n'
        "then\n"
        '  mark=" [local]"\n'
        "fi\n"
        'printf "%s%s\\n" "$*" "$mark" >> "$OUTCOME_GIT_LOG"\n'
        'if [ -n "$mark" ] && [ -n "$OUTCOME_FAIL_COMMIT" ]; then\n'
        '  case " $* " in\n'
        '    *" $OUTCOME_FAIL_WORD "*" $OUTCOME_FAIL_COMMIT "*)\n'
        '      echo "injected git failure" >&2; exit 128;;\n'
        '  esac\n'
        'fi\n'
        'case " $* " in *" --numstat "*)\n'
        '  [ -n "$OUTCOME_GIT_FAIL" ] && exit 1;;\n'
        "esac\n"
        'case " $* " in *" --no-renames "*)\n'
        '  [ -n "$OUTCOME_PATHS_FAIL" ] && exit 1;;\n'
        "esac\n"
        f'exec "{real}" "$@"\n'
    )
    wrapper.chmod(0o755)
    f.env["OUTCOME_GIT_LOG"] = str(log)
    return log


def remote_reads(log: Path) -> list[str]:
    """The logged ``git`` invocations that reach a remote."""
    return [
        line for line in log.read_text().splitlines()
        if {"fetch", "ls-remote", "pull", "push", "clone"} & set(line.split())
    ]


def git_version() -> tuple[int, ...]:
    """The installed Git's major and minor version."""
    text = subprocess.run(
        ["git", "version"], capture_output=True, text=True, check=True,
    ).stdout
    return tuple(int(number) for number in re.findall(r"\d+", text)[:2])


def forge_calls(f: ForgeFixture, start: int) -> list:
    """What each fake-forge call after the first ``start`` asked for."""
    return [
        call["arguments"] if "arguments" in call
        else [call["method"], call["path"]]
        for call in f.read_model()["calls"][start:]
    ]


def outcomes(f: ForgeFixture, group: str, command: str) -> list:
    """The outcomes of the events ``f`` recorded for one command."""
    return [
        event["outcome"] for event in read_events(
            Path(f.env["XDG_STATE_HOME"]) / "agent-squad/events")
        if (event["group"], event["command"]) == (group, command)
    ]


# The keys #200 adds to the outcome of a review without a merge hold, of a
# PR that touches no file of a built-in group, in a repository without
# configured patterns.
NO_HOLD_OR_PATHS = {
    "merge_hold": False, "hold_item": None, "paths_fixed": False,
    "paths_instructions": False, "paths_ci": False,
    "paths_configured": None,
}


# The pass-1 head of the tests of #228, and the lines that the heads of
# passes 2 and 3 change: line 2 and 5 since pass 1, line 3 since pass 2.
SEVEN = ("value = 1", "second = 2", "third = 3", "fourth = 4", "fifth = 5",
         "sixth = 6", "seventh = 7")
PASS_2 = {2: "second = 20", 5: "fifth = 50"}
PASS_3 = {**PASS_2, 3: "third = 30"}


def seven(f: ForgeFixture, changes: dict[int, str]) -> str:
    """Push the seven lines with ``changes``; return the head."""
    return f.push("".join(
        changes.get(number, line) + "\n"
        for number, line in enumerate(SEVEN, 1)))


def without_commits(value: object) -> str:
    """``value`` as JSON with its commit IDs replaced, so runs in fixtures
    with their own commits compare."""
    return re.sub(r"\b[0-9a-f]{40}\b", "<commit>",
                  json.dumps(value, sort_keys=True))


def strand_draft(f: ForgeFixture, head: str, verdict: str = "needs_human",
                 text: str = REVIEW) -> None:
    """Give the fake GitHub a stranded tagged draft, review 50, which
    ``review post`` submits before it publishes (REV-2)."""
    model = f.read_model()
    model["prs"]["1"]["reviews"].append({
        "id": 50, "user": {"login": "reviewer"}, "commit_id": head,
        "state": "PENDING", "submitted_at": None,
        "body": f"AGENT_SQUAD/0.5.0 REVIEW pr=1 head={head}"
                f" base={f.base} verdict={verdict}\n\n{text}",
    })
    f.save_model(model)


# Wraps commands.record_value in each CLI process: logs every call to
# RECORD_VALUE_LOG, and raises when RECORD_VALUE_FAIL is set (REV-20).
RECORD_VALUE_HOOK = '''
import os

if os.environ.get("RECORD_VALUE_LOG"):
    from agent_squad import commands

    _original = commands.record_value

    def _logged(value):
        with open(os.environ["RECORD_VALUE_LOG"], "a") as stream:
            stream.write("called\\n")
        if os.environ.get("RECORD_VALUE_FAIL"):
            raise commands.AgentSquadError("synthetic outcome error")
        return _original(value)

    commands.record_value = _logged
'''


class OutcomeTests:
    """Each command's outcome, on the fake forge ``fixture`` names."""

    fixture = ForgeFixture
    # Settings that make a review's thread roots fail to post.
    root_failure: dict = {}

    def fresh(self) -> tuple[ForgeFixture, str]:
        """Another fixture of this forge with a pull request; and its head."""
        f = self.fixture()
        self.addCleanup(f.close)
        f.initialize()
        head = f.candidate()
        f.create_pr()
        return f, head

    def setUp(self) -> None:
        self.f, self.head = self.fresh()
        self.store = Path(self.f.env["XDG_STATE_HOME"]) / "agent-squad/events"

    def last(self, group: str, command: str | None,
             exit_code: int = 0) -> dict | None:
        """The latest event's outcome, checking its command and exit."""
        event = read_events(self.store)[-1]
        self.assertEqual(list(event), list(FIELDS))
        self.assertEqual(event["schema_version"], 5)
        self.assertEqual(
            (event["group"], event["command"], event["exit_code"]),
            (group, command, exit_code),
        )
        if event["outcome"] is not None:
            self.assertEqual(list(event["outcome"]),
                             list(OUTCOME_FIELDS[group, command]))
        return event["outcome"]

    def configure_reviewer(self, kind: str, start_args: list[str]) -> None:
        path = self.f.repo / ".agent-squad/config.json"
        config = json.loads(path.read_text())
        config["reviewer"].update(kind=kind, start_args=start_args)
        path.write_text(json.dumps(config))

    def stop(self, reason: str, expected: int = 0) -> dict:
        return self.f.cli(
            "stop", "post", "--as", "reviewer", "--pr", "1", "--head",
            self.head, "--reason", reason, "--body",
            self.f.write("stop.md", "Scripted remaining problems."),
            expected=expected,
        )

    def push_lines(self, *lines: str) -> str:
        self.head = self.f.push("".join(line + "\n" for line in lines))
        return self.head

    def test_each_command_records_its_outcome(self) -> None:
        f = self.f
        self.configure_reviewer(
            "claude", ["--model", "claude-opus-5-5", "--effort=high"])
        f.cli("reviewer", "launch", "--pr", "1")
        self.assertEqual(self.last("reviewer", "launch"), {
            "reviewer_kind": "claude", "model": "claude-opus-5-5",
            "effort": "high",
            "reviewer_skill": digest(packaged_skill("squad-reviewer")),
        })
        f.review("changes_requested", [
            finding(), finding("optional", "Optional", line=3)])
        self.assertEqual(self.last("review", "post"), {
            "verdict": "changes_requested", "blocking": 1, "optional": 1,
            "pass": 1, "resumed": False, "diff_lines": 2,
            "diff_lines_since_previous": None,
            "findings_on_changed_lines": None,
            "findings_unchanged_since_first_pass": None,
            "closing_pass": False, "deferred": 0,
            **NO_HOLD_OR_PATHS,
        })
        for fid, options, expected in (
            ("REV-1", {"disposition": "rejected"},
             {"disposition": "rejected", "verification": None,
              "rejection": None}),
            ("REV-1", {"verification": "rejection-accepted"},
             {"disposition": None, "verification": "rejection-accepted",
              "rejection": None}),
            ("REV-2", {"disposition": "rejected", "not_pursued": True},
             {"disposition": "rejected", "verification": None,
              "rejection": "not-pursued"}),
            ("REV-2", {"disposition": "rejected", "deferred_to": 1},
             {"disposition": "rejected", "verification": None,
              "rejection": "deferred"}),
            # A reply without a tagged line still has an outcome.
            ("REV-1", {},
             {"disposition": None, "verification": None,
              "rejection": None}),
        ):
            with self.subTest(fid=fid, options=options):
                f.reply(fid, "Scripted reply prose.", **options)
                self.assertEqual(self.last("thread", "reply"), expected)
        f.decision(fid="REV-1")
        self.assertEqual(self.last("decision", "post"), {
            "kind": "finding", "merge_instruction": None,
            "recommendation": "followed", "budget": None,
            "task_amended": False, "reused": False,
        })
        f.decision(budget=5, recommendation="changed")
        self.assertEqual(self.last("decision", "post"), {
            "kind": "budget", "merge_instruction": None,
            "recommendation": "changed", "budget": 5,
            "task_amended": False, "reused": False,
        })
        f.decision(merge_instruction="record")
        self.assertEqual(self.last("decision", "post"), {
            "kind": None, "merge_instruction": "record",
            "recommendation": None, "budget": None,
            "task_amended": False, "reused": False,
        })
        self.stop("scope")
        self.assertEqual(self.last("stop", "post"), {"reason": "scope"})
        # Refused runs record no outcome.
        f.cli("reviewer", "launch", "--pr", "1", expected=4)
        self.assertIsNone(self.last("reviewer", "launch", 4))
        f.decision(budget=6, expected=4)
        self.assertIsNone(self.last("decision", "post", 4))
        f.review("approved", [finding()], expected=4)
        self.assertIsNone(self.last("review", "post", 4))
        # So do a usage error and a command without an outcome.
        f.cli("stop", "post", "--as", "reviewer", "--pr", "1", expected=2)
        self.assertIsNone(self.last("stop", "post", 2))
        f.status()
        self.assertIsNone(self.last("status", None))
        f.cli("reviewer", "close", "--pr", "1")
        self.assertIsNone(self.last("reviewer", "close"))

    def test_a_second_pass_measures_the_change_since_the_first(self) -> None:
        f = self.f
        self.push_lines("value = 1", "second = 2", "third = 3", "fourth = 4",
                        "fifth = 5")
        f.review("changes_requested", [finding()])
        self.push_lines("value = 1", "second = 2", "third = 30",
                        "fourth = 4", "fifth = 50")
        f.review("changes_requested", [
            # A changed line, an unchanged one beside it, and a range whose
            # start_line alone changed. Each starts on its own line, as
            # Forgejo's conversation anchors require.
            finding(title="Changed", line=5),
            finding("optional", "Beside", line=2),
            {**finding(title="Range", line=4), "start_line": 3},
            finding("optional", "Unchanged", line=1),
        ])
        self.assertEqual(self.last("review", "post"), {
            "verdict": "changes_requested", "blocking": 2, "optional": 2,
            "pass": 2, "resumed": False, "diff_lines": 4,
            "diff_lines_since_previous": 4,
            "findings_on_changed_lines": 2,
            "findings_unchanged_since_first_pass": 2,
            "closing_pass": False, "deferred": 0,
            **NO_HOLD_OR_PATHS,
        })

    def test_an_equal_or_unrelated_previous_head(self) -> None:
        f = self.f
        f.review("approved")
        f.review("approved")
        self.assertEqual(self.last("review", "post"), {
            "verdict": "approved", "blocking": 0, "optional": 0, "pass": 2,
            "resumed": False, "diff_lines": 2,
            "diff_lines_since_previous": 0, "findings_on_changed_lines": 0,
            "findings_unchanged_since_first_pass": 0,
            "closing_pass": False, "deferred": 0,
            **NO_HOLD_OR_PATHS,
        })
        # A rewritten branch: the reviewed head is no longer an ancestor.
        f.git("reset", "--hard", f.base, cwd=f.worktree)
        (f.worktree / "example.py").write_text("value = 1\nother = 2\n")
        f.git("commit", "-am", "test: rewrite", cwd=f.worktree)
        f.git("push", "--force", "origin", "HEAD", cwd=f.worktree)
        f.review("needs_human")
        self.assertEqual(self.last("review", "post"), {
            "verdict": "needs_human", "blocking": 0, "optional": 0,
            "pass": 3, "resumed": False, "diff_lines": 1,
            "diff_lines_since_previous": None,
            "findings_on_changed_lines": None,
            "findings_unchanged_since_first_pass": None,
            "closing_pass": False, "deferred": 0,
            **NO_HOLD_OR_PATHS,
        })

    def test_a_third_pass_counts_findings_unchanged_since_the_first(
        self,
    ) -> None:
        # #228: at pass 3, line 3 is changed since pass 2, line 2 since
        # pass 1 only, and line 7 since neither.
        for ranged in (False, True):
            with self.subTest(ranged=ranged):
                f, _ = self.fresh()
                seven(f, {})
                f.review("changes_requested", [finding()])
                self.assertIsNone(outcomes(f, "review", "post")[-1][
                    "findings_unchanged_since_first_pass"])
                seven(f, PASS_2)
                f.review("changes_requested", [
                    finding(title="Changed", line=5),
                    finding("optional", "Unchanged", line=1),
                    finding(title="Also changed", line=2),
                ])
                second = outcomes(f, "review", "post")[-1]
                self.assertEqual(
                    (second["pass"], second["findings_on_changed_lines"],
                     second["findings_unchanged_since_first_pass"]),
                    (2, 2, 1))
                seven(f, PASS_3)
                threads = [
                    finding(title="Since pass 2", line=3),
                    finding("optional", "Since pass 1", line=2),
                    finding(title="Unchanged", line=7),
                ]
                if ranged:
                    # Its start_line alone changed since pass 1, and not
                    # since pass 2.
                    threads.append(
                        {**finding("optional", "Range", line=6),
                         "start_line": 5})
                f.review("changes_requested", threads)
                third = outcomes(f, "review", "post")[-1]
                self.assertEqual(list(third),
                                 list(OUTCOME_FIELDS["review", "post"]))
                keys = list(third)
                self.assertEqual(
                    keys[keys.index("findings_on_changed_lines") + 1],
                    "findings_unchanged_since_first_pass")
                self.assertEqual(
                    (third["pass"], third["blocking"] + third["optional"],
                     third["diff_lines_since_previous"],
                     third["findings_on_changed_lines"],
                     third["findings_unchanged_since_first_pass"]),
                    (3, len(threads), 2, 1, 1))

    def test_a_pass_at_the_previous_head_counts_since_the_first(
        self,
    ) -> None:
        # #228: a diff between a head and itself has no changed line.
        f = self.f
        seven(f, {})
        f.review("changes_requested", [finding()])
        # The pass-1 head is the previous reviewed head and head.
        f.review("changes_requested", [
            finding(title="One", line=1), finding("optional", "Two", line=3)])
        self.assertEqual(
            [self.last("review", "post")[key] for key in (
                "pass", "diff_lines_since_previous",
                "findings_on_changed_lines",
                "findings_unchanged_since_first_pass")],
            [2, 0, 0, 2])
        seven(f, {2: "second = 20"})
        f.review("changes_requested", [finding(title="Three", line=4)])
        # Only the previous reviewed head is head; line 2 is changed since
        # pass 1.
        f.review("changes_requested", [
            finding(title="Changed", line=2),
            finding("optional", "Unchanged", line=1)])
        self.assertEqual(
            [self.last("review", "post")[key] for key in (
                "pass", "diff_lines_since_previous",
                "findings_on_changed_lines",
                "findings_unchanged_since_first_pass")],
            [4, 0, 0, 1])

    def rerun(self, f: ForgeFixture, log: Path, **env: str) -> tuple:
        """Run ``f``'s last command again with ``env`` added: its exit
        code, output, forge calls, and fetches."""
        arguments = f.history[-1]["command"][1:]
        saved = dict(f.env)
        f.env.update(env)
        log.write_text("")
        start = len(f.read_model()["calls"])
        try:
            result = f.run(
                [sys.executable, "-m", "agent_squad", *arguments, "--json"],
                cwd=f.worktree)
        finally:
            f.env = saved
        return (result.returncode, result.stdout, result.stderr,
                forge_calls(f, start), remote_reads(log))

    def test_a_branch_rewritten_after_the_first_pass(self) -> None:
        # #228: the pass-1 head is no ancestor of a later head.
        f = self.f
        first = seven(f, {})
        f.review("changes_requested", [finding()])
        f.git("reset", "--hard", f.base, cwd=f.worktree)
        (f.worktree / "example.py").write_text(
            "".join(line + "\n" for line in SEVEN[:4]))
        f.git("commit", "-am", "test: rewrite", cwd=f.worktree)
        f.git("push", "--force", "origin", "HEAD", cwd=f.worktree)
        f.review("changes_requested", [finding(line=3)])
        self.assertEqual(
            [self.last("review", "post")[key] for key in (
                "pass", "findings_on_changed_lines",
                "findings_unchanged_since_first_pass")],
            [2, None, None])
        head = f.push("value = 1\nsecond = 2\nthird = 30\nfourth = 4\n")
        f.review("changes_requested", [
            finding(title="Changed", line=3),
            finding("optional", "Unchanged", line=1)])
        third = self.last("review", "post")
        self.assertEqual(
            [third[key] for key in (
                "pass", "findings_on_changed_lines",
                "findings_unchanged_since_first_pass")],
            [3, 1, None])
        self.assertEqual(
            f.run(["git", "merge-base", "--is-ancestor", first, head])
            .returncode, 1)

    def test_a_missing_first_pass_head_loses_only_its_key(self) -> None:
        # #228: review post fetches every reviewed head before it publishes
        # and fails when it cannot, so a missing pass-1 head reaches the
        # outcome only when it goes after that fetch. The outcome of a pass
        # 3 is computed here from that pass's read, as review post does,
        # and with a pass-1 head that the repository does not hold.
        f = self.f
        seven(f, {})
        f.review("changes_requested", [finding()])
        seven(f, PASS_2)
        f.review("changes_requested", [finding(title="Second", line=5)])
        head = seven(f, PASS_3)
        threads = [
            finding(title="Since pass 2", line=3),
            finding("optional", "Since pass 1", line=2),
            finding(title="Unchanged", line=7),
        ]
        f.review("changes_requested", threads)
        recorded = outcomes(f, "review", "post")[-1]
        state = f.status()
        missing = "0123456789abcdef" * 2 + "01234567"
        self.assertEqual(
            f.run(["git", "merge-base", "--is-ancestor", missing, head])
            .returncode, 128)

        def compute(first: str) -> dict:
            reviews = [{**state["reviews"][0], "head": first},
                       *state["reviews"][1:]]
            return commands.review_outcome(
                f.worktree, f.base, head, commands.load_threads(threads),
                ["REV-3", "REV-4", "REV-5"], False,
                {"id": state["reviews"][2]["id"],
                 "state": {**state, "reviews": reviews}},
            )()

        found = compute(state["reviews"][0]["head"])
        self.assertEqual(found, recorded)
        self.assertEqual(found["findings_unchanged_since_first_pass"], 1)
        self.assertEqual(compute(missing), {
            **found, "findings_unchanged_since_first_pass": None})

    def test_a_git_error_in_the_first_pass_measure_loses_only_its_key(
        self,
    ) -> None:
        # #228: a pass 3 whose pass-1 head differs from its previous
        # reviewed head.
        f = self.f
        first = seven(f, {})
        f.review("changes_requested", [finding()])
        seven(f, PASS_2)
        f.review("changes_requested", [finding(title="Second", line=5)])
        head = seven(f, PASS_3)
        threads = [
            finding(title="Since pass 2", line=3),
            finding("optional", "Since pass 1", line=2),
            finding(title="Unchanged", line=7),
        ]
        f.review("changes_requested", threads)
        ident = f.status()["reviews"][2]["id"]
        f.review("changes_requested", threads, resume=ident)
        expected = self.last("review", "post")
        self.assertEqual(
            [expected[key] for key in (
                "pass", "resumed", "findings_on_changed_lines",
                "findings_unchanged_since_first_pass")],
            [3, True, 1, 1])
        log = wrap_git(f)

        def measure(lines: list[str]) -> list[str]:
            """The logged ancestry checks and diffs of the pass-1 head."""
            return [line for line in lines if f" {first} " in line
                    and line.endswith(" [local]") and (
                        "merge-base" in line or "--unified=0" in line)]

        disabled = self.rerun(f, log, AGENT_SQUAD_EVENTS="off")
        lines = log.read_text().splitlines()
        self.assertEqual(disabled[0], 0)
        self.assertEqual(measure(lines), [])
        self.assertEqual([line for line in lines
                          if line.endswith(" [local]")], [])
        # Recorded: the same run, and every outcome Git process on local
        # objects only: two ancestry checks, and three measures, the diff
        # since the pass-1 head, and the path check's five diffs.
        self.assertEqual(self.rerun(f, log), disabled)
        self.assertEqual(self.last("review", "post"), expected)
        lines = log.read_text().splitlines()
        work = [line for line in lines if line.endswith(" [local]")]
        self.assertEqual(
            sorted(line for line in lines if any(
                option in line for option in (
                    "--numstat", "--unified=0", "--no-renames"))),
            sorted(line for line in work if "diff" in line))
        self.assertEqual(
            [line.split()[0] for line in work if "diff" not in line],
            ["merge-base", "merge-base"])
        self.assertEqual(len([line for line in work if "diff" in line]),
                         3 + 1 + 4)
        self.assertEqual(measure(lines), [
            f"merge-base --is-ancestor {first} {head} [local]",
            *[line for line in lines if "--unified=0" in line
              and f" {first} {head} " in line]])
        self.assertEqual(len(measure(lines)), 2)
        for word, reached in (("merge-base", 1), ("--unified=0", 2)):
            with self.subTest(failing=word):
                self.assertEqual(self.rerun(
                    f, log, OUTCOME_FAIL_COMMIT=first,
                    OUTCOME_FAIL_WORD=word), disabled)
                # The failure was injected where the test means it.
                self.assertEqual(
                    len(measure(log.read_text().splitlines())), reached)
                self.assertEqual(
                    self.last("review", "post"),
                    {**expected, "findings_unchanged_since_first_pass": None})

    def test_git_settings_do_not_change_the_first_pass_measure(
        self,
    ) -> None:
        # #228: lines that diff algorithms align differently, and a block
        # that the indent heuristic slides, changed between pass 1 and
        # pass 2 only.
        f = self.f
        blocks = [
            "#include <stdio.h>", "",
            "/**", " * Print the first value.", " */",
            "void first(void) {", '    puts("first");', "}", "",
            "/**", " * Print the last value.", " */",
            "void last(void) {", '    puts("last");', "}",
        ]
        middle = [
            "/**", " * Print the middle value.", " */",
            "void middle(void) {", '    puts("middle");', "}", "",
        ]

        def push(moves: str, lines: list[str]) -> str:
            (f.worktree / "moves.txt").write_text(moves)
            (f.worktree / "blocks.c").write_text(
                "".join(line + "\n" for line in lines))
            f.git("add", "moves.txt", "blocks.c", cwd=f.worktree)
            f.git("commit", "-m", "test: alignment cases", cwd=f.worktree)
            f.git("push", "origin", "HEAD", cwd=f.worktree)
            return f.git("rev-parse", "HEAD", cwd=f.worktree)

        first = push("a\nb\nc\na\nb\nb\na\n", blocks)
        f.review("changes_requested", [finding()])
        f.git("update-index", "--add", "--cacheinfo", f"160000,{first},sub",
              cwd=f.worktree)
        push("c\nb\na\nb\na\nc\n", blocks[:9] + middle + blocks[9:])
        f.review("changes_requested", [finding(title="Second")])
        head = self.push_lines("value = 1", "second = 20", "third = 3")
        for key, value in (("diff.algorithm", "histogram"),
                           ("diff.indentHeuristic", "false"),
                           ("diff.submodule", "diff")):
            f.git("config", key, value)
        # Under these settings Git itself moves the first two findings off
        # the lines it calls added since pass 1.
        drawn = parse_diff(f.git(
            "diff", "--no-color", "--unified=0", first, head, "--",
            "moves.txt", "blocks.c"), measure=True)
        self.assertNotIn(3, drawn["moves.txt"])
        self.assertNotIn(10, drawn["blocks.c"])
        self.assertEqual(changed_lines(f.repo, first, head), {
            "moves.txt": {3, 6}, "blocks.c": set(range(10, 17)), "sub": {1},
            "example.py": {2},
        })
        f.review("changes_requested", [
            {**finding(title="Moved", line=3), "path": "moves.txt"},
            {**finding(title="Block", line=10), "path": "blocks.c"},
            {**finding("optional", "Include", line=1), "path": "blocks.c"},
        ])
        outcome = self.last("review", "post")
        self.assertEqual(
            (outcome["pass"], outcome["findings_on_changed_lines"],
             outcome["findings_unchanged_since_first_pass"]), (3, 0, 1))

    def test_a_resumed_third_pass_counts_its_published_anchors(
        self,
    ) -> None:
        # #228: the published roots decide, as for findings_on_changed_lines.
        f = self.f
        seven(f, {})
        f.review("changes_requested", [finding()])
        seven(f, PASS_2)
        f.review("changes_requested", [finding(title="Second", line=5)])
        seven(f, PASS_3)
        f.review("changes_requested", [
            finding(title="Kept", line=7),
            {**finding("optional", "Span", line=2), "start_line": 1},
        ])
        self.assertEqual(
            [self.last("review", "post")[key] for key in (
                "findings_on_changed_lines",
                "findings_unchanged_since_first_pass")], [0, 1])
        ident = f.status()["reviews"][2]["id"]
        # Counted where requested, these would give 1 and 0.
        f.review("changes_requested", [
            finding(title="Kept", line=3),
            {**finding("optional", "Span", line=5), "start_line": 4},
        ], resume=ident)
        outcome = self.last("review", "post")
        anchors = [f["anchor"] for f in f.status()["findings"][2:]]
        self.assertEqual(
            [(a["start_line"], a["line"]) for a in anchors],
            [(None, 7), (1, 2)])
        self.assertEqual(
            [outcome[key] for key in (
                "resumed", "pass", "findings_on_changed_lines",
                "findings_unchanged_since_first_pass")], [True, 3, 0, 1])

    def test_a_binary_file_counts_zero(self) -> None:
        f = self.f
        (f.worktree / "data.bin").write_bytes(b"\x00\x01\x02\n\x00")
        f.git("add", "data.bin", cwd=f.worktree)
        f.git("commit", "-m", "test: add binary", cwd=f.worktree)
        f.git("push", "origin", "HEAD", cwd=f.worktree)
        f.review("approved")
        self.assertEqual(self.last("review", "post")["diff_lines"], 2)
        (f.worktree / "data.bin").write_bytes(b"\x00\x03\n\x00\x04\n")
        f.git("commit", "-am", "test: change binary", cwd=f.worktree)
        f.git("push", "origin", "HEAD", cwd=f.worktree)
        f.review("approved")
        outcome = self.last("review", "post")
        self.assertEqual(
            (outcome["diff_lines"], outcome["diff_lines_since_previous"]),
            (2, 0))

    def test_a_review_whose_root_fails_and_its_resumption(self) -> None:
        f = self.f
        f.review("changes_requested", [finding()])
        self.push_lines("value = 1", "second = 2", "third = 30")
        f.settings(**self.root_failure, fail_roots=["REV-2"])
        failed = f.review("changes_requested", [finding(line=3)],
                          expected=1)
        self.assertIn("REV-2", failed["error"])
        expected = {
            "verdict": "changes_requested", "blocking": 1, "optional": 0,
            "pass": 2, "resumed": False, "diff_lines": 2,
            "diff_lines_since_previous": 2, "findings_on_changed_lines": 1,
            "findings_unchanged_since_first_pass": 0,
            "closing_pass": False, "deferred": 0,
            **NO_HOLD_OR_PATHS,
        }
        self.assertEqual(self.last("review", "post", 1), expected)
        f.settings(fail_roots=[])
        ident = f.status()["reviews"][1]["id"]
        f.review("changes_requested", [finding(line=3)], resume=ident)
        self.assertEqual(self.last("review", "post"),
                         {**expected, "resumed": True})
        # A refused resumption describes nothing.
        f.review("changes_requested", [finding(title="Other", line=3)],
                 resume=ident, expected=1)
        self.assertIsNone(self.last("review", "post", 1))

    def test_a_failed_task_mirror_and_its_reused_amendment(self) -> None:
        f = self.f
        f.settings(fail_mirror=True)
        task = TASK.replace("Exercise", "Amend")
        f.decision(task=task, expected=3)
        expected = {
            "kind": "task-amendment", "merge_instruction": None,
            "recommendation": "followed", "budget": None,
            "task_amended": True, "reused": False,
        }
        self.assertEqual(self.last("decision", "post", 3), expected)
        f.settings(fail_mirror=False)
        f.decision(task=task)
        self.assertEqual(self.last("decision", "post"),
                         {**expected, "reused": True})
        f.decision(merge_instruction="withdraw")
        self.assertEqual(self.last("decision", "post"), {
            "kind": None, "merge_instruction": "withdraw",
            "recommendation": None, "budget": None,
            "task_amended": False, "reused": False,
        })

    def test_a_reused_amendment_is_described_as_the_forge_holds_it(
        self,
    ) -> None:
        f = self.f
        # A retry with another budget and recommendation reuses the
        # amendment and describes it, not itself (REV-13).
        task = TASK.replace("Exercise", "Amend")
        posted = f.decision(task=task, budget=5, recommendation="followed")
        expected = {
            "kind": "task-amendment", "merge_instruction": None,
            "recommendation": "followed", "budget": 5,
            "task_amended": True, "reused": True,
        }
        for record in (True, False):
            with self.subTest(record_line=record):
                if not record:
                    # An amendment from before the Decision record line
                    # (§7.9): no kind and no recommendation are recorded.
                    model = f.read_model()
                    published = model["prs"]["1"]["conversation"][-1]
                    line = ("Decision record: kind=task-amendment"
                            " recommendation=followed\n\n")
                    self.assertIn(line, published["body"])
                    published["body"] = published["body"].replace(line, "")
                    f.save_model(model)
                    expected.update(kind=None, recommendation=None)
                rerun = f.decision(task=task, budget=6,
                                   recommendation="changed")
                self.assertEqual(rerun["decision"]["id"],
                                 posted["decision"]["id"])
                self.assertTrue(rerun["reused"])
                self.assertTrue(rerun["task_mirrored"])
                self.assertEqual(self.last("decision", "post"), expected)
                self.assertEqual(len(f.status()["decisions"]), 1)

    def test_a_resumed_review_keeps_its_published_anchors(self) -> None:
        f = self.f
        f.review("changes_requested", [finding()])
        # Lines 1 to 3 are unchanged, and lines 4 and 5 are added.
        self.push_lines("value = 1", "second = 2", "third = 3", "fourth = 4",
                        "fifth = 5")
        f.review("changes_requested", [
            finding(title="Kept", line=2),
            {**finding("optional", "Span", line=3), "start_line": 1},
        ])
        self.assertEqual(
            self.last("review", "post")["findings_on_changed_lines"], 0)
        ident = f.status()["reviews"][1]["id"]
        # The same titles and severities at changed lines: the published
        # roots on unchanged lines still decide.
        f.review("changes_requested", [
            finding(title="Kept", line=4),
            {**finding("optional", "Span", line=5), "start_line": 1},
        ], resume=ident)
        outcome = self.last("review", "post")
        anchors = [f["anchor"] for f in f.status()["findings"][1:]]
        self.assertEqual(
            [(a["start_line"], a["line"]) for a in anchors],
            [(None, 2), (1, 3)])
        self.assertEqual(
            (outcome["resumed"], outcome["pass"],
             outcome["findings_on_changed_lines"]), (True, 2, 0))

    def test_git_settings_do_not_change_the_measures(self) -> None:
        f = self.f
        # Valid repository settings that change Git's diff output (REV-3).
        f.git("config", "diff.interHunkContext", "1")
        f.git("config", "core.quotePath", "false")
        (f.worktree / "notes.txt").write_text("".join(
            f"note {n}\n" for n in range(5)))
        f.git("add", "notes.txt", cwd=f.worktree)
        f.git("commit", "-m", "test: add notes", cwd=f.worktree)
        f.git("push", "origin", "HEAD", cwd=f.worktree)
        first = f.git("rev-parse", "HEAD", cwd=f.worktree)
        f.review("changes_requested", [finding()])
        # Lines 1 and 3 change around an unchanged line 2; a file whose name
        # holds U+2028 is added; notes.txt is renamed unchanged.
        (f.worktree / "example.py").write_text(
            "value = 10\nsecond = 2\nthird = 30\n")
        (f.worktree / "a\u2028b.txt").write_text("one line\n")
        f.git("mv", "notes.txt", "moved.txt", cwd=f.worktree)
        f.git("add", "-A", cwd=f.worktree)
        f.git("commit", "-m", "test: edit around line 2", cwd=f.worktree)
        f.git("push", "origin", "HEAD", cwd=f.worktree)
        f.review("changes_requested", [finding(title="Between", line=2)])
        outcome = self.last("review", "post")
        self.assertEqual(
            (outcome["diff_lines"], outcome["diff_lines_since_previous"],
             outcome["findings_on_changed_lines"]), (10, 5, 0))
        head = f.git("rev-parse", "HEAD", cwd=f.worktree)
        self.assertEqual(
            changed_lines(f.repo, first, head)["example.py"], {1, 3})
        self.assertEqual(changed_line_count(f.repo, first, head), 5)

    def test_a_ctrl_c_while_the_outcome_is_computed_changes_nothing(
        self,
    ) -> None:
        f = self.f
        # The outcome's line count runs a git that sends SIGINT to the CLI,
        # as a Ctrl-C after the review was published would.
        real = shutil.which("git", path=f.env["PATH"])
        tools = f.root / "interrupting-git"
        tools.mkdir()
        sent = f.root / "interrupt-sent"
        (tools / "git").write_text(
            "#!/bin/sh\n"
            'if [ -n "$GIT_NO_LAZY_FETCH" ]; then\n'
            '  case " $* " in *" --numstat "*)\n'
            f'    : > "{sent}"; kill -INT "$PPID"; exec sleep 5;;\n'
            "  esac\n"
            "fi\n"
            f'exec "{real}" "$@"\n'
        )
        (tools / "git").chmod(0o755)
        result = subprocess.run(
            [sys.executable, "-m", "agent_squad", "review", "post", "--as",
             "reviewer", "--pr", "1", "--head", self.head, "--base",
             f.base, "--verdict", "changes_requested", "--summary",
             f.summary, "--verified-dispositions", f.verified, "--threads",
             f.write("threads.json", json.dumps([finding()])), "--json"],
            cwd=f.worktree, capture_output=True, text=True, timeout=90,
            env={**f.env, "PATH": f"{tools}{os.pathsep}{f.env['PATH']}"},
        )
        self.assertTrue(sent.exists())
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        self.assertIsNone(self.last("review", "post"))
        [review] = f.status()["reviews"]
        self.assertEqual(json.loads(result.stdout), {
            "review_id": review["id"], "head": self.head,
            "verdict": "changes_requested", "findings": ["REV-1"],
            "resumed": False,
        })

    def test_a_comment_the_forge_refuses_records_no_outcome(self) -> None:
        f = self.f
        f.settings(fail_comment=True)
        self.stop("scope", expected=1)
        self.assertIsNone(self.last("stop", "post", 1))
        f.decision(budget=4, expected=1)
        self.assertIsNone(self.last("decision", "post", 1))
        f.settings(fail_comment=False)
        self.assertEqual(f.status()["decisions"], [])

    def test_patch_text_does_not_change_the_measures(self) -> None:
        f = self.f
        # REV-7: a blank context line Git prints without its space, hunks
        # Git joins across one line of context, a removed line holding a
        # literal carriage return, and a file name that is not UTF-8. They
        # reach the PR by merges of its base branch, so they lie between
        # the reviewed heads but outside each review's own diff, which
        # anchor validation could not read before #186.
        f.git("config", "diff.suppressBlankEmpty", "true")
        f.git("config", "diff.interHunkContext", "1")
        branch = "refs/heads/issue-1"
        padding = "p1\np2\np3\np4\n"
        cases = {
            b"blank.txt": f"one\n\nthree\n{padding}last\n".encode(),
            b"cr.txt": b"x\ry\nkeep\nz\n",
        }
        main = plumbing_commit(f, [f.base], cases, "main: add the cases")
        f.git("push", "origin", f"{main}:refs/heads/main")
        first = plumbing_commit(f, [self.head, main], cases, "merge main")
        f.git("push", "origin", f"{first}:{branch}")
        f.review("changes_requested", [finding()], head=first, base=main)
        # The line with the carriage return is replaced in a hunk that
        # also adds a line, so splitting it there would break the hunk.
        cases = {
            b"blank.txt": f"ONE\n\nTHREE\n{padding}last\n".encode(),
            b"cr.txt": b"X\nkeep\nz\n",
            b"caf\xe9.txt": b"one\ntwo\n",
        }
        main = plumbing_commit(f, [main], cases, "main: change the cases")
        f.git("push", "origin", f"{main}:refs/heads/main")
        head = plumbing_commit(f, [first, main], {
            **cases,
            b"blank.txt": f"ONE\n\nTHREE\n{padding}LAST\n".encode(),
            b"cr.txt": b"X\nkeep\nZ\n",
        }, "merge main, and change the last lines")
        f.git("push", "origin", f"{head}:{branch}")
        f.review("changes_requested", [
            finding(title="Unchanged"),
            {**finding(title="Blank", line=8), "path": "blank.txt"},
            {**finding(title="Return", line=3), "path": "cr.txt"},
        ], head=head, base=main)
        outcome = self.last("review", "post")
        # blank.txt: 3 added, 3 deleted; cr.txt: 2 added, 2 deleted; the
        # file with a Latin-1 name: 2 added.
        self.assertEqual(
            (outcome["pass"], outcome["diff_lines_since_previous"],
             outcome["findings_on_changed_lines"]), (2, 12, 2))
        self.assertEqual(changed_lines(f.repo, first, head), {
            "blank.txt": {1, 3, 8}, "cr.txt": {1, 3}, "caf\udce9.txt": {1, 2},
        })

    def test_how_git_draws_a_difference_does_not_change_the_measures(
        self,
    ) -> None:
        f = self.f
        # Lines that diff algorithms align differently, and a block that
        # the indent heuristic slides by one line.
        blocks = [
            "#include <stdio.h>", "",
            "/**", " * Print the first value.", " */",
            "void first(void) {", '    puts("first");', "}", "",
            "/**", " * Print the last value.", " */",
            "void last(void) {", '    puts("last");', "}",
        ]
        middle = [
            "/**", " * Print the middle value.", " */",
            "void middle(void) {", '    puts("middle");', "}", "",
        ]

        def push(moves: str, lines: list[str]) -> str:
            (f.worktree / "moves.txt").write_text(moves)
            (f.worktree / "blocks.c").write_text(
                "".join(line + "\n" for line in lines))
            f.git("add", "moves.txt", "blocks.c", cwd=f.worktree)
            f.git("commit", "-m", "test: alignment cases", cwd=f.worktree)
            f.git("push", "origin", "HEAD", cwd=f.worktree)
            return f.git("rev-parse", "HEAD", cwd=f.worktree)

        first = push("a\nb\nc\na\nb\nb\na\n", blocks)
        f.review("changes_requested", [finding()])
        # The head also adds a submodule, which Git draws as one line.
        f.git("update-index", "--add", "--cacheinfo", f"160000,{first},sub",
              cwd=f.worktree)
        head = push("c\nb\na\nb\na\nc\n", blocks[:9] + middle + blocks[9:])
        # Git's defaults: moves.txt adds 2 lines and deletes 3, blocks.c
        # adds lines 10 to 16, and sub adds its commit line.
        expected = {
            "moves.txt": {3, 6}, "blocks.c": set(range(10, 17)), "sub": {1},
        }
        for settings in (
            {}, {"diff.algorithm": "patience"},
            {"diff.algorithm": "histogram"},
            {"diff.algorithm": "minimal", "diff.indentHeuristic": "false"},
            {"diff.submodule": "log"},
            {"diff.algorithm": "histogram", "diff.indentHeuristic": "false",
             "diff.submodule": "diff"},
        ):
            for key, value in settings.items():
                f.git("config", key, value)
            with self.subTest(settings=settings):
                self.assertEqual(changed_lines(f.repo, first, head), expected)
                self.assertEqual(changed_line_count(f.repo, first, head), 13)
        # Under the last settings Git itself would move both findings off
        # the lines it calls added, and draw no line for sub.
        f.review("changes_requested", [
            {**finding(title="Moved", line=3), "path": "moves.txt"},
            {**finding(title="Block", line=10), "path": "blocks.c"},
        ])
        outcome = self.last("review", "post")
        self.assertEqual(
            (outcome["diff_lines_since_previous"],
             outcome["findings_on_changed_lines"]), (13, 2))

    def test_a_blocked_reviewer_records_its_launch(self) -> None:
        f = self.f
        self.configure_reviewer("codex", ["-m", "gpt-6.2-sol"])
        for settings in ({"start_blocked_success": True},
                         {"start_not_ready": True}):
            with self.subTest(settings=settings):
                f.herdr_settings(**{"start_blocked_success": False,
                                    "start_not_ready": False, **settings})
                f.cli("reviewer", "launch", "--pr", "1", expected=3)
                self.assertEqual(self.last("reviewer", "launch", 3), {
                    "reviewer_kind": "codex", "model": "gpt-6.2-sol",
                    "effort": None,
                    "reviewer_skill": digest(
                        packaged_skill("squad-reviewer")),
                })
                f.cli("reviewer", "close", "--pr", "1")
        # A start that times out has no Reviewer for adopt: no outcome.
        f.herdr_settings(start_blocked_success=False, start_not_ready=False,
                         start_state="working")
        f.cli("reviewer", "launch", "--pr", "1", expected=1)
        self.assertIsNone(self.last("reviewer", "launch", 1))

    def test_a_git_error_is_no_ancestry_answer(self) -> None:
        # Only exit 1 of merge-base means "not an ancestor": a missing
        # object (exit 128) and Git that cannot start are errors, which give
        # outcome: null rather than a wrong count (REV-3).
        f = self.f
        self.assertTrue(commands.strictly_ancestor(f.repo, f.base, self.head))
        self.assertFalse(
            commands.strictly_ancestor(f.repo, self.head, f.base))
        with self.assertRaises(AgentSquadError):
            commands.strictly_ancestor(f.repo, "0" * 40, self.head)
        with patch.object(commands, "run_git", side_effect=AgentSquadError(
                "git merge-base failed: timed out")):
            with self.assertRaises(AgentSquadError):
                commands.strictly_ancestor(f.repo, f.base, self.head)

    def test_the_read_decides_the_verdict_and_the_findings(self) -> None:
        # The deciding read's entry for the review gives its verdict and
        # its findings by severity, not the run's inputs, as when the
        # review is edited between the run's reads (REV-18).
        f = self.f
        state = {"findings": [], "closing_pass": None, "reviews": [{
            "id": 7, "head": self.head, "verdict": "needs_human",
            # A review record of status carries its body, which the
            # outcome reads for the hold (#200).
            "body": "Scripted review without a hold.",
            "findings": [
                {"finding": "REV-1", "severity": "optional", "title": "A"},
                {"finding": "REV-2", "severity": "optional", "title": "B"},
            ],
        }]}
        outcome = commands.review_outcome(
            f.repo, f.base, self.head, commands.load_threads([finding()]),
            ["REV-1"], False, {"id": 7, "state": state},
        )()
        self.assertEqual(
            [outcome[key] for key in ("verdict", "blocking", "optional",
                                      "pass")],
            ["needs_human", 0, 2, 1])

    def test_a_read_after_publication_that_does_not_list_the_review_yet(
        self,
    ) -> None:
        # The final read lags behind the publication and does not list the
        # new review, though the read right after publication does. The
        # final read decides: null (#184 decision 7). The run is the same
        # as with recording off.
        runs, posts = {}, {}
        for name in ("off", "on"):
            f, _ = self.fresh()
            f.review("changes_requested", [finding()])
            if name == "off":
                f.env["AGENT_SQUAD_EVENTS"] = "off"
            f.settings(snapshot_reads=0,
                       lag_snapshot_read={"read": 3, "since": 1})
            start = len(f.read_model()["calls"])
            result = f.review("needs_human")
            runs[name] = without_commits((result, forge_calls(f, start)))
            posts[name] = outcomes(f, "review", "post")
            # That read left the new review out.
            self.assertEqual(len(f.read_model()["settings"]["lagged"]), 1)
            f.settings(lag_snapshot_read=None)
            self.assertEqual(len(f.status()["reviews"]), 2)
        self.assertEqual(runs["on"], runs["off"])
        self.assertEqual(posts["on"], [*posts["off"], None])

    def test_a_read_after_publication_that_fails(self) -> None:
        f = self.f
        f.review("changes_requested", [finding()])
        self.push_lines("value = 1", "second = 2", "third = 30")
        log = wrap_git(f)

        def fail_snapshot(read: int | None) -> int:
            # In a review post run, the second read of the pull request is
            # the one right after publication and the third the final read,
            # on both fakes.
            f.settings(snapshot_reads=0, fail_snapshot_read=read)
            log.write_text("")
            return len(f.read_model()["calls"])

        # A new review whose read right after publication fails, and its
        # resumption whose final read fails: no read after publishing shows
        # the review, and the read before publication never decides (#184
        # decision 7).
        fail_snapshot(2)
        error = f.review("changes_requested",
                         [finding(title="Kept", line=2)], expected=1)
        self.assertIn("injected snapshot read failure", error["error"])
        self.assertIsNone(self.last("review", "post", 1))
        fail_snapshot(None)
        ident = f.status()["reviews"][1]["id"]
        fail_snapshot(3)
        error = f.review("changes_requested",
                         [finding(title="Kept", line=2)], resume=ident,
                         expected=1)
        self.assertIn("injected snapshot read failure", error["error"])
        self.assertIsNone(self.last("review", "post", 1))
        # That resumption posted the root, on unchanged line 2.
        fail_snapshot(None)
        self.assertEqual(f.status()["findings"][1]["anchor"]["line"], 2)
        expected = {
            "verdict": "changes_requested", "blocking": 1, "optional": 0,
            "pass": 2, "resumed": True, "diff_lines": 2,
            "diff_lines_since_previous": 2, "findings_on_changed_lines": 0,
            "findings_unchanged_since_first_pass": 1,
            "closing_pass": False, "deferred": 0,
            **NO_HOLD_OR_PATHS,
        }
        # Resumed with changed line 3: the published root's anchor counts
        # (REV-2) when the reads succeed, and the outcome is null when the
        # read right after publication fails. With recording off, with it
        # on, and with it on while every fetch after the command's own is
        # refused, each run makes the same forge calls and the same fetches
        # (item 6).
        for read in (None, 2):
            runs = {}
            for name, env in (
                ("off", {"AGENT_SQUAD_EVENTS": "off"}), ("on", {}),
                ("refused", {}),
            ):
                if name == "refused":
                    env = {"OUTCOME_GIT_DENY_FETCH": str(len(runs["off"][2]))}
                with self.subTest(failed_read=read, events=name):
                    start = fail_snapshot(read)
                    events_before = len(read_events(self.store))
                    saved = dict(f.env)
                    f.env.update(env)
                    try:
                        result = f.review(
                            "changes_requested",
                            [finding(title="Kept", line=3)], resume=ident,
                            expected=1 if read else 0)
                    finally:
                        f.env = saved
                    if read:
                        self.assertIn("injected snapshot read failure",
                                      result["error"])
                    runs[name] = (result, forge_calls(f, start),
                                  remote_reads(log))
                    lines = log.read_text().splitlines()
                    local = [line for line in lines
                             if line.endswith(" [local]")]
                    if name == "off":
                        self.assertEqual(len(read_events(self.store)),
                                         events_before)
                        self.assertEqual(local, [])
                    elif read:
                        self.assertIsNone(self.last("review", "post", 1))
                        self.assertEqual(local, [])
                    else:
                        self.assertEqual(self.last("review", "post"),
                                         expected)
                        # The outcome's Git work, and only it, may fetch no
                        # missing object: its ancestry check and its
                        # diffs.
                        self.assertEqual(
                            [line.split()[0] for line in local
                             if "diff" not in line], ["merge-base"])
                        self.assertEqual(
                            sorted(line for line in lines
                                   if "--numstat" in line
                                   or "--unified=0" in line
                                   or "--no-renames" in line),
                            sorted(line for line in local if "diff" in line))
                        # Three measures, and the path check's raw diff
                        # and one diff for each built-in group (#200).
                        self.assertEqual(
                            len([line for line in local if "diff" in line]),
                            3 + 4)
            with self.subTest(failed_read=read):
                self.assertEqual(runs["on"], runs["off"])
                self.assertEqual(runs["refused"], runs["off"])
                # One fetch for each read the command derives a state from.
                self.assertEqual(len(runs["off"][2]), 1 if read else 3)
        fail_snapshot(None)
        self.assertEqual(f.status()["findings"][1]["anchor"]["line"], 2)

    def test_an_unconfirmed_write_records_no_outcome(self) -> None:
        f = self.f
        # The forge stores the review, but the run never gets its answer.
        f.settings(interrupt_after_body=True)
        f.review("approved", expected=1)
        self.assertIsNone(self.last("review", "post", 1))

    def test_a_failing_diff_and_disabled_recording_change_nothing(
        self,
    ) -> None:
        # An outcome's own work never shows in the command (item 6).
        f = self.f
        log = wrap_git(f)
        f.settings(**self.root_failure, fail_roots=["REV-1"])
        f.review("changes_requested", [finding()], expected=1)
        f.settings(fail_roots=[])
        ident = f.status()["reviews"][0]["id"]
        f.review("changes_requested", [finding()], resume=ident)
        self.assertIn("--numstat", log.read_text())
        arguments = f.history[-1]["command"][1:]

        def run(**env: str) -> tuple:
            saved = dict(f.env)
            f.env.update(env)
            log.write_text("")
            start = len(f.read_model()["calls"])
            try:
                result = f.run(
                    [sys.executable, "-m", "agent_squad", *arguments,
                     "--json"], cwd=f.worktree)
            finally:
                f.env = saved
            return (result.returncode, result.stdout, result.stderr,
                    forge_calls(f, start), remote_reads(log))

        before = len(read_events(self.store))
        disabled = run(AGENT_SQUAD_EVENTS="off")
        calls = log.read_text()
        self.assertEqual(len(read_events(self.store)), before)
        self.assertNotIn("--numstat", calls)
        self.assertNotIn("--unified=0", calls)
        # Recording adds no forge call and no fetch, and changes no output.
        self.assertEqual(run(), disabled)
        self.assertIsNotNone(self.last("review", "post"))
        failing = run(OUTCOME_GIT_FAIL="1")
        self.assertIn("--numstat", log.read_text())
        self.assertEqual(failing, disabled)
        self.assertEqual(disabled[0], 0)
        self.assertIsNone(self.last("review", "post"))


class GitHubOutcomeTests(OutcomeTests, unittest.TestCase):
    root_failure = {"reject_batch": True}

    def test_a_reused_amendment_computes_its_outcome_only_when_recording(
        self,
    ) -> None:
        # REV-20: the retry that repairs a failed Task mirror describes the
        # reused amendment only inside the outcome, so an error there does
        # not stop the repair, and recording off computes nothing.
        f = self.f
        hooks = f.root / "hooks"
        hooks.mkdir()
        (hooks / "sitecustomize.py").write_text(RECORD_VALUE_HOOK)
        log = f.root / "record-value.log"
        f.env.update(
            PYTHONPATH=os.pathsep.join((str(hooks), f.env["PYTHONPATH"])),
            RECORD_VALUE_LOG=str(log),
        )
        task = TASK.replace("Exercise", "Amend")
        f.settings(fail_mirror=True)
        f.decision(task=task, expected=3)
        f.settings(fail_mirror=False)
        self.assertTrue(f.status()["task_body_stale"])
        log.write_text("")
        f.env["RECORD_VALUE_FAIL"] = "1"
        failed = f.decision(task=task)
        self.assertEqual(log.read_text().count("called"), 1)
        self.assertIsNone(self.last("decision", "post"))
        self.assertFalse(f.status()["task_body_stale"])
        del f.env["RECORD_VALUE_FAIL"]
        log.write_text("")
        f.env["AGENT_SQUAD_EVENTS"] = "off"
        self.assertEqual(f.decision(task=task), failed)
        self.assertEqual(log.read_text(), "")
        self.assertEqual(len(f.status()["decisions"]), 1)

    def test_a_submitted_draft_counts_toward_the_pass(self) -> None:
        # review post submits a stranded tagged draft, then publishes. The
        # draft counts as an earlier review.
        f = self.f
        strand_draft(f, self.head)
        f.review("approved")
        outcome = self.last("review", "post")
        self.assertEqual(len(f.status()["reviews"]), 2)
        self.assertEqual(
            (outcome["pass"], outcome["diff_lines_since_previous"],
             outcome["findings_on_changed_lines"]), (2, 0, 0))

    def test_an_approval_a_stranded_draft_makes_invalid_is_refused(
        self,
    ) -> None:
        # The stranded draft lists a blocking finding, so review post
        # refuses an approval it would make invalid once submitted (#187).
        # The refused run records null; the draft stays pending, and the
        # next review, which submits it first, is pass 2.
        f = self.f
        blocked = REVIEW.replace("## Findings\n\nnone\n",
                                 "## Findings\n\nREV-1 [blocking] Draft\n")
        self.assertNotEqual(blocked, REVIEW)
        strand_draft(f, self.head, "changes_requested", blocked)
        error = f.review("approved", expected=4)["error"]
        self.assertIn("stranded drafts this post would submit first", error)
        self.assertEqual(f.status()["reviews"], [])
        f.review("needs_human")
        self.assertEqual(
            [(r["id"], r["verdict"]) for r in f.status()["reviews"]][0],
            (50, "changes_requested"))
        passes = outcomes(f, "review", "post")
        self.assertIsNone(passes[0])
        self.assertEqual(passes[1]["pass"], 2)

    def test_a_root_github_keeps_elsewhere_counts_where_it_is(self) -> None:
        # GitHub rejects the batch, and the root posted on its own is kept
        # at unchanged line 2 although the run asked for changed line 3.
        # The final read's anchor counts, not the one requested (REV-15).
        posts = {}
        for name, moved in (("requested", None), ("moved", {"line": 2})):
            f, _ = self.fresh()
            f.review("changes_requested", [finding()])
            f.push("value = 1\nsecond = 2\nthird = 30\n")
            f.settings(reject_batch=True, move_roots=moved)
            f.review("changes_requested", [finding(line=3)])
            self.assertEqual(f.status()["findings"][-1]["anchor"]["line"],
                             3 if moved is None else 2)
            posts[name] = outcomes(f, "review", "post")[-1]
        self.assertEqual(posts["requested"]["findings_on_changed_lines"], 1)
        self.assertEqual(posts["moved"]["findings_on_changed_lines"], 0)
        self.assertEqual({**posts["moved"], "findings_on_changed_lines": 1,
                          "findings_unchanged_since_first_pass": 0},
                         posts["requested"])

    def test_a_root_kept_elsewhere_in_a_third_pass(self) -> None:
        # #228: requested on line 2, changed since pass 1 only, and kept at
        # line 7, unchanged since pass 1: the final read's anchor counts.
        posts = {}
        for name, moved in (("requested", None), ("moved", {"line": 7})):
            f, _ = self.fresh()
            seven(f, {})
            f.review("changes_requested", [finding()])
            seven(f, PASS_2)
            f.review("changes_requested", [finding(title="Second", line=5)])
            seven(f, PASS_3)
            f.settings(reject_batch=True, move_roots=moved)
            f.review("changes_requested", [finding(title="Third", line=2)])
            self.assertEqual(f.status()["findings"][-1]["anchor"]["line"],
                             2 if moved is None else 7)
            posts[name] = outcomes(f, "review", "post")[-1]
        self.assertEqual(
            [posts[name]["findings_unchanged_since_first_pass"]
             for name in ("requested", "moved")], [0, 1])
        self.assertEqual(
            {**posts["moved"], "findings_unchanged_since_first_pass": 0},
            posts["requested"])

    def test_a_resumed_root_on_a_file_whose_name_holds_a_space(self) -> None:
        # Git ends a diff header with a tab when the name holds a space,
        # quoted or not. A published root on such a file still counts as on
        # a changed line (REV-16). Before #186 anchor validation kept the
        # tab in such a name, so the root's path is set in the fake forge.
        names = ("sample with space.py", "na\u00efve space.py", "sample.py")
        f, _ = self.fresh()
        f.review("changes_requested", [finding()])
        for name in names:
            (f.worktree / name).write_text("synthetic = 1\nchanged = 2\n")
            f.git("add", "--", name, cwd=f.worktree)
        f.push("value = 10\nsecond = 2\nthird = 3\n")
        items = [finding(title="Second finding")]
        f.review("changes_requested", items)
        counts = {}
        for name in names:
            model = f.read_model()
            row = next(c for c in model["prs"]["1"]["comments"]
                       if c["body"].startswith("[REV-2]"))
            row["path"] = name
            f.save_model(model)
            state = f.status()
            self.assertEqual(state["findings"][1]["anchor"]["path"], name)
            f.review("changes_requested", items,
                     resume=state["reviews"][1]["id"])
            counts[name] = outcomes(f, "review", "post")[-1][
                "findings_on_changed_lines"]
        self.assertEqual(counts, dict.fromkeys(names, 1))


class GitHubLaunchFormTests(unittest.TestCase):
    """Every accepted form through a real launch with the fake Herdr."""

    def test_reviewer_launch_records_only_accepted_forms(self) -> None:
        f = ForgeFixture()
        self.addCleanup(f.close)
        f.initialize()
        f.candidate()
        f.create_pr()
        store = Path(f.env["XDG_STATE_HOME"]) / "agent-squad/events"
        skill = f.home / ".agents/skills/squad-reviewer/SKILL.md"
        path = f.repo / ".agent-squad/config.json"
        for kind, start_args, model, effort in (
            ("claude", ["--model", "opus-a", "--effort", "low"],
             "opus-a", "low"),
            ("claude", ["--model=opus-b", "--effort=max"], "opus-b", "max"),
            ("codex", ["--model", "c1", "-c", "model_reasoning_effort=high"],
             "c1", "high"),
            ("codex", ["--model=c2", "--config",
                       "model_reasoning_effort='low'"], "c2", "low"),
            ("codex", ["-m", "c3"], "c3", None),
            ("codex", ["-c", 'model="c4"'], "c4", None),
            ("codex", ["--config", "model='c5'"], "c5", None),
            # A value outside the pattern and a repeated form.
            ("claude", ["--model", "/etc/x", "--effort", "a",
                        "--effort", "a"], None, None),
            # A profile or settings file alone.
            ("codex", ["-p", "fast"], None, None),
            ("claude", ["--settings", "s.json"], None, None),
            # The value of another option, shaped like a setting, is never
            # recorded, and a setting named beside it still is (REV-9).
            ("claude", ["--append-system-prompt",
                        "--model=Synthetic-prompt_42"], None, None),
            ("claude", ["--system-prompt", "--effort=Synthetic-prompt_43"],
             None, None),
            ("claude", ["--settings", "--model=Synthetic-settings_44"],
             None, None),
            ("claude", ["--model", "sonnet", "--append-system-prompt",
                        "--model=Synthetic-prompt_42", "--effort=medium"],
             "sonnet", "medium"),
            ("claude", ["--add-dir", "--model=Synthetic-dir_45", "/tmp/a",
                        "--effort", "low"], None, "low"),
            ("claude", ["--model", "--effort=Synthetic-level_46"],
             None, None),
            ("codex", ["-p", "model=Synthetic-profile_47", "-m", "c6"],
             "c6", None),
            ("codex", ["--enable", "model=Synthetic-feature_49", "-c",
                       "model_reasoning_effort=high"], None, "high"),
            # Codex refuses an option's value that looks like an option.
            ("codex", ["-p", "--model=Synthetic-profile_47", "-m", "c6"],
             None, None),
            ("codex", ["--enable", "-m", "-c",
                       "model_reasoning_effort=high"], None, None),
            # Claude Code's --help documents --tmux=classic for a worktree
            # launch (REV-17); a flag's other joined values are not
            # understood.
            ("claude", ["--model", "opus-c", "--worktree", "--tmux=classic"],
             "opus-c", None),
            ("claude", ["--model", "opus-d", "--worktree", "--tmux=other"],
             None, None),
            # Codex reads a value joined to a short option as that
            # option's; joined to -m, it is another spelling (REV-19).
            ("codex", ["-C.", "-pfast", "--model", "c8", "-c",
                       "model_reasoning_effort=high"], "c8", "high"),
            ("codex", ["-C=--model=Synthetic-dir_50", "-m", "c9"],
             "c9", None),
            ("codex", ["-mSynthetic-model_51", "-c",
                       "model_reasoning_effort=high"], None, None),
            # An argument that is not understood: nothing is recorded.
            ("claude", ["--model", "opus", "--unlisted-option"], None, None),
            ("codex", ["-m", "c7", "Synthetic-prompt_48"], None, None),
            # Absent arguments.
            ("claude", [], None, None),
        ):
            with self.subTest(kind=kind, start_args=start_args):
                config = json.loads(path.read_text())
                config["reviewer"].update(kind=kind, start_args=start_args)
                path.write_text(json.dumps(config))
                if not start_args:
                    skill.unlink()  # The last case: no installed skill.
                f.cli("reviewer", "launch", "--pr", "1")
                event = read_events(store)[-1]
                self.assertEqual(
                    (event["command"], event["exit_code"]), ("launch", 0))
                self.assertEqual(event["outcome"], {
                    "reviewer_kind": kind, "model": model, "effort": effort,
                    "reviewer_skill": None if not start_args else digest(
                        packaged_skill("squad-reviewer")),
                })
                f.cli("reviewer", "close", "--pr", "1")
        self.assertNotIn("Synthetic", "".join(
            path.read_text() for path in store.glob("events-*.jsonl")))

    def test_recording_off_never_reads_the_skill_file(self) -> None:
        f = ForgeFixture()
        self.addCleanup(f.close)
        f.initialize()
        f.candidate()
        f.create_pr()
        # An audit hook in each CLI process logs every open of the skill.
        hooks = f.root / "hooks"
        hooks.mkdir()
        (hooks / "sitecustomize.py").write_text(SKILL_OPENS_HOOK)
        log = f.root / "skill-opens.log"
        f.env.update(
            PYTHONPATH=os.pathsep.join((str(hooks), f.env["PYTHONPATH"])),
            SKILL_OPENS_LOG=str(log),
        )
        opens, calls = {}, {}
        for name, recording in (("off", {"AGENT_SQUAD_EVENTS": "off"}),
                                ("on", {})):
            log.write_text("")
            f.env.pop("AGENT_SQUAD_EVENTS", None)
            f.env.update(recording)
            start = len(f.herdr_model()["calls"])
            f.cli("reviewer", "launch", "--pr", "1")
            # Pane IDs differ between launches: compare the commands.
            calls[name] = [
                call[:2] for call in f.herdr_model()["calls"][start:]]
            opens[name] = len(log.read_text().splitlines())
            f.cli("reviewer", "close", "--pr", "1")
        self.assertEqual(opens["off"], 0)
        self.assertGreater(opens["on"], 0)
        # Recording makes no Herdr call beyond the command's own (item 6).
        self.assertEqual(calls["on"], calls["off"])


class ForgejoOutcomeTests(OutcomeTests, unittest.TestCase):
    """The shared cases, and Forgejo's refusals and read-backs."""

    fixture = ForgejoFixture

    def test_a_refused_resumption_records_no_outcome(self) -> None:
        f = self.f
        f.review("approved")
        ident = f.status()["reviews"][0]["id"]
        f.settings(pending_draft=True)
        error = f.review("approved", resume=ident, expected=4)
        self.assertIn("pending_draft", error["error"])
        self.assertIsNone(self.last("review", "post", 4))

    def test_a_confirmed_write_whose_read_back_fails(self) -> None:
        f = self.f
        # Forgejo stores the review, but its read-back fails: the run reads
        # no snapshot after publishing, and the outcome is null (#184
        # decision 7). Resuming records one.
        f.settings(fail_read_after_write=True)
        error = f.review("changes_requested", [finding()], expected=1)
        self.assertIn("published; read-back failed", error["error"])
        self.assertIsNone(self.last("review", "post", 1))
        f.settings(fail_read_after_write=False, fail_next_read=False)
        ident = f.status()["reviews"][0]["id"]
        f.review("changes_requested", [finding()], resume=ident)
        self.assertTrue(self.last("review", "post")["resumed"])
        # A reply whose read-back fails is null too (Task item 2).
        f.settings(fail_read_after_write=True)
        error = f.reply("REV-1", "Scripted reply prose.",
                        disposition="rejected", expected=1)
        self.assertIn("injected read-back failure", error["error"])
        self.assertIsNone(self.last("thread", "reply", 1))
        f.settings(fail_read_after_write=False, fail_next_read=False)
        self.assertEqual(
            len(f.status()["findings"][0]["replies"]), 1)


class LocalMeasureTests(unittest.TestCase):
    """An outcome's measures read local objects only (item 6)."""

    def setUp(self) -> None:
        f = self.f = ForgeFixture()
        self.addCleanup(f.close)
        f.initialize()
        self.first = f.candidate()
        self.second = f.push("value = 1\nsecond = 2\nthird = 30\n")
        self.blob = f.git("rev-parse", f"{self.first}:example.py")
        # A partial clone without file contents: Git fetches a missing one
        # from the remote when a command needs it.
        for key in ("uploadpack.allowFilter", "uploadpack.allowAnySHA1InWant"):
            f.git("config", key, "true", cwd=f.origin)
        self.clone = f.root / "partial"
        f.git("clone", "--quiet", "--filter=blob:none", "--no-checkout",
              f"file://{f.origin}", str(self.clone), cwd=f.root)
        self.assertFalse(self.present())

    def present(self) -> bool:
        """Whether the clone holds the first commit's file content.

        The check itself fetches nothing, whatever the Git version.
        """
        return subprocess.run(
            ["git", "cat-file", "-e", self.blob], cwd=self.clone,
            env={**self.f.env, "GIT_NO_LAZY_FETCH": "1",
                 "GIT_ALLOW_PROTOCOL": ""},
            capture_output=True,
        ).returncode == 0

    def assert_measures_fetch_nothing(self) -> None:
        clone, first, second = self.clone, self.first, self.second
        for measure in (changed_line_count, changed_lines):
            with self.subTest(measure=measure.__name__):
                with self.assertRaises(AgentSquadError):
                    measure(clone, first, second)
                self.assertFalse(self.present())
        self.assertTrue(commands.strictly_ancestor(clone, first, second))
        self.assertFalse(self.present())

    @unittest.skipUnless(
        git_version() >= (2, 45), "GIT_NO_LAZY_FETCH needs Git 2.45 or later")
    def test_a_measure_fetches_no_missing_object(self) -> None:
        clone, first, second = self.clone, self.first, self.second
        self.assert_measures_fetch_nothing()
        # The command's own diff still fetches what it needs.
        self.assertEqual(
            commentable_lines(clone, first, second)["example.py"], {1, 2, 3})
        self.assertTrue(self.present())
        self.assertEqual(changed_line_count(clone, first, second), 2)
        self.assertEqual(changed_lines(clone, first, second),
                         {"example.py": {3}})

    def test_a_git_that_ignores_no_lazy_fetch_still_fetches_nothing(
        self,
    ) -> None:
        # A Git before 2.45 ignores GIT_NO_LAZY_FETCH. This wrapper drops it,
        # so only the empty GIT_ALLOW_PROTOCOL keeps Git from the remote.
        older = self.f.root / "older-git"
        older.mkdir()
        log = older / "log"
        (older / "git").write_text(
            "#!/bin/sh\n"
            "unset GIT_NO_LAZY_FETCH\n"
            f'printf "%s\\n" "$*" >> "{log}"\n'
            f'exec "{shutil.which("git")}" "$@"\n'
        )
        (older / "git").chmod(0o755)
        with patch.dict(
            os.environ, PATH=f"{older}{os.pathsep}{os.environ['PATH']}"
        ):
            self.assert_measures_fetch_nothing()
        ran = log.read_text().splitlines()
        self.assertTrue(any("--numstat" in line for line in ran), ran)
        self.assertTrue(any("--unified=0" in line for line in ran), ran)


class ForgejoEventTests(unittest.TestCase):
    def test_forgejo_events_hash_the_configured_base_url(self) -> None:
        with ForgejoFixture() as f:
            f.initialize()
            result = f.run([sys.executable, "-m", "agent_squad", "issue",
                            "view", "--issue", "1"], cwd=f.repo)
            self.assertEqual(result.returncode, 0, result.stderr)
            store = Path(f.env["XDG_STATE_HOME"]) / "agent-squad/events"
            [line] = (store / f"events-{month()}.jsonl").read_text(
            ).splitlines()
            event = json.loads(line)
            forge = json.loads(
                (f.repo / ".agent-squad/config.json").read_text())["forge"]
            self.assertTrue(forge["base_url"])
            text = "\n".join((forge["kind"], forge["base_url"],
                              forge["owner"], forge["repo"]))
            self.assertEqual(
                (event["forge"], event["project"]),
                ("forgejo", hashlib.sha256(text.encode()).hexdigest()[:16]),
            )


if __name__ == "__main__":
    unittest.main()
