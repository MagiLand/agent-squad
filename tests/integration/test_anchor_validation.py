"""Anchor validation numbers lines as Git does, on each fake forge (#186).

Each case reaches the PR head through the index, so a file name that the
file system refuses and bytes such as a lone carriage return reach Git
unchanged. On the Forgejo fake, a root at an anchor of the recorded table
is served the hunk Forgejo 17.0.1 returned for it; the fake ``gh`` accepts
any anchor, so there the tests check the local check only.
"""

from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.fixtures.fake_forgejo import recorded_hunks
from tests.forge_support import (
    ForgeFixture, ForgejoFixture, finding, plumbing_commit,
)
from agent_squad.anchors import changed_lines, commentable_lines

OUTSIDE = "anchor is outside the right-side diff"
# Thirty numbered lines; a case changes lines 2 and 20, so that Git's
# default diff shows lines 1-5 and 17-23.
LONG = "".join(f"{number}\n" for number in range(1, 31))


def at(path: str, line: int) -> dict:
    """A blocking finding at ``path`` and ``line``."""
    return {**finding(title=f"Finding at line {line}", line=line),
            "path": path}


def served(*anchors: tuple[str, int]) -> dict:
    """Settings serving the recorded hunk for a root at each anchor."""
    rows = {(row["path"], row["line"]): row["diff_hunk"]
            for row in recorded_hunks() if row["start_line"] is None}
    return {"diff_hunks": {f"{path}:{line}": rows[path, line]
                           for path, line in anchors}}


