"""Right-side commentable lines from Git's unified diff."""

from __future__ import annotations

from pathlib import Path
import re
import subprocess

from .forge import Anchor
from .initialization import AgentSquadError, local_git_environment

# How Git draws a difference, fixed for an outcome's measures so that the
# same two commits give the same counts whatever diff.algorithm,
# diff.indentHeuristic or diff.submodule says (docs/events.md). The anchor
# check keeps the repository's own settings for all three.
MEASURE_OPTIONS = (
    "--diff-algorithm=myers", "--indent-heuristic", "--submodule=short",
)
# How Git prints a patch, fixed for the anchor check and the measures alike
# whatever any Git configuration says (#186): paths are quoted, a blank
# context line keeps its space prefix, and hunks are joined only by
# ``--unified``. A ``-c`` option outranks every other configuration source.
PATCH_SETTINGS = (
    "-c", "core.quotePath=true",
    "-c", "diff.suppressBlankEmpty=false",
    "-c", "diff.interHunkContext=0",
)


# The path check's built-in groups (spec §6.6, #200). Git matches each
# pattern as the pathspec ``:(top,glob,icase)<pattern>``. The ``fixed``
# group also holds every symbolic link and submodule pointer, which no
# pattern names.
PATH_GROUPS: dict[str, tuple[str, ...]] = {
    "fixed": ("**/.gitattributes",),
    "instructions": (
        "**/AGENTS.md", "**/AGENTS.override.md", "**/CLAUDE.md",
        "**/CLAUDE.local.md", "**/.claude/**", "**/.codex/**",
        "**/.agents/**", "**/.mcp.json",
    ),
    "ci": (
        ".github/workflows/**", ".forgejo/workflows/**",
        ".gitea/workflows/**", "**/action.yml", "**/action.yaml",
    ),
}
# The modes of a symbolic link and of a submodule pointer.
FIXED_MODES = ("120000", "160000")
# The variables that change how Git reads every pathspec. The path check
# gives each pattern its own magic, so it runs Git without them.
PATHSPEC_VARIABLES = (
    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS",
    "GIT_ICASE_PATHSPECS",
)
# What the path check's diffs compare whatever Git is configured to show:
# every touched file at each of its paths (no rename or copy detection,
# whatever diff.renames says), every file of the repository whatever
# diff.relative says, and every changed submodule pointer whatever
# diff.ignoreSubmodules or a submodule's ignore setting says. No Git
# command of the CLI but path_diff() passes --no-renames, so a test can
# tell its diffs apart: the path check's and the one that lists the
# replaced paths of #202.
PATH_CHECK_OPTIONS = (
    "--no-renames", "--no-relative", "--ignore-submodules=none",
    "--no-ext-diff", "--no-textconv", "--no-color", "-z",
)
# The pathspec magic of every built-in group's pattern.
BUILTIN_MAGIC = "top,glob,icase"


def pathspec_environment() -> dict[str, str]:
    """A Git process's environment for local objects only, without the
    variables that change how Git reads a pathspec."""
    return {
        key: value for key, value in local_git_environment().items()
        if key not in PATHSPEC_VARIABLES
    }


