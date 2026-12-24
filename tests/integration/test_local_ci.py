"""`pr local-ci` and the key `local_ci` of `status` on both fakes (#236).

The configured script is part of the base commit and sources a plan file
outside the repository, so each test decides what its run does without
touching the script, which would rule the run out.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import signal
import subprocess
import sys
import time
import unittest
from unittest.mock import patch

from tests._support import FakeClock, add_src_to_path
from tests.forge_support import ForgeFixture, ForgejoFixture, is_write
from tests.integration.test_ci_checks import (
    check_run, commit_status, forgejo_status,
)

add_src_to_path()

from agent_squad import local_ci  # noqa: E402
from agent_squad.forge import make_forge  # noqa: E402
from agent_squad.initialization import (  # noqa: E402
    AgentSquadError, GateError, Worktree, load_initialized_repository,
)

SCRIPT = "scripts/Check"
WAITED = "2026-12-01T10:00:00Z"
TOKENS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
          "GITHUB_ENTERPRISE_TOKEN")
KINDS = ("not_configured", "pr_not_open", "not_own_pr", "excluded_path",
         "script_missing", "check_failed", "not_waiting", "already_running")


class LocalCIContract:
    fixture: type = ForgeFixture

    def setUp(self) -> None:
        self.f = f = self.fixture()
        self.addCleanup(f.close)
        self.out = f.root / "out"
        self.out.mkdir()
        self.plan("exit 0")
        # The tokens are set, or a test that misses them would prove nothing.
        f.env.update({name: "synthetic" for name in TOKENS})
        f.env.update(PLAN=str(f.root / "plan.sh"), OUT=str(self.out))
        for name, text in (
            (SCRIPT, '#!/bin/sh\n. "$PLAN"\n'),
            ("scripts/no-interpreter", "#!/nonexistent/interpreter\n"),
            ("build/settings", "one\n"),
            (".github/workflows/test.yml", "on: push\n"),
        ):
            path = f.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
            path.chmod(0o755 if name.startswith("scripts/") else 0o644)
        f.git("add", ".")
        f.git("commit", "-m", "test: add the check script")
        f.git("push", "origin", "main")
        f.base = f.git("rev-parse", "HEAD")
        f.initialize()
        self.configure(wait_minutes=5, script=SCRIPT,
                       excluded_paths=["build/**"])
        self.head = f.candidate()
        f.create_pr()
        self.seed(self.waiting(WAITED))
        self.scratch = f.repo / ".agent-squad/review-scratch/pr1"
        self.checkout = self.scratch / "local-ci-checkout"

    # Forge-specific: the rows of a head's checks.
    def waiting(self, since: str) -> dict:
        raise NotImplementedError

    def running(self) -> dict:
        raise NotImplementedError

    def failed(self) -> dict:
        raise NotImplementedError

    def seed(self, *rows: dict, sha: str | None = None) -> None:
        raise NotImplementedError

    def comment_call(self) -> tuple[str, object]:
        """The comment request, and a failure the forge does not explain."""
        raise NotImplementedError

    def configure(self, **value: object) -> None:
        """Set local_ci, or remove it without arguments."""
        path = self.f.repo / ".agent-squad/config.json"
        data = json.loads(path.read_text())
        data.pop("local_ci", None)
        if value:
            data["local_ci"] = value
        path.write_text(json.dumps(data))

    def plan(self, text: str) -> None:
        """What the script does in its next run."""
        self.f.write("plan.sh", text + "\n")

    def local_ci(self, *args: str, expected: int = 0) -> dict:
        return self.f.cli("pr", "local-ci", "--as", "implementer", "--pr",
                          "1", *args, expected=expected)

    def start(self) -> subprocess.Popen:
        """Start a run whose script waits for the file ``go``."""
        self.plan(': > "$OUT/started"\n'
                  # It ends with the test's directory as well.
                  'while [ -d "$OUT" ] && [ ! -e "$OUT/go" ]; do sleep 0.05;'
                  " done")
        process = subprocess.Popen(
            [sys.executable, "-m", "agent_squad", "pr", "local-ci", "--as",
             "implementer", "--pr", "1", "--json"],
            cwd=self.f.worktree, env=self.f.env, text=True, shell=False,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(process.communicate)
        self.addCleanup(process.kill)
        self.addCleanup((self.out / "go").touch)
        self.wait_for(self.out / "started", process)
        return process

    def wait_for(
        self, path: Path, process: subprocess.Popen | None = None,
    ) -> None:
        end = time.monotonic() + 60
        while not path.exists():
            self.assertLess(time.monotonic(), end, f"no {path.name}")
            if process is not None and process.poll() is not None:
                self.fail(f"the run ended without {path.name}")
            time.sleep(0.05)

    def writes(self) -> list[dict]:
        return [c for c in self.f.read_model()["calls"] if is_write(c)]

    def comments(self) -> list[str]:
        return [row["body"] for row in
                self.f.read_model()["prs"]["1"].get("conversation", [])]

    def logs(self) -> list[Path]:
        return sorted(self.scratch.glob("local-ci-*.log"))

    def kinds(self) -> list[str]:
        report = self.local_ci("--check")
        self.assertEqual(report["eligible"], not report["reasons"])
        for reason in report["reasons"]:
            self.assertEqual(set(reason), {"kind", "message"})
            self.assertIn(reason["kind"], KINDS)
        return [reason["kind"] for reason in report["reasons"]]

    def refused(self, *kinds: str) -> str:
        """Both forms name exactly ``kinds``, run nothing, write nothing."""
        self.plan(': > "$OUT/ran"')
        before = len(self.writes())
        found = {str(p) for p in self.scratch.rglob("*")}
        self.assertEqual(self.kinds(), list(kinds))
        error = self.local_ci(expected=4)["error"]
        for kind in KINDS:
            if kinds == ("not_waiting",):
                self.assertTrue(error.startswith("error: not yet: "), error)
            else:
                self.assertTrue(
                    error.startswith(f"error: no local CI run: {kinds[0]}: "),
                    error)
                self.assertEqual(f" {kind}: " in error, kind in kinds, error)
        self.assertEqual(len(self.writes()), before)
        self.assertFalse((self.out / "ran").exists())
        self.assertEqual({str(p) for p in self.scratch.rglob("*")}, found)
        return error

    def amend(self, *paths: str, message: str = "test: change paths") -> None:
        """Commit and push the worktree's state; the new head waits too."""
        f = self.f
        f.git("add", "-A", *paths, cwd=f.worktree)
        f.git("commit", "-m", message, cwd=f.worktree)
        f.git("push", "origin", "HEAD", cwd=f.worktree)
        self.head = f.git("rev-parse", "HEAD", cwd=f.worktree)
        self.seed(self.waiting(WAITED))

    def test_a_run_tests_the_exact_head_in_a_repository_of_its_own(
        self,
    ) -> None:
        f = self.f
        (f.worktree / "uncommitted").write_text("not part of the head\n")
        branches = f.git("for-each-ref")
        self.plan(
            'pwd -P > "$OUT/cwd"\n'
            'echo "$0" > "$OUT/name"\n'
            'echo "$#" > "$OUT/count"\n'
            'cat > "$OUT/stdin"\n'
            'env > "$OUT/env"\n'
            'git rev-parse HEAD > "$OUT/head"\n'
            'git symbolic-ref -q HEAD > "$OUT/branch"\n'
            "find . -path ./.git -prune -o -type f -print | sort"
            ' > "$OUT/files"\n'
            "git branch made-by-the-script\n"
            "git push origin made-by-the-script\n"
            "git remote\n"
            "echo to standard output\n"
            "echo to standard error >&2\n"
            "exit 0")
        before = len(self.writes())
        result = self.local_ci()
        self.assertEqual(
            (result["head"], result["result"], result["exit_status"],
             result["signal"], result["checkout_left"]),
            (self.head, "passed", 0, None, None))
        self.assertNotIn("exit_code", result)

        def seen(name: str) -> str:
            return (self.out / name).read_text().strip()

        self.assertEqual(seen("cwd"), str(self.checkout.resolve()))
        self.assertEqual(seen("name"), f"./{SCRIPT}")
        self.assertEqual((seen("count"), seen("stdin")), ("0", ""))
        self.assertEqual((seen("head"), seen("branch")), (self.head, ""))
        self.assertEqual(
            sorted(line.removeprefix("./")
                   for line in seen("files").splitlines()),
            sorted(f.git("ls-tree", "-r", "--name-only",
                         self.head).splitlines()))
        names = {line.partition("=")[0] for line in
                 seen("env").splitlines()}
        self.assertEqual(names & set(TOKENS), set())
        self.assertIn("PLAN", names)
        # Nothing the script did to its repository reached this one.
        self.assertEqual(f.git("for-each-ref"), branches)
        self.assertFalse(self.checkout.exists())
        self.assertEqual(len(f.git("worktree", "list").splitlines()), 2)

        [log] = self.logs()
        self.assertEqual(result["log"]["path"], str(log))
        text = log.read_text()
        self.assertIn("to standard output\nto standard error\n", text)
        self.assertEqual(result["log"]["lines"], len(text.splitlines()))
        self.assertEqual(result["log"]["sha256"],
                         hashlib.sha256(log.read_bytes()).hexdigest())
        self.assertEqual(len(self.writes()), before + 1)
        body = self.comments()[-1]
        lines = body.split("\n")
        self.assertEqual(
            lines[0],
            f"AGENT_SQUAD/0.5.0 LOCAL_CI head={self.head} result=passed")
        for part in (f"- Script: `{SCRIPT}`, exit status 0",
                     f"- Operating system: {local_ci.system_text()}",
                     f"- Started: {result['started_at']}",
                     f"- Ended: {result['ended_at']}",
                     f"- Full log: `{log.name}`, {result['log']['lines']}"
                     f" lines, SHA-256 `{result['log']['sha256']}`"):
            self.assertIn(part, lines)
        self.assertNotIn(str(f.root), body)

    def test_each_run_keeps_its_own_log_and_a_failure_exits_zero(
        self,
    ) -> None:
        # The process that the first script leaves running holds no lock.
        self.plan('sleep 60 >/dev/null 2>&1 &\necho $! > "$OUT/pid"\n'
                  "echo first\nexit 0")
        first = self.local_ci()
        pid = int((self.out / "pid").read_text())
        self.addCleanup(self.end, pid)
        self.plan("echo second\nexit 1")
        second = self.local_ci()
        self.assertEqual((second["result"], second["exit_status"]),
                         ("failed", 1))
        self.plan("kill -9 $$")
        third = self.local_ci()
        self.assertEqual(
            (third["result"], third["exit_status"], third["signal"]),
            ("failed", None, 9))
        self.assertEqual(len(self.logs()), 3)
        for run, text in ((first, "first\n"), (second, "second\n"),
                          (third, "")):
            log = Path(run["log"]["path"])
            self.assertEqual(log.read_text(), text)
            self.assertEqual(
                run["log"]["sha256"],
                hashlib.sha256(log.read_bytes()).hexdigest())
        self.assertEqual(
            [body.split("\n")[0].rpartition(" ")[2]
             for body in self.comments()[-3:]],
            ["result=passed", "result=failed", "result=failed"])
        self.assertIn(f"- Script: `{SCRIPT}`, ended by signal 9 (SIGKILL)",
                      self.comments()[-1])

    @staticmethod
    def end(pid: int) -> None:
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    def test_the_excerpt_stays_one_block_of_bounded_size(self) -> None:
        code = (
            "import sys\n"
            "for n in range(150): print('line', n)\n"
            "print('\\x1b[31m\\rred\\r')\n"
            "print('`' * 30)\n"
            "print('~~~')\n"
            "print('x' * 100_000)\n"
            "sys.stdout.flush()\n"
            "sys.stdout.buffer.write(b'\\xff no line end')\n"
        )
        self.f.write("noise.py", code)
        self.plan(f"{shlex.quote(sys.executable)} "
                  f"{shlex.quote(str(self.f.root / 'noise.py'))}")
        result = self.local_ci()
        self.assertEqual(result["log"]["lines"], 155)
        body = self.comments()[-1]
        self.assertLess(len(body), 65_536)
        head, fence, block = body.partition("`" * 31 + "text\n")
        self.assertTrue(fence, body[:900])
        self.assertIn("The last 100 of 155 lines of the log:", head)
        self.assertTrue(block.endswith("\n" + "`" * 31))
        shown = block.split("\n")[:-1]
        self.assertEqual(shown[:95], [f"line {n}" for n in range(55, 150)])
        self.assertEqual(shown[95:], [
            "\\x1b[31m\\x0dred", "`" * 30, "~~~", "x" * 400 + " [cut]",
            "\ufffd no line end",
        ])

    def test_each_kind_is_refused_before_anything_runs(self) -> None:
        f = self.f
        with self.subTest(kind="not_waiting"):
            self.seed(self.running())
            self.assertIn(f"no check at {self.head} waits for a runner",
                          self.refused("not_waiting"))
        with self.subTest(kind="check_failed"):
            self.seed(self.waiting(WAITED), self.failed())
            self.assertIn("lint", self.refused("check_failed"))
            self.seed(self.failed())
            self.refused("check_failed", "not_waiting")
        self.seed(self.waiting(WAITED))
        with self.subTest(kind="not_configured"):
            self.configure()
            self.refused("not_configured")
        with self.subTest(kind="script_missing"):
            for script in ("scripts/none", "scripts", "build/settings",
                           "scripts//Check", "scripts/check"):
                self.configure(wait_minutes=5, script=script)
                self.assertIn(script, self.refused("script_missing"))
        self.configure(wait_minutes=5, script=SCRIPT)
        with self.subTest(kind="not_own_pr"):
            f.commit("value = 2\n")
            self.assertIn("implementation branch or HEAD changed",
                          self.refused("not_own_pr"))
            f.git("reset", "--hard", self.head, cwd=f.worktree)
            record = Path(f.git(
                "rev-parse", "--path-format=absolute", "--git-dir",
                cwd=f.worktree)) / "agent-squad-implementation.json"
            text = record.read_text()
            record.write_text(json.dumps({**json.loads(text), "pr": 2}))
            self.assertIn("ownership", self.refused("not_own_pr"))
            record.write_text(text)
        with self.subTest(kind="pr_not_open"):
            model = f.read_model()
            model["prs"]["1"].update(state="closed", merged=False)
            f.save_model(model)
            self.refused("pr_not_open")

    def test_a_path_that_rules_a_run_out_is_named(self) -> None:
        f = self.f
        for name, change, named in (
            ("script", lambda root: (root / SCRIPT).write_text(
                "#!/bin/sh\nexit 0\n"), SCRIPT),
            ("workflow", lambda root: (
                root / ".github/workflows/test.yml").write_text("on: x\n"),
             ".github/workflows/test.yml"),
            ("action", lambda root: (root / "Action.yml").write_text("a\n"),
             "Action.yml"),
            ("excluded", lambda root: (root / "build/settings").write_text(
                "two\n"), "build/settings"),
            ("workflow renamed", lambda root: (
                root / ".github/workflows/test.yml").rename(
                    root / "moved.yml"), ".github/workflows/test.yml"),
            ("excluded renamed", lambda root: (
                root / "build/settings").rename(root / "moved"),
             "build/settings"),
        ):
            with self.subTest(name=name):
                change(f.worktree)
                self.amend(".")
                self.assertIn(named, self.refused("excluded_path"))
                f.git("revert", "--no-edit", "HEAD", cwd=f.worktree)
                self.amend_empty()
        self.assertEqual(self.kinds(), [])
        (f.worktree / SCRIPT).rename(f.worktree / "scripts/moved")
        self.amend(".")
        error = self.refused("excluded_path", "script_missing")
        self.assertIn(f"{SCRIPT};", error)

    def amend_empty(self) -> None:
        f = self.f
        f.git("push", "origin", "HEAD", cwd=f.worktree)
        self.head = f.git("rev-parse", "HEAD", cwd=f.worktree)
        self.seed(self.waiting(WAITED))

    @contextmanager
    def in_process(self) -> Iterator[tuple]:
        """The repository and the forge, for tests that patch either."""
        with patch.dict(os.environ, self.f.env, clear=True):
            repository = load_initialized_repository(self.f.worktree)
            yield repository, make_forge(repository, "implementer")

    def direct(
        self, repository: object, forge: object, **options: bool,
    ) -> dict:
        with local_ci.plain_git(self.f.worktree) as environment:
            return local_ci.pr_local_ci(
                repository, forge, 1, environment, **options)

    def test_a_directory_of_another_origin_is_kept(self) -> None:
        # REV-1 of PR #239.
        f = self.f
        elsewhere = f.root / "elsewhere"
        elsewhere.mkdir()

        def worktree(path: Path) -> Path:
            f.git("worktree", "add", "--detach", str(path))
            return path

        def directory() -> Path:
            self.checkout.mkdir()
            return self.checkout

        def link() -> Path:
            self.checkout.symlink_to(elsewhere)
            return elsewhere

        def kill_a_run() -> None:
            for file in ("started", "go"):
                (self.out / file).unlink(missing_ok=True)
            process = self.start()
            process.kill()
            process.communicate()
            (self.out / "go").touch()
            self.assertTrue(self.checkout.exists())

        def killed_run_with_worktree() -> Path:
            kill_a_run()
            return worktree(self.checkout / "inner")

        def in_place_of_a_killed_run() -> Path:
            # Linux gives the new directory the old one's inode number.
            kill_a_run()
            shutil.rmtree(self.checkout)
            return directory()

        def repository_in_place_of_a_killed_run() -> Path:
            kill_a_run()
            shutil.rmtree(self.checkout)
            f.git("clone", str(f.repo), str(self.checkout))
            return self.checkout

        def put_back_after_another_run() -> Path:
            kill_a_run()
            aside = self.checkout.rename(f.root / "aside")
            self.plan("exit 0")
            self.local_ci()
            return aside.rename(self.checkout)

        self.scratch.mkdir(parents=True)
        for name, make in (
            ("worktree", lambda: worktree(self.checkout)),
            ("worktree below", lambda: worktree(self.checkout / "inner")),
            ("worktree in a killed run's checkout", killed_run_with_worktree),
            ("directory", directory),
            ("directory in a killed run's place", in_place_of_a_killed_run),
            ("repository in a killed run's place",
             repository_in_place_of_a_killed_run),
            ("checkout set aside and put back", put_back_after_another_run),
            ("symbolic link", link),
        ):
            with self.subTest(name=name):
                marker = make() / "unsaved"
                marker.write_text("work\n")
                registered = f.git("worktree", "list", "--porcelain")
                before = len(self.writes())
                self.plan(': > "$OUT/ran"')
                error = self.local_ci(expected=1)["error"]
                self.assertIn("cannot make a new checkout: ", error)
                self.assertIn(str(self.checkout), error)
                self.assertEqual(marker.read_text(), "work\n")
                self.assertEqual(
                    f.git("worktree", "list", "--porcelain"), registered)
                self.assertFalse((self.out / "ran").exists())
                self.assertEqual(len(self.writes()), before)
                # Clear the place for the next case.
                marker.unlink()
                if self.checkout.is_symlink():
                    self.checkout.unlink()
                else:
                    shutil.rmtree(self.checkout)
                f.git("worktree", "prune")
        # An empty directory holds nothing that could be lost.
        self.checkout.mkdir()
        self.assertEqual(self.local_ci()["result"], "passed")
        self.assertFalse(self.checkout.exists())

    def test_a_run_killed_at_any_point_of_its_checkout_is_followed(
        self,
    ) -> None:
        # REV-1 and REV-13 of PR #239: making and removing the checkout.
        # Each case replaces one function in the command's own process.
        begin = ("import os, pathlib, signal\n"
                 "from agent_squad import local_ci\n"
                 "die = lambda: os.kill(os.getpid(), signal.SIGKILL)\n")
        end = ("from agent_squad.cli import main\n"
               "main(['pr', 'local-ci', '--as', 'implementer',"
               " '--pr', '1'])\n")
        git = ("real = local_ci.subprocess.run\n"
               "def run(arguments, **options):\n"
               "    if 'clone' in arguments:\n        {}\n        die()\n"
               "    return real(arguments, **options)\n"
               "local_ci.subprocess.run = run\n")
        rename = ("real, calls = os.rename, []\n"
                  "def rename(source, target):\n"
                  "    calls.append(source)\n"
                  "    if len(calls) == {0} and {1}: die()\n"
                  "    real(source, target)\n"
                  "    if len(calls) == {0}: die()\n"
                  "os.rename = rename\n")
        unlink = ("real = os.unlink\n"
                  "def unlink(path, **options):\n"
                  "    real(path, **options)\n"
                  "    if str(path).endswith(local_ci.MARK_NAME): die()\n"
                  "os.unlink = unlink\n")
        for name, code, at_path in (
            ("Git made only .git",
             git.format("pathlib.Path(arguments[-1], '.git').mkdir("
                        "parents=True)"), False),
            ("clone without a checkout",
             git.format("real(arguments, **options)"), False),
            ("before the move to the path", rename.format(1, True), False),
            ("after the move to the path", rename.format(1, False), True),
            ("before the move from the path", rename.format(2, True), True),
            ("after the move from the path", rename.format(2, False), False),
            ("after the mark was removed", unlink, False),
        ):
            with self.subTest(name=name):
                before = len(self.writes())
                self.plan("exit 0")
                program = self.f.write("die.py", begin + code + end)
                result = self.f.run([sys.executable, program],
                                    cwd=self.f.worktree)
                self.assertEqual(result.returncode, -signal.SIGKILL,
                                 result.stderr)
                [left] = self.checkouts()
                self.assertEqual(left == self.checkout, at_path)
                self.assertTrue(any(left.iterdir()))
                self.assertEqual(len(self.writes()), before)
                self.assertEqual(self.local_ci()["result"], "passed")
                self.assertEqual(self.checkouts(), [])
                self.assertEqual(len(self.writes()), before + 1)

    def checkouts(self) -> list[Path]:
        """The checkout, and one under the name a run moves it to."""
        return sorted(self.scratch.glob("local-ci-checkout*"))

    def test_a_worktree_under_another_spelling_is_kept(self) -> None:
        # REV-12 of PR #239: Git keeps the letter case of a registration.
        f = self.f
        self.scratch.mkdir(parents=True)
        (self.scratch / "case").touch()
        if not (self.scratch / "CASE").exists():
            self.skipTest("this file system respects letter case")
        other = self.scratch / "LOCAL-CI-CHECKOUT/inner"
        add = ("git -C " + shlex.quote(str(f.repo))
               + " worktree add -q --detach " + shlex.quote(str(other)))
        self.plan(add)
        result = self.exit_three()
        self.assertEqual(result["result"], "passed")
        self.assertIn("holds a worktree", result["checkout_left"])
        self.assertIn("LOCAL-CI-CHECKOUT", f.git("worktree", "list"))
        marker = self.checkout / "inner/unsaved"
        marker.write_text("work\n")
        before = len(self.writes())
        self.assertIn("holds a worktree", self.local_ci(expected=1)["error"])
        self.assertEqual(marker.read_text(), "work\n")
        self.assertEqual(len(self.writes()), before)

    def test_a_worktree_is_compared_by_identity(self) -> None:
        # REV-12 of PR #239, on every file system: a link in place of the
        # other spelling, and a path that cannot be compared.
        f = self.f
        alias = f.root / "alias"
        alias.symlink_to(self.checkout)
        with self.in_process() as (repository, forge):
            for name, root, expected in (
                ("at the checkout", alias, "holds a worktree"),
                ("below it", alias / "scripts", "holds a worktree"),
                ("gone from below it", alias / "none/inner",
                 "holds a worktree"),
                ("not comparable", f.root / ("x" * 5000), "too long"),
                ("elsewhere", f.worktree, None),
                ("gone from elsewhere", f.root / "none/inner", None),
            ):
                with self.subTest(name=name):
                    with patch("agent_squad.local_ci.list_worktrees",
                               return_value=(Worktree(root, "", None),)):
                        left = self.direct(
                            repository, forge)["checkout_left"]
                        if expected is None:
                            self.assertIsNone(left)
                            continue
                        self.assertIn(expected, left)
                        self.assertTrue(
                            (self.checkout / SCRIPT).exists())
                        with self.assertRaisesRegex(
                            AgentSquadError, "cannot make a new checkout",
                        ):
                            self.direct(repository, forge)
                        self.assertTrue(
                            (self.checkout / SCRIPT).exists())
                    self.direct(repository, forge)
                    self.assertEqual(self.checkouts(), [])

    def test_a_lock_file_that_the_script_wrote_names_no_path(self) -> None:
        # The mark becomes part of the path that is deleted.
        victim = self.f.root / "victim"
        victim.mkdir()
        (victim / "file").touch()
        up = "/.." * 6 + "/" + str(self.f.root.resolve()).lstrip("/")
        for content in ("x" + up + "/victim", "", "A" * 32, "a" * 33):
            with self.subTest(content=content):
                self.plan(f"printf %s {shlex.quote(content)}"
                          " > ../local-ci.lock")
                self.assertIn("was not made by this command",
                              self.exit_three()["checkout_left"])
                self.assertTrue((victim / "file").exists())
                self.assertTrue((self.checkout / SCRIPT).exists())
                shutil.rmtree(self.checkout)

    def test_a_removal_follows_no_link(self) -> None:
        # REV-1 of PR #239: the mark is there, but outside the checkout.
        self.plan('mv .git "$OUT/moved" && ln -s "$OUT/moved" .git')
        result = self.exit_three()
        self.assertEqual(result["result"], "passed")
        self.assertIn(str(self.checkout), result["checkout_left"])
        self.assertTrue((self.out / "moved/HEAD").exists())
        self.assertTrue((self.out / "moved/agent-squad-local-ci").exists())
        shutil.rmtree(self.checkout)
        # A link beside ``.git`` goes, and what it names stays.
        self.plan('mkdir "$OUT/kept" && : > "$OUT/kept/file"'
                  ' && ln -s "$OUT/kept" linked')
        self.assertIsNone(self.local_ci()["checkout_left"])
        self.assertTrue((self.out / "kept/file").exists())

    def test_a_link_at_the_marked_name_is_reported(self) -> None:
        # Nothing is deleted through it, and a loop is no crash.
        name = 'local-ci-checkout-$(cat ../local-ci.lock)'
        for target in (name, "$OUT"):
            with self.subTest(target=target):
                self.plan(f'ln -s "{target}" "../{name}"')
                result = self.exit_three()
                self.assertEqual(result["result"], "passed")
                self.assertIn("could not be removed",
                              result["checkout_left"])
                self.assertTrue((self.checkout / SCRIPT).exists())
                self.assertTrue(self.out.is_dir())
                [link] = [p for p in self.checkouts() if p.is_symlink()]
                link.unlink()
                self.assertEqual(self.kinds(), [])
                self.plan("exit 0")
                self.assertEqual(self.local_ci()["result"], "passed")
                self.assertEqual(self.checkouts(), [])

    def test_a_worktree_the_script_put_in_place_is_kept(self) -> None:
        # REV-1 of PR #239: the same guard holds after the script ran.
        repo = shlex.quote(str(self.f.repo))
        self.plan(f'git -C {repo} worktree add -q --detach "$PWD/inner"')
        result = self.exit_three()
        self.assertEqual(result["result"], "passed")
        self.assertIn("holds a worktree", result["checkout_left"])
        self.assertTrue((self.checkout / "inner/example.py").exists())

    def test_no_program_of_the_change_runs_before_the_script(self) -> None:
        # REV-2 of PR #239.
        f = self.f
        real = shutil.which("git", path=f.env["PATH"])
        for name in ("tools/git", "git", "hooks/post-checkout"):
            path = f.worktree / name
            path.parent.mkdir(exist_ok=True)
            path.write_text(f'#!/bin/sh\necho {name} >> "$OUT/used"\n'
                            f'case $0 in *git) exec {real} "$@";; esac\n')
            path.chmod(0o755)
        self.amend(".")
        # One more that the change does not hold, in a worktree not clean.
        (f.worktree / "extra").mkdir()
        shutil.copy2(f.worktree / "git", f.worktree / "extra/git")
        # An absolute entry that records what each call of Git is given.
        record = f.root / "record"
        record.mkdir()
        (record / "git").write_text(
            f'#!/bin/sh\n{{ pwd; echo "$@"; env | grep -cE "$TOKENS"; }}'
            f' >> "$OUT/calls"\nexec {real} "$@"\n')
        (record / "git").chmod(0o755)
        f.env["TOKENS"] = "^(" + "|".join(TOKENS) + ")="
        self.plan(f"{real} remote > \"$OUT/remotes\"\n"
                  'echo "$PATH" > "$OUT/path"')
        for first in ("tools", "", "./tools", ".", "extra"):
            with self.subTest(first=first):
                search = os.pathsep.join(
                    (first, str(record), f.env["PATH"]))
                (self.out / "calls").write_text("")
                # Called in the worktree, which holds the same programs.
                with patch.dict(f.env, {
                    "PATH": search, "GIT_CONFIG_COUNT": "1",
                    "GIT_CONFIG_KEY_0": "core.hooksPath",
                    "GIT_CONFIG_VALUE_0": "hooks",
                }):
                    result = self.local_ci()
                self.assertEqual(result["result"], "passed")
                self.assertFalse((self.out / "used").exists())
                self.assertEqual((self.out / "remotes").read_text(), "")
                # The script itself gets the Developer's own search path.
                self.assertEqual((self.out / "path").read_text().strip(),
                                 search)
                lines = (self.out / "calls").read_text().splitlines()
                # Every call that makes the clone or runs in it (REV-24).
                setup = [
                    (call.split()[0], tokens) for place, call, tokens
                    in zip(lines[::3], lines[1::3], lines[2::3])
                    if call.startswith("clone ")
                    or "local-ci-checkout" in place
                ]
                self.assertEqual(setup, [
                    ("clone", "0"), ("config", "0"), ("checkout", "0"),
                    ("config", "0"), ("remote", "0"),
                ], lines)

    def separate_server(self) -> None:
        """Keep the fake Forgejo's own Git calls out of what is counted."""
        server = getattr(self.f, "server", None)
        if server is not None:
            server.server.git_env = dict(self.f.env)

    def test_no_program_of_the_change_runs_in_a_refusal(self) -> None:
        # REV-16 of PR #239: both forms run Git before they refuse.
        f = self.f
        self.separate_server()
        real = shutil.which("git", path=f.env["PATH"])
        for name in ("hooks/reference-transaction", "tools/git"):
            path = f.worktree / name
            path.parent.mkdir()
            path.write_text(f'#!/bin/sh\necho "$0" >> "$OUT/used"\n'
                            f'case $0 in *git) exec {real} "$@";; esac\n')
            path.chmod(0o755)
        # A hook that a setting defines, which Git has since 2.54.
        f.git("config", "hook.one's own.event", "reference-transaction")
        f.git("config", "hook.one's own.command",
              str(f.worktree / "hooks/reference-transaction"))
        (f.worktree / "build/settings").write_text("two\n")
        self.amend(".")
        linked = f.root / "linked"
        linked.symlink_to(f.worktree / "tools")
        program = f.root / "program"
        program.mkdir()
        (program / "git").symlink_to(f.worktree / "tools/git")
        f.git("init", str(f.root / "other"))
        plain = dict(f.env)
        outside = os.path.relpath(Path(real).parent, f.worktree)
        for name, search in (
            ("hooks", ()),
            ("hooks by an outer git -c", ()),
            ("hooks while git config reads another file", ()),
            ("absolute", (f.worktree / "tools",)),
            ("absolute, while GIT_DIR names another repository",
             (f.worktree / "tools",)),
            ("absolute after a relative one that finds Git",
             (outside, f.worktree / "tools")),
            ("through a link", (linked,)),
            ("through a link to the program", (program,)),
            ("through a parent", (f.repo / "build/.."
                                  / f.worktree.relative_to(f.repo)
                                  / "tools",)),
        ):
            for cwd in (f.worktree, f.repo):
                with self.subTest(name=name, cwd=cwd.name):
                    # The fetch then moves a ref, which calls the hook.
                    f.git("commit", "--allow-empty", "-m", "test: advance")
                    f.git("push", str(f.origin), "main")
                    before = len(self.writes())
                    self.plan(': > "$OUT/ran"')
                    # The Git calls above ran the hook of the setting.
                    (self.out / "used").unlink(missing_ok=True)
                    with patch.dict(f.env, {
                        "PATH": os.pathsep.join(
                            (*map(str, search), plain["PATH"])),
                        "GIT_CONFIG_COUNT": "1",
                        "GIT_CONFIG_KEY_0": "core.hooksPath",
                        "GIT_CONFIG_VALUE_0": str(f.worktree / "hooks")
                        if cwd == f.repo else "hooks",
                        **({"GIT_CONFIG_PARAMETERS":
                            f"'core.hooksPath'='{f.worktree}/hooks'"}
                           if "outer" in name else {}),
                        **({"GIT_CONFIG": os.devnull}
                           if "another file" in name else {}),
                        **({"GIT_DIR": str(f.root / "other/.git")}
                           if "GIT_DIR" in name else {}),
                    }):
                        base = ("pr", "local-ci", "--as", "implementer",
                                "--pr", "1")
                        report = f.cli(*base, "--check", cwd=cwd)
                        f.cli(*base, cwd=cwd, expected=4)
                    self.assertEqual(
                        [r["kind"] for r in report["reasons"]],
                        ["excluded_path"])
                    self.assertFalse((self.out / "used").exists())
                    self.assertFalse((self.out / "ran").exists())
                    self.assertEqual(len(self.writes()), before)
                    self.assertEqual(f.git("rev-parse", "origin/main"),
                                     f.git("rev-parse", "main"))

    def test_no_variable_leads_to_the_repository_from_elsewhere(self) -> None:
        # REV-16 of PR #239: the checkouts are looked for around the working
        # directory, so Git must not find the repository in another way.
        f = self.f
        self.separate_server()
        tools = f.worktree / "tools"
        tools.mkdir()
        (tools / "git").write_text(
            '#!/bin/sh\necho x >> "$OUT/used"\nexit 1\n')
        (tools / "git").chmod(0o755)
        outside = f.root / "outside"
        outside.mkdir()
        # REV-22: the command would work on a repository around it, with that
        # one's account.
        if next(local_ci.common_directories(outside), None) is not None:
            self.skipTest("the temporary directory is inside a checkout")
        with patch.dict(f.env, {
            "GIT_DIR": f.git("rev-parse", "--absolute-git-dir",
                             cwd=f.worktree),
            "GIT_WORK_TREE": str(f.worktree),
            "PATH": os.pathsep.join((str(tools), f.env["PATH"])),
        }):
            before = len(self.writes())
            for option in ((), ("--check",)):
                self.assertIn("a non-bare Git worktree is required", f.cli(
                    "pr", "local-ci", "--as", "implementer", "--pr", "1",
                    *option, cwd=outside, expected=1)["error"])
        self.assertFalse((self.out / "used").exists())
        self.assertEqual(len(self.writes()), before)

    def test_a_hook_that_only_the_clone_has_does_not_run(self) -> None:
        # REV-23 of PR #239: Git has such hooks since 2.54.
        include = self.f.root / "include"
        include.write_text('[hook "one"]\n event = post-checkout\n'
                           ' command = echo x >> \\"$OUT/used\\"\n')
        key = "includeIf.gitdir:**/local-ci-checkout*/.git.path"
        self.plan('git config hook.one.command > "$OUT/kept"')
        with patch.dict(self.f.env, {
            "GIT_CONFIG_PARAMETERS": f"'{key}'='{include}'",
        }):
            self.assertEqual(self.local_ci()["result"], "passed")
        self.assertFalse((self.out / "used").exists())
        # The script has the Developer's own settings.
        self.assertIn("echo x", (self.out / "kept").read_text())

    def test_a_search_path_never_means_a_checkout(self) -> None:
        # REV-16 of PR #239, by directory and without a call of Git.
        f = self.f
        outside = f.root / "outside"
        outside.mkdir()
        other = f.root / "other"
        f.git("init", str(other))
        (other / "tools").mkdir()
        bare = f.root / "separate"
        f.git("init", "--separate-git-dir", str(f.root / "git"), str(bare))
        loop = f.root / "loop"
        loop.symlink_to(loop)
        broken = f.root / "broken"
        broken.mkdir()
        (broken / ".git").write_text("gitdir: \0\n")
        pipe = f.root / "pipe"
        pipe.mkdir()
        os.mkfifo(pipe / ".git")
        pointer = f.root / "pointer"
        pointer.mkdir()
        (pointer / ".git").write_text("gitdir: ../metadata\n")
        (f.root / "metadata").mkdir()
        os.mkfifo(f.root / "metadata/commondir")
        # Git follows a link to such a file.
        followed = f.root / "followed"
        followed.mkdir()
        (followed / ".git").symlink_to(bare / ".git")
        programs = []
        for name in ("git", "gh"):
            programs.append(f.root / f"links-{name}")
            programs[-1].mkdir()
            (programs[-1] / name).symlink_to(f.worktree / SCRIPT)
        review = f.repo / ".agent-squad/worktrees/another"
        f.git("worktree", "add", "--detach", str(review))
        external = f.root / "external"
        f.git("worktree", "add", "--detach", str(external))
        run = f.root / "scratch/Local-CI-Checkout/tools"
        with patch.dict(os.environ, f.env, clear=True), patch(
            "subprocess.run", side_effect=AssertionError("a program ran"),
        ):
            for start in (f.repo, f.worktree, f.worktree / "scripts"):
                for entry, kept in (
                    (outside, True), (other / "tools", True), (bare, True),
                    (f.root / "missing", True),
                    (f.worktree, False), (f.worktree / "scripts", False),
                    (f.worktree / "none/yet", False), (review, False),
                    (external, False), (f.repo / "scripts", False),
                    (self.checkout / "tools", False), (run, False),
                    (loop, False), (broken, False), (pipe, False),
                    (pointer, False), (followed, True),
                    *((directory, False) for directory in programs),
                ):
                    with self.subTest(start=start.name, entry=str(entry)), \
                            patch.dict(os.environ, {"PATH": str(entry)}):
                        self.assertEqual(
                            local_ci.search_path(start),
                            str(entry) if kept else os.defpath)
            with self.assertRaisesRegex(AgentSquadError, "Git directory of"):
                local_ci.search_path(broken)

    def test_git_settings_are_added_to_those_that_are_there(self) -> None:
        with patch.dict(os.environ, {
            **self.f.env, "GIT_CONFIG_COUNT": "1",
            "GIT_CONFIG_KEY_0": "user.name", "GIT_CONFIG_VALUE_0": "Someone",
            "GIT_CONFIG_PARAMETERS":
                "'core.hooksPath'='hooks' 'user.email'='some=one'",
            "GIT_CONFIG": os.devnull,
        }, clear=True):
            self.f.git("config", "hook.A b'c!.d.command", "hooks/one")
            with local_ci.plain_git(self.f.worktree) as environment:
                self.assertNotIn("GIT_CONFIG", os.environ)
                self.assertEqual(environment["GIT_CONFIG"], os.devnull)
                for key, value in (("user.name", "Someone"),
                                   ("user.email", "some=one"),
                                   ("core.hooksPath", os.devnull),
                                   ("core.fsmonitor", "false"),
                                   ("hook.A b'c!.d.enabled", "false")):
                    result = subprocess.run(
                        ["git", "config", key], capture_output=True,
                        text=True, shell=False)
                    self.assertEqual(result.stdout.strip(), value)
                self.assertEqual(environment["GIT_CONFIG_COUNT"], "1")
                self.assertNotIn("GIT_CONFIG_KEY_1", environment)
                self.assertEqual(environment["GIT_CONFIG_PARAMETERS"],
                                 "'core.hooksPath'='hooks'"
                                 " 'user.email'='some=one'")
            with patch.dict(os.environ, {"GIT_CONFIG_COUNT": "many"}), \
                    self.assertRaisesRegex(AgentSquadError, "Git's settings"):
                with local_ci.plain_git(self.f.worktree):
                    pass

    def test_only_a_regular_file_is_a_mark(self) -> None:
        # REV-17 of PR #239: a link to the lock file, which has the mark, and
        # a pipe, which nobody writes to.
        for name, make in (
            ("link", lambda path: path.symlink_to("../../local-ci.lock")),
            ("pipe", os.mkfifo), ("directory", os.mkdir),
        ):
            with self.subTest(name=name):
                self.plan("exit 0")
                process = self.start()
                process.kill()
                process.communicate()
                (self.out / "go").touch()
                shutil.rmtree(self.checkout)
                (self.checkout / ".git").mkdir(parents=True)
                make(self.checkout / ".git/agent-squad-local-ci")
                unsaved = self.checkout / "unsaved"
                unsaved.touch()
                self.assertIn("was not made by this command",
                              self.local_ci(expected=1)["error"])
                self.assertTrue(unsaved.exists())
                shutil.rmtree(self.checkout)
                for file in ("started", "go"):
                    (self.out / file).unlink()

    def test_no_template_reaches_the_clone(self) -> None:
        # REV-17 of PR #239: its link would let the mark overwrite a file.
        template = self.f.root / "template"
        template.mkdir()
        other = Path(self.f.write("other", "kept\n"))
        (template / "agent-squad-local-ci").symlink_to(other)
        self.plan('ls .git > "$OUT/git"')
        with patch.dict(self.f.env, GIT_TEMPLATE_DIR=str(template)):
            self.assertEqual(self.local_ci()["result"], "passed")
        self.assertEqual(other.read_text(), "kept\n")
        self.assertIn("agent-squad-local-ci",
                      (self.out / "git").read_text().split())

    def test_a_search_path_never_means_the_current_directory(self) -> None:
        git = shutil.which("git", path=self.f.env["PATH"])
        search = f"/a:{Path(git).parent}"
        for given, expected in (
            ("", os.defpath), ("tools::.", os.defpath),
            (f"tools:{search.replace(':', ':.:')}{os.pathsep}", search),
        ):
            with self.subTest(given=given), patch.dict(
                os.environ, {**self.f.env, "PATH": given}, clear=True,
            ):
                before = dict(os.environ)
                with local_ci.plain_git(self.f.worktree) as environment:
                    self.assertEqual(os.environ["PATH"], expected)
                    self.assertEqual(environment["PATH"], given)
                    self.assertNotIn("GIT_GRAFT_FILE", environment)
                    self.assertEqual(set(TOKENS) & set(environment), set())
                self.assertEqual(dict(os.environ), before)

    def test_a_local_view_of_history_hides_no_change(self) -> None:
        # REV-3 of PR #239: the clone holds neither replacements nor grafts.
        f = self.f
        for name in (SCRIPT, ".github/workflows/test.yml"):
            with self.subTest(name=name, view="replacement"):
                path = f.worktree / name
                path.write_text(path.read_text() + "# changed\n")
                self.amend(".")
                parent = f.git("rev-parse", f"{self.head}^")
                f.git("replace", self.head, parent)
                self.assertEqual(
                    f.git("diff", "--name-only", parent, self.head), "")
                self.assertIn(name, self.refused("excluded_path"))
                f.git("replace", "-d", self.head)
        with self.subTest(view="graft"):
            changed = self.head
            (f.worktree / "example.py").write_text("value = 9\n")
            self.amend(".")
            f.git("commit", "--allow-empty", "-m", "test: move the base")
            f.git("push", "origin", "main")
            tip = f.git("rev-parse", "HEAD")
            grafts = f.repo / ".git/info/grafts"
            grafts.parent.mkdir(exist_ok=True)
            grafts.write_text(f"{tip} {changed}\n")
            if f.git("merge-base", tip, self.head) != changed:
                self.skipTest("this Git reads no grafts")
            self.assertIn(SCRIPT, self.refused("excluded_path"))

    def test_output_after_the_end_changes_no_log(self) -> None:
        # REV-4 of PR #239: a process that the script left keeps its output.
        self.plan("{ n=0; while [ ! -e \"$OUT/go\" ] && [ $n -lt 1200 ]; do"
                  " sleep 0.05; n=$((n + 1)); done\n"
                  '  echo late; : > "$OUT/wrote"; } &\n'
                  "echo in time")
        result = self.local_ci()
        self.assertFalse((self.out / "wrote").exists())
        (self.out / "go").touch()
        self.wait_for(self.out / "wrote")
        log = Path(result["log"]["path"])
        self.assertEqual(log.name.split("-")[2], self.head)
        self.assertEqual(log.read_text(), "in time\n")
        self.assertEqual(result["log"]["lines"], 1)
        self.assertEqual(result["log"]["sha256"],
                         hashlib.sha256(log.read_bytes()).hexdigest())
        self.assertIn(result["log"]["sha256"], self.comments()[-1])
        self.plan("echo another run")
        self.assertNotEqual(self.local_ci()["log"]["path"], str(log))
        self.assertEqual(result["log"]["sha256"],
                         hashlib.sha256(log.read_bytes()).hexdigest())
        self.assertEqual(len(self.logs()), 2)

    def test_an_answer_about_another_pr_starts_and_posts_nothing(
        self,
    ) -> None:
        # REV-6 of PR #239.
        before = len(self.writes())
        with self.in_process() as (repository, forge):
            right = forge.pr(1)
            wrong = replace(right, number=2)
            for name, answers, ran in (
                ("first read", [wrong], False),
                ("second read", [right, wrong], True),
            ):
                with self.subTest(name=name):
                    self.plan(': > "$OUT/ran"')
                    with patch.object(
                        type(forge), "pr", side_effect=answers,
                    ), self.assertRaisesRegex(
                        AgentSquadError, "#2 instead of #1",
                    ):
                        self.direct(repository, forge)
                    self.assertEqual((self.out / "ran").exists(), ran)
        self.assertEqual(len(self.writes()), before)
        self.assertFalse(self.checkout.exists())

    def test_an_answer_with_another_comment_confirms_nothing(self) -> None:
        # REV-7 of PR #239.
        with self.in_process() as (repository, forge):
            send = forge.comment
            for name, change in (("author", {"author": "someone"}),
                                 ("body", {"body": ""})):
                with self.subTest(name=name):
                    before = len(self.writes())
                    logs = len(self.logs())
                    with patch.object(
                        type(forge), "comment",
                        side_effect=lambda *a: replace(send(*a), **change),
                    ), self.assertRaisesRegex(
                        AgentSquadError, "comment may exist.*mismatch",
                    ):
                        self.direct(repository, forge)
                    self.assertEqual(len(self.writes()), before + 1)
                    self.assertEqual(len(self.logs()), logs + 1)

    def test_every_failure_to_remove_the_checkout_is_reported(self) -> None:
        # REV-8 and REV-9 of PR #239, whatever the process may write.
        for error in (RecursionError("maximum recursion depth exceeded"),
                      PermissionError(13, "Permission denied")):
            with self.subTest(error=type(error).__name__), \
                    self.in_process() as (repository, forge):
                before = len(self.writes())
                with patch("agent_squad.local_ci.shutil.rmtree",
                           side_effect=error):
                    result = self.direct(repository, forge)
                    self.assertEqual(result["exit_code"], 3)
                    self.assertIn(str(error), result["checkout_left"])
                    self.assertEqual(len(self.writes()), before + 1)
                    with self.assertRaisesRegex(
                        AgentSquadError, "cannot make a new checkout",
                    ):
                        self.direct(repository, forge)
                    self.assertEqual(len(self.writes()), before + 1)
                self.assertEqual(
                    self.direct(repository, forge)["result"],
                    "passed")

    def test_a_failure_around_the_run_posts_nothing(self) -> None:
        # REV-9 of PR #239.
        before = len(self.writes())
        with self.in_process() as (repository, forge):
            self.plan(': > "$OUT/ran"')
            with patch(
                "agent_squad.local_ci.clone",
                side_effect=AgentSquadError("cannot make a checkout"),
            ), self.assertRaisesRegex(AgentSquadError, "nothing was posted"):
                self.direct(repository, forge)
            self.assertFalse((self.out / "ran").exists())
            self.assertFalse(self.checkout.exists())
            self.assertEqual(self.logs(), [])
            self.plan("echo done")
            with patch.object(
                type(forge), "pr",
                side_effect=[forge.pr(1), AgentSquadError("no answer")],
            ), self.assertRaisesRegex(
                AgentSquadError, "could not be read again.*no answer",
            ):
                self.direct(repository, forge)
        [log] = self.logs()
        self.assertEqual(log.read_text(), "done\n")
        self.assertFalse(self.checkout.exists())
        self.assertEqual(len(self.writes()), before)

    def test_a_name_that_differs_in_case_only_rules_a_run_out(self) -> None:
        # REV-9 of PR #239. The index can hold both names on any system.
        f = self.f
        alias = "scripts/check"
        blob = f.git("rev-parse", f"HEAD:{SCRIPT}", cwd=f.worktree)

        def commit(*change: str) -> None:
            f.git("update-index", *change, cwd=f.worktree)
            f.git("commit", "-m", "test: change the index", cwd=f.worktree)
            self.amend_empty()

        commit("--add", "--cacheinfo", f"100755,{blob},{alias}")
        self.assertIn(alias, self.refused("excluded_path"))
        # Renamed away: the base holds the alias, the head another name.
        f.git("push", "origin", "HEAD:main", cwd=f.worktree)
        self.assertEqual(self.kinds(), [])
        f.git("update-index", "--force-remove", alias, cwd=f.worktree)
        commit("--add", "--cacheinfo", f"100755,{blob},moved")
        self.assertIn(alias, self.refused("excluded_path"))

    def test_a_wait_counts_from_the_limit_on(self) -> None:
        since = local_ci.instant(WAITED)
        with self.in_process() as (repository, forge):
            for seconds, expected in (
                (0, "the longest wait is 0 s"),
                (299.5, "the longest wait is 4 min 59 s"),
                (300, None), (4000, None),
            ):
                with self.subTest(seconds=seconds), patch(
                    "agent_squad.local_ci.time",
                    FakeClock(wall=since + seconds),
                ):
                    result = self.direct(repository, forge, check=True)
                    self.assertEqual(result["eligible"], expected is None)
                    if expected is not None:
                        [reason] = result["reasons"]
                        self.assertEqual(reason["kind"], "not_waiting")
                        self.assertIn("for 5 min; " + expected,
                                      reason["message"])

    def test_unavailable_checks_show_no_wait(self) -> None:
        self.f.settings(checks_denied=["developer"])
        self.assertIn("unavailable", self.refused("not_waiting"))

    def test_nothing_is_posted_when_the_pr_changed_meanwhile(self) -> None:
        f = self.f
        before = len(self.writes())
        worktree = shlex.quote(str(f.worktree))
        self.plan(f"git -C {worktree} commit -q --allow-empty -m 'test: x'"
                  f" && git -C {worktree} push -q origin HEAD")
        error = self.local_ci(expected=4)["error"]
        head = f.git("rev-parse", "HEAD", cwd=f.worktree)
        self.assertNotEqual(head, self.head)
        self.assertIn("nothing was posted: the head of pull request #1"
                      f" changed from {self.head} to {head}", error)
        self.assertIn(str(self.logs()[0]), error)
        self.head = head
        self.seed(self.waiting(WAITED))
        close = (
            "import json, sys\npath = sys.argv[1]\n"
            "model = json.load(open(path))\n"
            "model['prs']['1']['state'] = 'closed'\n"
            "json.dump(model, open(path, 'w'))\n"
        )
        self.plan(" ".join(map(shlex.quote, (
            sys.executable, f.write("close.py", close), str(f.model_path)))))
        self.assertIn("pull request #1 is no longer open",
                      self.local_ci(expected=4)["error"])
        self.assertEqual(len(self.writes()), before)
        self.assertFalse(self.checkout.exists())

    def test_a_script_that_cannot_start_has_no_result(self) -> None:
        self.configure(wait_minutes=5, script="scripts/no-interpreter")
        before = len(self.writes())
        error = self.local_ci(expected=1)["error"]
        self.assertIn("scripts/no-interpreter could not be started", error)
        self.assertIn("nothing was posted", error)
        self.assertEqual(len(self.writes()), before)
        self.assertEqual(self.logs(), [])
        self.assertFalse(self.checkout.exists())

    def test_an_unconfirmed_comment_is_sent_once(self) -> None:
        call, failure = self.comment_call()
        self.f.settings(call_failures={call: failure})
        before = len(self.writes())
        self.plan("echo kept")
        error = self.local_ci(expected=1)["error"]
        self.assertIn("the comment may exist", error)
        self.assertIn("the script passed", error)
        self.assertEqual(len(self.writes()), before + 1)
        [log] = self.logs()
        self.assertEqual(log.read_text(), "kept\n")
        self.assertIn(str(log), error)

    @unittest.skipIf(os.geteuid() == 0, "root removes the locked directory")
    def test_a_checkout_that_stays_is_named_and_the_result_counts(
        self,
    ) -> None:
        self.plan("mkdir locked && : > locked/file && chmod 500 locked")
        self.addCleanup(lambda: [
            path.chmod(0o700) for path in self.scratch.glob("*/locked")])
        result = self.exit_three()
        [left] = self.checkouts()
        locked = left / "locked"
        self.assertIn(str(left), result["checkout_left"])
        self.assertEqual(result["result"], "passed")
        self.assertIn(str(self.checkout), result["checkout_left"])
        self.assertIn("result=passed", self.comments()[-1])
        # The next run does not start over what it cannot remove.
        self.plan(': > "$OUT/ran"')
        before = len(self.writes())
        error = self.local_ci(expected=1)["error"]
        self.assertIn("cannot make a new checkout: ", error)
        self.assertFalse((self.out / "ran").exists())
        self.assertEqual(len(self.writes()), before)
        self.assertEqual(self.checkouts(), [left])
        locked.chmod(0o700)
        self.assertEqual(self.local_ci()["result"], "passed")
        self.assertEqual(self.checkouts(), [])

    def exit_three(self) -> dict:
        result = self.f.run(
            [sys.executable, "-m", "agent_squad", "pr", "local-ci", "--as",
             "implementer", "--pr", "1", "--json"], cwd=self.f.worktree)
        self.assertEqual(result.returncode, 3, result.stderr)
        return json.loads(result.stdout)

    def test_a_second_run_is_refused_while_one_is_going(self) -> None:
        process = self.start()
        marker = self.checkout / "example.py"
        self.assertTrue(marker.exists())
        self.assertEqual(self.kinds(), ["already_running"])
        self.assertIn("already_running", self.local_ci(expected=4)["error"])
        # REV-18 of PR #239: both runs passed the first look at the lock.
        before = len(self.writes())
        with self.in_process() as (repository, forge), patch(
            "agent_squad.local_ci.lock_is_held", return_value=False,
        ), self.assertRaisesRegex(GateError, "already_running"):
            self.direct(repository, forge)
        self.assertEqual(len(self.writes()), before)
        self.assertTrue(marker.exists())
        (self.out / "go").touch()
        output, error = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, error)
        self.assertEqual(json.loads(output)["result"], "passed")
        self.assertEqual(self.kinds(), [])

    def test_a_killed_run_blocks_neither_the_next_nor_the_merge(
        self,
    ) -> None:
        f = self.f
        before = len(self.writes())
        process = self.start()
        process.kill()
        process.communicate()
        (self.out / "go").touch()
        self.assertTrue(self.checkout.exists())
        self.assertEqual(len(self.writes()), before)
        self.assertEqual(self.logs(), [])
        (self.checkout / "stray").write_text("left\n")
        self.assertEqual(self.kinds(), [])
        self.plan('ls > "$OUT/files"')
        self.assertEqual(self.local_ci()["result"], "passed")
        self.assertNotIn("stray", (self.out / "files").read_text())
        self.assertFalse(self.checkout.exists())
        # Without a next run, the cleanup after the merge takes it away.
        for name in ("started", "go"):
            (self.out / name).unlink()
        process = self.start()
        process.kill()
        process.communicate()
        (self.out / "go").touch()
        self.assertTrue(self.checkout.exists())
        f.review("approved")
        merged = f.cli("pr", "merge", "--as", "implementer", "--pr", "1",
                       cwd=f.repo)
        self.assertTrue(merged["merged"])
        self.assertFalse(self.scratch.exists())

    def test_an_interrupted_run_posts_nothing(self) -> None:
        before = len(self.writes())
        process = self.start()
        process.send_signal(signal.SIGINT)
        process.communicate(timeout=60)
        # The interrupt ends the command as it ends any Python program.
        self.assertIn(process.returncode, (130, -signal.SIGINT))
        self.assertEqual(self.logs(), [])
        self.assertEqual(len(self.writes()), before)
        self.assertFalse(self.checkout.exists())
        self.assertEqual(self.kinds(), [])

    def test_git_variables_do_not_lead_back_to_the_repository(self) -> None:
        # As in a Git hook, whose variables name the hook's repository.
        f = self.f
        self.scratch.mkdir(parents=True)
        branch = f.git("symbolic-ref", "HEAD")
        self.plan('git rev-parse --show-toplevel > "$OUT/top"')
        with patch.dict(os.environ, f.env, clear=True):
            repository = load_initialized_repository(f.repo)
            with patch.dict(os.environ, {
                "GIT_DIR": str(f.repo / ".git"),
                "GIT_WORK_TREE": str(f.repo),
                "GIT_INDEX_FILE": str(f.repo / ".git/index"),
            }):
                with local_ci.plain_git(f.worktree) as environment:
                    lock = local_ci.take_lock(self.scratch)
                    self.addCleanup(os.close, lock)
                    local_ci.clone(
                        local_ci.Checkout(
                            self.checkout, repository.primary, lock),
                        self.head)
                    run = local_ci.run_script(
                        SCRIPT, self.checkout, self.head, environment)
        self.assertEqual(run.status, 0, run.log.read_text())
        self.assertEqual((self.out / "top").read_text().strip(),
                         str(self.checkout.resolve()))
        self.assertEqual(f.git("symbolic-ref", "HEAD"), branch)

    def test_plain_text_names_the_result_and_each_reason(self) -> None:
        def text(*args: str) -> str:
            result = self.f.run(
                [sys.executable, "-m", "agent_squad", "pr", "local-ci",
                 "--as", "implementer", "--pr", "1", *args],
                cwd=self.f.worktree)
            self.assertEqual(result.returncode, 0, result.stderr)
            return result.stdout

        self.assertEqual(text("--check"),
                         f"A local CI run at {self.head} is possible.\n")
        shown = text()
        [log] = self.logs()
        comment = self.f.read_model()["prs"]["1"]["conversation"][-1]["id"]
        self.assertEqual(shown, f"Local CI passed at {self.head}: comment"
                                f" {comment}, log {log}\n")
        self.seed(self.running())
        self.assertEqual(
            text("--check"),
            f"A local CI run at {self.head} is not possible:\n- not_waiting:"
            f" no check at {self.head} waits for a runner\n")

    def post(self, body: str, author: str = "developer") -> int:
        """Write a conversation comment straight into the fake's model."""
        model = self.f.read_model()
        rows = model["prs"]["1"].setdefault("conversation", [])
        number = 9000 + len(rows)
        rows.append({
            "id": number, "body": body, "user": {"login": author},
            "created_at": f"2026-12-20T10:00:{len(rows):02}Z",
        })
        self.f.save_model(model)
        return number

    def test_status_reports_the_newest_result_and_nothing_else_changes(
        self,
    ) -> None:
        f = self.f
        f.review("approved")
        f.decision(merge_instruction="record", body="")
        self.configure()
        self.assertIsNone(f.status()["local_ci"])
        self.configure(wait_minutes=7, script=SCRIPT)
        empty = {"wait_minutes": 7, "script": SCRIPT, "result": None}
        baseline = f.status()
        self.assertEqual(baseline["local_ci"], empty)
        self.assertEqual(baseline["next_action"], "merge")
        line = "AGENT_SQUAD/0.5.0 LOCAL_CI head={} result={}"
        other = self.post(line.format("a" * 40, "passed"))
        malformed = [
            self.post(line.format(self.head, "green")),
            self.post(line.format(self.head[:7], "passed")),
            self.post(line.format(self.head, "passed") + " x"),
        ]
        foreign = self.post(line.format(self.head, "passed"), "reviewer")
        state = f.status()
        self.assertEqual(state["local_ci"], empty)
        found = {(d["kind"], d["id"]) for d in state["diagnostics"]}
        self.assertEqual(
            found, {("malformed", n) for n in malformed}
            | {("unauthorized", foreign)})
        self.assertNotIn(other, {n for _, n in found})
        for result in ("failed", "passed"):
            number = self.post(line.format(self.head, result) + "\n\ntext")
            state = f.status()
            self.assertEqual(
                {key: value for key, value in
                 state["local_ci"]["result"].items() if key != "created_at"},
                {"id": number, "result": result})
            self.assertTrue(state["local_ci"]["result"]["created_at"])
            for key in baseline:
                if key not in ("local_ci", "diagnostics"):
                    self.assertEqual(state[key], baseline[key], key)
        # A new head has no result yet.
        f.push("value = 5\n")
        self.assertIsNone(f.status()["local_ci"]["result"])

    def test_a_real_run_is_the_result_status_reports(self) -> None:
        self.plan("exit 1")
        comment = self.local_ci()["comment"]
        self.assertEqual(self.f.status()["local_ci"]["result"],
                         {**comment, "result": "failed"})


