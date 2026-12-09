"""Every relative Markdown link in a tracked file points somewhere (#211).

An inline link, `[text](target)` or `![text](target)`, whose target has no
scheme and does not start with `#`, must name a file or a folder that exists,
resolved against the folder of the file that holds it, with the part from `#`
on removed. Anchors, reference-style links, and links inside fenced code
blocks or inline code spans are not checked.
"""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

from tests._support import PROJECT_ROOT

FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
BACKTICKS = re.compile(r"`+")
BLANK_LINE = re.compile(r"\n[ \t]*\n")
# Link text: brackets nested one level deep, escapes kept whole.
TEXT = re.compile(
    r"\[(?:[^\[\]\\]|\\.|\[(?:[^\[\]\\]|\\.)*\])*\]\(", re.DOTALL)
SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")


def blank(text: str) -> str:
    """Spaces in place of every character but a newline."""
    return re.sub(r"[^\n]", " ", text)


def without_fences(text: str) -> str:
    """The text with each fenced code block blanked, its fences included."""
    lines = text.split("\n")
    fence = ""
    for number, line in enumerate(lines):
        found = FENCE.match(line)
        if not fence and found:
            fence = found.group(1)
        elif fence:
            if (found and found.group(1)[0] == fence[0]
                    and len(found.group(1)) >= len(fence)
                    and not line.strip().strip(fence[0])):
                lines[number] = ""
                fence = ""
                continue
        else:
            continue
        lines[number] = ""
    return "\n".join(lines)


def without_code_spans(text: str) -> str:
    """The text with each inline code span blanked.

    A span opens with a run of backticks and closes with the next run of the
    same length in the same paragraph; a run that nothing closes is text.
    """
    parts = []
    position = 0
    while (opening := BACKTICKS.search(text, position)) is not None:
        run = opening.group()
        closing = next(
            (later for later in BACKTICKS.finditer(text, opening.end())
             if later.group() == run), None)
        if closing is None or BLANK_LINE.search(
                text, opening.end(), closing.start()):
            parts.append(text[position:opening.end()])
            position = opening.end()
            continue
        parts.append(text[position:opening.start()])
        parts.append(blank(text[opening.start():closing.end()]))
        position = closing.end()
    parts.append(text[position:])
    return "".join(parts)


def destination(text: str, start: int) -> tuple[int, str]:
    """Where a link's target starts after `](`, and the target itself."""
    while start < len(text) and text[start] in " \t\n":
        start += 1
    if text.startswith("<", start):
        end = text.find(">", start)
        return start, text[start + 1:end] if end != -1 else ""
    depth = 0
    end = start
    while end < len(text) and not text[end].isspace():
        if text[end] == "\\":
            end += 2
            continue
        if text[end] == "(":
            depth += 1
        elif text[end] == ")":
            if depth == 0:
                break
            depth -= 1
        end += 1
    return start, text[start:end]


def links(text: str) -> list[tuple[int, str]]:
    """Each inline link's target, with the line on which the target starts.

    Code is blanked first, so a link inside it is not found.
    """
    prose = without_code_spans(without_fences(text))
    found = []
    for opening in re.finditer(r"\[", prose):
        if opening.start() and prose[opening.start() - 1] == "\\":
            continue
        matched = TEXT.match(prose, opening.start())
        if matched is None or BLANK_LINE.search(matched.group()):
            continue
        start, target = destination(prose, matched.end())
        found.append((prose.count("\n", 0, start) + 1, target))
    return found


