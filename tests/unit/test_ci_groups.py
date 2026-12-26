"""Keep the CI layout: the suite in four parts, and lint, on every run."""

import re
import unittest

from tests._support import PROJECT_ROOT

WORKFLOW = PROJECT_ROOT / ".github/workflows/test.yml"
# CI and make venv install this exact version, so a new release cannot
# fail CI without a commit.
PYCODESTYLE = "pycodestyle==2.15.0"
# The lines before the jobs, without the cron line, which has its own guard.
HEADER = """\
name: Tests
on:
  pull_request:
  schedule:
  workflow_dispatch:
permissions:
  contents: read
concurrency:
  group: tests-${{ github.event.pull_request.number || github.run_id }}
  cancel-in-progress: true
"""
MACOS_CONDITION = (
    "    if: github.event_name == 'schedule' || "
    "github.event_name == 'workflow_dispatch'\n")
PARTS = """\
    strategy:
      fail-fast: false
      matrix:
        part: [1, 2, 3, 4]
    steps:
      - uses: actions/checkout@v7
      - uses: actions/setup-python@v7
        with:
          python-version: '{python}'
      - run: python -m pip install 'setuptools>=77' .
      - run: python scripts/run-test-files --part ${{{{ matrix.part }}}}/4
"""
JOBS = {
    "test": """\
    runs-on: ubuntu-26.04
    timeout-minutes: 10
""" + PARTS.format(python="3.11"),
    # The commit subject check compares with origin/main, so lint fetches
    # the whole history.
    "lint": f"""\
    runs-on: ubuntu-26.04
    timeout-minutes: 10
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0
      - uses: actions/setup-python@v7
        with:
          python-version: '3.11'
      - run: python -m pip install '{PYCODESTYLE}'
      - run: make lint
""",
    "macos": MACOS_CONDITION + """\
    runs-on: macos-latest
    timeout-minutes: 15
""" + PARTS.format(python="3.12"),
}


def significant(text: str) -> list[str]:
    """The lines that are neither blank nor a whole-line comment."""
    return [line for line in text.splitlines()
            if line.strip() and not line.lstrip().startswith("#")]