class GitHubLocalCITests(LocalCIContract, unittest.TestCase):
    def waiting(self, since: str) -> dict:
        return {**check_run("test", None, status="queued"),
                "started_at": since}

    def running(self) -> dict:
        return check_run("test", None, status="in_progress")

    def failed(self) -> dict:
        return check_run("lint", "failure")

    def seed(self, *rows: dict, sha: str | None = None) -> None:
        model = self.f.read_model()
        model.setdefault("checks", {})[sha or self.head] = {
            "check_runs": list(rows)}
        self.f.save_model(model)

    def comment_call(self) -> tuple[str, object]:
        return ("POST /repos/MagiLand/trial/issues/1/comments",
                "gh: HTTP 502")

    def test_a_pending_commit_status_waits_for_no_runner(self) -> None:
        model = self.f.read_model()
        model["checks"][self.head] = {
            "statuses": [commit_status("ci/other", "pending")]}
        self.f.save_model(model)
        self.refused("not_waiting")


class ForgejoLocalCITests(LocalCIContract, unittest.TestCase):
    fixture = ForgejoFixture

    def waiting(self, since: str) -> dict:
        return {**forgejo_status("Tests / unit (pull_request)", "pending"),
                "description": "Waiting to run", "created_at": since}

    def running(self) -> dict:
        return {**self.waiting(WAITED), "description": "Has started running"}

    def failed(self) -> dict:
        return forgejo_status("Tests / lint (pull_request)", "failure")

    def seed(self, *rows: dict, sha: str | None = None) -> None:
        model = self.f.read_model()
        model.setdefault("checks", {})[sha or self.head] = list(rows)
        self.f.save_model(model)

    def comment_call(self) -> tuple[str, object]:
        return "POST /repos/MagiLand/trial/issues/1/comments", "drop"


if __name__ == "__main__":
    unittest.main()
