"""Append one content-free event per CLI run to a user-level store.

Only ``events report`` reads the store, and only to print figures; nothing
in it is authority for any decision (#198). ``docs/events.md`` is the
committed schema.
"""

from __future__ import annotations

import argparse
from collections import Counter
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
import errno
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
from typing import TYPE_CHECKING
import uuid

from . import __version__

if TYPE_CHECKING:
    from .initialization import ForgeConfiguration

SCHEMA_VERSION = 5
FIELDS = (
    "schema_version", "id", "time", "tool_version", "project", "forge",
    "group", "command", "role", "pr", "issue", "exit_code", "duration_ms",
    "outcome",
)
# The commands that describe what their write did, and the keys, in order,
# of each one's outcome (docs/events.md).
OUTCOME_FIELDS: dict[tuple[str, str], tuple[str, ...]] = {
    ("review", "post"): (
        "verdict", "blocking", "optional", "pass", "resumed", "diff_lines",
        "diff_lines_since_previous", "findings_on_changed_lines",
        "findings_unchanged_since_first_pass", "closing_pass", "deferred",
        "merge_hold", "hold_item",
        "paths_fixed", "paths_instructions", "paths_ci", "paths_configured",
    ),
    ("thread", "reply"): ("disposition", "verification", "rejection"),
    ("decision", "post"): (
        "kind", "merge_instruction", "recommendation", "budget",
        "task_amended", "reused",
    ),
    ("stop", "post"): ("reason",),
    ("reviewer", "launch"): (
        "reviewer_kind", "model", "effort", "reviewer_skill",
    ),
}
# The only argument values the store holds: a model or an effort level
# named in reviewer.start_args, and only in this form.
SETTING_VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,63}")
# Per Reviewer kind and setting: the options naming it, and the Codex
# configuration key a -c or --config value names it with.
SETTING_OPTIONS = {
    "claude": {"model": ("--model",), "effort": ("--effort",)},
    "codex": {"model": ("--model", "-m"), "effort": ()},
}
CONFIG_KEYS = {"model": "model", "effort": "model_reasoning_effort"}
CONFIG_OPTIONS = ("-c", "--config")
# The harness versions whose --help the option lists below were read from.
HARNESS_VERSIONS = {"claude": "2.1.332", "codex": "0.172.0"}
# Per Reviewer kind: every option its harness's --help lists for the
# top-level command, by the arguments it takes, so that the value of one
# option is never read as another option (REV-9). "exit" holds the help
# and version options, after which the harness starts no session.
# docs/events.md repeats the lists. A row that gives an option fewer
# arguments than the harness does, such as a value-taking option under
# "flag" or "optional", lets the option's value be read as a setting; one
# that gives it more lets the next option's value be read as one.
HARNESS_OPTIONS: dict[str, dict[str, tuple[str, ...]]] = {
    "claude": {
        "flag": (
            "--allow-dangerously-skip-permissions", "--ax-screen-reader",
            "--bg", "--background", "--bare", "--brief", "--chrome", "-c",
            "--continue", "--dangerously-skip-permissions", "--desktop",
            "--disable-slash-commands",
            "--exclude-dynamic-system-prompt-sections", "--fork-session",
            "--forward-subagent-text", "--ide",
            "--include-hook-events", "--include-partial-messages",
            "--no-chrome", "--no-session-persistence", "-p", "--print",
            "--replay-user-messages", "--restricted", "--safe-mode",
            "--strict-mcp-config", "--tmux", "--verbose",
        ),
        "exit": ("-h", "--help", "-v", "--version"),
        "value": (
            "--agent", "--agents", "--append-system-prompt", "--autocompact",
            "--debug-file", "--effort", "--environment", "--fallback-model",
            "--input-format", "--json-schema", "--max-budget-usd", "--model",
            "-n", "--name", "--output-format", "--permission-mode",
            "--permission-prompts", "--plugin-dir", "--plugin-url",
            "--remote-control-session-name-prefix", "--session-id",
            "--setting-sources", "--settings", "--system-prompt",
            "--system-prompt-snapshot",
        ),
        "optional": (
            "--cloud", "-d", "--debug", "--from-pr", "--prompt-suggestions",
            "--remote-control", "-r", "--resume", "--teleport", "-w",
            "--worktree",
        ),
        "variadic": (
            "--add-dir", "--allowedTools", "--allowed-tools", "--betas",
            "--disallowedTools", "--disallowed-tools", "--file",
            "--mcp-config", "--tools",
        ),
    },
    "codex": {
        "flag": (
            "--strict-config", "--oss", "--approve-for-me",
            "--dangerously-bypass-approvals-and-sandbox",
            "--dangerously-bypass-hook-trust", "--worktree", "--search",
            "--no-alt-screen", "--no-daemon",
        ),
        "exit": ("-h", "--help", "-V", "--version"),
        "value": (
            "-c", "--config", "--enable", "--disable", "--remote",
            "--remote-auth-token-env", "-m", "--model", "--local-provider",
            "-p", "--profile", "-s", "--sandbox", "-C", "--cd", "--add-dir",
            "-a", "--ask-for-approval",
        ),
        "variadic": ("-i", "--image"),
    },
}
# The values a flag takes joined with "=", which --help documents: Claude
# Code's --tmux=classic (REV-17). A flag with any other joined value is
# not understood.
FLAG_VALUES: dict[str, dict[str, tuple[str, ...]]] = {
    "claude": {"--tmux": ("classic",)}, "codex": {},
}
# Arguments a harness acts on wherever they stand, before it reads its
# options: with --handle-uri, Claude Code handles a URI instead of starting
# a session.
INTERCEPTED = {"claude": ("--handle-uri",), "codex": ()}
DISABLE_VARIABLE = "AGENT_SQUAD_EVENTS"
DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
FILE_FLAGS = (
    os.O_WRONLY | os.O_APPEND | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    | os.O_CLOEXEC
)