class AnchorCases:
    """The four kinds of PR of #186, posted on one fake forge."""

    fixture: type[ForgeFixture]

    def setUp(self) -> None:
        f = self.f = self.fixture()
        self.addCleanup(f.close)
        # Two cases change files that the base branch already holds.
        (f.repo / "blank.txt").write_text("one\n\nthree\n")
        (f.repo / "long.txt").write_text(LONG)
        f.git("add", "blank.txt", "long.txt")
        f.git("commit", "-m", "test: seed the anchor cases")
        f.base = f.git("rev-parse", "HEAD")
        f.git("push", "origin", "main")
        f.initialize()
        self.head = f.candidate()
        f.create_pr()

    def change(self, files: dict[bytes, bytes]) -> None:
        """Push a PR head that writes ``files``."""
        self.head = plumbing_commit(
            self.f, [self.head], files, "test: add the case"
        )
        self.f.git("push", "origin", f"{self.head}:refs/heads/issue-1")

    def post(
        self, verdict: str, threads: list[dict] | None = None,
        expected: int = 0,
    ) -> dict:
        return self.f.review(verdict, threads, head=self.head,
                             expected=expected)

    def refused(self, threads: list[dict]) -> str:
        """The error of a review the anchor check refuses."""
        error = self.post("changes_requested", threads, expected=1)["error"]
        self.assertTrue(error.startswith(f"error: {OUTSIDE}: "), error)
        return error

    def open(self, fid: str, path: str, line: int, expected: int = 0) -> dict:
        return self.f.cli(
            "thread", "open", "--as", "reviewer", "--pr", "1",
            "--finding", fid, "--path", path, "--line", str(line),
            expected=expected,
        )

    def anchored(self) -> dict[str, tuple[str, int]]:
        """Each finding's anchor, as ``status`` derives it."""
        state = self.f.status()
        self.assertFalse(state["gates"]["unanchored_findings"])
        self.assertTrue(all(not item["unanchored"]
                            for item in state["findings"]))
        return {item["finding"]: (item["anchor"]["path"],
                                  item["anchor"]["line"])
                for item in state["findings"]}

    def test_a_carriage_return_inside_a_line(self) -> None:
        # More new-side lines follow the carriage return in its hunk, so
        # splitting the line there broke the hunk. A file with CRLF line
        # endings keeps its numbering.
        self.change({b"cr.txt": b"a\nx\ry\nb\n",
                     b"crlf.txt": b"a\r\nb\r\nc\r\n"})
        self.post("approved")
        self.f.settings(**served(("cr.txt", 2), ("cr.txt", 3),
                                 ("crlf.txt", 2)))
        self.post("changes_requested", [
            finding(), at("cr.txt", 2), at("cr.txt", 3), at("crlf.txt", 2),
        ])
        self.assertEqual(self.anchored(), {
            "REV-1": ("example.py", 2), "REV-2": ("cr.txt", 2),
            "REV-3": ("cr.txt", 3), "REV-4": ("crlf.txt", 2),
        })

    def test_a_form_feed_and_u2028_inside_a_line(self) -> None:
        self.change({b"ff.txt": b"a\nx\x0cy\nb\n",
                     b"ls.txt": "a\nx y\nb\n".encode()})
        self.f.settings(**served(("ff.txt", 3), ("ls.txt", 3)))
        self.post("changes_requested",
                  [finding(), at("ff.txt", 3), at("ls.txt", 3)])
        self.assertEqual(self.anchored(), {
            "REV-1": ("example.py", 2), "REV-2": ("ff.txt", 3),
            "REV-3": ("ls.txt", 3),
        })

    def test_a_blank_context_line_git_could_print_bare(self) -> None:
        # The setting makes Git print the unchanged blank line 2 without
        # its space prefix, unless the anchor diff fixes it.
        self.f.git("config", "diff.suppressBlankEmpty", "true")
        self.change({b"blank.txt": b"one\n\nTHREE\n"})
        self.post("approved")
        self.f.settings(**served(("blank.txt", 2)))
        self.post("changes_requested", [finding(), at("blank.txt", 2)])
        self.assertEqual(self.anchored(), {
            "REV-1": ("example.py", 2), "REV-2": ("blank.txt", 2),
        })

    def test_hunk_context_does_not_widen_the_check(self) -> None:
        f = self.f
        lines = LONG.splitlines(keepends=True)
        lines[1], lines[19] = "TWO\n", "TWENTY\n"
        self.change({b"long.txt": "".join(lines).encode()})

        def environment() -> None:
            # Only the environment sets it now.
            f.git("config", "--unset", "diff.interHunkContext")
            f.env.update(GIT_CONFIG_COUNT="1",
                         GIT_CONFIG_KEY_0="diff.interHunkContext",
                         GIT_CONFIG_VALUE_0="20")

        sources = {
            "repository": lambda: f.git(
                "config", "diff.interHunkContext", "20"),
            "environment": environment,
        }
        for source, configure in sources.items():
            configure()
            for line in (6, 16):
                with self.subTest(source=source, line=line):
                    error = self.refused([finding(), at("long.txt", line)])
                    self.assertTrue(error.endswith(f": long.txt:{line}"))
        self.post("changes_requested",
                  [finding(), at("long.txt", 5), at("long.txt", 17)])
        self.assertEqual(self.anchored(), {
            "REV-1": ("example.py", 2), "REV-2": ("long.txt", 5),
            "REV-3": ("long.txt", 17),
        })
        self.assertEqual(f.status()["budget"]["used"], 1)

    def test_a_name_that_holds_a_space(self) -> None:
        # Git ends the file's +++ line with a tab, which is not its name.
        self.change({b"my notes.txt": b"one\n"})
        # The anchor check and the measures name the file the same way. They
        # run Git in the fixture's environment, as the CLI does, so no Git
        # configuration of the caller reaches them.
        with patch.dict(os.environ, self.f.env, clear=True):
            read = [reader(self.f.repo, self.f.base, self.head)
                    for reader in (commentable_lines, changed_lines)]
        for lines in read:
            self.assertEqual(lines["my notes.txt"], {1})
            self.assertNotIn("my notes.txt\t", lines)
        error = self.refused([finding(), at("my notes.txt\t", 1)])
        self.assertTrue(error.endswith(": my notes.txt\t:1"))
        self.post("changes_requested", [finding(), at("my notes.txt", 1)])
        self.assertEqual(self.anchored(), {
            "REV-1": ("example.py", 2), "REV-2": ("my notes.txt", 1),
        })

    def test_a_name_that_is_not_utf8(self) -> None:
        self.change({b"caf\xe9.txt": b"one\ntwo\n"})
        self.post("approved")
        # The threads file holds the escaped byte as "caf\udce9.txt". The
        # finding on example.py comes first, so it passed the check.
        for path in ("caf\udce9.txt", "caf\ufffd.txt"):
            with self.subTest(path=path):
                error = self.refused([finding(), at(path, 1)])
                self.assertTrue(error.endswith(".txt:1"))
                self.assertNotIn("example.py", error)
        self.post("changes_requested", [finding()])
        self.assertEqual(self.anchored(), {"REV-1": ("example.py", 2)})

    def test_thread_open_applies_the_same_rules(self) -> None:
        f = self.f
        self.change({b"cr.txt": b"a\nx\ry\nb\n", b"my notes.txt": b"one\n"})
        f.settings(**self.stranded)
        self.post("changes_requested",
                  [at("my notes.txt", 1), at("cr.txt", 3)], expected=1)
        self.assertEqual(f.status()["next_action"], "open_threads")
        f.settings(**self.released, **served(("cr.txt", 3)))
        error = self.open("REV-1", "my notes.txt\t", 1, expected=1)
        self.assertEqual(error["error"],
                         f"error: {OUTSIDE}: my notes.txt\t:1")
        self.open("REV-1", "my notes.txt", 1)
        self.open("REV-2", "cr.txt", 3)
        self.assertEqual(self.anchored(), {
            "REV-1": ("my notes.txt", 1), "REV-2": ("cr.txt", 3),
        })


class FixtureIsolationTests(unittest.TestCase):
    def test_the_callers_git_attributes_stay_out(self) -> None:
        # A caller's attributes file could mark the cases' files binary.
        with tempfile.TemporaryDirectory() as config:
            (Path(config) / "git").mkdir()
            (Path(config) / "git/attributes").write_text("*.txt -diff\n")
            with patch.dict(os.environ, XDG_CONFIG_HOME=config):
                f = ForgeFixture()
                self.addCleanup(f.close)
            self.assertEqual(f.git("check-attr", "diff", "--", "cr.txt"),
                             "cr.txt: diff: unspecified")
        self.assertEqual(f.env["GIT_ATTR_NOSYSTEM"], "1")


class GitHubAnchorTests(AnchorCases, unittest.TestCase):
    fixture = ForgeFixture
    # The forge refuses the review with its comments (HTTP 422), so the
    # fallback checks the anchors again and posts the findings as text.
    stranded = {"reject_batch": True, "interrupt_after_body": True}
    released = {"reject_batch": False, "interrupt_after_body": False}


class ForgejoAnchorTests(AnchorCases, unittest.TestCase):
    fixture = ForgejoFixture
    stranded = {"fail_roots": ["REV-1", "REV-2"]}
    released = {"fail_roots": []}
