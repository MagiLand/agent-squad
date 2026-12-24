"""What rules a local CI run out, and how its comment is written (#236)."""

import hashlib
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests._support import add_src_to_path

add_src_to_path()

from agent_squad.conventions import (  # noqa: E402
    first_line, parse_line, render_line,
)
from agent_squad.initialization import (  # noqa: E402
    AgentSquadError, LocalCIConfiguration,
)
from agent_squad.local_ci import (  # noqa: E402
    MARK_NAME, Checkout, Log, Reason, Run, code, comment_body, duration,
    excluded_files, is_executable, read_log, read_plain, refusal_text, shown,
    system_text,
)
from tests.integration.test_path_check import (  # noqa: E402
    LINK, Repository,
)

HEAD = "a" * 40
EXECUTABLE = "100755"


class ExcludedFilesTests(unittest.TestCase):
    """The commits are made without a working tree, so the file system's
    own treatment of letter case plays no part."""

    def setUp(self) -> None:
        self.repo = Repository()
        self.addCleanup(self.repo.close)
        isolated = patch.dict(os.environ, self.repo.env, clear=True)
        isolated.start()
        self.addCleanup(isolated.stop)

    def touched(
        self, base: dict, head: dict, script: str = "scripts/Check.sh",
        excluded: tuple[str, ...] | None = None, configured: bool = True,
    ) -> list[str]:
        return excluded_files(
            self.repo.root, self.repo.commit(base), self.repo.commit(head),
            LocalCIConfiguration(5, script, excluded) if configured else None,
        )

    def test_the_script_counts_at_any_letter_case(self) -> None:
        script = {"scripts/Check.sh": (EXECUTABLE, "one\n"), "README": "r\n"}
        for name, head, expected in (
            ("changed", {**script, "scripts/Check.sh": (EXECUTABLE, "2\n")},
             ["scripts/Check.sh"]),
            ("mode", {**script, "scripts/Check.sh": ("100644", "one\n")},
             ["scripts/Check.sh"]),
            ("renamed away", {"README": "r\n",
                              "scripts/new": (EXECUTABLE, "one\n")},
             ["scripts/Check.sh"]),
            ("other case", {**script, "scripts/check.sh": "evil\n"},
             ["scripts/check.sh"]),
            ("other case of a directory",
             {**script, "SCRIPTS/check.SH": "evil\n"}, ["SCRIPTS/check.SH"]),
            ("link in place of the directory",
             {**script, "Scripts": (LINK, "evil")}, ["Scripts"]),
            ("beside it", {**script, "scripts/Check.sh.bak": "x\n",
                           "scripts/other": "x\n", "Check.sh": "x\n"}, []),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.touched(script, head), expected)

    def test_the_script_path_is_no_pattern(self) -> None:
        script = "scripts/*[c]?"
        base = {script: (EXECUTABLE, "one\n")}
        self.assertEqual(
            self.touched(base, {**base, "scripts/abc": "x\n"}, script), [])
        self.assertEqual(self.touched(base, {}, script), [script])

    def test_unicode_composition_makes_no_other_script(self) -> None:
        composed, split = "caf\u00e9", "cafe\u0301"
        base = {composed: (EXECUTABLE, "one\n")}
        self.assertEqual(
            self.touched(base, {**base, split: "evil\n"}, composed), [split])

    def test_the_ci_group_and_the_configured_patterns_count(self) -> None:
        base = {"README": "r\n"}
        head = {**base, "docker/Dockerfile": "x\n", "Docker/file": "x\n",
                ".GitHub/workflows/a.yml": "x\n", "a/ACTION.yaml": "x\n",
                "AGENTS.md": "x\n", ".gitattributes": "x\n"}
        ci = [".GitHub/workflows/a.yml", "a/ACTION.yaml"]
        self.assertEqual(self.touched(base, head), ci)
        self.assertEqual(self.touched(base, head, excluded=()), ci)
        self.assertEqual(self.touched(base, head, configured=False), ci)
        # A configured pattern respects letter case, as in the path check.
        self.assertEqual(self.touched(base, head, excluded=("docker/**",)),
                         [*ci, "docker/Dockerfile"])

    def test_only_a_regular_executable_file_is_a_script(self) -> None:
        head = self.repo.commit({
            "good": (EXECUTABLE, "x\n"), "plain": "x\n",
            "link": (LINK, "good"), "dir/inner": (EXECUTABLE, "x\n"),
            # REV-5 of PR #239: a name is no pattern and keeps its bytes.
            ":check": (EXECUTABLE, "x\n"),
            ":(glob)check": (EXECUTABLE, "x\n"),
            "return\r\nname": (EXECUTABLE, "x\n"),
        })
        for name, expected in (
            ("good", True), ("dir/inner", True), ("plain", False),
            ("link", False), ("dir", False), ("dir/", False),
            ("dir//inner", False), ("Good", False), ("none", False),
            (":check", True), (":(glob)check", True),
            ("return\r\nname", True), ("return\nname", False),
            ("goo?", False), (":(icase)GOOD", False),
        ):
            for variables in ({}, {"GIT_ICASE_PATHSPECS": "1"},
                              {"GIT_GLOB_PATHSPECS": "1"}):
                with self.subTest(name=name, variables=variables), \
                        patch.dict(os.environ, variables):
                    self.assertEqual(
                        is_executable(self.repo.root, head, name), expected)
        with self.assertRaises(AgentSquadError):
            is_executable(self.repo.root, HEAD, "good")