Outcome = Callable[[], dict[str, object]]

# The forge part of the configuration the current run read, if any.
_observed: ForgeConfiguration | None = None
# What the run's write did, computed only when the event is recorded.
_outcome: Outcome | None = None


def observe(forge: ForgeConfiguration) -> None:
    """Remember the configuration this run read, for its event."""
    global _observed
    _observed = forge


def outcome(compute: Outcome) -> None:
    """Hand the recorder what this run's write did, once the write happened.

    ``compute`` runs only when the event is recorded, so a run with
    recording disabled computes nothing, and an error in it records
    ``outcome: null`` without changing the command. A ``compute`` may
    instead absorb an error of its own: a failed path check leaves only
    its four keys null in a ``review post`` outcome (#200), and a Git error
    in the separate pass-1 measure only
    ``findings_unchanged_since_first_pass`` (#228). A Ctrl-C still
    records ``outcome: null``.
    """
    global _outcome
    _outcome = compute


def forget() -> None:
    global _observed, _outcome
    _observed = None
    _outcome = None


def computed_outcome(
    group: str | None, command: str | None
) -> dict[str, object] | None:
    """Return the documented outcome, or None on any error or mismatch."""
    fields = OUTCOME_FIELDS.get((group, command))
    if _outcome is None or fields is None:
        return None
    try:
        value = _outcome()
    except (Exception, KeyboardInterrupt):
        # A Ctrl-C here comes after the command finished: the run keeps
        # its exit code and output, as it would without recording.
        return None
    if not isinstance(value, dict) or tuple(value) != fields or any(
        item is not None and type(item) not in (bool, int, str)
        for item in value.values()
    ):
        return None
    return value


