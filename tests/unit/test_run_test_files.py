"""Run the per-file test runner against fixture test files."""

import contextlib
import errno
import importlib.machinery
import importlib.util
import io
import os
from pathlib import Path
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
from types import ModuleType
import unittest
from unittest import mock

from tests._support import PROJECT_ROOT

RUNNER = "scripts/run-test-files"
# A bound after which a test fails instead of hanging. The tests never wait
# a fixed time: they coordinate with their fixtures through files and a FIFO.
DEADLINE = 120.0
FILE_LINE = re.compile(r"^(tests/\S+\.py: .*)$", re.MULTILINE)
SECONDS = re.compile(r" in \d+\.\d{3}s")
# The line above each captured stream of a failed file.
STREAM_HEADER = re.compile(
    r"^#{20} Standard (output|error) of (\S+) #{20}$", re.MULTILINE)
STATE_DIRECTORIES = ("ran", "running", "started", "most", "finished")

# Every fixture module records that it ran. hold() keeps a test running until
# `peers` fixture tests run at once, or until every fixture file has started,
# and records the most fixture tests it saw running at once.
FIXTURE_HEADER = '''\
import os
from pathlib import Path
import time
import unittest

STATE = Path(os.environ["RUNNER_FIXTURE_STATE"])
(STATE / "ran" / __name__).touch()


def hold(peers, files):
    running = STATE / "running" / __name__
    running.touch()
    (STATE / "started" / __name__).touch()
    most = 0
    deadline = time.monotonic() + 60
    try:
        while True:
            now = len(list(running.parent.iterdir()))
            most = max(most, now)
            if (now >= peers
                    or len(list((STATE / "started").iterdir())) >= files):
                break
            if time.monotonic() > deadline:
                raise AssertionError("no other fixture test started")
            time.sleep(0.01)
    finally:
        running.unlink()
        (STATE / "most" / __name__).write_text(str(most))
'''


# A whole unittest report of five tests, one skipped, that a fixture test
# can print. The test case is local, so the fixture's loader never finds it.
NESTED_REPORT = '''
import atexit
import io
import sys


def nested_report():
    class Nested(unittest.TestCase):
        def test_a(self):
            pass

        def test_b(self):
            pass

        def test_c(self):
            pass

        def test_d(self):
            pass

        @unittest.skip("nested")
        def test_e(self):
            pass

    stream = io.StringIO()
    unittest.TextTestRunner(stream=stream).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(Nested))
    return stream.getvalue()
'''


def normalized(text: str) -> str:
    return SECONDS.sub(" in Xs", text)


def printed_streams(output: str) -> dict[tuple[str, str], str]:
    """The streams printed for failed files, by path and stream name."""
    parts = STREAM_HEADER.split(output.rsplit(f"{'-' * 70}\nRan ", 1)[0])
    return {(parts[index + 1], parts[index]): parts[index + 2][1:]
            for index in range(1, len(parts), 3)}


def file_lines(output: str) -> list[str]:
    """The per-file lines, sorted, with their seconds replaced."""
    return sorted(normalized(line) for line in FILE_LINE.findall(output))