def path_diff(
    root: Path, base: str, head: str, form: str, specs: tuple[str, ...] = (),
) -> str:
    """``git diff`` of the two commits as the path check runs it, in
    ``form`` (``--name-only`` or ``--raw``), limited to ``specs``.

    Paths that are not UTF-8 keep their bytes as escapes, so a caller can
    give them back to Git or to the file system. A Git failure raises.
    """
    try:
        result = subprocess.run(
            ["git", "diff", *PATH_CHECK_OPTIONS, form, base, head, "--",
             *specs],
            cwd=root, shell=False, capture_output=True, timeout=45,
            env=pathspec_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AgentSquadError(f"git diff failed: {error}") from None
    if result.returncode:
        raise AgentSquadError(
            result.stderr.decode("utf-8", "replace").strip()
            or f"git exited {result.returncode}"
        )
    return result.stdout.decode("utf-8", "surrogateescape")


def group_pathspecs(group: tuple[str, ...], magic: str = BUILTIN_MAGIC
                    ) -> tuple[str, ...]:
    return tuple(f":({magic}){pattern}" for pattern in group)


def raw_records(output: str) -> list[tuple[str, str, str]]:
    """``(old mode, new mode, path)`` for each record of a ``--raw -z``
    diff without rename detection: its status fields,
    ``:<old mode> <new mode> <old> <new> <status>``, then one path."""
    fields = output.split("\0")[:-1]
    return [
        (*fields[index][1:].split()[:2], fields[index + 1])
        for index in range(0, len(fields), 2)
    ]


def path_check(
    root: Path, base: str, head: str, patterns: tuple[str, ...] | None,
) -> dict[str, bool | None]:
    """Which built-in groups, and whether any configured pattern, the files
    that ``git diff <base> <head>`` touches match (spec §6.6, #200).

    Git does all the matching, on local objects only. ``patterns`` is
    ``review_before_merge_paths``; ``paths_configured`` is None when it is
    absent or empty. A Git failure raises.
    """

    def touches(magic: str, group: tuple[str, ...]) -> bool:
        return bool(path_diff(
            root, base, head, "--name-only", group_pathspecs(group, magic),
        ))

    linked = any(
        mode in FIXED_MODES
        for record in raw_records(path_diff(root, base, head, "--raw"))
        for mode in record[:2]
    )
    return {
        "paths_fixed": linked or touches(BUILTIN_MAGIC, PATH_GROUPS["fixed"]),
        "paths_instructions": touches(
            BUILTIN_MAGIC, PATH_GROUPS["instructions"]
        ),
        "paths_ci": touches(BUILTIN_MAGIC, PATH_GROUPS["ci"]),
        "paths_configured": (
            touches("top,glob", patterns) if patterns else None
        ),
    }


def unquote_path(value: str, errors: str = "strict") -> str:
    """Decode Git's quoted UTF-8 paths, including octal byte escapes.

    ``errors`` is the decoding's: ``surrogateescape`` keeps the bytes of a
    path that is not UTF-8 as escapes that no path read as UTF-8 equals.
    """
    if not value.startswith('"'):
        return value
    raw = bytearray()
    index = 1
    while index < len(value) - 1:
        char = value[index]
        if char != "\\":
            raw.extend(char.encode("utf-8"))
        else:
            index += 1
            char = value[index]
            if char in "01234567":
                raw.append(int(value[index:index + 3], 8))
                index += 2
            else:
                raw.extend(
                    {
                        "t": b"\t",
                        "n": b"\n",
                        "r": b"\r",
                        "a": b"\a",
                        "b": b"\b",
                        "f": b"\f",
                        "v": b"\v",
                        "\\": b"\\",
                        '"': b'"',
                    }[char]
                )
        index += 1
    return raw.decode("utf-8", errors)


def parse_diff(diff: str, measure: bool = False) -> dict[str, set[int]]:
    """Map each head-side path to its right-side lines.

    Only a line feed ends a line. Without ``measure``, for the anchor
    check, a path that is not UTF-8 has no commentable lines, like a binary
    file, so no anchor path names it (#186). With ``measure``, for an
    outcome, only ``+`` lines count, and such a path is kept with its bytes
    escaped: the anchor check refuses it, so no finding is on it.
    """
    result: dict[str, set[int]] = {}
    path = None
    line_number = 0
    remaining = 0
    for line in diff.split("\n"):
        if line.startswith("diff --git "):
            path = None
            remaining = 0
        elif remaining:
            if line.startswith((" ", "+")):
                if path is not None and (
                    not measure or line.startswith("+")
                ):
                    result[path].add(line_number)
                line_number += 1
                remaining -= 1
            elif line.startswith("-") or line.startswith("\\ No newline"):
                continue
            else:
                raise AgentSquadError("invalid unified diff hunk")
        elif line.startswith("+++ "):
            header = line[4:]
            if header.endswith("\t"):
                # Git ends the header with a tab when the name, quoted or
                # not, holds a space; a name holding a tab is always quoted
                # (REV-16, #186).
                header = header[:-1]
            try:
                value = unquote_path(
                    header, "surrogateescape" if measure else "strict"
                )
            except UnicodeDecodeError:
                # No forge can name a path that is not UTF-8, so the anchor
                # check gives it no lines, like a binary file (#186).
                path = None
            else:
                path = (
                    None if value == "/dev/null"
                    else value.removeprefix("b/")
                )
            if path is not None:
                result.setdefault(path, set())
        elif line.startswith("@@ "):
            match = re.match(r"@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@", line)
            if match is None:
                raise AgentSquadError("invalid unified diff header")
            line_number = int(match[1])
            remaining = int(match[2]) if match[2] is not None else 1
    return result


def patch_output(root: Path, *arguments: str, local: bool = False) -> str:
    """Git's output, decoded without universal newlines (REV-7).

    Only LF separates the lines of a patch; a carriage return inside a
    source line stays part of it. A Git failure raises. With ``local`` Git
    never fetches a missing object, so a measure makes no remote read.
    """
    try:
        result = subprocess.run(
            ["git", *arguments], cwd=root, shell=False, capture_output=True,
            timeout=45, env=local_git_environment() if local else None,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AgentSquadError(f"git {arguments[0]} failed: {error}") from None
    if result.returncode:
        raise AgentSquadError(
            result.stderr.decode("utf-8", "replace").strip()
            or f"git exited {result.returncode}"
        )
    return result.stdout.decode("utf-8", "replace").rstrip("\n")


def commentable_lines(root: Path, base: str, head: str) -> dict[str, set[int]]:
    """Lines a finding may anchor to: added and context lines (§11.2).

    The patch is read as bytes, so only a line feed ends a line, and is
    printed with ``PATCH_SETTINGS``. The diff algorithm, the indent
    heuristic and the submodule format follow the repository's settings,
    and in a partial clone Git may fetch a missing object, as before (#186).
    """
    return parse_diff(
        patch_output(
            root,
            *PATCH_SETTINGS,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            "--unified=3",
            "--find-renames",
            base,
            head,
            "--",
        )
    )


def changed_lines(root: Path, base: str, head: str) -> dict[str, set[int]]:
    """Lines added or changed on the head side, for an outcome's measures.

    The patch has no context, is printed with ``PATCH_SETTINGS`` as the
    anchor check's is, and is drawn with ``MEASURE_OPTIONS`` from local
    objects only, whatever the repository sets.
    """
    return parse_diff(
        patch_output(
            root,
            *PATCH_SETTINGS,
            "diff",
            "--no-ext-diff",
            "--no-textconv",
            "--no-color",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            *MEASURE_OPTIONS,
            "--unified=0",
            "--find-renames",
            base,
            head,
            "--",
            local=True,
        ),
        measure=True,
    )


def changed_line_count(root: Path, base: str, head: str) -> int:
    """Added plus deleted lines, as the anchor diff finds renames.

    ``--numstat`` reports a binary file as ``-`` twice, which counts 0.
    With ``-z`` each record ends at a NUL, so no character a path may hold
    splits one (REV-3); a rename's record has an empty path followed by
    its source and destination.
    """
    fields = iter(patch_output(
        root, "diff", "--no-ext-diff", "--no-textconv", "--no-color",
        *MEASURE_OPTIONS, "--numstat", "-z", "--find-renames", base, head,
        "--", local=True,
    ).split("\0"))
    total = 0
    for record in fields:
        if not record:
            continue  # The empty field after the final NUL.
        added, deleted, path = record.split("\t", 2)
        if not path:
            next(fields), next(fields)
        total += sum(int(count) for count in (added, deleted) if count != "-")
    return total


def validate_anchor(anchor: Anchor, lines: dict[str, set[int]]) -> None:
    available = lines.get(anchor.path, set())
    if (
        type(anchor.line) is not int
        or anchor.line not in available
        or (
            anchor.start_line is not None
            and (
                type(anchor.start_line) is not int
                or anchor.start_line not in available
                or anchor.start_line > anchor.line
            )
        )
    ):
        raise AgentSquadError(
            "anchor is outside the right-side diff:"
            f" {anchor.path}:{anchor.line}"
        )