def named_settings(
    kind: str, start_args: tuple[str, ...]
) -> dict[str, str | None]:
    """Read the model and the effort level from the Reviewer's arguments.

    The arguments are read once, left to right, as the harness reads them:
    an option of ``HARNESS_OPTIONS`` takes the arguments its row says, so
    its value is never read as a setting, and ``--`` ends the options
    (REV-1, REV-9). A value joined to a Codex short option that takes one,
    as in ``-C.``, is that option's whole value, as Codex reads it, except
    for ``-m`` and ``-c`` (REV-19). Only the documented forms name a
    setting. One named
    more than once, or with a value that fails ``SETTING_VALUE``, is None.
    Both are None for these arguments, after which the harness starts no
    session: a help or version option, an ``INTERCEPTED`` argument, or an
    option that needs a value and gets none. The harness's other refusals,
    such as a value outside an option's choices, are not detected. Both
    are also None when any argument before ``--`` is not understood: an
    option the table lacks, another spelling, or a positional argument. A
    profile or settings file is never read.
    """
    nothing: dict[str, str | None] = {"model": None, "effort": None}
    table = HARNESS_OPTIONS.get(kind)
    if table is None or any(
        token in INTERCEPTED[kind] for token in start_args
    ):
        return nothing
    takes = {name: arity for arity, names in table.items() for name in names}
    names = {
        option: setting
        for setting, options in SETTING_OPTIONS[kind].items()
        for option in options
    }
    found: dict[str, list[str | None]] = {"model": [], "effort": []}
    tokens = list(start_args)

    def dashed(index: int) -> bool:
        """Whether the argument looks like an option: ``--`` does, ``-``
        alone does not."""
        return len(tokens[index]) > 1 and tokens[index].startswith("-")

    index = 0
    while index < len(tokens):
        token = tokens[index]
        index += 1
        if token == "--":
            break
        name, joined, attached = token.partition("=")
        if not (joined and name.startswith("--")):
            name, attached = token, None
            if kind == "codex" and len(token) > 2 and (
                takes.get(token[:2]) in ("value", "variadic")
                and token[:2] not in names
                and token[:2] not in CONFIG_OPTIONS
            ):
                # Codex reads -C. and -pfast as -C "." and -p "fast", and a
                # value joined with "=" too (REV-19). Joined to -m or -c, a
                # value is another spelling, which is not understood.
                name, attached = token[:2], token[2:]
        arity = takes.get(name)
        if arity in (None, "exit") or (
            arity == "flag" and attached is not None
            and attached not in FLAG_VALUES[kind].get(name, ())
        ):
            return nothing
        value = attached
        if attached is not None:
            pass  # A joined value is the option's whole value.
        elif arity in ("value", "variadic"):
            # Claude Code takes the next argument whatever it looks like,
            # "--" included. Codex never takes one that looks like an
            # option: it reads it as one, and refuses to start, as either
            # harness does when the value is missing.
            if index == len(tokens) or (kind == "codex" and dashed(index)):
                return nothing
            value = tokens[index]
            index += 1
            while arity == "variadic" and index < len(tokens) and (
                not dashed(index)
            ):
                index += 1
        elif arity == "optional" and index < len(tokens) and (
            not dashed(index)
        ):
            index += 1
        if name in names:
            found[names[name]].append(value)
        elif kind == "codex" and name in CONFIG_OPTIONS and value is not None:
            key, _, text = value.partition("=")
            for setting, wanted in CONFIG_KEYS.items():
                if key.strip() != wanted:
                    continue
                if attached is not None or key != wanted:
                    found[setting].append(None)  # Another spelling.
                    continue
                if len(text) >= 2 and text[0] == text[-1] and (
                    text[0] in "'\""
                ):
                    text = text[1:-1]
                found[setting].append(text)
    return {
        setting: (
            values[0] if len(values) == 1 and values[0] is not None
            and SETTING_VALUE.fullmatch(values[0]) else None
        )
        for setting, values in found.items()
    }


def skill_digest(path: Path) -> str | None:
    """Fingerprint a regular file, or None when it cannot be read."""
    try:
        # O_NONBLOCK keeps a FIFO at the path from blocking the command.
        descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        digest = hashlib.sha256()
        while chunk := os.read(descriptor, 1 << 16):
            digest.update(chunk)
        return digest.hexdigest()[:16]
    except OSError:
        return None
    finally:
        os.close(descriptor)


