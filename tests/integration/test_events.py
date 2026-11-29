"""Each CLI process appends one content-free event to its store (#148)."""

from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

from tests.fixtures.fake_forgejo import Handler, recording
from tests.forge_support import (
    REVIEW, TASK, ForgeFixture, ForgejoFixture, finding,
)
from agent_squad import commands, events
from agent_squad.anchors import (
    changed_line_count, changed_lines, commentable_lines,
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

# Git that cannot start, as run_git sees it: once the file that
# OUTCOME_START_MARK names exists, the first process whose arguments name
# merge-base and the argument OUTCOME_START_FAIL names removes it and fails
# to start (#184).
START_FAILURE_HOOK = '''
import os
import sys

_MARK = os.environ.get("OUTCOME_START_MARK")
_TARGET = os.environ.get("OUTCOME_START_FAIL")


def _started(event, args):
    if event != "subprocess.Popen" or not (_MARK and _TARGET):
        return
    arguments = [os.fsdecode(a) for a in args[1]]
    if ("merge-base" in arguments and _TARGET in arguments
            and os.path.exists(_MARK)):
        os.remove(_MARK)
        raise OSError("injected start failure")


sys.addaudithook(_started)
'''


def plumbing_commit(
    f: ForgeFixture, parents: list[str], files: dict[bytes, bytes],
    message: str,
) -> str:
    """A commit of the first parent's tree with ``files`` written in it.

    Plumbing keeps a file name that is not UTF-8, which some file systems
    refuse to check out.
    """
    index = f.root / "plumbing-index"

    def git(*args: str, data: bytes | None = None) -> str:
        result = subprocess.run(
            ["git", *args], cwd=f.repo, input=data, capture_output=True,
            env={**f.env, "GIT_INDEX_FILE": str(index)}, timeout=90,
            shell=False,
        )
        if result.returncode:
            raise AssertionError(result.stderr.decode(errors="replace"))
        return result.stdout.decode().strip()

    git("read-tree", parents[0])
    for path, content in files.items():
        blob = git("hash-object", "-w", "--stdin", data=content)
        git("update-index", "-z", "--index-info",
            data=b"100644 " + blob.encode() + b"\t" + path + b"\0")
    tree = git("write-tree")
    index.unlink()
    return git("commit-tree", tree,
               *(arg for parent in parents for arg in ("-p", parent)),
               "-m", message)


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

    ``OUTCOME_GIT_FAIL`` in the environment fails each ``--numstat`` diff.
    ``OUTCOME_GIT_FAIL_ANCESTRY`` names an argument, such as
    ``--is-ancestor`` or a commit: each ``merge-base`` that only the
    recorder runs, a ``[local]`` one, exits 128 when its arguments include
    it (REV-10).
    ``OUTCOME_GIT_DENY_FETCH`` refuses every fetch after the first one the
    log holds, so a test empties the log before the run it measures.
    ``OUTCOME_GIT_FAIL_ONCE`` names a command, such as ``worktree list``:
    once the file ``OUTCOME_GIT_MARK`` names exists, the next process of
    that command that is not ``[local]`` removes it and exits 128. A fake
    forge creates that file at a write when its ``mark_after_write`` names
    it. A line ends with `` [local]`` when the process ran with
    ``GIT_NO_LAZY_FETCH`` and an empty ``GIT_ALLOW_PROTOCOL``.
    """
    log = f.root / "git.log"
    log.write_text("")
    real = shutil.which("git", path=f.env["PATH"])
    wrapper = f.bin / "git"
    wrapper.write_text(
        "#!/bin/sh\n"
        'if [ "$1" = fetch ] && [ -n "$OUTCOME_GIT_DENY_FETCH" ] \\\n'
        '    && grep -q "^fetch " "$OUTCOME_GIT_LOG"; then\n'
        '  printf "refused %s\\n" "$*" >> "$OUTCOME_GIT_LOG"\n'
        '  echo "injected fetch refusal" >&2\n'
        "  exit 1\n"
        "fi\n"
        "mark=\n"
        'if [ -n "$GIT_NO_LAZY_FETCH" ] \\\n'
        '    && [ "${GIT_ALLOW_PROTOCOL+set}$GIT_ALLOW_PROTOCOL" = set ]\n'
        "then\n"
        '  mark=" [local]"\n'
        "fi\n"
        'printf "%s%s\\n" "$*" "$mark" >> "$OUTCOME_GIT_LOG"\n'
        'case " $* " in *" --numstat "*)\n'
        '  [ -n "$OUTCOME_GIT_FAIL" ] && exit 1;;\n'
        "esac\n"
        'if [ "$1" = merge-base ] && [ -n "$mark" ] \\\n'
        '    && [ -n "$OUTCOME_GIT_FAIL_ANCESTRY" ]; then\n'
        '  case " $* " in *" $OUTCOME_GIT_FAIL_ANCESTRY "*)\n'
        '    echo "injected ancestry failure" >&2\n'
        "    exit 128;;\n"
        "  esac\n"
        "fi\n"
        'if [ -n "$OUTCOME_GIT_FAIL_ONCE" ] && [ -z "$mark" ] \\\n'
        '    && [ -e "$OUTCOME_GIT_MARK" ]; then\n'
        '  case " $* " in *" $OUTCOME_GIT_FAIL_ONCE "*)\n'
        '    rm -f "$OUTCOME_GIT_MARK"\n'
        '    echo "fatal: injected failure" >&2\n'
        "    exit 128;;\n"
        "  esac\n"
        "fi\n"
        f'exec "{real}" "$@"\n'
    )
    wrapper.chmod(0o755)
    f.env["OUTCOME_GIT_LOG"] = str(log)
    f.env["OUTCOME_GIT_MARK"] = str(f.root / "git-mark")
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
        self.assertEqual(event["schema_version"], 2)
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
        })

    def test_an_equal_or_unrelated_previous_head(self) -> None:
        f = self.f
        f.review("approved")
        f.review("approved")
        self.assertEqual(self.last("review", "post"), {
            "verdict": "approved", "blocking": 0, "optional": 0, "pass": 2,
            "resumed": False, "diff_lines": 2,
            "diff_lines_since_previous": 0, "findings_on_changed_lines": 0,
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
        })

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
        # anchor validation reads with the repository's settings.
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

    def test_a_start_answer_naming_another_reviewer_records_no_launch(
        self,
    ) -> None:
        f = self.f
        # Herdr's answer to the start names another Reviewer than the one
        # requested, which launch refuses with exit 3: no outcome. With the
        # answer unchanged, one; and also when it names the requested
        # Reviewer in a state this version does not know, which launch
        # refuses with exit 1 after Herdr started that Reviewer.
        for fields, code in (
            ({"name": "another"}, 3), ({"agent": "another"}, 3),
            ({"cwd": "/elsewhere"}, 3), ({"workspace_id": "w-another"}, 3),
            ({"pane_id": "p-another"}, 3), ({"terminal_id": "t-another"}, 3),
            ({"agent_status": "starting"}, 1), ({}, 0),
        ):
            with self.subTest(fields=fields):
                f.herdr_settings(start_answer_fields=fields)
                result = f.cli("reviewer", "launch", "--pr", "1",
                               expected=code)
                outcome = self.last("reviewer", "launch", code)
                if code == 3:
                    self.assertIn("unexpected Reviewer identity",
                                  result["error"])
                    self.assertIsNone(outcome)
                else:
                    self.assertIsNotNone(outcome)
                if code == 1:
                    self.assertIn("invalid agent state", result["error"])
                f.cli("reviewer", "close", "--pr", "1")
        f.herdr_settings(start_answer_fields={})
        # An answer whose agent is not an object names no Reviewer: launch
        # fails with exit 1, as before, and records no outcome.
        for agent in ("text", None, []):
            with self.subTest(agent=agent):
                f.herdr_settings(start_answer_agent={"value": agent})
                result = f.cli("reviewer", "launch", "--pr", "1",
                               expected=1)
                self.assertIn("Herdr response has no agent object",
                              result["error"])
                self.assertIsNone(self.last("reviewer", "launch", 1))
                f.herdr_settings(start_answer_agent=None)
                f.cli("reviewer", "close", "--pr", "1")

    def test_a_git_error_is_no_ancestry_answer(self) -> None:
        f = self.f
        inputs = commands.load_threads([finding()])
        absent = "0" * 40
        for previous, expected in ((absent, None), (f.base, 2)):
            compute = self.outcome(inputs, previous)
            with self.subTest(previous=previous):
                if expected is None:
                    # merge-base exits 128 for a missing object (REV-3),
                    # an error no handler in derive takes for malformed
                    # evidence (REV-10).
                    with self.assertRaises(commands.OutcomeFailure) as raised:
                        compute()
                    self.assertNotIsInstance(raised.exception,
                                             AgentSquadError)
                    events.forget()
                    events.outcome(compute)
                    self.assertIsNone(
                        events.computed_outcome("review", "post"))
                    events.forget()
                else:
                    self.assertEqual(
                        compute()["diff_lines_since_previous"], expected)
        # Git that cannot start or times out is no answer either.
        with patch.object(commands, "run_git", side_effect=AgentSquadError(
                "git merge-base failed: timed out")):
            with self.assertRaises(commands.OutcomeFailure):
                commands.strictly_ancestor(f.repo, f.base, self.head)
        # The command's own check keeps its answers and its error, and
        # tells an outcome only which checks did not answer.
        failures: list[str] = []
        self.assertTrue(commands.is_ancestor(
            f.repo, f.base, self.head, failures=failures))
        self.assertFalse(commands.is_ancestor(
            f.repo, self.head, f.base, failures=failures))
        self.assertEqual(failures, [])
        self.assertFalse(commands.is_ancestor(
            f.repo, absent, self.head, failures=failures))
        self.assertEqual(failures, ["git merge-base exited 128"])
        with patch.object(commands, "run_git", side_effect=AgentSquadError(
                "git merge-base failed: timed out")):
            with self.assertRaises(AgentSquadError):
                commands.is_ancestor(f.repo, f.base, self.head,
                                     failures=failures)
        self.assertEqual(failures[1:], ["git merge-base failed: timed out"])
        # A fixed disposition's check lists only Git that cannot start or
        # times out, since its other answers decide no review (REV-10).
        listed: list[str] = []
        self.assertFalse(commands.is_ancestor(
            f.repo, absent, self.head, failures=listed, exits=False))
        self.assertEqual(listed, [])
        with patch.object(commands, "run_git", side_effect=AgentSquadError(
                "git merge-base failed: timed out")):
            with self.assertRaises(AgentSquadError):
                commands.is_ancestor(f.repo, f.base, self.head,
                                     failures=listed, exits=False)
        self.assertEqual(listed, ["git merge-base failed: timed out"])
        # A head that is not an ancestor: null fields in a valid outcome.
        unrelated = f.git("commit-tree", "-m", "x", "-p", f.base,
                          f.git("rev-parse", f.base + "^{tree}"))
        outcome = self.outcome(inputs, unrelated)()
        self.assertEqual(
            (outcome["pass"], outcome["diff_lines_since_previous"]),
            (2, None))

    def test_an_ancestry_error_in_a_read_that_decides_the_pass(self) -> None:
        # One of the command's own ancestry checks fails, which its read
        # takes for "not an ancestor", leaving the first review out. The
        # outcome is null, not a pass that review's absence changes, and the
        # run is the same with recording off (REV-10). The check fails
        # after the second review's publication, also when the read after
        # publication does not list that review yet, so that its rebuild
        # could answer the check again; and in the read before publication
        # when the read after publication fails, for a new review, whose
        # rebuild could answer it again too, and for a --resume.
        runs, posts = {}, {}
        cases = ("current", "lags", "fails", "resume")
        for mode in ("off", "on"):
            for case in cases:
                resume = case == "resume"
                before = case in ("fails", "resume")
                f, _ = self.fresh()
                f.review("changes_requested", [finding()])
                ident = None
                if resume:
                    f.review("needs_human")
                    ident = f.status()["reviews"][1]["id"]
                if before:
                    f.settings(snapshot_reads=0, fail_snapshot_read=2)
                elif case == "lags":
                    f.settings(snapshot_reads=0,
                               lag_snapshot_read={"read": 2, "new": True})
                wrap_git(f)
                mark = Path(f.env["OUTCOME_GIT_MARK"])
                if before:
                    mark.write_text("")  # The run's first check fails.
                else:
                    f.settings(mark_after_write=str(mark))
                f.env["OUTCOME_GIT_FAIL_ONCE"] = "merge-base --is-ancestor"
                if mode == "off":
                    f.env["AGENT_SQUAD_EVENTS"] = "off"
                start = len(f.read_model()["calls"])
                result = f.review("needs_human", resume=ident,
                                  expected=1 if before else 0)
                self.assertFalse(mark.exists())
                if case == "lags":
                    self.assertEqual(len(
                        f.read_model()["settings"]["lagged"]["hidden"]), 1)
                runs[mode, case] = without_commits(
                    (result, forge_calls(f, start)))
                posts[mode, case] = outcomes(f, "review", "post")
        for case in cases:
            with self.subTest(case=case):
                self.assertEqual(runs["on", case], runs["off", case])
                self.assertEqual(posts["on", case],
                                 [*posts["off", case], None])

    def test_an_ancestry_error_for_an_earlier_review_in_the_rebuild(
        self,
    ) -> None:
        # The read after publication fails, so the reviews read before
        # publication, with the one published, decide the pass; or it does
        # not list the published review yet, which is added to it. A Git
        # error in the first review's ancestry check of that rebuild alone
        # gives null, not pass 1 for a state that leaves that review out
        # (REV-10). The injection fails only that check, of the base against
        # the first head: the published review's checks, the outcome's check
        # of the previous reviewed head, and the command's own checks still
        # answer, so a rebuild that skips the check or takes its error for
        # an answer records a pass. The run is the same as with recording
        # off.
        runs, posts, failed = {}, {}, {}
        reads = ("fails", "lags")
        for read in reads:
            for mode in ("off", "on", "failing"):
                f, first = self.fresh()
                f.review("changes_requested", [finding()])
                f.push("value = 1\nsecond = 2\nthird = 30\n")
                f.settings(snapshot_reads=0, **(
                    {"fail_snapshot_read": 2} if read == "fails"
                    else {"lag_snapshot_read": {"read": 2, "new": True}}))
                log = wrap_git(f)
                if mode == "off":
                    f.env["AGENT_SQUAD_EVENTS"] = "off"
                elif mode == "failing":
                    f.env["OUTCOME_GIT_FAIL_ANCESTRY"] = f"{f.base} {first}"
                start = len(f.read_model()["calls"])
                result = f.review("needs_human",
                                  expected=1 if read == "fails" else 0)
                if read == "fails":
                    self.assertIn("injected snapshot read failure",
                                  result["error"])
                else:
                    self.assertEqual(len(
                        f.read_model()["settings"]["lagged"]["hidden"]), 1)
                runs[read, mode] = without_commits(
                    (result, forge_calls(f, start)))
                posts[read, mode] = outcomes(f, "review", "post")
                failed[read, mode] = [
                    line for line in log.read_text().splitlines()
                    if line.startswith("merge-base ")
                    and first in line.split() and line.endswith(" [local]")
                ]
        for read in reads:
            with self.subTest(read_after_publication=read):
                self.assertEqual(runs[read, "on"], runs[read, "off"])
                self.assertEqual(runs[read, "failing"], runs[read, "off"])
                self.assertEqual(len(posts[read, "off"]), 1)
                self.assertEqual(posts[read, "on"][:1], posts[read, "off"])
                self.assertEqual(posts[read, "on"][1]["pass"], 2)
                self.assertEqual(posts[read, "failing"],
                                 [*posts[read, "off"], None])
                self.assertEqual(failed[read, "off"], [])
                self.assertNotEqual(failed[read, "failing"], [])

    def test_an_ancestry_error_for_a_fixed_disposition(self) -> None:
        # A fixed disposition names a SHA that no local object holds, so
        # Git exits 128 in its ancestry checks. They decide only that the
        # disposition does not stand, never which reviews count: the third
        # review keeps its pass whether the read after publication decides
        # or fails, and the run is the same as with recording off. When that
        # read fails, the rebuild answers those checks without Git: the
        # recording run starts no Git process that may fetch. Git that
        # cannot start in the check of whether the approval stands, which
        # makes the read after publication leave the approval out, gives
        # null (REV-10).
        absent = "ab" * 20
        runs, posts, git = {}, {}, {}
        for name in ("off", "on", "fails-off", "fails", "start"):
            f, _ = self.fresh()
            f.review("changes_requested", [finding()])
            fix = f.push("value = 1\nsecond = 20\n")
            f.reply("REV-1", "Fixed.", disposition="fixed", sha=fix)
            f.reply("REV-1", "Checked.", verification="fixed")
            f.review("approved")
            model = f.read_model()
            for comment in model["prs"]["1"]["comments"]:
                comment["body"] = comment["body"].replace(
                    f"DISPOSITION fixed {fix}", f"DISPOSITION fixed {absent}")
            f.save_model(model)
            self.assertIn("invalid_disposition",
                          [d["kind"] for d in f.status()["diagnostics"]])
            mark = f.root / "start-mark"
            if name in ("off", "fails-off"):
                f.env["AGENT_SQUAD_EVENTS"] = "off"
            if name.startswith("fails"):
                f.settings(snapshot_reads=0, fail_snapshot_read=2)
                log = wrap_git(f)
            elif name == "start":
                hooks = f.root / "hooks"
                hooks.mkdir()
                (hooks / "sitecustomize.py").write_text(START_FAILURE_HOOK)
                f.env.update(
                    PYTHONPATH=os.pathsep.join(
                        (str(hooks), f.env["PYTHONPATH"])),
                    OUTCOME_START_MARK=str(mark), OUTCOME_START_FAIL=absent,
                )
                f.settings(mark_after_write=str(mark))
            start = len(f.read_model()["calls"])
            result = f.review("needs_human",
                              expected=1 if name.startswith("fails") else 0)
            self.assertFalse(mark.exists())
            runs[name] = without_commits((result, forge_calls(f, start)))
            posts[name] = outcomes(f, "review", "post")
            if name.startswith("fails"):
                git[name] = [
                    re.sub(r"\b[0-9a-f]{40}\b", "<commit>", line)
                    for line in log.read_text().splitlines()
                ]
        self.assertEqual(runs["on"], runs["off"])
        self.assertEqual(runs["fails"], runs["fails-off"])
        self.assertEqual(runs["start"], runs["off"])
        self.assertEqual(posts["fails-off"], posts["off"])
        added = list(git["fails"])
        for line in git["fails-off"]:
            added.remove(line)
        self.assertTrue(any("merge-base" in line for line in added))
        self.assertEqual(
            [line for line in added if not line.endswith(" [local]")], [])
        self.assertEqual(len(posts["off"]), 2)
        self.assertEqual(posts["on"][:2], posts["off"])
        self.assertEqual(posts["on"][2], {
            "verdict": "needs_human", "blocking": 0, "optional": 0,
            "pass": 3, "resumed": False, "diff_lines": 1,
            "diff_lines_since_previous": 0, "findings_on_changed_lines": 0,
        })
        self.assertEqual(posts["fails"], posts["on"])
        self.assertEqual(posts["start"], [*posts["off"], None])

    def test_a_read_after_publication_that_does_not_list_the_review_yet(
        self,
    ) -> None:
        # The read after publication lags behind the publication and does
        # not list the new review: the review counts as the forge answered
        # it, after the reviews that read lists, as when that read is
        # current. The run is the same as with recording off.
        runs, posts = {}, {}
        for name in ("off", "lags", "current"):
            f, _ = self.fresh()
            f.review("changes_requested", [finding()])
            f.push("value = 1\nsecond = 2\nthird = 30\n")
            if name == "off":
                f.env["AGENT_SQUAD_EVENTS"] = "off"
            if name != "current":
                f.settings(snapshot_reads=0,
                           lag_snapshot_read={"read": 2, "new": True})
            start = len(f.read_model()["calls"])
            result = f.review("needs_human")
            runs[name] = without_commits((result, forge_calls(f, start)))
            posts[name] = outcomes(f, "review", "post")
            if name != "current":
                # That read left the new review out.
                self.assertEqual(len(
                    f.read_model()["settings"]["lagged"]["hidden"]), 1)
            f.settings(lag_snapshot_read=None)
            self.assertEqual(len(f.status()["reviews"]), 2)
        self.assertEqual(runs["lags"], runs["off"])
        self.assertEqual(len(posts["off"]), 1)
        self.assertEqual(posts["lags"], posts["current"])
        self.assertEqual(posts["lags"][1], {
            "verdict": "needs_human", "blocking": 0, "optional": 0,
            "pass": 2, "resumed": False, "diff_lines": 2,
            "diff_lines_since_previous": 2, "findings_on_changed_lines": 0,
        })

    def outcome(self, inputs: list, previous: str):
        """A review outcome after one earlier review at ``previous``."""
        return commands.review_outcome(
            self.f.repo, self.f.base, self.head, "changes_requested", inputs,
            ["REV-1"], False, {"id": 2},
            lambda: {"reviews": [{"id": 1, "head": previous},
                                 {"id": 2, "head": self.head}],
                     "findings": []},
        )

    def test_a_read_after_publication_that_fails(self) -> None:
        f = self.f
        f.review("changes_requested", [finding()])
        self.push_lines("value = 1", "second = 2", "third = 30")
        log = wrap_git(f)

        def fail_second_snapshot() -> int:
            # The second read of the pull request in a review post run is
            # the one after publication, on both fakes.
            f.settings(snapshot_reads=0, fail_snapshot_read=2)
            log.write_text("")
            return len(f.read_model()["calls"])

        # A new review: the reviews read before publication decide.
        fail_second_snapshot()
        error = f.review("changes_requested",
                         [finding(title="Kept", line=2)], expected=1)
        self.assertIn("injected snapshot read failure", error["error"])
        expected = {
            "verdict": "changes_requested", "blocking": 1, "optional": 0,
            "pass": 2, "resumed": False, "diff_lines": 2,
            "diff_lines_since_previous": 2, "findings_on_changed_lines": 0,
        }
        self.assertEqual(self.last("review", "post", 1), expected)
        f.settings(fail_snapshot_read=None)
        ident = f.status()["reviews"][1]["id"]
        # Its root exists on unchanged line 2 once a clean resume has run.
        f.review("changes_requested", [finding(title="Kept", line=2)],
                 resume=ident)
        self.assertEqual(f.status()["findings"][1]["anchor"]["line"], 2)
        # Resumed with changed line 3 while that read fails again: the
        # published root's anchor counts (REV-2), with recording off, with
        # it on, and with it on while every later fetch is refused. Each
        # run makes the same forge calls and the same fetches (item 6).
        runs = {}
        for name, env in (
            ("off", {"AGENT_SQUAD_EVENTS": "off"}), ("on", {}),
            ("refused", {"OUTCOME_GIT_DENY_FETCH": "1"}),
        ):
            start = fail_second_snapshot()
            events_before = len(read_events(self.store))
            saved = dict(f.env)
            f.env.update(env)
            try:
                error = f.review(
                    "changes_requested", [finding(title="Kept", line=3)],
                    resume=ident, expected=1)
            finally:
                f.env = saved
            self.assertIn("injected snapshot read failure", error["error"])
            runs[name] = (error, forge_calls(f, start), remote_reads(log))
            lines = log.read_text().splitlines()
            local = [line for line in lines if line.endswith(" [local]")]
            if name == "off":
                self.assertEqual(len(read_events(self.store)), events_before)
                self.assertEqual(local, [])
            else:
                self.assertEqual(self.last("review", "post", 1),
                                 {**expected, "resumed": True})
                # The outcome's Git work, and only it, may fetch no missing
                # object: its ancestry check and its three diffs.
                self.assertEqual(
                    [line.split()[0] for line in local if "diff" not in line],
                    ["merge-base"])
                self.assertEqual(
                    sorted(line for line in lines
                           if "--numstat" in line or "--unified=0" in line),
                    sorted(line for line in local if "diff" in line))
                self.assertEqual(
                    len([line for line in local if "diff" in line]), 3)
        self.assertEqual(runs["on"], runs["off"])
        self.assertEqual(runs["refused"], runs["off"])
        self.assertEqual(len(runs["off"][2]), 1)
        f.settings(fail_snapshot_read=None)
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

    def test_a_review_github_keeps_as_a_draft(self) -> None:
        f = self.f
        # GitHub stores the review as a draft and answers with it, or with
        # the review requested: the run keeps its result, and its event
        # records no outcome. The answer shows a draft (REV-12), or the read
        # after publication holds one, which has no pass.
        submitted = {"state": "APPROVED",
                     "submitted_at": "2026-01-01T00:00:00Z"}
        for answer in ({}, submitted):
            with self.subTest(answer=answer):
                f.settings(keep_review_pending=True, answer_fields=answer)
                result = f.review("approved")
                self.assertEqual((result["verdict"], result["findings"]),
                                 ("approved", []))
                self.assertIsNone(self.last("review", "post"))
                f.settings(keep_review_pending=False, answer_fields={})
                self.assertEqual(
                    [r["state"] for r in
                     f.read_model()["prs"]["1"]["reviews"]], ["PENDING"])
                self.assertEqual(f.status()["reviews"], [])
                model = f.read_model()
                model["prs"]["1"]["reviews"] = []
                f.save_model(model)

    def test_an_answer_that_shows_another_write_records_no_outcome(
        self,
    ) -> None:
        f = self.f
        f.review("changes_requested", [finding()])
        # And a review of another account's, which status does not count.
        model = f.read_model()
        model["prs"]["1"]["reviews"].append({
            "id": 60, "user": {"login": "developer"}, "commit_id": self.head,
            "state": "COMMENTED", "submitted_at": "2026-01-01T00:00:10Z",
            "body": "Looks fine to me.",
        })
        f.save_model(model)
        state = f.status()
        self.assertEqual(len(state["reviews"]), 1)
        root = state["findings"][0]["root"]["id"]
        # Each field that names the write, changed in GitHub's answer alone:
        # the run keeps its exit code, and its event records no outcome.
        # The unchanged answer then records one (Task item 2).
        other = ({"user": {"login": "someone-else"}},
                 {"body": "Other text."})
        for group, command, write, changes in (
            # needs_human asks for COMMENTED, which a dismissal also reads as.
            # A new review's answer cannot name a review read before it, the
            # tagged one or the other account's.
            ("review", "post", lambda: f.review("needs_human"), (
                {"state": "PENDING", "submitted_at": None},
                {"state": "APPROVED"}, {"state": "DISMISSED"},
                {"commit_id": "0" * 40}, {"id": state["reviews"][0]["id"]},
                {"id": 60}, *other)),
            ("thread", "reply",
             lambda: f.reply("REV-1", "Scripted reply prose."),
             ({"in_reply_to_id": root + 1000}, *other)),
            ("decision", "post", lambda: f.decision(fid="REV-1"), other),
            ("stop", "post", lambda: self.stop("scope"), other),
        ):
            for fields in (*changes, {}):
                with self.subTest(command=command, fields=fields):
                    f.settings(answer_fields=fields)
                    write()
                    outcome = self.last(group, command)
                    if fields:
                        self.assertIsNone(outcome)
                    else:
                        self.assertIsNotNone(outcome)

    def test_an_answer_naming_an_earlier_review_and_a_failed_read_after(
        self,
    ) -> None:
        # GitHub stores a new review but answers with the ID of a review the
        # run read before publishing, the tagged one or another account's,
        # and the read after publication fails. The answer then decides with
        # the reviews read before publication, which list both, so it shows
        # no new review: null, not a pass for the review it names (REV-12).
        # The unchanged answer records the pass.
        f = self.f
        f.review("changes_requested", [finding()])
        model = f.read_model()
        model["prs"]["1"]["reviews"].append({
            "id": 60, "user": {"login": "developer"}, "commit_id": self.head,
            "state": "COMMENTED", "submitted_at": "2026-01-01T00:00:10Z",
            "body": "Looks fine to me.",
        })
        f.save_model(model)
        tagged = f.status()["reviews"][0]["id"]
        for fields in ({"id": tagged}, {"id": 60}, {}):
            with self.subTest(fields=fields):
                f.settings(answer_fields=fields, snapshot_reads=0,
                           fail_snapshot_read=2)
                result = f.review("needs_human", expected=1)
                self.assertIn("injected snapshot read failure",
                              result["error"])
                f.settings(answer_fields={}, fail_snapshot_read=None)
                outcome = self.last("review", "post", 1)
                if fields:
                    self.assertIsNone(outcome)
                else:
                    self.assertEqual(outcome["pass"],
                                     len(f.status()["reviews"]))

    def test_a_submitted_draft_counts_toward_the_pass(self) -> None:
        # review post submits a stranded tagged draft, then publishes. The
        # draft counts as an earlier review, also when the read after
        # publication does not list the new review yet. A read that still
        # shows the draft as a draft, although GitHub answered it as
        # submitted, cannot tell a read that lags from a submission GitHub
        # did not keep: null.
        for lag, expected in (
            (None, (2, 0, 0)), ({"new": True}, (2, 0, 0)),
            ({"pending": True}, None),
            ({"new": True, "pending": True}, None),
        ):
            with self.subTest(lag=lag):
                f, head = self.fresh()
                strand_draft(f, head)
                f.settings(snapshot_reads=0, lag_snapshot_read=(
                    {"read": 2, **lag} if lag else None))
                f.review("approved")
                if lag:
                    # That read lagged as requested.
                    lagged = f.read_model()["settings"]["lagged"]
                    self.assertEqual(
                        (len(lagged["hidden"]), lagged["pending"]),
                        (1 if lag.get("new") else 0,
                         [50] if lag.get("pending") else []))
                outcome = outcomes(f, "review", "post")[-1]
                f.settings(lag_snapshot_read=None)
                self.assertEqual(len(f.status()["reviews"]), 2)
                if expected is None:
                    self.assertIsNone(outcome)
                else:
                    self.assertEqual(
                        (outcome["pass"], outcome["diff_lines_since_previous"],
                         outcome["findings_on_changed_lines"]), expected)

    def test_a_submission_answered_as_a_draft(self) -> None:
        # GitHub stores the stranded draft's submission but answers it with
        # the draft. The read after publication shows the submission, which
        # decides: the draft counts. When that read fails, the answer
        # decides, and it shows a draft: null, not a pass that leaves out a
        # review status counts. A read after publication that still shows
        # the draft cannot tell a read that lags from a submission GitHub
        # did not keep, whatever the answer showed: null too.
        for read, settings, expected in (
            ("current", {}, 2), ("fails", {"fail_snapshot_read": 2}, None),
            ("lags", {"lag_snapshot_read": {"read": 2, "pending": True}},
             None),
        ):
            with self.subTest(read_after_publication=read):
                f, head = self.fresh()
                strand_draft(f, head)
                f.settings(snapshot_reads=0, submit_answer_fields={
                    "state": "PENDING", "submitted_at": None}, **settings)
                f.review("approved", expected=1 if read == "fails" else 0)
                if read == "lags":
                    # That read lagged as requested.
                    self.assertEqual(
                        f.read_model()["settings"]["lagged"]["pending"], [50])
                f.settings(fail_snapshot_read=None, lag_snapshot_read=None,
                           submit_answer_fields={})
                self.assertEqual(
                    [r["state"] for r in
                     f.read_model()["prs"]["1"]["reviews"]],
                    ["COMMENTED", "APPROVED"])
                self.assertEqual(len(f.status()["reviews"]), 2)
                outcome = outcomes(f, "review", "post")[-1]
                if expected is None:
                    self.assertIsNone(outcome)
                else:
                    self.assertEqual(outcome["pass"], expected)

    def test_a_review_a_submitted_draft_makes_invalid_has_no_pass(
        self,
    ) -> None:
        # The stranded draft that review post submits first lists a blocking
        # finding, so the approval it then publishes has unsettled blocking
        # findings: status counts the draft and not the approval. Whether
        # the read after publication decides, fails, or does not list the
        # approval yet, the reviews that decide hold the draft and the
        # approval as GitHub answered them, and the approval has no pass.
        # The next review is pass 2.
        blocked = REVIEW.replace("## Findings\n\nnone\n",
                                 "## Findings\n\nREV-1 [blocking] Draft\n")
        self.assertNotEqual(blocked, REVIEW)
        for read, settings in (
            ("current", {}), ("fails", {"fail_snapshot_read": 2}),
            ("lags", {"lag_snapshot_read": {"read": 2, "new": True}}),
        ):
            with self.subTest(read_after_publication=read):
                f, head = self.fresh()
                strand_draft(f, head, "changes_requested", blocked)
                f.settings(snapshot_reads=0, **settings)
                f.review("approved", expected=1 if read == "fails" else 0)
                if read == "lags":
                    self.assertEqual(len(
                        f.read_model()["settings"]["lagged"]["hidden"]), 1)
                f.settings(fail_snapshot_read=None, lag_snapshot_read=None)
                self.assertEqual(
                    [(r["id"], r["verdict"]) for r in f.status()["reviews"]],
                    [(50, "changes_requested")])
                f.review("needs_human")
                passes = outcomes(f, "review", "post")
                self.assertIsNone(passes[0])
                self.assertEqual(passes[1]["pass"], 2)

    def test_a_submitted_draft_and_a_failed_read_after_publication(
        self,
    ) -> None:
        # REV-2: review post submits a stranded tagged draft, publishes, and
        # the read after publication fails. The same run with recording off,
        # with it on, and with it on while every fetch after the first is
        # refused: each makes the same forge calls and one fetch, and the
        # outcome keeps the submitted draft's place. When the rebuilt
        # state's own ancestry checks fail, the outcome is null, not a pass
        # that leaves the reviews out (REV-10).
        runs, posts, git = {}, {}, {}
        for name, env in (
            ("off", {"AGENT_SQUAD_EVENTS": "off"}), ("on", {}),
            ("refused", {"OUTCOME_GIT_DENY_FETCH": "1"}),
            ("failing", {"OUTCOME_GIT_FAIL_ANCESTRY": "--is-ancestor"}),
        ):
            f, head = self.fresh()
            strand_draft(f, head)
            f.settings(snapshot_reads=0, fail_snapshot_read=2)
            log = wrap_git(f)
            start = len(f.read_model()["calls"])
            f.env.update(env)
            error = f.review("approved", expected=1)
            self.assertIn("injected snapshot read failure", error["error"])
            runs[name] = (error, forge_calls(f, start), remote_reads(log))
            # Each fixture has its own commits: compare without their IDs.
            git[name] = [
                re.sub(r"\b[0-9a-f]{40}\b", "<commit>", line)
                for line in log.read_text().splitlines()
            ]
            posts[name] = outcomes(f, "review", "post")
            self.assertEqual(
                [r["state"] for r in f.read_model()["prs"]["1"]["reviews"]],
                ["COMMENTED", "APPROVED"])
        self.assertEqual(runs["on"], runs["off"])
        self.assertEqual(runs["refused"], runs["off"])
        self.assertEqual(runs["failing"], runs["off"])
        self.assertEqual(len(runs["off"][2]), 1)
        self.assertEqual(posts["off"], [])
        self.assertEqual(posts["failing"], [None])
        self.assertIn("merge-base", "\n".join(git["failing"]))
        self.assertEqual(posts["on"], posts["refused"])
        self.assertEqual(posts["on"], [{
            "verdict": "approved", "blocking": 0, "optional": 0, "pass": 2,
            "resumed": False, "diff_lines": 2,
            "diff_lines_since_previous": 0, "findings_on_changed_lines": 0,
        }])
        # Every Git process that only a recording run started may fetch no
        # missing object, the ancestry checks of the rebuilt state included.
        self.assertEqual(git["on"], git["refused"])
        added = list(git["on"])
        for line in git["off"]:
            added.remove(line)
        self.assertTrue(any("merge-base" in line for line in added))
        self.assertTrue(any("--numstat" in line for line in added))
        self.assertEqual(
            [line for line in added if not line.endswith(" [local]")], [])
        self.assertEqual(
            [line for line in git["off"] if line.endswith(" [local]")], [])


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
        opens = {}
        for name, recording in (("off", {"AGENT_SQUAD_EVENTS": "off"}),
                                ("on", {})):
            log.write_text("")
            f.env.pop("AGENT_SQUAD_EVENTS", None)
            f.env.update(recording)
            f.cli("reviewer", "launch", "--pr", "1")
            opens[name] = len(log.read_text().splitlines())
            f.cli("reviewer", "close", "--pr", "1")
        self.assertEqual(opens["off"], 0)
        self.assertGreater(opens["on"], 0)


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
        f.settings(fail_read_after_write=True)
        error = f.review("changes_requested", [finding()], expected=1)
        self.assertIn("published; read-back failed", error["error"])
        self.assertEqual(self.last("review", "post", 1), {
            "verdict": "changes_requested", "blocking": 1, "optional": 0,
            "pass": 1, "resumed": False, "diff_lines": 2,
            "diff_lines_since_previous": None,
            "findings_on_changed_lines": None,
        })
        f.settings(fail_read_after_write=False, fail_next_read=False)
        ident = f.status()["reviews"][0]["id"]
        f.review("changes_requested", [finding()], resume=ident)
        self.assertTrue(self.last("review", "post")["resumed"])
        f.settings(fail_read_after_write=True)
        error = f.reply("REV-1", "Scripted reply prose.",
                        disposition="rejected", expected=1)
        self.assertIn("injected read-back failure", error["error"])
        self.assertEqual(self.last("thread", "reply", 1), {
            "disposition": "rejected", "verification": None,
            "rejection": None,
        })
        f.settings(fail_read_after_write=False, fail_next_read=False)
        self.assertEqual(
            len(f.status()["findings"][0]["replies"]), 1)

    def test_a_read_back_whose_token_check_fails(self) -> None:
        f = self.f
        # Before each request the adapter checks the token file, which runs
        # `git worktree list`, and Git fails there right after the write: a
        # Git error, not a forge error, though the POST's answer showed the
        # write. The event describes the write as when the forge fails the
        # read-back, and a reply the answer places in another conversation
        # stays unconfirmed (REV-11). Recording off, the run fails alike.
        reviews = {}
        for events_setting in ("off", "on"):
            g = self.fresh()[0] if events_setting == "off" else f
            wrap_git(g)
            g.env["OUTCOME_GIT_FAIL_ONCE"] = "worktree list"
            g.env["AGENT_SQUAD_EVENTS"] = events_setting
            g.settings(mark_after_write=g.env["OUTCOME_GIT_MARK"])
            reviews[events_setting] = g.review(
                "changes_requested", [finding()], expected=1)
            self.assertFalse(Path(g.env["OUTCOME_GIT_MARK"]).exists())
            if events_setting == "off":
                self.assertEqual(outcomes(g, "review", "post"), [])
        self.assertIn("injected failure", reviews["on"]["error"])
        self.assertEqual(reviews["on"], reviews["off"])
        self.assertEqual(self.last("review", "post", 1), {
            "verdict": "changes_requested", "blocking": 1, "optional": 0,
            "pass": 1, "resumed": False, "diff_lines": 2,
            "diff_lines_since_previous": None,
            "findings_on_changed_lines": None,
        })
        mark = f.env["OUTCOME_GIT_MARK"]
        ident = f.status()["reviews"][0]["id"]
        f.review("changes_requested", [finding()], resume=ident)
        errors = {}
        for moved, events_setting in ((None, "off"), (None, "on"),
                                      ("position", "on")):
            with self.subTest(moved=moved, events=events_setting):
                before = len(read_events(self.store))
                f.env["AGENT_SQUAD_EVENTS"] = events_setting
                f.settings(mark_after_write=mark, reply_elsewhere=moved)
                error = f.reply("REV-1", "Scripted reply prose.",
                                disposition="rejected", expected=1)
                self.assertFalse(Path(mark).exists())
                errors[moved, events_setting] = error
                if events_setting == "off":
                    self.assertEqual(len(read_events(self.store)), before)
                elif moved is None:
                    self.assertEqual(self.last("thread", "reply", 1), {
                        "disposition": "rejected", "verification": None,
                        "rejection": None,
                    })
                else:
                    self.assertIsNone(self.last("thread", "reply", 1))
        self.assertIn("injected failure", errors[None, "on"]["error"])
        self.assertEqual(errors[None, "on"], errors[None, "off"])

    def test_a_draft_is_not_a_published_review(self) -> None:
        f = self.f
        # Forgejo stores the review as a draft (REV-6). The read after the
        # POST shows it, which decides also when the POST's answer shows
        # the review requested; or that read fails, and the POST's answer
        # shows the draft.
        for settings in ({}, {"review_answer_fields": {"state": "APPROVED"}},
                         {"fail_read_after_write": True}):
            with self.subTest(settings=settings):
                f.settings(unknown_event_pending=True, **settings)
                error = f.review("approved", expected=1)
                self.assertIn("read-back failed", error["error"])
                self.assertIsNone(self.last("review", "post", 1))
                f.settings(unknown_event_pending=False,
                           review_answer_fields={},
                           fail_read_after_write=False, fail_next_read=False)
                self.assertEqual(f.status()["reviews"], [])
                model = f.read_model()
                model["prs"]["1"]["reviews"] = []
                f.save_model(model)

    def interrupt_read_back(self, pattern: str, *args: str) -> int:
        """Run the CLI with ``args`` and send it SIGINT while Forgejo holds
        the first read after a POST to a path matching ``pattern``."""
        posted = [False]
        reached, release = threading.Event(), threading.Event()
        original = Handler.handle_request

        def handle_request(handler: Handler) -> None:
            path = urlsplit(handler.path).path
            if (posted[0] and handler.command == "GET"
                    and re.search(pattern, path)):
                posted[0] = False
                reached.set()
                release.wait(30)
                return  # The client has gone; answer nothing.
            original(handler)
            if handler.command == "POST" and re.search(pattern, path):
                posted[0] = True

        with patch.object(Handler, "handle_request", handle_request):
            process = subprocess.Popen(
                [sys.executable, "-m", "agent_squad", *args, "--json"],
                cwd=self.f.worktree, env=self.f.env,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
            try:
                self.assertTrue(reached.wait(60), "no read-back")
                process.send_signal(signal.SIGINT)
                return process.wait(60)
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()
                release.set()

    def interrupt_review(self, verdict: str, threads: list[dict]) -> int:
        f = self.f
        return self.interrupt_read_back(
            r"/pulls/1/reviews(/\d+)?$", "review", "post", "--as",
            "reviewer", "--pr", "1", "--head", self.head, "--base", f.base,
            "--verdict", verdict, "--summary", f.summary,
            "--verified-dispositions", f.verified,
            "--threads", f.write("threads.json", json.dumps(threads)))

    def interrupt_reply(self) -> int:
        return self.interrupt_read_back(
            r"/pulls/1/reviews/\d+/comments$", "thread", "reply", "--as",
            "implementer", "--pr", "1", "--finding", "REV-1",
            "--disposition", "rejected", "--body",
            self.f.write("reply.md", "Scripted reply prose."))

    def test_a_ctrl_c_during_a_read_back_keeps_a_confirmed_write(
        self,
    ) -> None:
        f = self.f
        # Ctrl-C after Forgejo's answer showed the write, while the run
        # reads it back: the run ends with 130 and describes the write, as
        # when the read-back fails.
        self.assertNotEqual(
            self.interrupt_review("changes_requested", [finding()]), 0)
        self.assertEqual(self.last("review", "post", 130), {
            "verdict": "changes_requested", "blocking": 1,
            "optional": 0, "pass": 1, "resumed": False, "diff_lines": 2,
            "diff_lines_since_previous": None,
            "findings_on_changed_lines": None,
        })
        # Resuming posts the review's thread root.
        ident = f.status()["reviews"][0]["id"]
        f.review("changes_requested", [finding()], resume=ident)
        self.assertNotEqual(self.interrupt_reply(), 0)
        self.assertEqual(self.last("thread", "reply", 130), {
            "disposition": "rejected", "verification": None,
            "rejection": None,
        })
        self.assertEqual(len(f.status()["findings"][0]["replies"]), 1)

    def test_a_write_its_answer_does_not_show_stays_unconfirmed(
        self,
    ) -> None:
        f = self.f
        # Forgejo's answer shows a draft, or a reply with other text, so
        # neither a failed nor an interrupted read-back confirms the write
        # (REV-6).
        f.settings(unknown_event_pending=True)
        self.assertNotEqual(self.interrupt_review("approved", []), 0)
        self.assertIsNone(self.last("review", "post", 130))
        f.settings(unknown_event_pending=False)
        model = f.read_model()
        model["prs"]["1"]["reviews"] = []
        f.save_model(model)
        f.review("changes_requested", [finding()])
        f.settings(answer_other_body=True, fail_read_after_write=True)
        error = f.reply("REV-1", "Scripted reply prose.",
                        disposition="rejected", expected=1)
        self.assertIn("injected read-back failure", error["error"])
        self.assertIsNone(self.last("thread", "reply", 1))
        f.settings(fail_read_after_write=False, fail_next_read=False)
        self.assertNotEqual(self.interrupt_reply(), 0)
        self.assertIsNone(self.last("thread", "reply", 130))
        # Both replies were stored.
        f.settings(answer_other_body=False)
        self.assertEqual(len(f.status()["findings"][0]["replies"]), 2)

    def test_a_reply_answered_in_another_conversation(self) -> None:
        f = self.f
        f.review("changes_requested", [finding()])
        # Forgejo stores the reply, and answers, with another review, path,
        # or position than the root's: neither a failed nor an interrupted
        # read-back confirms it (REV-11). In place, the answer does.
        for moved in ("review", "path", "position", None):
            with self.subTest(moved=moved):
                f.settings(reply_elsewhere=moved, fail_read_after_write=True)
                error = f.reply("REV-1", "Scripted reply prose.",
                                disposition="rejected", expected=1)
                self.assertIn("injected read-back failure", error["error"])
                outcome = self.last("thread", "reply", 1)
                f.settings(fail_read_after_write=False, fail_next_read=False)
                self.assertNotEqual(self.interrupt_reply(), 0)
                interrupted = self.last("thread", "reply", 130)
                if moved is None:
                    self.assertEqual(outcome, {
                        "disposition": "rejected", "verification": None,
                        "rejection": None,
                    })
                    self.assertEqual(interrupted, outcome)
                else:
                    self.assertIsNone(outcome)
                    self.assertIsNone(interrupted)

    def test_an_answer_naming_an_earlier_review_stays_unconfirmed(
        self,
    ) -> None:
        f = self.f
        f.review("needs_human")
        first = f.status()["reviews"][0]["id"]
        # And a review of another account's, which status does not count.
        model = f.read_model()
        model["prs"]["1"]["reviews"].append({
            "id": 90, "user": {"login": "developer"},
            "commit_id": self.head, "state": "COMMENT", "dismissed": False,
            "body": "Looks fine to me.",
            "created_at": "2026-01-01T00:00:10Z",
            "submitted_at": "2026-01-01T00:00:10Z",
        })
        f.save_model(model)
        self.assertEqual(len(f.status()["reviews"]), 1)
        wrap_git(f)
        mark = f.env["OUTCOME_GIT_MARK"]
        f.env["OUTCOME_GIT_FAIL_ONCE"] = "worktree list"
        # Forgejo stores a new review but answers the POST with the ID of a
        # review the run read before publishing, the tagged one or the
        # other account's, and the read-back then fails, fails in its token
        # check, or is interrupted: the answer shows no new review, so none
        # of them confirms the write (REV-12). The run is the same as with
        # recording off, and the unchanged answer confirms the write.
        for answer in ({"id": first}, {"id": 90}, {}):
            for way in ("refused", "token check"):
                errors = {}
                for events_setting in ("off", "on"):
                    with self.subTest(answer=answer, way=way,
                                      events=events_setting):
                        before = len(read_events(self.store))
                        f.env["AGENT_SQUAD_EVENTS"] = events_setting
                        f.settings(
                            review_answer_fields=answer,
                            fail_read_after_write=way == "refused",
                            mark_after_write=(
                                mark if way == "token check" else None))
                        error = f.review("needs_human", expected=1)["error"]
                        if answer and way == "refused":
                            self.assertIn(f"review {answer['id']} published",
                                          error)
                        # Each run stores a review of its own.
                        errors[events_setting] = re.sub(
                            r"review \d+ published", "review <id> published",
                            error)
                        f.settings(fail_read_after_write=False,
                                   fail_next_read=False)
                        self.assertFalse(Path(mark).exists())
                        if events_setting == "off":
                            self.assertEqual(
                                len(read_events(self.store)), before)
                        elif answer:
                            self.assertIsNone(self.last("review", "post", 1))
                        else:
                            self.assertEqual(
                                self.last("review", "post", 1)["pass"],
                                len(f.status()["reviews"]))
                self.assertEqual(errors["on"], errors["off"])
        f.env["AGENT_SQUAD_EVENTS"] = "on"
        for answer in ({"id": first}, {"id": 90}):
            with self.subTest(answer=answer, way="interrupted"):
                before = len(read_events(self.store))
                f.settings(review_answer_fields=answer)
                self.assertNotEqual(
                    self.interrupt_review("needs_human", []), 0)
                self.assertEqual(len(read_events(self.store)), before + 1)
                self.assertIsNone(self.last("review", "post", 130))

    def test_a_read_back_that_is_not_a_review(self) -> None:
        f = self.f
        # The read-back answers 200 with something that is not a review row,
        # as a gateway answering for Forgejo would: that read failed, so the
        # POST's answer, which shows the review, confirms the write. A review
        # request in the review's place, as Forgejo records one, is read and
        # shows no review: null (REV-6).
        request = recording("015-setup-requested-reviews.json")[0]
        self.assertEqual(request["state"], "REQUEST_REVIEW")
        for value in ({"message": "synthetic gateway answer"}, None, [],
                      request):
            with self.subTest(value=value):
                f.settings(read_back_answer={"value": value})
                error = f.review("needs_human", expected=1)
                self.assertIn("read-back failed", error["error"])
                outcome = self.last("review", "post", 1)
                f.settings(read_back_answer=None)
                if value is request:
                    self.assertIsNone(outcome)
                else:
                    self.assertEqual(
                        outcome["pass"], len(f.status()["reviews"]))

    def test_a_reply_the_read_back_does_not_show(self) -> None:
        f = self.f
        f.review("changes_requested", [finding()])
        # The read after the POST succeeds without the reply (REV-6).
        f.settings(drop_root=True)
        error = f.reply("REV-1", "Scripted reply prose.",
                        disposition="rejected", expected=1)
        self.assertIn("read-back mismatch", error["error"])
        self.assertIsNone(self.last("thread", "reply", 1))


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
        self.assertFalse(
            commands.is_ancestor(clone, second, first, local=True))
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
