"""Every relative Markdown link in a tracked file points somewhere (#211).

An inline link, `[text](target)` or `![text](target)`, whose target has no
scheme and does not start with `#`, must name a file or a folder that Git
tracks, resolved against the folder of the file that holds it, with the part
from `#` on removed. The target is decided from Git's index alone: a target
that leaves the checkout, an absolute one, a file that Git does not track or
ignores, and a tracked symbolic link point nowhere, whatever is on disk.
Anchors, reference-style links, and links inside fenced code blocks or inline
code spans are not checked. Only regular files that Git tracks are read.
"""

import os
from pathlib import Path
import posixpath
import re
import subprocess
import tempfile
import unittest

from agent_squad.conventions import fence_marker
from agent_squad.reviewer import shown
from tests._support import PROJECT_ROOT

QUOTE = re.compile(r"^(?:\s*>)+")
BACKTICKS = re.compile(r"`+")
BLANK_LINE = re.compile(r"\n[ \t]*\n")
SCHEME = re.compile(r"[A-Za-z][A-Za-z0-9+.-]*:")
REGULAR = ("100644", "100755")


def blank(text: str) -> str:
    """Spaces in place of every character but a newline."""
    return re.sub(r"[^\n]", " ", text)


def without_fences(text: str) -> str:
    """The text with each fenced code block blanked, its fences included.

    A fence may be indented, as in a list item, or quoted; a fence opened in
    a block quote ends with the quote.
    """
    lines = text.split("\n")
    fence = None
    quoted_fence = False
    for number, line in enumerate(lines):
        quoted = QUOTE.match(line) is not None
        if fence is not None and quoted_fence and not quoted:
            fence = None
        inside = quoted and (fence is None or quoted_fence)
        after = fence_marker(
            (QUOTE.sub("", line) if inside else line).lstrip(), fence)
        if fence is not None or after is not None:
            lines[number] = ""
        if fence is None and after is not None:
            quoted_fence = quoted
        fence = after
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


def label_end(text: str, start: int) -> int | None:
    """Just past the `]` that closes the label opened at `start`.

    Brackets nest to any depth; the label may span lines but not a blank
    line.
    """
    depth = 0
    index = start
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index + 1
        elif char == "\n" and BLANK_LINE.match(text, index):
            return None
        index += 1
    return None


def space_after(text: str, index: int) -> int:
    while index < len(text) and text[index] in " \t\n":
        index += 1
    return index


def inline_link(text: str, start: int) -> tuple[int, str] | None:
    """Where the target of the link whose label opens at `start` starts,
    and the target; None unless a complete inline link opens there."""
    end = label_end(text, start)
    if end is None or not text.startswith("(", end):
        return None
    begin = space_after(text, end + 1)
    if text.startswith("<", begin):
        close = text.find(">", begin)
        if close == -1 or "\n" in text[begin:close]:
            return None
        target, after = text[begin + 1:close], close + 1
    else:
        after, depth = begin, 0
        while after < len(text) and not text[after].isspace():
            if text[after] == "\\":
                after += 2
                continue
            if text[after] == "(":
                depth += 1
            elif text[after] == ")":
                if depth == 0:
                    break
                depth -= 1
            after += 1
        target = text[begin:after]
    rest = space_after(text, after)
    if rest > after and rest < len(text) and text[rest] in "\"'(":
        closer = ")" if text[rest] == "(" else text[rest]
        rest += 1
        while rest < len(text) and text[rest] != closer:
            rest += 2 if text[rest] == "\\" else 1
        rest = space_after(text, rest + 1)
    if not text.startswith(")", rest):
        return None
    return begin, target


def links(text: str) -> list[tuple[int, str]]:
    """Each inline link's target, with the line on which the target starts.

    Code is blanked first, so a link inside it is not found.
    """
    prose = without_code_spans(without_fences(text))
    found = []
    for opening in re.finditer(r"\[", prose):
        if opening.start() and prose[opening.start() - 1] == "\\":
            continue
        link = inline_link(prose, opening.start())
        if link is not None:
            start, target = link
            found.append((prose.count("\n", 0, start) + 1, target))
    return found


def destination_path(source: str, target: str) -> str:
    """The path that a relative link of `source` names, without its anchor.

    An absolute target stays absolute and one that leaves the checkout
    starts with `..`, so neither is ever a name in Git's index.
    """
    return posixpath.normpath(posixpath.join(
        posixpath.dirname(source), target.split("#", 1)[0]))