class RunnerFixture(unittest.TestCase):
    """A checkout of fixture test files with a copy of the runner."""

    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.base = Path(temporary.name).resolve()
        self.root = self.base / "checkout"
        self.state = self.base / "state"
        self.tmp = self.base / "tmp"
        self.elsewhere = self.base / "elsewhere"
        for directory in (self.root / "scripts", self.tmp, self.elsewhere):
            directory.mkdir(parents=True)
        shutil.copyfile(PROJECT_ROOT / RUNNER, self.root / RUNNER)
        (self.root / "tests").mkdir()
        (self.root / "tests/__init__.py").touch()
        self.reset_state()

    def reset_state(self) -> None:
        shutil.rmtree(self.state, ignore_errors=True)
        for name in STATE_DIRECTORIES:
            (self.state / name).mkdir(parents=True)

    def write_module(self, relative: str, *tests: str, top: str = "") -> None:
        """Write a fixture module with one test method per body."""
        path = self.root / relative
        for package in path.relative_to(self.root / "tests").parents:
            directory = self.root / "tests" / package
            directory.mkdir(exist_ok=True)
            (directory / "__init__.py").touch()
        methods = "".join(
            f"    def test_{index}(self):\n"
            + textwrap.indent(body, " " * 8) + "\n"
            for index, body in enumerate(tests))
        path.write_text(
            FIXTURE_HEADER + top + "\n\nclass Fixture(unittest.TestCase):\n"
            + methods, encoding="utf-8")

    def environment(
        self, env: dict[str, str] | None = None, **extra: str,
    ) -> dict[str, str]:
        return {**(os.environ if env is None else env),
                "RUNNER_FIXTURE_STATE": str(self.state),
                # The runner keeps captured output under TMPDIR.
                "TMPDIR": str(self.tmp), **extra}

    def run_files(
        self, *arguments: str, env: dict[str, str] | None = None,
        **extra: str,
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(self.root / RUNNER), *arguments],
            # The script must find its checkout from another cwd.
            cwd=self.elsewhere, env=self.environment(env, **extra),
            text=True, capture_output=True, timeout=DEADLINE, shell=False,
        )

    def ran(self) -> set[str]:
        return {path.name for path in (self.state / "ran").iterdir()}

    def checkout_files(self) -> set[str]:
        return {path.relative_to(self.root).as_posix()
                for path in self.root.rglob("*")
                if path.is_file() and "__pycache__" not in path.parts}

    def assert_summary(self, output: str, ran: str, result: str) -> None:
        lines = output.splitlines()
        self.assertEqual(
            [lines[-4], normalized(lines[-3]), lines[-2], lines[-1]],
            ["-" * 70, ran, "", result], output)