def launch_outcome(kind: str, start_args: tuple[str, ...]) -> Outcome:
    """The Reviewer's configuration, for a run whose Reviewer started."""
    kind = str(kind)  # The configuration's StrEnum, as its plain word.

    def compute() -> dict[str, object]:
        try:
            home = Path.home()
        except (OSError, RuntimeError):
            skill = None
        else:
            skill = skill_digest(
                home / ".agents/skills/squad-reviewer/SKILL.md"
            )
        settings = named_settings(kind, start_args)
        return {
            "reviewer_kind": kind,
            "model": settings["model"],
            "effort": settings["effort"],
            "reviewer_skill": skill,
        }
    return compute


def disabled(environ: Mapping[str, str]) -> bool:
    return environ.get(DISABLE_VARIABLE) == "off"


def store_directory(environ: Mapping[str, str]) -> Path:
    """Return the events directory under the XDG state directory.

    A relative XDG_STATE_HOME is invalid under the XDG specification and is
    ignored, so a relative value never places the store in a repository.
    """
    value = environ.get("XDG_STATE_HOME", "")
    base = Path(value) if os.path.isabs(value) else (
        Path.home() / ".local/state"
    )
    if not base.is_absolute():
        raise OSError(f"state directory is not absolute: {base}")
    return base / "agent-squad/events"


def file_name(when: datetime) -> str:
    return when.strftime("events-%Y-%m.jsonl")


def open_owned_directory(name: str, parent: int) -> int:
    """Create or open one store directory without following a link."""
    try:
        os.mkdir(name, 0o700, dir_fd=parent)
    except FileExistsError:
        pass
    return os.open(name, DIRECTORY_FLAGS | os.O_NOFOLLOW, dir_fd=parent)


def open_store(directory: Path, name: str) -> int:
    """Open the month's file for appending, creating what is missing.

    The state directory itself may be reached through links; the two
    directories this tool owns and the file are never followed.
    """
    os.makedirs(directory.parent.parent, mode=0o700, exist_ok=True)
    descriptors = [os.open(directory.parent.parent, DIRECTORY_FLAGS)]
    try:
        for part in (directory.parent.name, directory.name):
            descriptors.append(open_owned_directory(part, descriptors[-1]))
        # O_NONBLOCK keeps a FIFO at the path from blocking the command.
        descriptor = os.open(name, FILE_FLAGS, 0o600, dir_fd=descriptors[-1])
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise OSError(f"not a regular file: {directory / name}")
        return descriptor
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def project_id(forge: ForgeConfiguration) -> str:
    """Hash the configured forge identity; no part of it is stored."""
    text = "\n".join(
        (forge.kind, forge.base_url or "", forge.owner, forge.repo)
    )
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def subcommands(
    current: argparse.ArgumentParser,
) -> dict[str, argparse.ArgumentParser]:
    for action in current._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action.choices
    return {}


def command_names(
    root: argparse.ArgumentParser, arguments: list[str]
) -> tuple[str | None, str | None]:
    """Name the group and command only where the CLI defines the words."""
    groups = subcommands(root)
    if not arguments or arguments[0] not in groups:
        return None, None
    commands = subcommands(groups[arguments[0]])
    if len(arguments) > 1 and arguments[1] in commands:
        return arguments[0], arguments[1]
    return arguments[0], None


def run_event(
    root: argparse.ArgumentParser,
    arguments: list[str],
    args: argparse.Namespace | None,
    exit_code: int,
    started: float,
    ended: datetime,
) -> dict[str, object]:
    if args is None:
        group, command = command_names(root, arguments)
        role = pr = issue = None
    else:
        group, command = args.group, getattr(args, "command", None)
        role = getattr(args, "role", None)
        pr, issue = getattr(args, "pr", None), getattr(args, "issue", None)
    return {
        "schema_version": SCHEMA_VERSION,
        "id": str(uuid.uuid4()),
        "time": ended.strftime("%Y-%m-%dT%H:%M:%S.")
        + f"{ended.microsecond // 1000:03d}Z",
        "tool_version": __version__,
        "project": None if _observed is None else project_id(_observed),
        "forge": None if _observed is None else _observed.kind,
        "group": group,
        "command": command,
        "role": role,
        "pr": pr,
        "issue": issue,
        "exit_code": exit_code,
        "duration_ms": round((time.monotonic() - started) * 1000),
        # Last, so computing it never counts toward the run's duration.
        "outcome": computed_outcome(group, command),
    }