class CommentTests(unittest.TestCase):
    def log_of(self, content: bytes) -> Log:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "a.log"
            path.write_bytes(content)
            log = read_log(path)
        self.assertEqual(log.sha256, hashlib.sha256(content).hexdigest())
        return log

    def test_a_log_is_counted_and_its_end_shown(self) -> None:
        for content, lines, excerpt in (
            (b"", 0, ()),
            (b"\n", 1, ("",)),
            (b"a\r\nb\rc\nd", 3, ("a", "b\\x0dc", "d")),
            (b"x" * 400 + b"\n", 1, ("x" * 400,)),
            (b"x" * 401 + b"\n", 1, ("x" * 400 + " [cut]",)),
            # The cut counts the line as it is shown.
            (b"\x07" * 101, 1, ("\\x07" * 100 + " [cut]",)),
        ):
            with self.subTest(content=content[:9]):
                log = self.log_of(content)
                self.assertEqual((log.lines, log.excerpt), (lines, excerpt))
        log = self.log_of(b"".join(b"%d\n" % n for n in range(250)))
        self.assertEqual(log.lines, 250)
        self.assertEqual(log.excerpt, tuple(map(str, range(150, 250))))

    def test_the_largest_comment_stays_below_a_forges_limit(self) -> None:
        for line in (b"x", b"`", b"\x07", b"\xff"):
            with self.subTest(line=line):
                log = self.log_of((line * 5000 + b"\n") * 300)
                body = comment_body(
                    HEAD, "passed", "scripts/ci", "macOS 27.3 (arm64)",
                    Run(0, "s", "e", Path("/tmp/x.log")), log)
                self.assertLess(len(body), 65_536)
                # The block's end is the comment's last line and no other.
                fence = body.split("\n")[-1]
                self.assertGreaterEqual(len(fence), 3)
                self.assertEqual(set(fence), {"`"})
                self.assertEqual(
                    [row for row in body.split("\n")
                     if row.startswith(fence)], [fence + "text", fence])

    def test_the_first_line_is_the_tagged_line(self) -> None:
        for result in ("passed", "failed"):
            body = comment_body(
                HEAD, result, "scripts/ci", "Linux", Run(
                    1, "s", "e", Path("/private/x.log")), self.log_of(b""))
            parsed = parse_line(first_line(body))
            self.assertEqual((parsed.kind, parsed.fields),
                             ("local_ci", {"head": HEAD, "result": result}))
            self.assertNotIn("/private", body)
        for fields in ({"head": HEAD[:7], "result": "passed"},
                       {"head": HEAD, "result": "green"}):
            with self.subTest(fields=fields), self.assertRaises(
                AgentSquadError
            ):
                render_line("local_ci", **fields)

    def test_text_of_the_change_stays_on_its_line(self) -> None:
        self.assertEqual(shown("a\nb\tc\x1b\udcff\u00e9"),
                         "a\\x0ab\\x09c\\x1b\\xff\u00e9")
        self.assertEqual(code("a"), "`a`")
        self.assertEqual(code("a``b"), "``` a``b ```")
        self.assertEqual(
            [duration(s) for s in (-3, 0, 59.9, 60, 299, 300)],
            ["0 s", "0 s", "59 s", "1 min", "4 min 59 s", "5 min"])
        waiting = Reason("not_waiting", "no check waits")
        self.assertEqual(refusal_text([waiting]), "not yet: no check waits")
        self.assertEqual(
            refusal_text([Reason("check_failed", "x failed"), waiting]),
            "no local CI run: check_failed: x failed; not_waiting: no check"
            " waits")

    def test_the_mark_is_a_new_and_regular_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            mark = "0" * 32
            pipe = root / "pipe"
            os.mkfifo(pipe)
            # Open for both, so the pipe holds the mark and never ends.
            descriptor = os.open(pipe, os.O_RDWR)
            self.addCleanup(os.close, descriptor)
            os.write(descriptor, mark.encode())
            self.assertIsNone(read_plain(pipe, 64))
            checkout = Checkout(root / "checkout", root, root / "lock")
            git = checkout.aside(mark) / ".git"
            git.mkdir(parents=True)
            other = root / "other"
            other.write_text("kept")
            (git / MARK_NAME).symlink_to(other)
            with self.assertRaises(FileExistsError):
                checkout.put_in_place(mark)
            self.assertEqual(other.read_text(), "kept")
            self.assertFalse(checkout.path.exists())

    def test_the_system_is_named_with_version_and_machine(self) -> None:
        with patch("agent_squad.local_ci.platform") as platform:
            platform.machine.return_value = "x86_64"
            platform.release.return_value = "6.8.0"
            platform.system.return_value = "Linux"
            platform.freedesktop_os_release.return_value = {
                "NAME": "Ubuntu", "VERSION_ID": "24.04"}
            self.assertEqual(system_text(), "Ubuntu 24.04 (x86_64)")
            platform.freedesktop_os_release.side_effect = OSError
            self.assertEqual(system_text(), "Linux 6.8.0 (x86_64)")
            platform.system.return_value = "Darwin"
            platform.mac_ver.return_value = ("27.3", ("", "", ""), "arm64")
            self.assertEqual(system_text(), "macOS 27.3 (x86_64)")


if __name__ == "__main__":
    unittest.main()