class CILayoutTests(unittest.TestCase):
    def test_workflow_runs_four_parts_and_lint_with_the_event_policy(
        self,
    ) -> None:
        self.assert_workflow_layout(WORKFLOW.read_text(encoding="utf-8"))

    def test_layout_guard_accepts_comments_and_blank_lines(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        for place in ("jobs:\n", "  test:\n", "    strategy:\n", "on:\n"):
            with self.subTest(after=place):
                self.assertIn(place, workflow)
                self.assert_workflow_layout(workflow.replace(
                    place, place + "\n    # A note.\n"))

    def test_layout_guard_rejects_other_layouts(self) -> None:
        workflow = WORKFLOW.read_text(encoding="utf-8")
        test, lint, macos = (
            re.search(rf"(?ms)^  {name}:\n.*?(?=^  \S|\Z)", workflow)[0]
            for name in ("test", "lint", "macos"))
        concurrency = re.search(
            r"(?m)^concurrency:\n(?:  .*\n)+", workflow)[0]
        group = re.search(r"(?m)^  group: .*\n", concurrency)[0]
        install = f"      - run: python -m pip install '{PYCODESTYLE}'\n"

        def edited(block: str, old: str, new: str) -> str:
            self.assertIn(old, block)
            return workflow.replace(block, block.replace(old, new, 1))

        def conditional(block: str) -> str:
            return edited(block, "    runs-on:",
                          "    if: github.event_name == 'schedule'\n"
                          "    runs-on:")

        rejected = {
            "push trigger": edited(
                workflow, "  pull_request:\n",
                "  pull_request:\n  push:\n    branches: [main]\n"),
            "no pull request trigger": edited(
                workflow, "  pull_request:\n", ""),
            "filtered pull request trigger": edited(
                workflow, "  pull_request:\n",
                "  pull_request:\n    paths-ignore: ['**.md']\n"),
            "no schedule": edited(
                workflow, "  schedule:\n    - cron: '17 5 * * 1'\n", ""),
            "daily schedule": edited(workflow, "17 5 * * 1", "17 5 * * *"),
            "no manual trigger": edited(
                workflow, "  workflow_dispatch:\n", ""),
            "manual trigger with an input": edited(
                workflow, "  workflow_dispatch:\n",
                "  workflow_dispatch:\n    inputs:\n      part:\n"),
            "no permissions": edited(
                workflow, "permissions:\n  contents: read\n", ""),
            "wider permissions": edited(
                workflow, "  contents: read\n",
                "  contents: read\n  checks: write\n"),
            "no concurrency": edited(workflow, concurrency, ""),
            "one group for every run": edited(
                concurrency, group, "  group: tests\n"),
            "one group for each ref": edited(
                concurrency, group, "  group: tests-${{ github.ref }}\n"),
            "older pull request run goes on": edited(
                concurrency, "  cancel-in-progress: true\n", ""),
            "missing part": edited(test, "[1, 2, 3, 4]", "[1, 2, 3]"),
            "part twice": edited(test, "[1, 2, 3, 4]", "[1, 2, 3, 3]"),
            "extra part": edited(test, "[1, 2, 3, 4]", "[1, 2, 3, 4, 4]"),
            "excluded part": edited(
                test, "        part: [1, 2, 3, 4]\n",
                "        part: [1, 2, 3, 4]\n"
                "        exclude: [{part: 4}]\n"),
            "other number of parts": edited(test, "}}/4", "}}/5"),
            "fixed part": edited(test, "${{ matrix.part }}", "1"),
            "parts that stop each other": edited(
                test, "      fail-fast: false\n", ""),
            "conditional test job": conditional(test),
            "conditional test step": edited(
                test, "      - run: python scripts",
                "      - if: github.event_name == 'schedule'\n"
                "        run: python scripts"),
            "test job that may fail": edited(
                test, "    strategy:\n",
                "    continue-on-error: true\n    strategy:\n"),
            "no test job": edited(workflow, test, ""),
            "other test time limit": edited(
                test, "timeout-minutes: 10", "timeout-minutes: 20"),
            "macos without its condition": edited(
                macos, MACOS_CONDITION, ""),
            "macos on the schedule only": edited(
                macos, " || github.event_name == 'workflow_dispatch'", ""),
            "macos on pull requests": edited(
                macos, "github.event_name == 'schedule'",
                "github.event_name == 'pull_request'"),
            "macos with a missing part": edited(
                macos, "[1, 2, 3, 4]", "[1, 2, 4]"),
            "no macos job": edited(workflow, macos, ""),
            "unknown extra job": workflow + lint.replace(
                "  lint:", "  format:", 1),
            "second lint job": workflow + lint,
            "unpinned install": edited(
                lint, install,
                "      - run: python -m pip install pycodestyle\n"),
            "other pinned version": edited(
                lint, PYCODESTYLE, "pycodestyle==2.14.0"),
            "no install": edited(lint, install, ""),
            "conditional lint job": conditional(lint),
            "no make lint": edited(lint, "      - run: make lint\n", ""),
            "shallow lint checkout": edited(
                lint, "          fetch-depth: 0\n", ""),
        }
        for label, text in rejected.items():
            with self.subTest(rejected=label):
                self.assertNotEqual(text, workflow)
                with self.assertRaises(AssertionError):
                    self.assert_workflow_layout(text)

    def test_make_venv_installs_the_ci_pycodestyle_pin(self) -> None:
        makefile = (PROJECT_ROOT / "Makefile").read_text(encoding="utf-8")
        self.assertIn(f"'{PYCODESTYLE}'", makefile.split("\nvenv:\n", 1)[1])

    def assert_workflow_layout(self, workflow: str) -> None:
        # Rather than parse YAML or GitHub expressions, accept one explicit
        # form of the header and of each job, apart from comments and blank
        # lines. Any other key, condition, or step fails.
        # No subTest here: it records a failure instead of raising it, and
        # the rejected layouts above must raise.
        header, jobs_text = workflow.split("\njobs:\n", 1)
        self.assert_one_weekly_schedule(workflow)
        self.assertEqual(
            [line for line in significant(header)
             if not line.startswith("    - cron: ")],
            HEADER.splitlines())
        blocks = re.split(r"^  ([\w-]+):\n", jobs_text, flags=re.MULTILINE)
        self.assertEqual(significant(blocks[0]), [])
        self.assertEqual(sorted(blocks[1::2]), sorted(JOBS))
        for name, block in zip(blocks[1::2], blocks[2::2]):
            self.assertEqual(
                significant(block), JOBS[name].splitlines(), name)

    def assert_one_weekly_schedule(self, workflow: str) -> None:
        # The scheduled run only catches changes outside the repository
        # (runner image, setuptools, Python patch), so once a week suffices.
        # Rather than count YAML entry forms, accept one explicit form: one
        # schedule key whose block, up to the next key indented by at most
        # two spaces, holds only blank lines, comments, and one cron line.
        self.assertEqual(
            len(re.findall(r"""\bschedule['"]?[ \t]*:""", workflow)), 1,
            "Expected one schedule key")
        schedule = re.search(
            r"(?m)^  schedule:\n((?:(?! {0,2}[^\s#-]).*\n)*)", workflow)
        self.assertIsNotNone(schedule, "Expected a schedule trigger")
        lines = [line for line in schedule[1].splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(len(lines), 1, "Expected one schedule entry line")
        cron = re.fullmatch(r"    - cron: '([^']*)'", lines[0])
        self.assertIsNotNone(cron, "Expected a one-line single-quoted cron")
        fields = cron[1].split()
        self.assertEqual(len(fields), 5, "Expected five cron fields")
        self.assertEqual(fields[2:4], ["*", "*"],
                         "Day-of-month and month must be '*'")
        self.assertRegex(fields[4], r"^(?:[0-6]|SUN|MON|TUE|WED|THU|FRI|SAT)$",
                         "Day-of-week must name a single day")

    def test_schedule_guard_accepts_only_one_single_day_entry(self) -> None:
        weekly = "    - cron: '17 5 * * 1'\n"
        daily = "    - cron: '17 5 * * *'\n"
        comment = "  # second schedule\n"
        accepted = {
            "numeric weekday": [weekly],
            "named weekday": ["    - cron: '17 5 * * MON'\n"],
            "blank line before the entry": ["\n", weekly],
            "comment before the entry": [comment, weekly],
            "blank line after the entry": [weekly, "\n"],
            "whitespace line after the entry": [weekly, "   \n"],
            "unindented comment after the entry": [weekly, "# note\n"],
            "commented-out second entry": [weekly, "    # " + daily[4:]],
        }
        rejected = {
            "daily": [daily],
            "no entry": [],
            "adjacent second entry": [weekly, daily],
            "second entry after a blank line": [weekly, "\n", daily],
            "second entry after a whitespace line": [weekly, "   \n", daily],
            "second entry after a comment": [weekly, comment, daily],
            "second entry indented two spaces": [
                weekly, "  - cron: '17 5 * * *'\n"],
            "second entry indented with a tab": [
                weekly, "\t- cron: '17 5 * * *'\n"],
            "second entry with a bare dash": [
                weekly, "    -\n", "      cron: '17 5 * * *'\n"],
            "second entry as an alias": [
                "    - &weekly {cron: '17 5 * * 1'}\n", "    - *weekly\n"],
            "second schedule key": [weekly, "  schedule:\n", daily],
            "second schedule key in flow style": [
                weekly, "on: {schedule: [{cron: '17 5 * * *'}]}\n"],
            "flow sequence": [
                "    [{cron: '17 5 * * 1'}, {cron: '17 5 * * *'}]\n"],
            "weekly entry with a bare dash": [
                "    -\n", "      cron: '17 5 * * 1'\n"],
            "entry indented two spaces": ["  - cron: '17 5 * * 1'\n"],
            "double-quoted entry": ["    - cron: \"17 5 * * 1\"\n"],
            "four fields": ["    - cron: '17 5 * 1'\n"],
            "six fields": ["    - cron: '17 5 * * 1 1'\n"],
            "restricted day of month": ["    - cron: '17 5 1 * 1'\n"],
            "restricted month": ["    - cron: '17 5 * 1 1'\n"],
            "weekday range": ["    - cron: '17 5 * * 1-5'\n"],
            "weekday list": ["    - cron: '17 5 * * 1,4'\n"],
            "weekday step": ["    - cron: '17 5 * * */2'\n"],
        }

        def workflow(lines: list[str]) -> str:
            return ("on:\n  pull_request:\n  schedule:\n"
                    + "".join(lines) + "permissions:\n  contents: read\n")

        for label, lines in accepted.items():
            with self.subTest(accepted=label):
                self.assert_one_weekly_schedule(workflow(lines))
        for label, lines in rejected.items():
            with self.subTest(rejected=label):
                with self.assertRaises(AssertionError):
                    self.assert_one_weekly_schedule(workflow(lines))