def record(
    root: argparse.ArgumentParser,
    arguments: list[str],
    args: argparse.Namespace | None,
    exit_code: int,
    started: float,
    environ: Mapping[str, str] = os.environ,
) -> None:
    """Append the run's event; any failure leaves the command unchanged.

    A Ctrl-C while recording also leaves it unchanged, since the command
    has already finished. Recording never writes to or flushes standard
    output or standard error: waiting there for a slow reader would bring
    that wait, and a Ctrl-C during it, into the recording.
    """
    try:
        if disabled(environ):
            return
        ended = datetime.now(timezone.utc)
        event = run_event(root, arguments, args, exit_code, started, ended)
        line = (json.dumps(event, separators=(",", ":")) + "\n").encode()
        descriptor = open_store(store_directory(environ), file_name(ended))
        try:
            os.write(descriptor, line)
        finally:
            os.close(descriptor)
    except (Exception, KeyboardInterrupt):
        pass


EVENT_FILE = re.compile(r"events-[0-9]{4}-[0-9]{2}\.jsonl")
# The path check's result, which a row leaves out of a review (#198
# decision 11); a key that a later change adds to the check is kept.
PATH_KEYS = ("paths_fixed", "paths_instructions", "paths_ci",
             "paths_configured")
# The words counted per word, by section of a row and by outcome key.
WORDS = {
    "replies": ("disposition", "verification", "rejection"),
    "decisions": ("kind", "recommendation", "merge_instruction"),
    "stops": ("reason",),
}
SECTIONS = {
    ("thread", "reply"): "replies",
    ("decision", "post"): "decisions",
    ("stop", "post"): "stops",
}


def unreadable(path: Path, error: OSError | str) -> OSError:
    """The error that ends the report, naming the whole path."""
    if isinstance(error, OSError):
        error = (
            "a symbolic link" if error.errno == errno.ELOOP
            else error.strerror or str(error)
        )
    return OSError(f"cannot read the event store: {path}: {error}")


def read_store(
    directory: Path,
) -> tuple[int, list[dict[str, object]], int]:
    """Read every event file as the recorder writes it, changing nothing.

    Returns the number of files read, the events in the order of their
    files and lines, and the number of lines skipped. A missing directory
    is an empty store; anything else that cannot be read as the recorder
    writes it raises ``OSError`` naming its path.
    """
    paths = [directory.parent.parent, directory.parent, directory]
    descriptors: list[int] = []
    try:
        for index, path in enumerate(paths):
            try:
                descriptors.append(
                    os.open(path, DIRECTORY_FLAGS) if index == 0
                    else os.open(path.name, DIRECTORY_FLAGS | os.O_NOFOLLOW,
                                 dir_fd=descriptors[-1])
                )
            except FileNotFoundError:
                return 0, [], 0
            except OSError as error:
                raise unreadable(path, error) from None
        try:
            names = sorted(
                name for name in os.listdir(descriptors[-1])
                if EVENT_FILE.fullmatch(name)
            )
        except OSError as error:
            raise unreadable(directory, error) from None
        found: list[dict[str, object]] = []
        skipped = 0
        for name in names:
            data = read_file(directory / name, descriptors[-1])
            *lines, unfinished = data.split(b"\n")
            skipped += bool(unfinished)
            for line in lines:
                if not line:
                    continue
                try:
                    # Only UTF-8, and only JSON: no NaN or Infinity (REV-1).
                    event = json.loads(line.decode("utf-8"),
                                       parse_constant=not_json)
                except (ValueError, RecursionError):
                    # Not JSON, not UTF-8, or nested too deeply to parse.
                    event = None
                if isinstance(event, dict) and isinstance(
                    event.get("time"), str
                ):
                    found.append(event)
                else:
                    skipped += 1
        return len(names), found, skipped
    finally:
        for descriptor in descriptors:
            os.close(descriptor)


def not_json(name: str) -> object:
    """Refuse the constants Python's decoder accepts and JSON lacks."""
    raise ValueError(f"not JSON: {name}")