class FileRunnerTests(RunnerFixture):
    def test_all_files_pass_and_the_summary_adds_their_tests(self) -> None:
        self.write_module("tests/test_one.py", "pass")
        self.write_module("tests/test_two.py", "pass", "pass")
        self.write_module("tests/sub/test_three.py", "pass", "pass", "pass")
        # Neither name matches test_*.py, so neither file runs.
        for name in ("tests/helpers.py", "tests/sub/sample_test.py"):
            (self.root / name).write_text(
                "raise AssertionError('imported')\n", encoding="utf-8")
        before = self.checkout_files()

        result = self.run_files()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(file_lines(result.stdout), [
            "tests/sub/test_three.py: Ran 3 tests in Xs, OK",
            "tests/test_one.py: Ran 1 test in Xs, OK",
            "tests/test_two.py: Ran 2 tests in Xs, OK",
        ])
        self.assert_summary(result.stdout, "Ran 6 tests in Xs", "OK")
        self.assertEqual(self.ran(), {
            "tests.test_one", "tests.test_two", "tests.sub.test_three"})
        self.assertIsNone(STREAM_HEADER.search(result.stdout))
        self.assertEqual(self.checkout_files(), before)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_reads_each_files_result_from_its_own_unittest_report(
        self,
    ) -> None:
        # The fixture prints a nested report to standard output, where it
        # follows unittest's own report, and writes one to standard error
        # before unittest's own report.
        self.write_module(
            "tests/test_nested.py",
            "print(nested_report(), end='')",
            "sys.stderr.write(nested_report())",
            "atexit.register(sys.stdout.write, nested_report())",
            top=NESTED_REPORT)
        self.write_module("tests/test_plain.py", "pass")

        result = self.run_files()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(file_lines(result.stdout), [
            "tests/test_nested.py: Ran 3 tests in Xs, OK",
            "tests/test_plain.py: Ran 1 test in Xs, OK",
        ])
        self.assert_summary(result.stdout, "Ran 4 tests in Xs", "OK")
        alone = subprocess.run(
            [sys.executable, "-m", "unittest", "tests/test_nested.py"],
            cwd=self.root, env=self.environment(), text=True,
            capture_output=True, timeout=DEADLINE, shell=False)
        self.assertEqual(alone.stdout.count("Ran 5 tests in "), 2)
        self.assertEqual(alone.stderr.count("Ran 5 tests in "), 1)

    def test_runs_files_of_the_same_name_in_different_folders(self) -> None:
        self.write_module("tests/unit/test_same.py", "pass")
        self.write_module("tests/integration/test_same.py", "pass", "pass")

        result = self.run_files()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(file_lines(result.stdout), [
            "tests/integration/test_same.py: Ran 2 tests in Xs, OK",
            "tests/unit/test_same.py: Ran 1 test in Xs, OK",
        ])
        self.assert_summary(result.stdout, "Ran 3 tests in Xs", "OK")
        self.assertEqual(self.ran(), {
            "tests.unit.test_same", "tests.integration.test_same"})

    def test_prints_only_the_output_of_a_failed_file(self) -> None:
        self.write_module(
            "tests/test_failing.py",
            "print('failing file output')\nself.fail('fixture failure')")
        self.write_module("tests/test_passing.py",
                          "print('passing file output')")
        self.write_module("tests/sub/test_passing.py", "pass")
        before = self.checkout_files()

        result = self.run_files("--jobs", "1")

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.ran(), {
            "tests.test_failing", "tests.test_passing",
            "tests.sub.test_passing"})
        self.assertEqual(file_lines(result.stdout), [
            "tests/sub/test_passing.py: Ran 1 test in Xs, OK",
            "tests/test_failing.py: Ran 1 test in Xs, FAILED (failures=1)",
            "tests/test_passing.py: Ran 1 test in Xs, OK",
        ])
        self.assertEqual(STREAM_HEADER.findall(result.stdout), [
            ("output", "tests/test_failing.py"),
            ("error", "tests/test_failing.py"),
        ])
        alone = subprocess.run(
            [sys.executable, "-m", "unittest", "tests/test_failing.py"],
            cwd=self.root, env=self.environment(), text=True,
            capture_output=True, timeout=DEADLINE, shell=False)
        self.assertEqual(alone.stdout, "failing file output\n")
        self.assertIn("AssertionError: fixture failure", alone.stderr)
        self.assertEqual(
            {key: normalized(text)
             for key, text in printed_streams(result.stdout).items()},
            {("tests/test_failing.py", "output"): alone.stdout,
             ("tests/test_failing.py", "error"): normalized(alone.stderr)})
        self.assertNotIn("passing file output", result.stdout)
        self.assert_summary(
            result.stdout, "Ran 3 tests in Xs",
            "FAILED (1 of 3 files): tests/test_failing.py")
        self.assertEqual(self.checkout_files(), before)
        self.assertEqual(list(self.tmp.iterdir()), [])

    def test_a_file_without_a_unittest_result_fails(self) -> None:
        self.write_module("tests/test_exits.py", "pass", top="os._exit(0)")
        self.write_module(
            "tests/test_crashes.py", "pass",
            top="print('partial output', end='', flush=True)\nos._exit(3)")
        self.write_module("tests/test_passing.py", "pass")

        result = self.run_files()

        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(file_lines(result.stdout), [
            "tests/test_crashes.py: exit status 3 without a unittest result",
            "tests/test_exits.py: exit status 0 without a unittest result",
            "tests/test_passing.py: Ran 1 test in Xs, OK",
        ])
        # The runner ends an unterminated stream with a newline.
        self.assertEqual(printed_streams(result.stdout), {
            ("tests/test_crashes.py", "output"): "partial output\n",
            ("tests/test_crashes.py", "error"): "(empty)\n",
            ("tests/test_exits.py", "output"): "(empty)\n",
            ("tests/test_exits.py", "error"): "(empty)\n",
        })
        self.assert_summary(
            result.stdout, "Ran 1 test in Xs",
            "FAILED (2 of 3 files): tests/test_crashes.py, "
            "tests/test_exits.py")

    def test_skipped_tests_show_in_the_file_line_and_the_summary(
        self,
    ) -> None:
        skip = "self.skipTest('fixture')"
        self.write_module("tests/test_plain.py", "pass")
        self.write_module("tests/test_skip_one.py", "pass", skip)
        self.write_module("tests/test_skip_two.py", skip, skip, "pass")

        result = self.run_files()

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(file_lines(result.stdout), [
            "tests/test_plain.py: Ran 1 test in Xs, OK",
            "tests/test_skip_one.py: Ran 2 tests in Xs, OK (skipped=1)",
            "tests/test_skip_two.py: Ran 3 tests in Xs, OK (skipped=2)",
        ])
        self.assert_summary(
            result.stdout, "Ran 6 tests in Xs", "OK (skipped=3)")

    def test_runs_at_most_the_job_limit_at_once(self) -> None:
        files = 5
        for index in range(files):
            self.write_module(
                f"tests/test_hold_{index}.py",
                f"hold(int(os.environ['RUNNER_FIXTURE_PEERS']), {files})")
        reports = {}
        for jobs in (2, 1):
            with self.subTest(jobs=jobs):
                self.reset_state()
                result = self.run_files(
                    "--jobs", str(jobs), RUNNER_FIXTURE_PEERS=str(jobs))
                self.assertEqual(result.returncode, 0,
                                 result.stdout + result.stderr)
                most = [int(path.read_text(encoding="utf-8"))
                        for path in (self.state / "most").iterdir()]
                self.assertEqual(len(most), files)
                # hold() makes the first tests wait for a peer, so the
                # limit is reached as well as never exceeded.
                self.assertEqual(max(most), jobs, most)
                lines = result.stdout.splitlines()
                reports[jobs] = (file_lines(result.stdout),
                                 normalized("\n".join(lines[-3:])))
        self.assertEqual(reports[1], reports[2])
        self.assertEqual(len(reports[1][0]), files)

    def test_rejects_a_job_limit_that_is_not_a_positive_integer(
        self,
    ) -> None:
        self.write_module("tests/test_one.py", "pass")
        for value in ("0", "-1", "two", "1.5", ""):
            with self.subTest(jobs=value):
                result = self.run_files("--jobs", value)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("argument --jobs", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.ran(), set())

    def test_prepends_checkout_src_to_pythonpath(self) -> None:
        src = self.root / "src"
        external = self.base / "external"
        for directory, value in ((src, "checkout"), (external, "external")):
            directory.mkdir()
            (directory / "runner_fixture.py").write_text(
                f"VALUE = {value!r}\n", encoding="utf-8")
        inherited = os.pathsep.join((str(external), str(self.base / "other")))
        for existing in (None, "", inherited):
            with self.subTest(pythonpath=existing):
                env = dict(os.environ, RUNNER_SENTINEL="preserved")
                env.pop("PYTHONPATH", None)
                if existing is not None:
                    env["PYTHONPATH"] = existing
                expected = str(src)
                if existing:
                    expected += os.pathsep + existing
                self.write_module(
                    "tests/test_environment.py",
                    "import runner_fixture\n"
                    "self.assertEqual(runner_fixture.VALUE, 'checkout')\n"
                    "self.assertEqual(os.environ['PYTHONPATH'], "
                    f"{expected!r})\n"
                    "self.assertEqual(os.environ['RUNNER_SENTINEL'], "
                    "'preserved')")
                result = self.run_files(env=env)
                self.assertEqual(result.returncode, 0,
                                 result.stdout + result.stderr)
                self.assertEqual(file_lines(result.stdout), [
                    "tests/test_environment.py: Ran 1 test in Xs, OK"])

    def test_a_signal_stops_the_running_tests_and_starts_no_more(
        self,
    ) -> None:
        # Each fixture test, and a child it starts, hold a FIFO open for
        # writing. Reading end of file proves that both have ended, and the
        # finished markers that they were stopped rather than waited for.
        body = (
            "import subprocess\n"
            "import sys\n"
            "fifo = os.open(os.environ['RUNNER_FIXTURE_FIFO'], os.O_WRONLY)\n"
            "subprocess.Popen([sys.executable, '-c', "
            "'import pathlib, sys, time; time.sleep(60); "
            "pathlib.Path(sys.argv[1]).touch()', "
            "str(STATE / 'finished' / (__name__ + '.child'))], "
            "pass_fds=(fifo,))\n"
            "os.write(fifo, (__name__ + '\\n').encode())\n"
            "time.sleep(60)\n"
            "(STATE / 'finished' / __name__).touch()")
        self.write_module("tests/test_hold_a.py", body)
        self.write_module("tests/test_hold_b.py", body)
        for signum in (signal.SIGTERM, signal.SIGINT):
            with self.subTest(signal=signum.name):
                self.reset_state()
                fifo = self.state / "fifo"
                os.mkfifo(fifo)
                reader = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)
                self.addCleanup(os.close, reader)
                # Until a fixture writes, this keeps the FIFO from
                # reporting end of file.
                keeper = os.open(fifo, os.O_WRONLY)
                try:
                    runner = subprocess.Popen(
                        [sys.executable, str(self.root / RUNNER),
                         "--jobs", "1"],
                        cwd=self.elsewhere,
                        env=self.environment(RUNNER_FIXTURE_FIFO=str(fifo)),
                        stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                        text=True, shell=False)
                    self.addCleanup(self.stop_runner, runner)
                    readable, _, _ = select.select(
                        [reader], [], [], DEADLINE)
                    self.assertTrue(readable, "No fixture test started")
                    started = os.read(reader, 4096).decode().splitlines()
                finally:
                    os.close(keeper)

                runner.send_signal(signum)
                stdout, stderr = runner.communicate(timeout=DEADLINE)

                self.assertEqual(runner.returncode, -signum, stderr)
                self.assertIn(
                    f"Stopped by {signum.name}; test files stopped: 1, "
                    "not started: 1", stderr)
                self.assertEqual(len(started), 1, started)
                # The runner waits for the test process but not for its
                # child, which ends on its own after the group's SIGTERM.
                rest = b""
                while True:
                    readable, _, _ = select.select(
                        [reader], [], [], DEADLINE)
                    self.assertTrue(
                        readable, "A stopped test process is still running")
                    chunk = os.read(reader, 4096)
                    if not chunk:
                        break
                    rest += chunk
                self.assertEqual(rest, b"", "Another test file started")
                self.assertEqual(
                    list((self.state / "finished").iterdir()), [])
                self.assertNotIn("Ran ", stdout)
                self.assertEqual(list(self.tmp.iterdir()), [])

    def test_fails_when_there_is_no_test_file(self) -> None:
        result = self.run_files()

        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("No test_*.py file under", result.stderr)
        self.assertEqual(result.stdout, "")

    def load_runner(self) -> ModuleType:
        """Import the copied script, which has no .py suffix."""
        loader = importlib.machinery.SourceFileLoader(
            "run_test_files", str(self.root / RUNNER))
        module = importlib.util.module_from_spec(
            importlib.util.spec_from_loader(loader.name, loader))
        loader.exec_module(module)
        return module

    def started(
        self, runner: ModuleType, *arguments: str,
    ) -> tuple[list[str], int]:
        """The files that a run starts, and the most it runs at once."""
        # In-process, a stand-in for Popen sees every start, which a test
        # file cannot: a process may start without having run any code yet.
        live: list[object] = []
        most: list[int] = []
        paths: list[str] = []

        class Process:
            def __init__(self, arguments: list[str], **options) -> None:
                options["stderr"].write(b"Ran 1 test in 0.001s\n\nOK\n")
                paths.append(arguments[-1])
                live.append(self)
                most.append(len(live))
                self.polls, self.returncode, self.pid = 3, None, 0

            def poll(self) -> int | None:
                self.polls -= 1
                if self.polls == 0:
                    self.returncode = 0
                    live.remove(self)
                return self.returncode

        for signum in (signal.SIGINT, signal.SIGTERM):
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))
        with mock.patch.object(runner.subprocess, "Popen", Process), \
                mock.patch.object(runner.time, "sleep"), \
                mock.patch.object(sys, "argv", [RUNNER, *arguments]), \
                contextlib.redirect_stdout(io.StringIO()) as output:
            self.assertEqual(runner.main(), 0, output.getvalue())
        return paths, max(most)

    def test_starts_files_up_to_the_job_limit_and_never_more(self) -> None:
        for index in range(5):
            (self.root / f"tests/test_{index}.py").touch()
        runner = self.load_runner()
        for jobs in (1, 2, 3):
            with self.subTest(jobs=jobs):
                paths, most = self.started(runner, f"--jobs={jobs}")
                self.assertEqual(len(paths), 5)
                self.assertEqual(most, jobs)

    def test_the_parts_divide_the_test_files_of_the_repository(self) -> None:
        every = sorted(
            path.relative_to(PROJECT_ROOT).as_posix()
            for path in (PROJECT_ROOT / "tests").rglob("test_*.py"))
        self.assertGreater(len(every), 8)
        runner = self.load_runner()
        with mock.patch.object(
                runner, "__file__", str(PROJECT_ROOT / RUNNER)):
            for parts in range(1, 9):
                with self.subTest(parts=parts):
                    started = [
                        path for part in range(1, parts + 1)
                        for path in self.started(
                            runner, "--part", f"{part}/{parts}")[0]]
                    # Sorted lists are equal only when no file is missing
                    # and none is in two parts.
                    self.assertEqual(sorted(started), every)

    def test_stopping_tolerates_a_group_whose_leader_has_exited(self) -> None:
        # macOS answers EPERM to killpg when the group holds only its exited,
        # not yet reaped leader.
        runner = self.load_runner()
        process = subprocess.Popen(
            [sys.executable, "-c", "pass"], start_new_session=True)
        refused = PermissionError(errno.EPERM, "Operation not permitted")
        with mock.patch.object(runner.os, "killpg",
                               side_effect=refused) as killpg:
            runner.stop_processes({process: ("tests/test_x.py", Path())})
        killpg.assert_any_call(process.pid, signal.SIGTERM)
        self.assertEqual(process.returncode, 0)

    @staticmethod
    def stop_runner(runner: subprocess.Popen) -> None:
        if runner.poll() is None:
            runner.kill()
            runner.communicate()