def broken_links(
    root: Path, env: dict[str, str] | None = None,
) -> list[str] | None:
    """`<file>:<line>: <target>` for each relative link that points nowhere,
    with a file or target that holds a character that is not printable
    quoted with its escapes.

    Only regular files that Git tracks are read, and a target passes only
    when it names one of them or a folder above one. None when `root` is not
    in a Git checkout.
    """
    listed = subprocess.run(
        ["git", "ls-files", "-s", "-z"], cwd=root, env=env,
        capture_output=True, shell=False,
    )
    if listed.returncode != 0:
        return None
    files = set()
    for entry in listed.stdout.decode("utf-8", "surrogateescape").split("\0"):
        if entry and entry.split(" ", 1)[0] in REGULAR:
            files.add(entry.split("\t", 1)[1])
    folders = {"."}
    for name in files:
        while (name := posixpath.dirname(name)):
            folders.add(name)
    found = []
    for name in sorted(n for n in files if n.endswith(".md")):
        path = root / name
        if path.is_symlink() or not path.is_file():
            continue
        for line, target in links(path.read_text(encoding="utf-8")):
            if not target or target.startswith("#") or SCHEME.match(target):
                continue
            named = destination_path(name, target)
            if named not in files and named not in folders:
                found.append(f"{shown(name)}:{line}: {shown(target)}")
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

    def git(self, *args: str, cwd: Path | None = None) -> None:
        subprocess.run(["git", *args], cwd=cwd or self.root, env=self.env,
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

    def test_a_link_is_read_as_commonmark_reads_it(self) -> None:
        self.write("README.md", "\n".join((
            "A [label](",
            "next-line-gone.md) here.",
            "A [label [with [nested] brackets]](nested-gone.md) here.",
            'A [titled](titled-gone.md "A title") here.',
            "An [incomplete](incomplete-gone.md link, not a link.",
            "A [spaced](spaced gone.md) target, not a link.",
            "> ~~~",
            "> A [quoted fence](quoted-gone.md) here.",
            "> ~~~",
            "> ~~~",
            "> A [fence the quote ends](quote-end-gone.md) here.",
            "After the quote, [this](after-quote-gone.md) is a link.",
            "",
            "```",
            "> ```",
            "A [fenced](fenced-quote-gone.md) line after a quote marker.",
            "```",
            "- A list item:",
            "  - A nested item:",
            "",
            "    ```",
            "",
            "    A [fence in a list](listed-gone.md) here.",
            "    ```",
            "",
            "```code``` is a span, so [this](after-span-gone.md) is a link.",
            "")))
        self.git("init", "-q")
        self.git("add", ".")
        self.assertEqual(broken_links(self.root, self.env), [
            "README.md:2: next-line-gone.md",
            "README.md:3: nested-gone.md",
            "README.md:4: titled-gone.md",
            "README.md:12: after-quote-gone.md",
            "README.md:26: after-span-gone.md",
        ])

    def test_a_tracked_symbolic_link_is_not_followed(self) -> None:
        self.write(".gitignore", "/.local/\n")
        self.write(".local/draft.md", "A [draft link](draft-gone.md).\n")
        (self.root / "notes.md").symlink_to(".local/draft.md")
        self.write("plain.md", "Present.\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.assertEqual(broken_links(self.root, self.env), [])
        # A tracked regular file that a symbolic link has replaced on disk.
        (self.root / "plain.md").unlink()
        (self.root / "plain.md").symlink_to(".local/draft.md")
        self.assertEqual(broken_links(self.root, self.env), [])

    def test_a_target_is_decided_by_the_index_alone(self) -> None:
        repo = self.root / "repo"
        outside = self.root / "outside.md"
        self.write("outside.md", "Outside the checkout.\n")
        self.write("repo/.gitignore", "/.local/\n")
        self.write("repo/.local/draft.md", "Ignored.\n")
        self.write("repo/untracked.md", "Not added.\n")
        self.write("repo/docs/guide.md", "Present.\n")
        self.write("repo/docs/sub/kept.txt", "Present.\n")
        self.write("repo/docs/page.md", "\n".join((
            "A [parent link](../README.md) here.",
            "A [link to the top](..) here.",
            "")))
        (repo / "link-out.md").symlink_to("../outside.md")
        (repo / "out").symlink_to("..")
        self.write("repo/README.md", "\n".join((
            "A [link out](../outside.md) here.",
            f"An [absolute link](<{outside}>) here.",
            "An [ignored file](.local/draft.md) here.",
            "An [untracked file](untracked.md) here.",
            "A [tracked symbolic link](link-out.md) here.",
            "A [path through one](out/outside.md) here.",
            "A [tracked file](docs/guide.md#part) here.",
            "A [folder](docs/sub) here.",
            "")))
        self.git("init", "-q", cwd=repo)
        self.git("add", ".gitignore", "README.md", "docs", "link-out.md",
                 "out", cwd=repo)
        for target in ("../outside.md", str(outside), ".local/draft.md",
                       "untracked.md", "link-out.md", "out/outside.md"):
            with self.subTest(target=target):
                self.assertTrue((repo / target).is_file())
        self.assertEqual(broken_links(repo, self.env), [
            "README.md:1: ../outside.md",
            f"README.md:2: {outside}",
            "README.md:3: .local/draft.md",
            "README.md:4: untracked.md",
            "README.md:5: link-out.md",
            "README.md:6: out/outside.md",
        ])

    def test_characters_that_are_not_printable_are_escaped(self) -> None:
        self.write("odd\x1bname.md", "A [link](gone\x1b.md) here.\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.assertEqual(broken_links(self.root, self.env), [
            '"odd\\u001bname.md":1: "gone\\u001b.md"',
        ])
        with self.assertRaises(AssertionError) as raised:
            self.assert_links_resolve(self.root, self.env)
        self.assertNotIn("\x1b", str(raised.exception))

    def test_untracked_files_are_neither_read_nor_targets(self) -> None:
        self.write("README.md", "A [link](guide.md) here.\n")
        self.git("init", "-q")
        self.git("add", ".")
        self.write("draft.md", "A [link](gone.md) here.\n")
        self.write("guide.md", "Present.\n")
        self.assertEqual(broken_links(self.root, self.env), [
            "README.md:1: guide.md",
        ])
        self.git("add", "guide.md")
        self.assertEqual(broken_links(self.root, self.env), [])

    def test_outside_a_git_checkout_the_test_is_skipped(self) -> None:
        self.write("README.md", "A [missing file](gone.md) here.\n")
        self.assertIsNone(broken_links(self.root, self.env))
        with self.assertRaises(unittest.SkipTest):
            self.assert_links_resolve(self.root, self.env)


if __name__ == "__main__":
    unittest.main()