def read_file(path: Path, parent: int) -> bytes:
    """One event file's bytes; never a link, never anything but a file."""
    try:
        # O_NONBLOCK keeps a FIFO at the path from blocking the command.
        descriptor = os.open(
            path.name,
            os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
            dir_fd=parent,
        )
    except OSError as error:
        raise unreadable(path, error) from None
    try:
        if stat.S_ISREG(os.fstat(descriptor).st_mode):
            chunks = []
            while chunk := os.read(descriptor, 1 << 16):
                chunks.append(chunk)
            return b"".join(chunks)
    except OSError as error:
        raise unreadable(path, error) from None
    finally:
        os.close(descriptor)
    raise unreadable(path, "not a regular file")


def word_counts(counter: Counter[str]) -> dict[str, int]:
    return {word: counter[word] for word in sorted(counter)}


def report(
    environ: Mapping[str, str],
    project: str | None,
    since: str | None,
    until: str | None,
) -> dict[str, object]:
    """The figures of ``events report`` (docs/events.md, "Report")."""
    files, stored, skipped = read_store(store_directory(environ))
    ordered = sorted(stored, key=lambda event: event["time"])
    scoped = [
        event for event in ordered
        if (project is None or event.get("project") == project)
        and (since is None or event["time"] >= since)
        and (until is None or event["time"] < until)
    ]
    # Per project and pull request, each review by its pass (REV-2).
    reviews: dict[tuple, dict[int, dict[str, object]]] = {}
    sections: dict[tuple, dict[str, list[dict]]] = {}
    launches: dict[tuple, object] = {}
    for event in scoped:
        command = (event.get("group"), event.get("command"))
        outcome = event.get("outcome")
        if command not in OUTCOME_FIELDS or outcome is None:
            continue
        key = (event.get("project"), event.get("pr"))
        if command == ("reviewer", "launch"):
            launches[key] = outcome
        elif command == ("review", "post"):
            sections.setdefault(key, {})
            reviews.setdefault(key, {}).setdefault(outcome["pass"], {
                "time": event["time"],
                "tool_version": event.get("tool_version"),
                "reviewer": launches.get(key),
                "outcome": {
                    name: value for name, value in outcome.items()
                    if name not in PATH_KEYS
                },
            })
        elif command != ("decision", "post") or (
            outcome.get("reused") is not True
        ):
            # A reused Task amendment repeats a decision already counted.
            sections.setdefault(key, {}).setdefault(
                SECTIONS[command], []).append(outcome)
    rows = [row(key, reviews.get(key, {}), sections[key])
            for key in sorted(sections)]
    return {
        "store": {"files": files, "events": len(stored),
                  "skipped_lines": skipped},
        "scope": {"project": project, "since": since, "until": until},
        "pull_requests": rows,
        "totals": totals(rows),
    }


def tally(name: str, outcomes: list[dict]) -> dict[str, object]:
    """A row's count and its words per key, for one section."""
    return {"count": len(outcomes), **{
        key: word_counts(Counter(
            value for outcome in outcomes
            if isinstance(value := outcome.get(key), str)
        ))
        for key in WORDS[name]
    }}


def row(
    key: tuple, by_pass: dict[int, dict[str, object]],
    sections: dict[str, list[dict]],
) -> dict[str, object]:
    passes = sorted(by_pass)
    approvals = [
        number for number in passes
        if by_pass[number]["outcome"].get("verdict") == "approved"
    ]
    return {
        "project": key[0],
        "pr": key[1],
        "complete": bool(passes) and passes == list(range(1, len(passes) + 1)),
        "approved": bool(passes) and passes[-1] in approvals,
        "passes": passes[-1] if passes else None,
        "first_approval": approvals[0] if approvals else None,
        "reviews": [by_pass[number] for number in passes],
        **{name: tally(name, sections.get(name, [])) for name in WORDS},
    }