def broken_links(
    root: Path, env: dict[str, str] | None = None,
) -> list[str] | None:
    """`<file>:<line>: <target>` for each relative link that points nowhere.

    Only files that Git tracks are read. None when `root` is not in a Git
    checkout.
    """
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--", "*.md"], cwd=root, env=env,
        capture_output=True, shell=False,
    )
    if listed.returncode != 0:
        return None
    found = []
    for name in sorted(filter(None, listed.stdout.decode().split("\0"))):
        path = root / name
        if not path.is_file():
            continue
        for line, target in links(path.read_text(encoding="utf-8")):
            if not target or target.startswith("#") or SCHEME.match(target):
                continue
            if not (path.parent / target.split("#", 1)[0]).exists():
                found.append(f"{name}:{line}: {target}")
    return found


class MarkdownLinkTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        # Neither the user's Git configuration nor a repository around the
        # temporary folder may change what Git reports for it.
        self.env = {name: value for name, value in os.environ.items()
                    if not name.startswith("GIT_")}
        self.env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1",
                        GIT_CEILING_DIRECTORIES=str(self.root.parent))

    def assert_links_resolve(
        self, root: Path, env: dict[str, str] | None = None,
    ) -> None:
        found = broken_links(root, env)
        if found is None:
            self.skipTest("not a Git checkout")
        if found:
            self.fail("These relative Markdown links point to no file or "
                      "folder:\n" + "\n".join(found))

    def test_every_relative_link_points_to_a_file_or_folder(self) -> None:
        self.assert_links_resolve(PROJECT_ROOT)

    def write(self, name: str, text: str) -> None:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def git(self, *args: str) -> None:
        subprocess.run(["git", *args], cwd=self.root, env=self.env,
                       check=True, capture_output=True, shell=False)

    def test_links_that_point_nowhere_are_named_with_file_and_line(
            self) -> None:
        self.write("guide.md", "Present.\n")
        self.write("docs/notes.md", "Present.\n")
        self.write("docs/folder/kept.txt", "Present.\n")
        self.write("README.md", "\n".join((
            "# Title",
            "A [missing file](gone.md) here.",
            "An ![image](pictures/gone.png) here.",
            "A [text over",
            "two lines](spanning.md) here.",
            "A [present file](guide.md#a-heading) here.",
            "A [folder](docs/folder) here.",
            "A [secure site](https://example.invalid/gone.md) here.",
            "A [site](http://example.invalid/gone.md) here.",
            "A [mail](mailto:someone@example.invalid) here.",
            "A [heading](#title) here.",
            "```markdown",
            "A [fenced link](fenced-gone.md) here.",
            "```",
            "~~~",
            "A [tilde-fenced link](tilde-gone.md) here.",
            "~~~",
            "An inline `[code link](code-gone.md)` here,",
            "and ``a [double](double-gone.md) span`` here.",
            "")))
        self.write("docs/sub/page.md", "\n".join((
            "A [parent link](../missing.md) here.",
            "A [parent link](../notes.md) here.",
            "")))
        self.git("init", "-q")
        self.git("add", ".")
        self.assertEqual(broken_links(self.root, self.env), [
            "README.md:2: gone.md",
            "README.md:3: pictures/gone.png",
            "README.md:5: spanning.md",
            "docs/sub/page.md:1: ../missing.md",
        ])
        with self.assertRaises(AssertionError) as raised:
            self.assert_links_resolve(self.root, self.env)
        self.assertIn("README.md:5: spanning.md", str(raised.exception))

    def test_untracked_files_are_not_read(self) -> None:
        self.write("README.md", "A [link](guide.md) here.\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.write("draft.md", "A [link](gone.md) here.\n")
        self.assertEqual(broken_links(self.root, self.env), [
            "README.md:1: guide.md",
        ])
        self.write("guide.md", "Present.\n")
        self.assertEqual(broken_links(self.root, self.env), [])

    def test_outside_a_git_checkout_the_test_is_skipped(self) -> None:
        self.write("README.md", "A [missing file](gone.md) here.\n")
        self.assertIsNone(broken_links(self.root, self.env))
        with self.assertRaises(unittest.SkipTest):
            self.assert_links_resolve(self.root, self.env)


if __name__ == "__main__":
    unittest.main()