class SelectionTests(RunnerFixture):
    """The options --part and --quick, and make check."""

    def write_sized(self, relative: str, padding: int, body: str = "pass",
                    ) -> None:
        self.write_module(relative, body, top="#" * padding)

    def git(self, *args: str) -> None:
        subprocess.run(
            ["git", "-c", "user.name=T", "-c", "user.email=t@example.invalid",
             *args],
            # The user's Git configuration may sign commits or run hooks.
            cwd=self.root, env=self.git_environment(), check=True,
            capture_output=True, shell=False)

    def git_environment(self) -> dict[str, str]:
        return dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull,
                    GIT_CONFIG_NOSYSTEM="1")

    def commit(self, message: str = "test: a commit") -> None:
        self.git("add", "--all")
        self.git("commit", "-q", "-m", message)

    def start_branch(self) -> None:
        """Commit the files and make that commit the branch's base."""
        self.git("init", "-q", "-b", "main")
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")

    def started_in_order(self, *arguments: str) -> list[str]:
        # With one job, each file ends before the next one starts.
        result = self.run_files("--jobs", "1", *arguments,
                                env=self.git_environment())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return [line.partition(":")[0]
                for line in FILE_LINE.findall(result.stdout)]

    def test_files_start_in_order_of_size_largest_first(self) -> None:
        # Neither the paths nor the file names are in the order of size. The
        # two files of 200 have the same size, and their names are not in
        # the order of their paths.
        for relative, padding in (
                ("tests/integration/test_a.py", 100),
                ("tests/integration/test_z.py", 200),
                ("tests/unit/test_b.py", 200),
                ("tests/unit/test_c.py", 0),
                ("tests/unit/test_d.py", 300)):
            self.write_sized(relative, padding)
        ordered = [
            "tests/unit/test_d.py", "tests/integration/test_z.py",
            "tests/unit/test_b.py", "tests/integration/test_a.py",
            "tests/unit/test_c.py"]
        self.start_branch()
        # Every file differs from this base, so --quick selects them all.
        self.git("rm", "-q", "-r", "--cached", "tests")
        self.git("commit", "-q", "-m", "test: remove the files")
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        for arguments, expected in (
                ((), ordered), (("--quick",), ordered),
                (("--part", "1/1"), ordered),
                (("--part", "1/2"), ordered[0::2]),
                (("--part", "2/2"), ordered[1::2]),
                (("--part", "2/3"), ordered[1::3])):
            with self.subTest(arguments=arguments):
                self.assertEqual(self.started_in_order(*arguments), expected)

    def test_quick_selects_unit_files_and_changed_integration_files(
        self,
    ) -> None:
        for name in ("unchanged", "main", "committed", "staged", "unstaged",
                     "deleted", "removed"):
            self.write_module(f"tests/integration/test_{name}.py", "pass")
        self.write_module("tests/unit/test_unit.py", "pass")
        self.start_branch()
        # origin/main moves on and changes a file, which the branch does not.
        self.git("switch", "-q", "-c", "ahead")
        self.write_sized("tests/integration/test_main.py", 1)
        self.commit()
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        self.git("switch", "-q", "main")
        self.assertEqual(self.started_in_order("--quick"),
                         ["tests/unit/test_unit.py"])

        self.write_sized("tests/integration/test_committed.py", 1)
        (self.root / "tests/integration/test_removed.py").unlink()
        self.commit()
        self.write_sized("tests/integration/test_staged.py", 1)
        self.git("add", "--all")
        self.write_sized("tests/integration/test_unstaged.py", 1)
        self.write_module("tests/integration/test_untracked.py", "pass")
        (self.root / "tests/integration/test_deleted.py").unlink()
        # Neither file is a test file under tests/integration/.
        self.write_module("tests/integration/support.py", "pass")
        self.write_module("tests/other/test_elsewhere.py", "pass")

        self.assertEqual(sorted(self.started_in_order("--quick")), [
            "tests/integration/test_committed.py",
            "tests/integration/test_staged.py",
            "tests/integration/test_unstaged.py",
            "tests/integration/test_untracked.py",
            "tests/unit/test_unit.py"])

    def test_quick_runs_nothing_without_a_base_to_compare_with(self) -> None:
        self.write_module("tests/unit/test_unit.py", "pass")
        self.start_branch()
        self.git("switch", "-q", "--orphan", "unrelated")
        self.git("commit", "-q", "--allow-empty", "-m", "test: unrelated")
        self.git("switch", "-q", "main")
        for label, update, message in (
                ("unrelated", ("refs/remotes/origin/main", "unrelated"),
                 "HEAD and origin/main have no merge base"),
                # A local branch of that name is not the remote's branch.
                ("missing", ("-d", "refs/remotes/origin/main"),
                 "no origin/main to compare with")):
            with self.subTest(base=label):
                self.git("update-ref", *update)
                if label == "missing":
                    self.git("branch", "origin/main")
                result = self.run_files("--quick", env=self.git_environment())
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr,
                                 f"run-test-files --quick: {message}\n")
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.ran(), set())

    def test_rejects_a_part_that_is_not_i_of_n(self) -> None:
        self.write_module("tests/unit/test_unit.py", "pass")
        for value in ("0/4", "5/4", "1/0", "0/0", "1", "a/4", "1/a", "1/",
                      "-1/4", "1/4/4", " 1/4", ""):
            with self.subTest(part=value):
                result = self.run_files(f"--part={value}")
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("argument --part", result.stderr)
                self.assertEqual(result.stdout, "")
                self.assertEqual(self.ran(), set())

    def test_rejects_a_part_together_with_quick(self) -> None:
        self.write_module("tests/unit/test_unit.py", "pass")
        self.start_branch()
        for arguments in (("--part", "1/1", "--quick"),
                          ("--quick", "--part", "1/1")):
            with self.subTest(arguments=arguments):
                result = self.run_files(
                    *arguments, env=self.git_environment())
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("not allowed with argument", result.stderr)
                self.assertEqual(self.ran(), set())

    def test_a_selection_without_a_file_fails(self) -> None:
        self.write_module("tests/integration/test_one.py", "pass")
        self.start_branch()
        for arguments in (("--part", "2/2"), ("--quick",)):
            with self.subTest(arguments=arguments):
                result = self.run_files(
                    *arguments, env=self.git_environment())
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertEqual(result.stderr, "No test file is selected\n")
                self.assertEqual(self.ran(), set())

    def make_check(
        self, *arguments: str, failing: str = "none", **extra: str,
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        """Run make check; return its result and the Python commands."""
        shutil.copyfile(PROJECT_ROOT / "Makefile", self.root / "Makefile")
        # The lint steps need the whole repository and pycodestyle, so a
        # stand-in records them. It runs the test runner for real.
        calls = self.base / "calls"
        calls.write_text("", encoding="utf-8")
        python = self.base / "bin/python"
        python.parent.mkdir(exist_ok=True)
        python.write_text(
            "#!/bin/sh\n"
            "printf '%s\\n' \"$*\" >>\"$CHECK_CALLS\"\n"
            "case \"$*\" in\n"
            "  *\"$CHECK_FAILING\"*) exit 1;;\n"
            "  scripts/run-test-files*) exec \"$CHECK_PYTHON\" \"$@\";;\n"
            "esac\n", encoding="utf-8")
        python.chmod(0o755)
        # This test may itself run under make, whose options and variables
        # would reach the make that it starts.
        env = {name: value for name, value in self.environment(
                   self.git_environment(), **extra).items()
               if name not in {"MAKEFLAGS", "MFLAGS", "MAKELEVEL",
                               "GNUMAKEFLAGS", "JOBS", "PYTHON"}}
        result = subprocess.run(
            ["make", "check", f"PYTHON={python}", *arguments],
            cwd=self.root, text=True, capture_output=True, timeout=DEADLINE,
            env={**env, "CHECK_CALLS": str(calls), "CHECK_FAILING": failing,
                 "CHECK_PYTHON": sys.executable},
            shell=False)
        return result, calls.read_text(encoding="utf-8").splitlines()

    def test_make_check_runs_lint_and_then_the_quick_run(self) -> None:
        self.write_module("tests/unit/test_unit.py", "pass")
        self.write_module("tests/integration/test_unchanged.py", "pass")
        self.start_branch()
        result, calls = self.make_check()
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual([call.split()[:2] for call in calls], [
            ["-m", "pycodestyle"], ["scripts/check-commit-subjects"],
            ["-m", "unittest"], ["scripts/run-test-files", "--quick"]])
        self.assertEqual(file_lines(result.stdout), [
            "tests/unit/test_unit.py: Ran 1 test in Xs, OK"])

        for step in ("pycodestyle", "check-commit-subjects", "unittest"):
            with self.subTest(failing=step):
                self.reset_state()
                result, calls = self.make_check(failing=step)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(step, calls[-1])
                self.assertEqual(self.ran(), set())

    def test_make_check_fails_when_a_selected_test_fails(self) -> None:
        self.write_module("tests/unit/test_unit.py", "pass")
        self.start_branch()
        self.write_module("tests/integration/test_new.py", "self.fail()")
        result, _ = self.make_check()
        self.assertNotEqual(result.returncode, 0)
        self.assert_summary(
            result.stdout, "Ran 2 tests in Xs",
            "FAILED (1 of 2 files): tests/integration/test_new.py")

    def test_make_check_passes_the_job_limit_on(self) -> None:
        files = 5
        for index in range(files):
            self.write_module(
                f"tests/unit/test_hold_{index}.py", f"hold(2, {files})")
        self.start_branch()
        result, calls = self.make_check("JOBS=2")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(
            calls[-1], "scripts/run-test-files --quick --jobs 2")
        most = [int(path.read_text(encoding="utf-8"))
                for path in (self.state / "most").iterdir()]
        self.assertEqual((len(most), max(most)), (files, 2))