def totals(rows: list[dict]) -> dict[str, object]:
    approved = [r for r in rows if r["complete"] and r["approved"]]
    passes = Counter(r["passes"] for r in approved)
    outcomes = [review["outcome"] for r in rows for review in r["reviews"]]

    def findings(items: list[dict]) -> int:
        return sum(o["blocking"] + o["optional"] for o in items)

    first = [o for o in outcomes if o["pass"] == 1]
    later = [o for o in outcomes if o["pass"] > 1]
    measured = [o for o in later if o["findings_on_changed_lines"] is not None]
    # An outcome recorded before version 5 has no such key (#228).
    first_measured = [
        o for o in later
        if type(o.get("findings_unchanged_since_first_pass")) is int
    ]
    summed: dict[str, object] = {}
    for name, keys in WORDS.items():
        summed[name] = {"count": sum(r[name]["count"] for r in rows), **{
            key: word_counts(sum(
                (Counter(r[name][key]) for r in rows), Counter()
            ))
            for key in keys
        }}
    return {
        "pull_requests": {
            "recorded": len(rows),
            "complete": sum(r["complete"] for r in rows),
            "approved": len(approved),
            "passes": {str(n): passes[n] for n in sorted(passes)},
            "mean_passes": float(round(
                Fraction(sum(r["passes"] for r in approved), len(approved)), 2
            )) if approved else None,
            "approved_before_last_pass": sum(
                r["first_approval"] < r["passes"] for r in approved
            ),
        },
        "reviews": {
            "first_pass": {
                "reviews": len(first),
                "blocking": sum(o["blocking"] for o in first),
                "optional": sum(o["optional"] for o in first),
            },
            "later_passes": {
                "reviews": len(later),
                "blocking": sum(o["blocking"] for o in later),
                "optional": sum(o["optional"] for o in later),
                "measured_reviews": len(measured),
                "measured_findings": findings(measured),
                "findings_on_changed_lines": sum(
                    o["findings_on_changed_lines"] for o in measured
                ),
                "first_pass_measured_reviews": len(first_measured),
                "first_pass_measured_findings": findings(first_measured),
                "first_pass_measured_on_changed_lines": sum(
                    o["findings_on_changed_lines"] for o in first_measured
                ),
                "findings_unchanged_since_first_pass": sum(
                    o["findings_unchanged_since_first_pass"]
                    for o in first_measured
                ),
            },
        },
        **summed,
    }


def report_lines(result: dict) -> list[str]:
    """The four summary lines that precede the object (#198 part 6)."""
    figures = result["totals"]["pull_requests"]
    later = result["totals"]["reviews"]["later_passes"]
    approved = figures["approved"]
    counts = {int(n): c for n, c in figures["passes"].items()}
    mean = figures["mean_passes"]
    return [
        f"Pull requests: {figures['recorded']} recorded,"
        f" {figures['complete']} complete, {approved} approved.",
        f"Approved by pass 1: {counts.get(1, 0)} of {approved}."
        f" By pass 2: {counts.get(1, 0) + counts.get(2, 0)} of {approved}.",
        f"Five or more passes: {sum(c for n, c in counts.items() if n >= 5)}"
        f" of {approved}. Mean: "
        + ("none." if mean is None else f"{mean:.2f} passes."),
        f"Later passes: reviews {later['reviews']}, findings"
        f" {later['blocking'] + later['optional']}; on lines changed since"
        " the previous reviewed head:"
        f" {later['findings_on_changed_lines']} of"
        f" {later['measured_findings']} measured; unchanged since the first"
        f" pass: {later['findings_unchanged_since_first_pass']} of"
        f" {later['first_pass_measured_findings']} measured.",
    ]


def diagnose(environ: Mapping[str, str] = os.environ) -> tuple[str, str]:
    """Return doctor's severity and detail; never a failure."""
    if disabled(environ):
        return "pass", f"recording disabled by {DISABLE_VARIABLE}=off"
    directory: object = "the state directory"
    try:
        directory = store_directory(environ)
        os.close(open_store(
            directory, file_name(datetime.now(timezone.utc))
        ))
    except (OSError, RuntimeError, ValueError) as error:
        return "warn", (
            f"not writable: {directory}: {error}; commands still run and"
            f" record nothing; set {DISABLE_VARIABLE}=off to stop recording"
        )
    return "pass", f"writable: {directory}"
