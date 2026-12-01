"""Diff parsing at the boundaries GitHub silently omits."""

from pathlib import Path
import unittest

from tests._support import add_src_to_path

add_src_to_path()
from agent_squad.anchors import (  # noqa: E402
    Anchor,
    parse_diff,
    unquote_path,
    validate_anchor,
)
from agent_squad.initialization import AgentSquadError  # noqa: E402


class AnchorTests(unittest.TestCase):
    def test_multiple_hunks_count_only_right_lines(self) -> None:
        diff = """diff --git a/a.py b/a.py
--- a/a.py
+++ b/a.py
@@ -1,3 +1,3 @@
 context
-deleted
+added
 end
@@ -20,2 +20,3 @@
 context
+added
 end
"""
        lines = parse_diff(diff)
        self.assertEqual(lines, {"a.py": {1, 2, 3, 20, 21, 22}})
        validate_anchor(Anchor("a.py", 22, 20), lines)
        for anchor in [
            Anchor("a.py", 4),
            Anchor("missing", 2),
            Anchor("a.py", 20, 22),
            Anchor("a.py", 20, 19),
            Anchor("a.py", True),
        ]:
            with self.assertRaises(AgentSquadError):
                validate_anchor(anchor, lines)

    def test_new_deleted_renamed_binary_and_no_trailing_newline(self) -> None:
        diff = """diff --git a/new b/new
new file mode 100644
--- /dev/null
+++ b/new
@@ -0,0 +1,2 @@
+one
+two
\\ No newline at end of file
diff --git a/deleted b/deleted
deleted file mode 100644
--- a/deleted
+++ /dev/null
@@ -1 +0,0 @@
-gone
diff --git a/old b/renamed
similarity index 80%
rename from old
rename to renamed
--- a/old
+++ b/renamed
@@ -1 +1 @@
-old
+new
diff --git a/pic b/pic
Binary files a/pic and b/pic differ
"""
        self.assertEqual(parse_diff(diff), {"new": {1, 2}, "renamed": {1}})

    def test_quoted_git_paths_and_literal_header_text_in_hunk(self) -> None:
        self.assertEqual(
            unquote_path(r'"b/caf\303\251\tname.py"'), "b/café\tname.py"
        )
        diff = (
            "diff --git a/file b/file\n--- a/file\n+++ b/file\n@@ -0,0 +1,2"
            " @@\n+++ a source line\n+@@ another source line\n"
        )
        self.assertEqual(parse_diff(diff), {"file": {1, 2}})

    def test_a_name_that_holds_a_space_loses_the_tab_git_adds(self) -> None:
        # Git ends the header with a tab when the name holds a space,
        # quoted or not. The anchor check drops it as a measure does
        # (REV-16, #186), so both name the file the same way.
        diff = (
            "diff --git a/sp ace.py b/sp ace.py\n--- a/sp ace.py\t\n"
            "+++ b/sp ace.py\t\n@@ -1 +1,2 @@\n a\n+b\n"
            'diff --git "a/na\\303\\257ve sp.py" "b/na\\303\\257ve sp.py"\n'
            '--- "a/na\\303\\257ve sp.py"\t\n'
            '+++ "b/na\\303\\257ve sp.py"\t\n@@ -1 +1,2 @@\n b\n+c\n'
        )
        self.assertEqual(parse_diff(diff, measure=True),
                         {"sp ace.py": {2}, "naïve sp.py": {2}})
        lines = parse_diff(diff)
        self.assertEqual(lines, {"sp ace.py": {1, 2}, "naïve sp.py": {1, 2}})
        validate_anchor(Anchor("sp ace.py", 2), lines)
        with self.assertRaisesRegex(
            AgentSquadError, "outside the right-side diff"
        ):
            validate_anchor(Anchor("sp ace.py\t", 2), lines)

    def test_a_name_that_is_not_utf8_has_no_commentable_lines(self) -> None:
        diff = (
            'diff --git "a/caf\\351.txt" "b/caf\\351.txt"\n'
            "new file mode 100644\n--- /dev/null\n"
            '+++ "b/caf\\351.txt"\n@@ -0,0 +1,2 @@\n+one\n+two\n'
            "diff --git a/other.txt b/other.txt\n--- a/other.txt\n"
            "+++ b/other.txt\n@@ -1 +1,2 @@\n a\n+b\n"
        )
        lines = parse_diff(diff)
        self.assertEqual(lines, {"other.txt": {1, 2}})
        validate_anchor(Anchor("other.txt", 2), lines)
        # Neither the escaped bytes nor a replacement character name it.
        for path in ("caf\udce9.txt", "caf\ufffd.txt"):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(
                    AgentSquadError, "outside the right-side diff"
                ),
            ):
                validate_anchor(Anchor(path, 1), lines)
        # A measure keeps counting the file's lines (#184).
        self.assertEqual(
            parse_diff(diff, measure=True),
            {"caf\udce9.txt": {1, 2}, "other.txt": {2}},
        )

    def test_only_a_line_feed_ends_a_patch_line(self) -> None:
        diff = (
            "diff --git a/f b/f\n--- a/f\n+++ b/f\n@@ -1,4 +1,4 @@\n"
            " a\r\n-x\ry\n+x\x0cy\n x\u2028y\n b\n"
        )
        self.assertEqual(parse_diff(diff), {"f": {1, 2, 3, 4}})

    def test_malformed_diff_hunks_and_headers_are_refused(self) -> None:
        for diff, error in [
            (
                "+++ b/file\n@@ -1 +1 @@\ninvalid\n",
                "invalid unified diff hunk",
            ),
            ("+++ b/file\n@@ invalid @@\n", "invalid unified diff header"),
        ]:
            with (
                self.subTest(diff=diff),
                self.assertRaisesRegex(AgentSquadError, error),
            ):
                parse_diff(diff)
