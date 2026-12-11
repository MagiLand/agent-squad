"""The event store's location, fields, and silence on failure (#148)."""

import contextlib
import hashlib
import io
import json
import os
from pathlib import Path
import re
import shutil
import tempfile
import unittest
from unittest.mock import patch

from tests._support import PROJECT_ROOT, add_src_to_path

add_src_to_path()

from agent_squad import (  # noqa: E402
    __version__, commands, conventions, events,
)
from agent_squad.cli import main, parser  # noqa: E402
from agent_squad.initialization import (  # noqa: E402
    AgentKind, ForgeConfiguration,
)


STOP = ("stop", "post", "--as", "reviewer", "--pr", "1", "--head", "h",
        "--reason")


def documented_section(name: str) -> str:
    text = (PROJECT_ROOT / "docs/events.md").read_text(encoding="utf-8")
    return text.split(f"## {name}\n", 1)[1].split("\n## ", 1)[0]


def documented_fields() -> list[str]:
    """The first column of the field table in docs/events.md."""
    return re.findall(r"^\| `([a-z_]+)` \|", documented_section("Fields"),
                      re.MULTILINE)


def documented_outcomes() -> dict[tuple[str, str], list[tuple[str, str]]]:
    """Each command's outcome keys and value texts, in documented order."""
    rows: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for match in re.finditer(
        r"^\| `([a-z-]+) ([a-z-]+)` \| `([a-z_]+)` \| (.*) \|$",
        documented_section("Outcomes"), re.MULTILINE,
    ):
        rows.setdefault((match[1], match[2]), []).append((match[3], match[4]))
    return rows


def words(text: str) -> list[str]:
    """The fixed words a documented value names, without null or booleans."""
    return [
        value for value in re.findall(r"`([^`]+)`", text)
        if re.fullmatch(r"[a-z][a-z_-]*", value)
        and value not in ("null", "true", "false")
    ]


def pattern_words(kind: str, group: str) -> list[str]:
    """The alternatives of one named group of a tagged-line pattern."""
    source = conventions.PATTERNS[kind].pattern
    return re.search(rf"\(\?P<{group}>([a-z_|-]+)\)", source)[1].split("|")


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.environ = {"XDG_STATE_HOME": str(self.root / "state")}
        self.store = self.root / "state/agent-squad/events"

    def run_cli(self, *arguments: str, environ: dict | None = None,
                result: object = None,
                streams: tuple[io.StringIO, io.StringIO] | None = None,
                ) -> tuple[object, str, str]:
        """Run main in-process against this test's store."""
        stdout, stderr = streams or (io.StringIO(), io.StringIO())
        execute = (
            patch("agent_squad.cli.execute", side_effect=result)
            if isinstance(result, BaseException) or callable(result)
            else patch("agent_squad.cli.execute", return_value=result or {})
        )
        values = dict(self.environ if environ is None else environ)
        with (
            patch.dict(os.environ, values),
            execute,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            # Only the given variables choose the store, never the caller's.
            for key in ("AGENT_SQUAD_EVENTS", "XDG_STATE_HOME"):
                if key not in values:
                    os.environ.pop(key, None)
            try:
                code: object = main(list(arguments))
            except SystemExit as stop:
                code = ("exit", stop.code)
        return code, stdout.getvalue(), stderr.getvalue()

    def events(self) -> list[dict]:
        return [
            json.loads(line)
            for path in sorted(self.store.glob("events-*.jsonl"))
            for line in path.read_text().splitlines()
        ]

    def test_suite_runs_with_the_store_off(self) -> None:
        self.assertEqual(os.environ.get("AGENT_SQUAD_EVENTS"), "off")

    def test_documented_values_equal_the_cli_lists(self) -> None:
        text = (PROJECT_ROOT / "docs/events.md").read_text(encoding="utf-8")
        rows = {
            match[1]: [
                value for value in re.findall(r"`([a-z-]+)`", match[2])
                if value != "null"
            ]
            for match in re.finditer(
                r"^\| `([a-z_]+)` \| (.*) \|$", documented_section("Fields"),
                re.MULTILINE)
        }
        self.assertIn("schema version 5", text)
        groups = events.subcommands(parser())
        self.assertEqual(rows["group"], list(groups))
        roles = {
            choice
            for group in groups.values()
            for leaf in (events.subcommands(group) or {"": group}).values()
            for action in leaf._actions if "--as" in action.option_strings
            for choice in action.choices
        }
        self.assertEqual(
            [value for value in rows["role"] if not value.startswith("-")],
            sorted(roles),
        )
        self.assertEqual(rows["forge"], ["github", "forgejo"])
        self.assertEqual(
            sorted(name for name, p in groups.items()
                   if not events.subcommands(p)),
            ["doctor", "init", "status"],
        )

    def test_documented_outcomes_equal_the_cli_fields_and_words(
        self,
    ) -> None:
        documented = documented_outcomes()
        self.assertEqual(
            {command: [key for key, _ in rows]
             for command, rows in documented.items()},
            {command: list(keys)
             for command, keys in events.OUTCOME_FIELDS.items()},
        )
        groups = events.subcommands(parser())
        for group, command in events.OUTCOME_FIELDS:
            self.assertIn(command, events.subcommands(groups[group]))
        choices = {
            action.dest: list(action.choices)
            for group in groups.values()
            for leaf in events.subcommands(group).values()
            for action in leaf._actions if action.choices
        }
        values = {
            (command, key): words(text)
            for command, rows in documented.items() for key, text in rows
        }
        for key, expected in (
            (("review", "post", "verdict"), list(conventions.VERDICTS)),
            (("thread", "reply", "disposition"), choices["disposition"]),
            (("thread", "reply", "verification"), choices["verification"]),
            (("thread", "reply", "rejection"), ["not-pursued", "deferred"]),
            (("decision", "post", "kind"),
             ["finding", *conventions.GENERAL_KINDS]),
            (("decision", "post", "merge_instruction"),
             choices["merge_instruction"]),
            (("decision", "post", "recommendation"),
             choices["recommendation"]),
            (("stop", "post", "reason"), pattern_words("stop", "reason")),
            (("reviewer", "launch", "reviewer_kind"),
             [kind.value for kind in AgentKind]),
            # The one word of hold_item; its numbers are not words (#200).
            (("review", "post", "hold_item"),
             [commands.hold_item("Task: The Task asks for it.")]),
        ):
            with self.subTest(key=key):
                self.assertEqual(values[(key[0], key[1]), key[2]], expected)
        self.assertEqual(pattern_words("review", "verdict"),
                         list(conventions.VERDICTS))
        self.assertEqual(choices["recommendation"],
                         list(conventions.RECOMMENDATIONS))
        self.assertEqual(list(conventions.DISPOSITIONS),
                         choices["disposition"])
        self.assertEqual(choices["kind"], list(conventions.GENERAL_KINDS))
        # The documented forms and pattern are the ones the parser applies.
        configuration, reading = documented_section("Outcomes").split(
            "### Reviewer configuration\n", 1)[1].split(
            "### Reviewer arguments\n", 1)
        forms = {
            match[1]: (match[2], match[3])
            for match in re.finditer(
                r"^\| `([a-z]+)` \| (.*) \| (.*) \|$", configuration,
                re.MULTILINE)
        }
        self.assertEqual(sorted(forms), sorted(events.SETTING_OPTIONS))
        for kind, texts in forms.items():
            for setting, text in zip(("model", "effort"), texts):
                with self.subTest(kind=kind, setting=setting):
                    for form in re.findall(r"`([^`]+)`", text):
                        arguments = tuple(form.replace("=X", "=v1").replace(
                            " X", " v1").split(" "))
                        self.assertEqual(events.named_settings(
                            kind, arguments)[setting], "v1")
        self.assertIn(
            f"`^{events.SETTING_VALUE.pattern}$`", configuration)
        # The documented options of each harness are the ones the parser
        # knows, under the same number of arguments.
        takes = {"no value": "flag", "one value": "value",
                 "an optional value": "optional",
                 "one or more values": "variadic",
                 "help or version": "exit"}
        documented_options: dict[str, dict[str, tuple[str, ...]]] = {}
        for match in re.finditer(
                r"^\| `([a-z]+)` \| ([a-z ]+) \| (.*) \|$", reading,
                re.MULTILINE):
            documented_options.setdefault(match[1], {})[takes[match[2]]] = (
                tuple(re.findall(r"`([^`]+)`", match[3])))
        self.assertEqual(documented_options, events.HARNESS_OPTIONS)
        for version in events.HARNESS_VERSIONS.values():
            self.assertIn(version, reading)

    def test_location_follows_the_xdg_state_directory(self) -> None:
        home = self.root / "home"
        with patch.dict(os.environ, {"HOME": str(home)}):
            for value, expected in (
                (str(self.root / "s"), self.root / "s/agent-squad/events"),
                (None, home / ".local/state/agent-squad/events"),
                ("", home / ".local/state/agent-squad/events"),
                # A relative value is invalid under XDG and never lands the
                # store in the current repository.
                ("relative/state", home / ".local/state/agent-squad/events"),
            ):
                with self.subTest(value=value):
                    environ = {} if value is None else {
                        "XDG_STATE_HOME": value}
                    self.assertEqual(events.store_directory(environ),
                                     expected)

    def test_project_hashes_the_documented_recipe(self) -> None:
        self.assertEqual(events.project_id(ForgeConfiguration(
            "github", "MagiLand", "agent-squad")), "bd476f319d518727")
        self.assertEqual(events.project_id(ForgeConfiguration(
            "forgejo", "team", "project",
            "https://forge.example.org/api/v1")), "935c0db9b7c57f9c")

    def test_command_names_come_only_from_the_parser(self) -> None:
        root = parser()
        for arguments, expected in (
            ([], (None, None)),
            (["MARKER"], (None, None)),
            (["--as", "implementer"], (None, None)),
            (["status", "--pr", "MARKER"], ("status", None)),
            (["pr"], ("pr", None)),
            (["pr", "MARKER"], ("pr", None)),
            (["pr", "--as", "merge"], ("pr", None)),
            (["pr", "merge", "--pr", "MARKER"], ("pr", "merge")),
            (["skill", "install", "MARKER"], ("skill", "install")),
        ):
            with self.subTest(arguments=arguments):
                self.assertEqual(events.command_names(root, arguments),
                                 expected)

    def test_one_event_per_run_with_the_documented_fields(self) -> None:
        self.assertEqual(self.run_cli("pr", "head", "--pr", "7")[0], 0)
        written = self.events()
        self.assertEqual(len(written), 1)
        self.assertEqual(list(written[0]), list(events.FIELDS))
        self.assertEqual(documented_fields(), list(events.FIELDS))
        event = written[0]
        self.assertEqual(
            {k: event[k] for k in events.FIELDS
             if k not in ("id", "time", "duration_ms")},
            {"schema_version": 5, "tool_version": __version__,
             "project": None, "forge": None,
             "group": "pr", "command": "head", "role": None, "pr": 7,
             "issue": None, "exit_code": 0, "outcome": None},
        )
        self.assertRegex(event["id"], r"^[0-9a-f]{8}-[0-9a-f]{4}-4")
        self.assertRegex(
            event["time"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$")
        self.assertEqual(
            sorted(self.store.iterdir()),
            [self.store / f"events-{event['time'][:7]}.jsonl"],
        )
        self.assertIsInstance(event["duration_ms"], int)

    def test_role_and_numbers_come_only_from_their_options(self) -> None:
        printed = {"issue": 9, "comments": []}
        self.run_cli("issue", "create", "--as", "implementer", "--title",
                     "t", "--body", "b.md", "--from-issue", "3",
                     "--from-pr", "4", result=printed)
        self.run_cli("issue", "view", "--issue", "5", result=printed)
        self.assertEqual(
            [(e["role"], e["pr"], e["issue"]) for e in self.events()],
            [("implementer", None, None), (None, None, 5)],
        )

    def test_usage_errors_are_recorded_and_help_is_not(self) -> None:
        for arguments in (["--help"], ["--version"], ["pr", "--help"],
                          ["pr", "merge", "--help"]):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_cli(*arguments)[0], ("exit", 0))
        self.assertEqual(self.events(), [])
        for arguments in (["pr", "merge", "--as", "MARKER"], ["MARKER"],
                          ["pr", "create", "--as", "implementer", "--issue",
                           "2", "--report", "r.md", "--partial"]):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.run_cli(*arguments)[0], ("exit", 2))
        self.assertEqual(
            [(e["group"], e["command"], e["role"], e["issue"],
              e["exit_code"]) for e in self.events()],
            [("pr", "merge", None, None, 2), (None, None, None, None, 2),
             # Found after parsing, so the parsed options are known.
             ("pr", "create", "implementer", 2, 2)],
        )

    def test_an_uncaught_exception_is_recorded_and_still_raised(
        self,
    ) -> None:
        with self.assertRaises(RuntimeError):
            self.run_cli("status", "--pr", "1", result=RuntimeError("x"))
        with self.assertRaises(KeyboardInterrupt):
            self.run_cli("status", "--pr", "1", result=KeyboardInterrupt())
        self.assertEqual([e["exit_code"] for e in self.events()], [1, 130])

    def test_each_run_forgets_the_previous_runs_configuration(self) -> None:
        events.observe(ForgeConfiguration("github", "owner", "repo"))
        self.run_cli("MARKER")
        self.assertEqual([e["project"] for e in self.events()], [None])

    def test_a_fifo_with_a_reader_is_not_written(self) -> None:
        self.store.mkdir(parents=True)
        name = "events-2026-01.jsonl"
        os.mkfifo(self.store / name)
        reader = os.open(self.store / name, os.O_RDONLY | os.O_NONBLOCK)
        self.addCleanup(os.close, reader)
        with self.assertRaisesRegex(OSError, "not a regular file"):
            events.open_store(self.store, name)

    def test_disabled_recording_writes_nothing(self) -> None:
        environ = {**self.environ, "AGENT_SQUAD_EVENTS": "off"}
        self.run_cli("pr", "head", "--pr", "1", environ=environ)
        self.run_cli("MARKER", environ=environ)
        self.assertFalse((self.root / "state").exists())

    def test_a_failing_store_changes_no_output_or_exit_code(self) -> None:
        disabled = {**self.environ, "AGENT_SQUAD_EVENTS": "off"}
        failures = {
            "write": patch("agent_squad.events.os.write",
                           side_effect=OSError("disk full")),
            "event": patch("agent_squad.events.run_event",
                           side_effect=ValueError("bad")),
            "home": patch("agent_squad.events.Path.home",
                          side_effect=RuntimeError("no home")),
        }
        for name, failure in failures.items():
            for arguments, result in (
                (("pr", "head", "--pr", "1"), {"head": "x"}),
                (("pr", "head", "--pr", "1"), ValueError("forge failed")),
                (("pr", "head"), None),
            ):
                with self.subTest(failure=name, arguments=arguments):
                    expected = self.run_cli(
                        *arguments, environ=disabled, result=result)
                    with failure:
                        actual = self.run_cli(
                            *arguments,
                            environ={"HOME": str(self.root / "h")}
                            if name == "home" else self.environ,
                            result=result)
                    self.assertEqual(actual, expected)
        self.assertEqual(self.events(), [])

    def test_an_outcome_is_recorded_only_for_its_documented_command(
        self,
    ) -> None:
        reason = {"reason": "scope"}

        def stopped(args: object) -> dict:
            events.outcome(lambda: dict(reason))
            return {"id": 1}

        self.run_cli(*STOP, "scope", "--body", "b.md", result=stopped)
        # A command without an outcome ignores one handed over anyway.
        self.run_cli("pr", "head", "--pr", "1", result=stopped)
        # The next run starts without the previous run's outcome.
        self.run_cli(*STOP, "scope", "--body", "b.md", result={"id": 2})
        self.assertEqual([e["outcome"] for e in self.events()],
                         [reason, None, None])

    def test_an_outcome_of_the_wrong_shape_is_null(self) -> None:
        for value in (
            {"reason": "scope", "extra": 1}, {}, ["scope"], None,
            {"reason": 1.5}, {"reason": ["scope"]}, {"reason": {"x": 1}},
            # A string subclass, such as the configuration's StrEnum.
            {"reason": AgentKind.CLAUDE},
        ):
            with self.subTest(value=value):
                events.forget()
                events.outcome(lambda: value)
                self.assertIsNone(events.computed_outcome("stop", "post"))
        events.outcome(lambda: {"reason": None})
        self.assertEqual(events.computed_outcome("stop", "post"),
                         {"reason": None})
        self.assertIsNone(events.computed_outcome("status", None))
        events.forget()
        self.assertIsNone(events.computed_outcome("stop", "post"))

    def test_an_outcome_is_computed_last_and_only_when_recorded(
        self,
    ) -> None:
        clock = [0.0]
        calls = []

        def compute() -> dict:
            calls.append(True)
            clock[0] = 100.0  # Ten seconds of git would not be counted.
            return {"reason": "budget"}

        def stopped(args: object) -> dict:
            events.outcome(compute)
            return {}

        arguments = (*STOP, "budget", "--body", "b.md")
        disabled = {**self.environ, "AGENT_SQUAD_EVENTS": "off"}
        with patch("agent_squad.events.time.monotonic",
                   side_effect=lambda: clock[0]), \
                patch("agent_squad.cli.time.monotonic",
                      side_effect=lambda: clock[0]):
            self.run_cli(*arguments, environ=disabled, result=stopped)
            self.assertEqual(calls, [])
            self.run_cli(*arguments, result=stopped)
        self.assertEqual(calls, [True])
        [event] = self.events()
        self.assertEqual((event["duration_ms"], event["outcome"]),
                         (0, {"reason": "budget"}))

    def test_a_failing_outcome_changes_no_output_or_exit_code(self) -> None:
        disabled = {**self.environ, "AGENT_SQUAD_EVENTS": "off"}

        def failing(error: BaseException, value: object) -> object:
            def compute() -> dict:
                raise error

            def run(args: object) -> object:
                events.outcome(compute)
                if isinstance(value, BaseException):
                    raise value
                return value
            return run

        arguments = (*STOP, "repeat", "--body", "b.md")
        # A Ctrl-C while the outcome is computed comes after the command
        # finished, so it changes nothing either.
        for error in (OSError("git failed"), ValueError("bad"),
                      RuntimeError("no home"), KeyboardInterrupt()):
            for value in ({"id": 1}, ValueError("forge failed")):
                with self.subTest(error=error, value=value):
                    expected = self.run_cli(
                        *arguments, environ=disabled,
                        result=failing(error, value))
                    try:
                        actual = self.run_cli(
                            *arguments, result=failing(error, value))
                    except KeyboardInterrupt:
                        self.fail("the outcome's Ctrl-C ended the run")
                    self.assertEqual(actual, expected)
                    self.assertIsNone(self.events()[-1]["outcome"])
        self.assertEqual(
            [e["exit_code"] for e in self.events()], [0, 1] * 4)

    def test_a_ctrl_c_while_recording_changes_no_output_or_exit_code(
            self) -> None:
        disabled = {**self.environ, "AGENT_SQUAD_EVENTS": "off"}
        arguments = (*STOP, "repeat", "--body", "b.md")
        for value in ({"id": 1}, ValueError("forge failed")):
            with self.subTest(value=value):
                expected = self.run_cli(
                    *arguments, environ=disabled, result=value)
                with patch.object(events, "open_store",
                                  side_effect=KeyboardInterrupt):
                    try:
                        actual = self.run_cli(*arguments, result=value)
                    except KeyboardInterrupt:
                        self.fail("a Ctrl-C while recording ended the run")
                self.assertEqual(actual, expected)
        self.assertEqual(self.events(), [])

    def test_recording_leaves_the_output_streams_alone(self) -> None:
        # Writing or flushing either stream could wait for a slow reader,
        # and a Ctrl-C during that wait would then end the run otherwise
        # than with recording off.
        recording = [False]
        touched: list = []

        class Stream(io.StringIO):
            def write(self, text: str) -> int:
                if recording[0]:
                    touched.append(("write", text))
                return super().write(text)

            def flush(self) -> None:
                if recording[0]:
                    touched.append(("flush",))
                super().flush()

        real = events.record

        def watched(*args: object, **options: object) -> None:
            recording[0] = True
            try:
                real(*args, **options)
            finally:
                recording[0] = False

        def run(value: object) -> object:
            def execute(args: object) -> object:
                events.outcome(lambda: {"reason": "repeat"})
                if isinstance(value, BaseException):
                    raise value
                return value
            return execute

        arguments = (*STOP, "repeat", "--body", "b.md")
        with patch.object(events, "record", watched):
            for value in ({"id": 1}, ValueError("forge failed")):
                with self.subTest(value=value):
                    _, out, err = self.run_cli(
                        *arguments, result=run(value),
                        streams=(Stream(), Stream()))
                    self.assertTrue(out or err)
                    self.assertEqual(touched, [])
                    self.assertEqual(self.events()[-1]["outcome"],
                                     {"reason": "repeat"})

    def test_named_settings_take_only_the_documented_forms(self) -> None:
        for kind, arguments, model, effort in (
            ("claude", ("--model", "opus", "--effort", "high"),
             "opus", "high"),
            ("claude", ("--model=claude-opus-5-5", "--effort=max"),
             "claude-opus-5-5", "max"),
            ("codex", ("--model", "gpt-6.2-sol"), "gpt-6.2-sol", None),
            ("codex", ("--model=o3",), "o3", None),
            ("codex", ("-m", "o3", "-c", "model_reasoning_effort=high"),
             "o3", "high"),
            ("codex", ("-c", 'model="o3"', "--config",
                       "model_reasoning_effort='low'"), "o3", "low"),
            ("codex", ("--config", "model='vendor/m:1@v+2'"),
             "vendor/m:1@v+2", None),
            # A profile or settings file beside a named setting is ignored.
            ("codex", ("-p", "fast", "-m", "o3"), "o3", None),
            ("claude", ("--settings", "s.json", "--model", "opus"),
             "opus", None),
            # Other options and their values are skipped, never recorded.
            ("codex", ("--add-dir", "/secret", "-c", "api_key=SECRET",
                       "-m", "o3"), "o3", None),
            # Claude Code's --help documents --tmux=classic (REV-17).
            ("claude", ("--model", "opus", "--worktree", "--tmux=classic",
                        "--effort", "high"), "opus", "high"),
            ("claude", ("--tmux=classic", "--model=opus"), "opus", None),
            # The kind decides the forms.
            ("claude", ("-m", "o3", "-c", "model=o3", "--config",
                        "model_reasoning_effort=high"), None, None),
            ("codex", ("--effort", "high", "--effort=high"), None, None),
            # Not named, or named another way.
            ("codex", (), None, None),
            ("codex", ("-p", "fast"), None, None),
            ("codex", ("--profile", "fast"), None, None),
            ("claude", ("--settings", "s.json"), None, None),
            ("codex", ("--config=model=o3",), None, None),
            ("codex", ("-m=o3",), None, None),
            ("codex", ("-mo3",), None, None),
            ("codex", ("-c", "model =o3"), None, None),
            ("codex", ("-cmodel=o3",), None, None),
            ("claude", ("--model-x=o3",), None, None),
            ("claude", ("--modelo3",), None, None),
            # Named more than once, even with the same value.
            ("codex", ("-m", "o3", "--model", "o3"), None, None),
            ("codex", ("-c", "model=o3", "-c", "model=o3"), None, None),
            ("claude", ("--effort", "high", "--effort=high"), "x", None),
            # Another spelling beside a documented form is a second naming.
            ("codex", ("-m", "o3", "--config=model=o4"), None, None),
            ("codex", ("-m", "o3", "-c", " model = o4"), None, None),
            ("codex", ("-c", "model_reasoning_effort=high", "-m", "o3",
                       "--config=model_reasoning_effort=low"), "o3", None),
            # A missing value.
            ("claude", ("--model",), None, None),
            ("codex", ("-c",), None, None),
            # After the separator every argument is positional (REV-1).
            ("claude", ("--", "--model", "opus", "--effort=high"),
             None, None),
            ("codex", ("--", "-m", "o3", "-c", "model=o3", "--config",
                       "model_reasoning_effort=high"), None, None),
            ("claude", ("--model", "opus", "--effort", "high", "--",
                        "--model=other", "--effort", "low"), "opus", "high"),
            ("codex", ("-m", "o3", "--", "-m", "o4"), "o3", None),
            # The separator where a value is due: Claude Code takes it as
            # that value, and Codex refuses to start.
            ("claude", ("--model", "--", "opus"), None, None),
            ("claude", ("--effort", "high", "--model", "--", "opus"),
             None, None),
            ("claude", ("--effort", "high", "--append-system-prompt", "--",
                        "--model=opus"), "opus", "high"),
            ("claude", ("--append-system-prompt", "--", "--model", "opus"),
             "opus", None),
            ("codex", ("-c", "--", "model=o3"), None, None),
            ("codex", ("--config", "--", "model_reasoning_effort=high"),
             None, None),
            ("codex", ("-c", "--", "-m", "o3"), None, None),
            ("codex", ("-m", "--", "-c", "model_reasoning_effort=high"),
             None, None),
        ):
            if model == "x":  # Only the effort is repeated here.
                arguments = (*arguments, "--model", "x")
            with self.subTest(kind=kind, arguments=arguments):
                self.assertEqual(
                    events.named_settings(kind, arguments),
                    {"model": model, "effort": effort},
                )

    def test_an_option_value_is_never_read_as_a_setting(self) -> None:
        # REV-9: the value another option takes may look like a setting.
        for kind, arguments, model, effort in (
            ("claude", ("--append-system-prompt",
                        "--model=Synthetic-prompt_42"), None, None),
            ("claude", ("--system-prompt", "--effort=Synthetic-prompt_43"),
             None, None),
            ("claude", ("--settings", "--model=Synthetic-settings_44"),
             None, None),
            ("claude", ("--model", "sonnet", "--append-system-prompt",
                        "--model=Synthetic-prompt_42", "--effort=medium"),
             "sonnet", "medium"),
            ("claude", ("--append-system-prompt", "--model", "Prompt_1",
                        "--model", "opus"), None, None),
            # The arguments are read once: a setting's own value is not
            # read again as the other setting.
            ("claude", ("--model", "--effort=high"), None, None),
            ("claude", ("--effort", "--model", "opus"), None, None),
            ("claude", ("--model", "--effort", "high"), None, None),
            # Codex reads an argument that looks like an option as one,
            # even where a value is due, and then refuses to start.
            ("codex", ("-m", "-c", "model_reasoning_effort=high"),
             None, None),
            ("codex", ("-p", "--model=Profile_1"), None, None),
            ("codex", ("-p", "-m", "o3"), None, None),
            ("codex", ("-c", "--model=o3"), None, None),
            ("codex", ("-c", "-m", "o3"), None, None),
            ("codex", ("--config", "-c", "model=o3"), None, None),
            ("codex", ("-p", "model=o4", "-m", "c6"), "c6", None),
            ("codex", ("-c", "model_reasoning_effort=x", "--profile",
                       "model_reasoning_effort=high"), None, "x"),
            # A lone "-" is a value to both harnesses.
            ("claude", ("-r", "-", "--model", "x"), "x", None),
            ("claude", ("--add-dir", "a", "-", "--model", "x"), "x", None),
            ("codex", ("-p", "-", "-m", "c6"), "c6", None),
            ("codex", ("-i", "a", "-", "-m", "c6"), "c6", None),
        ):
            with self.subTest(kind=kind, arguments=arguments):
                self.assertEqual(
                    events.named_settings(kind, arguments),
                    {"model": model, "effort": effort},
                )
        # Every option of each harness, by the arguments it takes. The
        # model that follows is recorded only where the harness reads it.
        real = {"model": "real", "effort": None}
        none = {"model": None, "effort": None}
        for kind, table in events.HARNESS_OPTIONS.items():
            listed = {
                option for options in events.SETTING_OPTIONS[kind].values()
                for option in options
            } | set(events.CONFIG_OPTIONS if kind == "codex" else ())
            for arity, options in table.items():
                for option in options:
                    if option in listed:
                        continue  # The forms above cover a setting's own.
                    # Codex never takes a value that looks like an option.
                    dashed = none if kind == "codex" else real
                    cases = {
                        "flag": (
                            ((option, "--model", "real"), real),
                            ((option, "--model=real"), real),
                            ((option, "word", "--model", "real"), none),
                        ),
                        "exit": (
                            ((option, "--model", "real"), none),
                            (("--model", "real", option), none),
                            (("--model", "real", "--", option), real),
                        ),
                        "value": (
                            ((option, "--model=Leak_1", "--model", "real"),
                             dashed),
                            ((option, "-", "--model", "real"), real),
                            ((option, "--model", "Leak_1"), none),
                            ((option, "word", "--model", "real"), real),
                            ((option, "--model=Leak_1"), none),
                            ((option,), none),
                        ),
                        "optional": (
                            ((option, "--model", "real"), real),
                            ((option, "word", "--model", "real"), real),
                            ((option, "word", "word", "--model", "real"),
                             none),
                            ((option, "-5", "--model", "real"), none),
                        ),
                        "variadic": (
                            ((option, "--model=Leak_1", "word", "word",
                              "--model", "real"), dashed),
                            ((option, "-", "-", "--model", "real"), real),
                            ((option, "--model", "Leak_1"), none),
                            ((option, "word", "--model=real"), real),
                        ),
                    }[arity]
                    for arguments, expected in cases:
                        with self.subTest(kind=kind, arguments=arguments):
                            self.assertEqual(
                                events.named_settings(kind, arguments),
                                expected)
                    if option.startswith("--"):
                        joined = (option + "=--model=Leak_1", "--model",
                                  "real")
                        with self.subTest(kind=kind, arguments=joined):
                            self.assertEqual(
                                events.named_settings(kind, joined),
                                none if arity in ("flag", "exit") else real)
                    if kind == "codex" and len(option) == 2 and (
                        arity in ("value", "variadic")
                    ):
                        # REV-19: Codex reads a value joined to a short
                        # option that takes one as its whole value.
                        for arguments, expected in (
                            ((option + "word", "--model", "real"), real),
                            ((option + "=--model=Leak_1", "--model", "real"),
                             real),
                            ((option + "word", "word", "--model", "real"),
                             none),
                        ):
                            with self.subTest(kind=kind, arguments=arguments):
                                self.assertEqual(
                                    events.named_settings(kind, arguments),
                                    expected)
        # A joined value is the whole value: what follows is positional.
        self.assertEqual(events.named_settings(
            "claude", ("--add-dir=/a", "/b", "--model", "real")), none)

    def test_an_argument_not_understood_records_no_setting(self) -> None:
        for kind, arguments in (
            # An option the table lacks, wherever it stands.
            ("claude", ("--unlisted", "--model", "opus")),
            ("claude", ("--model", "opus", "--unlisted")),
            ("claude", ("--model", "opus", "--unlisted", "--effort", "low")),
            ("codex", ("-m", "o3", "--full-auto")),
            ("codex", ("--unlisted=1", "-m", "o3")),
            # A hidden option: the help of the harness does not list it.
            ("claude", ("--system-prompt-file", "--model=opus")),
            # A positional argument, such as a prompt or a subcommand.
            ("claude", ("--model", "opus", "Review this.")),
            ("claude", ("mcp", "--model", "opus")),
            ("codex", ("exec", "-m", "o3")),
            ("codex", ("-m", "o3", "-")),
            # Another spelling of a known option.
            ("claude", ("-pc", "--model", "opus")),
            ("claude", ("-nname", "--model", "opus")),
            ("claude", ("--verbose=1", "--model", "opus")),
            # A joined value that --help does not document for a flag.
            ("claude", ("--tmux=other", "--model", "opus")),
            ("claude", ("--tmux=", "--model", "opus")),
            ("codex", ("--search=classic", "-m", "o3")),
            # Joined to Codex's -m or -c, a value is another spelling
            # (REV-19).
            ("codex", ("-mo3", "-c", "model_reasoning_effort=high")),
            ("codex", ("-m=o3",)),
            ("codex", ("-cmodel_reasoning_effort=high", "-m", "o3")),
            ("codex", ("-m", "o3", "--search=1")),
            # An empty argument.
            ("claude", ("--model", "opus", "")),
        ):
            with self.subTest(kind=kind, arguments=arguments):
                self.assertEqual(
                    events.named_settings(kind, arguments),
                    {"model": None, "effort": None})

    def test_arguments_that_start_no_session_record_no_setting(
            self) -> None:
        none = {"model": None, "effort": None}
        for kind, arguments in (
            # Help or version, wherever it stands before the separator.
            ("claude", ("--help", "--model", "opus")),
            ("claude", ("--model", "opus", "-h")),
            ("claude", ("--model", "opus", "-v")),
            ("claude", ("--effort", "high", "--version")),
            ("codex", ("-m", "o3", "--help")),
            ("codex", ("-h", "-m", "o3")),
            ("codex", ("-m", "o3", "-V")),
            ("codex", ("--version", "-c", "model=o3")),
            # An option that needs a value, at the end.
            ("claude", ("--model", "opus", "--append-system-prompt")),
            ("codex", ("-m", "o3", "-p")),
            # Claude Code handles a URI instead, wherever --handle-uri
            # stands, even as another option's value or after "--".
            ("claude", ("--handle-uri", "claude://x", "--model", "opus")),
            ("claude", ("--model", "opus", "--handle-uri", "claude://x")),
            ("claude", ("--append-system-prompt", "--handle-uri",
                        "--model", "opus")),
            ("claude", ("--model", "opus", "--", "--handle-uri", "x")),
        ):
            with self.subTest(kind=kind, arguments=arguments):
                self.assertEqual(
                    events.named_settings(kind, arguments), none)
        for kind, arguments, model in (
            # After the separator, help is a positional argument.
            ("claude", ("--model", "opus", "--", "--help"), "opus"),
            ("codex", ("-m", "o3", "--", "--version"), "o3"),
            # Claude Code takes it as a value that is due; Codex refuses.
            ("claude", ("--append-system-prompt", "--help",
                        "--model", "opus"), "opus"),
            ("codex", ("-p", "--help", "-m", "o3"), None),
            # Only Claude Code acts on --handle-uri.
            ("codex", ("-p", "--handle-uri", "-m", "o3"), None),
            ("codex", ("-m", "o3", "--", "--handle-uri"), "o3"),
        ):
            with self.subTest(kind=kind, arguments=arguments):
                self.assertEqual(
                    events.named_settings(kind, arguments),
                    {"model": model, "effort": None})

    def test_a_named_setting_must_match_the_value_pattern(self) -> None:
        for value, expected in (
            ("a", "a"), ("A" * 64, "A" * 64), ("A" * 65, None),
            ("", None), ("-high", None), (".o3", None), ("o3\n", None),
            ("o3 high", None), ("o3\tx", None), ("model_x", "model_x"),
            ("o3;rm", None), ("tête", None), ("o3=4", None),
            ("~/.secret", None), ("/etc/token", None),
            # A relative path that starts with a letter or digit passes.
            ("models/x.gguf", "models/x.gguf"),
        ):
            with self.subTest(value=value):
                self.assertEqual(
                    events.named_settings("claude", ("--model", value)),
                    {"model": expected, "effort": None})
        # Quotes are removed once, and only from a -c or --config value.
        for item, expected in (
            ('model="o3"', "o3"), ("model='o3'", "o3"),
            ("model=\"'o3'\"", None), ("model=\"o3'", None),
            ('model="', None), ('model=""', None), ("model=o3", "o3"),
            # Spaces around the value are kept, so it fails the pattern.
            ("model= o3", None), ("model=o3 ", None),
        ):
            with self.subTest(item=item):
                self.assertEqual(events.named_settings(
                    "codex", ("-c", item))["model"], expected)
        self.assertIsNone(events.named_settings(
            "claude", ("--model", '"o3"'))["model"])
        self.assertEqual(
            events.named_settings("other", ("--model", "o3")),
            {"model": None, "effort": None})

    def test_the_skill_fingerprint_reads_only_a_regular_file(self) -> None:
        path = self.root / "SKILL.md"
        path.write_bytes(b"skill text\n")
        self.assertEqual(
            events.skill_digest(path),
            hashlib.sha256(b"skill text\n").hexdigest()[:16])
        self.assertIsNone(events.skill_digest(self.root / "missing.md"))
        self.assertIsNone(events.skill_digest(self.root))
        fifo = self.root / "fifo"
        os.mkfifo(fifo)
        self.assertIsNone(events.skill_digest(fifo))
        home = self.root / "home"
        installed = home / ".agents/skills/squad-reviewer/SKILL.md"
        installed.parent.mkdir(parents=True)
        installed.write_bytes(b"installed\n")
        compute = events.launch_outcome(
            AgentKind.CODEX, ("-m", "o3", "--add-dir", "/secret"))
        with patch.dict(os.environ, {"HOME": str(home)}):
            self.assertEqual(compute(), {
                "reviewer_kind": "codex", "model": "o3", "effort": None,
                "reviewer_skill":
                    hashlib.sha256(b"installed\n").hexdigest()[:16],
            })
            self.assertIs(type(compute()["reviewer_kind"]), str)
            installed.unlink()
            self.assertIsNone(compute()["reviewer_skill"])
        with patch("agent_squad.events.Path.home",
                   side_effect=RuntimeError("no home")):
            self.assertIsNone(compute()["reviewer_skill"])

    def test_doctor_row_reports_writable_unwritable_and_disabled(
        self,
    ) -> None:
        blocked = self.root / "file"
        blocked.write_text("not a directory\n")
        for environ, severity, detail in (
            (self.environ, "pass", f"writable: {self.store}"),
            ({"XDG_STATE_HOME": str(blocked)}, "warn",
             f"not writable: {blocked}/agent-squad/events: "),
            # The temporary location keeps a broken check out of HOME.
            ({**self.environ, "AGENT_SQUAD_EVENTS": "off"}, "pass",
             "recording disabled by AGENT_SQUAD_EVENTS=off"),
        ):
            with self.subTest(severity=severity, detail=detail):
                shutil.rmtree(self.root / "state", ignore_errors=True)
                result = events.diagnose(environ)
                self.assertEqual(result[0], severity)
                self.assertTrue(result[1].startswith(detail), result[1])
                self.assertEqual((self.root / "state").exists(),
                                 detail.startswith("writable"))


if __name__ == "__main__":
    unittest.main()
