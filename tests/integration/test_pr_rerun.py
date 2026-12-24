"""`pr rerun` through both fake forges (#203).

Each test seeds failed jobs in one forge-neutral form, which each fixture
class writes into its fake forge's model: on GitHub a check run, its job,
and its workflow run, the unit; on Forgejo a commit status and its job,
the unit. Waits are tested in process on a virtual clock; a command run
as a process sees jobs that failed long ago or a moment ago.
"""

import contextlib
from datetime import datetime, timedelta, timezone
import io
import json
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from tests._support import ADVICE, FakeClock, add_src_to_path
from tests.forge_support import ForgeFixture, ForgejoFixture

add_src_to_path()

from agent_squad.commands import (  # noqa: E402
    CHECK_POLL_INTERVAL,
    RERUN_CONFIRM_LIMIT,
    RERUN_LIMIT,
    RERUN_WAITS,
    pr_rerun,
)
from agent_squad.cli import main  # noqa: E402
from agent_squad.events import SCHEMA_VERSION  # noqa: E402
from agent_squad.forge import make_forge  # noqa: E402
from agent_squad.forgejo import Forgejo  # noqa: E402
from agent_squad.github import GitHub  # noqa: E402
from agent_squad.initialization import (  # noqa: E402
    AgentSquadError,
    GateError,
    load_initialized_repository,
)

MERGE_COMMIT = "d" * 40
# The end of a failed attempt for the tests on a virtual clock.
ENDED = "2026-12-01T00:00:00Z"
ENDED_AT = datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()


def ago(seconds: int) -> str:
    """A forge timestamp ``seconds`` before now, for a command run as a
    process, which reads the real clock."""
    moment = datetime.now(timezone.utc) - timedelta(seconds=seconds)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def job(
    name: str, *, result: str = "failure", attempt: int = 1,
    ended: str | None = None, group: int = 1, needs: tuple = (),
    running: bool = False,
) -> dict:
    """One Actions job in forge-neutral form.

    Jobs of one ``group`` belong to one workflow run. On GitHub the run is
    the unit, so its jobs share the first job's ``attempt`` and ``ended``,
    and ``running`` leaves the run unfinished; on Forgejo each job is a
    unit, ``needs`` names jobs of its run it needs, and ``running`` is a
    job still running, whose status is pending.
    """
    return {
        "name": name, "result": result, "attempt": attempt,
        "ended": ended or ago(1000), "group": group, "needs": list(needs),
        "running": running,
    }


class RerunMixin:
    fixture = ForgeFixture

    def setUp(self) -> None:
        self.f = self.fixture()
        self.addCleanup(self.f.close)
        self.f.initialize()
        self.head = self.f.candidate()
        self.f.create_pr()

    # Forge-specific: write jobs, name units, find requests.
    def seed(self, jobs: list[dict], sha: str | None = None) -> None:
        raise NotImplementedError

    def unit_of(self, name: str) -> int:
        raise NotImplementedError

    def rerun_requests(self) -> list[tuple[int, str]]:
        """Each rerun request sent, in order: (unit ID, account)."""
        raise NotImplementedError

    def attempt_of(self, name: str) -> int:
        raise NotImplementedError

    def other_status(self, sha: str | None = None) -> None:
        """Add a failed commit status that no Actions job stands behind."""
        raise NotImplementedError

    def refuse(self, name: str, status: int, message: str) -> None:
        """Make the forge refuse the rerun request for ``name``'s unit."""
        raise NotImplementedError

    def drop(self, name: str) -> None:
        """Make the rerun request for ``name``'s unit end without an
        HTTP status."""
        raise NotImplementedError

    def set_url(self, name: str, url: str) -> None:
        """Give ``name``'s failed check another URL."""
        raise NotImplementedError

    def fail_unit_read(self, name: str, message: str) -> None:
        """Make the read of ``name``'s unit fail with 403 and ``message``."""
        raise NotImplementedError

    def unit_of_failed(self, name: str) -> int:
        """The unit of the failed job called ``name``."""
        raise NotImplementedError

    def check_name(self, name: str) -> str:
        """The name of job ``name``'s check as the forge shows it."""
        raise NotImplementedError

    def slow(self, forge, method: str, seconds: float, *,
             after: int = 0) -> None:
        """Make every call of ``forge.<method>`` after the first ``after``
        take ``seconds`` on the virtual clock."""
        original = getattr(forge, method)
        calls = [0]

        def slowed(*args):
            found = original(*args)
            calls[0] += 1
            if calls[0] > after:
                self.clock.now += seconds
            return found

        setattr(forge, method, slowed)

    def rerun(self, *args: str, expected: int = 0,
              cwd: Path | None = None) -> dict:
        return self.f.cli("pr", "rerun", "--as", "implementer", "--pr", "1",
                          *args, expected=expected, cwd=cwd)

    def on_clock(
        self, elapsed: float, *, wait: int | None = None,
        merge_commit: bool = False, on_sleep=None, forge_hook=None,
    ) -> tuple[dict | Exception, FakeClock]:
        """Run the command in process; ``elapsed`` seconds have passed
        since ENDED when it starts. Returns the result or the error."""
        clock = FakeClock(on_sleep, wall=ENDED_AT + elapsed)
        self.clock = clock
        with patch.dict(os.environ, self.f.env, clear=True):
            repository = load_initialized_repository(self.f.repo)
            forge = make_forge(repository, "implementer")
            if forge_hook is not None:
                forge_hook(forge)
            with patch("agent_squad.commands.time", clock):
                try:
                    result = pr_rerun(forge, 1, wait,
                                      merge_commit=merge_commit)
                except AgentSquadError as error:
                    return error, clock
        return result, clock

    def cli_on_clock(
        self, elapsed: float, *args: str, on_sleep=None,
    ) -> tuple[int, str, str]:
        """Run `pr rerun --json` through the command line in process, on
        the virtual clock; returns the exit status, stdout, and stderr."""
        self.clock = FakeClock(on_sleep, wall=ENDED_AT + elapsed)
        out, err = io.StringIO(), io.StringIO()
        with patch.dict(os.environ, self.f.env, clear=True), \
                contextlib.chdir(self.f.worktree), \
                patch("agent_squad.commands.time", self.clock), \
                contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            status = main(["pr", "rerun", "--as", "implementer", "--pr", "1",
                           *args, "--json"])
        return status, out.getvalue(), err.getvalue()

    def on_checks_reads(self, changes: dict):
        """Patch the adapter so that ``changes[n]`` runs just before its
        n-th checks read; each read of a decision reads the checks twice,
        before and after the units' reads."""
        read = self.adapter.checks
        calls = [0]

        def checks(forge, sha):
            calls[0] += 1
            if calls[0] in changes:
                changes[calls[0]]()
            return read(forge, sha)

        return patch.object(self.adapter, "checks", checks)

    def on_second_checks_read(self, change):
        """``change`` runs just before the checks read after the units'
        reads."""
        return self.on_checks_reads({2: change})

    def close_pr(self, *, merged: bool = True) -> None:
        model = self.f.read_model()
        model["prs"]["1"].update(
            state="closed", merged=merged, merge_commit_sha=MERGE_COMMIT,
        )
        self.f.save_model(model)

    # Criterion 1.
    def test_one_failed_check_is_rerun_once_as_the_implementer(self) -> None:
        self.seed([job("unit"), job("lint", result="success")])
        result = self.rerun()
        unit = self.unit_of("unit")
        self.assertEqual(result, {
            "head": self.head,
            "reruns": [{"id": unit, "attempt": 2}],
            "waited_seconds": 0,
        })
        self.assertEqual(self.rerun_requests(), [(unit, "developer")])
        self.assertEqual(self.attempt_of("unit"), 2)

    def test_plain_text_names_the_commit_and_each_unit(self) -> None:
        self.seed([job("unit")])
        result = self.f.run(
            [sys.executable, "-m", "agent_squad", "pr",
             "rerun", "--as", "implementer", "--pr", "1"],
            cwd=self.f.worktree,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout,
            f"Rerun at {self.head}: {self.unit_of('unit')} now at attempt"
            " 2.\n",
        )

    # Criterion 4.
    def test_no_request_unless_the_summary_is_failed(self) -> None:
        for summary, jobs in (
            ("passed", [job("unit", result="success")]),
            ("pending", [job("unit", result="pending")]),
            ("none", []),
        ):
            with self.subTest(summary=summary):
                self.seed(jobs)
                refused = self.rerun(expected=4)["error"]
                self.assertEqual(
                    refused,
                    f"error: no rerun sent: the checks at {self.head} are"
                    f" {summary}, not failed",
                )
        self.seed([job("unit")])
        self.f.settings(checks_denied=["developer"])
        self.assertIn("are unavailable, not failed",
                      self.rerun(expected=4)["error"])
        self.assertEqual(self.rerun_requests(), [])

    def test_no_request_when_a_failed_check_has_no_actions_job(self) -> None:
        self.seed([job("unit")])
        self.other_status()
        refused = self.rerun(expected=4)["error"]
        self.assertTrue(refused.startswith(
            "error: no rerun sent: these failed checks have no Actions job"
            " of this repository and cannot be rerun: ci/external ("
        ), refused)
        self.assertEqual(self.rerun_requests(), [])

    def test_no_request_once_a_unit_had_three_reruns(self) -> None:
        self.seed([job("unit", attempt=4, group=1),
                   job("lint", attempt=1, group=2)])
        refused = self.rerun(expected=4)["error"]
        unit = self.unit_of("unit")
        self.assertTrue(refused.startswith(
            f"error: no rerun sent: the limit of 3 reruns is reached for"
        ), refused)
        self.assertTrue(refused.endswith(f" {unit} (attempt 4)"), refused)
        self.assertEqual(self.rerun_requests(), [])
        self.assertEqual(RERUN_LIMIT, 3)

    def test_refusals_hold_also_with_wait(self) -> None:
        self.seed([job("unit", attempt=4)])
        result, clock = self.on_clock(10_000, wait=300)
        self.assertIsInstance(result, GateError)
        self.assertIn("the limit of 3 reruns", str(result))
        self.assertEqual(clock.sleeps, [])

    # Criterion 6.
    def test_each_wait_ends_on_its_second(self) -> None:
        self.assertEqual(RERUN_WAITS, (60, 300, 900))
        for attempt, wait in zip((1, 2, 3), RERUN_WAITS):
            with self.subTest(attempt=attempt):
                self.seed([job("unit", attempt=attempt, ended=ENDED)])
                refused, _ = self.on_clock(wait - 1)
                self.assertIsInstance(refused, GateError)
                self.assertTrue(str(refused).startswith(
                    "not yet: 1 seconds until every wait after a failed"
                    " attempt has passed: "
                ), str(refused))
                self.assertEqual(self.rerun_requests(), [])
                result, _ = self.on_clock(wait)
                self.assertEqual(result["reruns"], [
                    {"id": self.unit_of("unit"), "attempt": attempt + 1}
                ])
                self.f.save_model({**self.f.read_model(), "calls": []})

    def test_a_recent_failure_exits_four_not_yet(self) -> None:
        self.seed([job("unit", ended=ago(5))])
        refused = self.rerun(expected=4)["error"]
        self.assertTrue(refused.startswith("error: not yet: "), refused)
        self.assertEqual(self.rerun_requests(), [])

    # Criterion 9.
    def test_wait_sends_once_the_wait_has_passed(self) -> None:
        self.seed([job("unit", ended=ENDED)])
        result, clock = self.on_clock(25, wait=300)
        self.assertEqual(result["waited_seconds"], 40)
        self.assertEqual(clock.sleeps, [CHECK_POLL_INTERVAL] * 4)
        self.assertEqual(len(self.rerun_requests()), 1)

    def test_wait_that_elapses_first_exits_with_not_yet(self) -> None:
        self.seed([job("unit", ended=ENDED)])
        refused, clock = self.on_clock(5, wait=25)
        self.assertIsInstance(refused, GateError)
        self.assertTrue(str(refused).startswith("not yet: 30 seconds"),
                        str(refused))
        self.assertEqual(clock.sleeps, [10.0, 10.0, 5.0])
        self.assertEqual(self.rerun_requests(), [])

    def test_wait_ends_at_once_when_the_summary_stops_failing(self) -> None:
        self.seed([job("unit", ended=ENDED)])

        def passed() -> None:
            self.seed([job("unit", result="success", ended=ENDED)])

        refused, clock = self.on_clock(5, wait=300, on_sleep=passed)
        self.assertIsInstance(refused, GateError)
        self.assertIn("are passed, not failed", str(refused))
        self.assertEqual(clock.sleeps, [CHECK_POLL_INTERVAL])
        self.assertEqual(self.rerun_requests(), [])

    def test_wait_ends_at_once_when_the_head_changes(self) -> None:
        self.seed([job("unit", ended=ENDED)])
        refused, clock = self.on_clock(
            5, wait=300, on_sleep=lambda: self.f.push("moved = 1\n"))
        self.assertIsInstance(refused, GateError)
        self.assertIn(f"changed from {self.head} to", str(refused))
        self.assertEqual(clock.sleeps, [CHECK_POLL_INTERVAL])
        self.assertEqual(self.rerun_requests(), [])

    def test_head_changed_after_the_checks_read_sends_nothing(self) -> None:
        self.seed([job("unit")])

        def hook(forge) -> None:
            read = forge.checks

            def checks_then_push(sha: str):
                found = read(sha)
                self.f.push("moved = 1\n")
                return found

            forge.checks = checks_then_push

        refused, _ = self.on_clock(10_000, forge_hook=hook)
        self.assertIsInstance(refused, GateError)
        self.assertIn(f"the head of pull request #1 changed from {self.head}",
                      str(refused))
        self.assertEqual(self.rerun_requests(), [])

    def test_usage_errors_exit_two(self) -> None:
        self.seed([job("unit")])
        for args in (("--as", "implementer", "--wait", "0"),
                     ("--as", "reviewer"), ()):
            with self.subTest(args=args):
                self.f.cli("pr", "rerun", "--pr", "1", *args, expected=2)
        self.assertEqual(self.rerun_requests(), [])

    # Criterion 10.
    def test_merge_commit_reruns_at_the_merge_commit(self) -> None:
        self.seed([job("unit", result="success")])
        self.seed([job("unit")], sha=MERGE_COMMIT)
        self.close_pr()
        result = self.rerun("--merge-commit", cwd=self.f.repo)
        self.assertEqual(result["head"], MERGE_COMMIT)
        self.assertEqual(result["reruns"],
                         [{"id": self.unit_of("unit"), "attempt": 2}])

    def test_merge_commit_of_an_unmerged_pr_is_refused_first(self) -> None:
        self.seed([job("unit")], sha=MERGE_COMMIT)
        self.close_pr(merged=False)
        calls = len(self.f.read_model()["calls"])
        refused = self.rerun("--merge-commit", expected=4, cwd=self.f.repo)
        self.assertEqual(refused["error"],
                         "error: pull request #1 is not merged")
        self.assertEqual(self.check_reads(calls), [])
        self.assertEqual(self.rerun_requests(), [])

    # Criterion 12.
    def test_refused_request_exits_one_and_sends_no_other(self) -> None:
        self.seed([job("unit", group=1), job("lint", group=2)])
        first = min(self.unit_of("unit"), self.unit_of("lint"))
        name = "unit" if first == self.unit_of("unit") else "lint"
        self.refuse(name, 403, "Must have admin rights to Repository.")
        refused = self.rerun(expected=1)["error"]
        self.assertTrue(refused.startswith(
            "error: the forge accepted no rerun request before the request"
            f" for {self.unit_name} {first} failed: "
        ), refused)
        self.assertIn("Must have admin rights to Repository.", refused)
        self.assertEqual([unit for unit, _ in self.rerun_requests()],
                         [first])

    def test_request_without_a_status_exits_one(self) -> None:
        self.seed([job("unit")])
        self.drop("unit")
        refused = self.rerun(expected=1)["error"]
        self.assertIn("a write, failed without an HTTP status", refused)
        self.assertTrue(refused.endswith(ADVICE), refused)
        self.assertEqual(len(self.rerun_requests()), 1)

    def test_a_failed_second_request_names_the_accepted_one(self) -> None:
        self.seed([job("unit", group=1), job("lint", group=2)])
        first, second = sorted((self.unit_of("unit"), self.unit_of("lint")))
        name = "unit" if second == self.unit_of("unit") else "lint"
        self.refuse(name, 403, "refused for the test")
        refused = self.rerun(expected=1)["error"]
        self.assertTrue(refused.startswith(
            "error: the forge accepted 1 rerun request before the request"
            f" for {self.unit_name} {second} failed: "
        ), refused)
        self.assertEqual([unit for unit, _ in self.rerun_requests()],
                         [first, second])

    # Criterion 13.
    # REV-1 of PR #213, a Task amendment of 2026-12-08: through the
    # command line, as the Implementer runs it.
    def test_a_check_that_fails_during_the_wait_sends_nothing(self) -> None:
        self.seed([job("unit", ended=ENDED)])

        def another_fails() -> None:
            self.seed([job("unit", ended=ENDED),
                       job("test", ended=ENDED, group=2)])

        status, out, err = self.cli_on_clock(5, "--wait", "300",
                                             on_sleep=another_fails)
        self.assertEqual(status, 4, err)
        self.assertEqual(out, "")
        self.assertEqual(err, (
            "error: no rerun sent: these checks failed after the command's"
            f" first read: {self.check_name('test')} ({self.unit_name}"
            f" {self.unit_of('test')} at attempt 1)\n"))
        self.assertEqual(self.clock.sleeps, [10.0])
        self.assertEqual(self.rerun_requests(), [])

    def test_a_failure_under_a_judged_name_elsewhere_sends_nothing(
            self) -> None:
        self.seed([job("unit", ended=ENDED)])

        def same_name_elsewhere() -> None:
            # The judged job passes; a job of another run with the same
            # name fails.
            self.seed([job("unit", result="success", ended=ENDED),
                       job("unit", ended=ENDED, group=2)])

        status, _, err = self.cli_on_clock(5, "--wait", "300",
                                           on_sleep=same_name_elsewhere)
        self.assertEqual(status, 4, err)
        self.assertEqual(err, (
            "error: no rerun sent: these checks failed after the command's"
            f" first read: {self.check_name('unit')} ({self.unit_name}"
            f" {self.unit_of_failed('unit')} at attempt 1)\n"))
        self.assertEqual(self.rerun_requests(), [])

    # REV-8 and REV-9 of PR #213: the checks read again after the units'
    # reads refuses at once, with no wait.
    def test_a_check_that_fails_during_the_units_reads_is_named(
            self) -> None:
        self.seed([job("unit", ended=ENDED)])

        def another_fails() -> None:
            self.seed([job("unit", ended=ENDED),
                       job("test", ended=ENDED, group=2)])

        with self.on_second_checks_read(another_fails):
            status, _, err = self.cli_on_clock(10_000, "--wait", "300")
        self.assertEqual(status, 4, err)
        # No unit read matched the new check, so it shows its own URL
        # (REV-11 of PR #213).
        self.assertTrue(err.startswith(
            "error: no rerun sent: these checks failed after the command's"
            f" first read: {self.check_name('test')} ("), err)
        self.assertTrue(err.endswith("/job/11)\n" if self.unit_name
                                     == "workflow run" else "/jobs/0)\n"),
                        err)
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.rerun_requests(), [])

    def test_the_second_read_refuses_a_summary_no_longer_failed(
            self) -> None:
        self.seed([job("unit", ended=ENDED)])

        def passed() -> None:
            self.seed([job("unit", result="success", ended=ENDED)])

        with self.on_second_checks_read(passed):
            status, _, err = self.cli_on_clock(10_000, "--wait", "300")
        self.assertEqual(status, 4, err)
        self.assertEqual(err, f"error: no rerun sent: the checks at"
                         f" {self.head} are passed, not failed\n")
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.rerun_requests(), [])

    def test_the_second_read_refuses_a_moved_head(self) -> None:
        self.seed([job("unit", ended=ENDED)])

        def push_while_another_fails() -> None:
            self.seed([job("unit", ended=ENDED),
                       job("test", ended=ENDED, group=2)])
            self.f.push("moved = 1\n")

        with self.on_second_checks_read(push_while_another_fails):
            status, _, err = self.cli_on_clock(10_000, "--wait", "300")
        self.assertEqual(status, 4, err)
        self.assertIn(f"the head of pull request #1 changed from {self.head}",
                      err)
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.rerun_requests(), [])

    # REV-10 of PR #213: a check that stops failing during the units'
    # reads refuses, and only after every other refusal.
    def assert_refused_at_once(self, status: int, err: str) -> None:
        self.assertEqual(status, 4, err)
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.rerun_requests(), [])

    def test_a_check_that_stops_failing_during_the_units_reads_refuses(
            self) -> None:
        self.seed([job("unit", ended=ENDED), job("lint", group=2)])
        with self.on_second_checks_read(lambda: self.seed([
                job("unit", ended=ENDED),
                job("lint", result="success", group=2)])):
            status, _, err = self.cli_on_clock(10_000, "--wait", "300")
        self.assert_refused_at_once(status, err)
        self.assertEqual(err, (
            "error: no rerun sent: these checks stopped failing while the"
            f" checks were read: {self.check_name('lint')}"
            f" ({self.unit_name} {self.unit_of('lint')} at attempt 1);"
            " read the checks again\n"))

    def test_a_new_failure_is_named_although_another_check_recovers(
            self) -> None:
        # The first decision waits; the second reads a new failure,
        # ``test``, in both of its reads while ``lint`` stops failing.
        a, b = job("unit", ended=ENDED), job("lint", ended=ENDED, group=2)
        c = job("test", ended=ENDED, group=3)
        self.seed([a, b])
        with self.on_checks_reads({
                3: lambda: self.seed([a, b, c]),
                4: lambda: self.seed([
                    a, job("lint", result="success", ended=ENDED, group=2),
                    c])}):
            status, _, err = self.cli_on_clock(30, "--wait", "300")
        self.assertEqual(status, 4, err)
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertEqual(self.rerun_requests(), [])
        self.assertEqual(err, (
            "error: no rerun sent: these checks failed after the command's"
            f" first read: {self.check_name('test')}"
            f" ({self.unit_name} {self.unit_of('test')} at attempt 1)\n"))

    def test_a_check_with_no_job_refuses_although_another_recovers(
            self) -> None:
        self.seed([job("unit", ended=ENDED), job("lint", group=2)])
        self.other_status()

        def lint_recovers() -> None:
            self.seed([job("unit", ended=ENDED),
                       job("lint", result="success", group=2)])
            self.other_status()

        with self.on_second_checks_read(lint_recovers):
            status, _, err = self.cli_on_clock(10_000, "--wait", "300")
        self.assert_refused_at_once(status, err)
        self.assertTrue(err.startswith(
            "error: no rerun sent: these failed checks have no Actions job"
        ), err)

    def test_the_limit_refuses_although_another_check_recovers(
            self) -> None:
        self.seed([job("unit", attempt=4, ended=ENDED),
                   job("lint", group=2)])
        with self.on_second_checks_read(lambda: self.seed([
                job("unit", attempt=4, ended=ENDED),
                job("lint", result="success", group=2)])):
            status, _, err = self.cli_on_clock(10_000, "--wait", "300")
        self.assert_refused_at_once(status, err)
        self.assertIn("the limit of 3 reruns is reached", err)

    # REV-2 of PR #213: a read that ends after a deadline.
    def test_an_eligible_read_that_ends_after_the_wait_sends_nothing(
            self) -> None:
        self.seed([job("unit", ended=ENDED)])
        # The first read leaves 5 seconds; the second, whose two checks
        # reads take 6 seconds each, ends 12 seconds after the 10-second
        # wait. Each read reads the checks twice (REV-7 of PR #213).
        refused, _ = self.on_clock(
            55, wait=10,
            forge_hook=lambda forge: self.slow(forge, "checks", 6, after=2))
        self.assertIsInstance(refused, GateError)
        self.assertTrue(str(refused).startswith("not yet: 5 seconds"),
                        str(refused))
        self.assertEqual(self.rerun_requests(), [])

    def test_a_slow_first_read_still_sends(self) -> None:
        self.seed([job("unit", ended=ENDED)])
        result, _ = self.on_clock(
            1000, wait=10,
            forge_hook=lambda forge: self.slow(forge, "checks", 30))
        self.assertEqual(len(self.rerun_requests()), 1)
        self.assertEqual(result["reruns"][0]["attempt"], 2)

    def test_a_higher_attempt_read_after_the_limit_does_not_count(
            self) -> None:
        self.seed([job("unit", ended=ENDED)])

        def hook(forge) -> None:
            send = forge.rerun
            sent = [False]

            def rerun(unit):
                send(unit)
                sent[0] = True

            forge.rerun = rerun
            read = forge.read_unit

            def read_unit(unit):
                found = read(unit)
                if sent[0]:
                    self.clock.now += RERUN_CONFIRM_LIMIT + 1
                return found

            forge.read_unit = read_unit

        failed, _ = self.on_clock(1000, forge_hook=hook)
        self.assertIsInstance(failed, AgentSquadError)
        self.assertNotIsInstance(failed, GateError)
        self.assertIn("not visible yet after 60 seconds", str(failed))
        self.assertEqual(len(self.rerun_requests()), 1)

    def test_no_confirming_read_starts_after_the_limit(self) -> None:
        self.seed([job("a", ended=ENDED), job("b", ended=ENDED, group=2)])
        starts = []

        def hook(forge) -> None:
            send, read = forge.rerun, forge.read_unit
            sent = []

            def rerun(unit):
                send(unit)
                sent.append(unit)

            def read_unit(unit):
                if len(sent) < 2:
                    return read(unit)
                # Every confirming read takes 25 seconds and still shows
                # the old attempt.
                starts.append(self.clock.now)
                self.clock.now += 25
                return unit

            forge.rerun, forge.read_unit = rerun, read_unit

        failed, clock = self.on_clock(10_000, forge_hook=hook)
        self.assertIsInstance(failed, AgentSquadError)
        self.assertIn("not visible yet after 60 seconds", str(failed))
        first = starts[0]
        self.assertEqual([start - first for start in starts],
                         [0, 25, 52])
        self.assertEqual(clock.sleeps, [2.0])

    # REV-3 of PR #213.
    def test_head_changed_while_the_units_were_read_sends_nothing(
            self) -> None:
        self.seed([job("unit")])

        def hook(forge) -> None:
            read = forge.rerun_unit

            def rerun_unit_then_push(check, sha):
                found = read(check, sha)
                self.f.push("moved = 1\n")
                return found

            forge.rerun_unit = rerun_unit_then_push

        refused, _ = self.on_clock(10_000, forge_hook=hook)
        self.assertIsInstance(refused, GateError)
        self.assertIn(f"the head of pull request #1 changed from {self.head}",
                      str(refused))
        self.assertEqual(self.rerun_requests(), [])

    # REV-5 of PR #213.
    def test_forge_text_in_a_refusal_is_shown_escaped(self) -> None:
        self.seed([job("unit")])
        self.set_url("unit", "https://ci.example/\x1b[31mred")
        refused = self.rerun(expected=4)["error"]
        self.assertIn("\\x1b[31mred", refused)
        self.assertNotIn("\x1b", refused)
        self.assertEqual(self.rerun_requests(), [])

    def test_a_failed_read_is_shown_escaped(self) -> None:
        self.seed([job("unit")])
        self.fail_unit_read("unit", "no \x1b[31mway")
        failed = self.rerun(expected=1)["error"]
        self.assertIn("\\x1b[31mway", failed)
        self.assertNotIn("\x1b", failed)
        self.assertEqual(self.rerun_requests(), [])

    def test_a_refusal_message_is_shown_escaped(self) -> None:
        self.seed([job("unit")])
        self.refuse("unit", 403, "no \x1b[31mway")
        failed = self.rerun(expected=1)["error"]
        self.assertIn("\\x1b[31mway", failed)
        self.assertNotIn("\x1b", failed)

    def test_a_run_is_recorded_as_one_event_without_outcome(self) -> None:
        self.seed([job("unit")])
        store = Path(self.f.env["XDG_STATE_HOME"]) / "agent-squad/events"
        before = len(read_events(store))
        self.rerun()
        self.seed([job("unit", ended=ago(5))])
        self.rerun("--wait", "1", expected=4)
        events = read_events(store)[before:]
        self.assertEqual(
            [{key: event[key] for key in (
                "schema_version", "group", "command", "role", "pr",
                "exit_code", "outcome")} for event in events],
            [{"schema_version": SCHEMA_VERSION, "group": "pr",
              "command": "rerun", "role": "implementer", "pr": 1,
              "exit_code": code, "outcome": None} for code in (0, 4)],
        )


def read_events(store: Path) -> list[dict]:
    return [
        json.loads(line)
        for path in sorted(store.glob("events-*.jsonl"))
        for line in path.read_text().splitlines()
    ]


class GitHubRerunTests(RerunMixin, unittest.TestCase):
    adapter = GitHub
    unit_name = "workflow run"

    def seed(self, jobs: list[dict], sha: str | None = None) -> None:
        """Group g is workflow run 500 + g with check suite g; the jobs are
        numbered from 10 in order. GitHub lists check runs newest first."""
        sha = sha or self.head
        model = self.f.read_model()
        runs, check_runs, workflows = {}, [], {}
        actions = model.setdefault("actions", {})
        for index, row in enumerate(jobs):
            run, ident = 500 + row["group"], 10 + index
            first = runs.setdefault(run, row)
            conclusion = {"failure": "failure", "success": "success",
                          "skipped": "skipped"}.get(row["result"])
            check_runs.append({
                "id": ident, "name": row["name"],
                "status": "completed" if conclusion else "in_progress",
                "conclusion": conclusion,
                "check_suite": {"id": row["group"]},
                "app": {"slug": "github-actions"},
                "html_url": "https://github.com/MagiLand/trial/actions/runs/"
                f"{run}/job/{ident}",
                "started_at": "2026-11-30T23:55:00Z",
                "completed_at": "2026-11-30T23:59:00Z",
            })
            actions.setdefault("jobs", {})[str(ident)] = {
                "id": ident, "run_id": run, "head_sha": sha,
                "name": row["name"],
            }
            status = "in_progress" if any(
                other["running"] for other in jobs
                if other["group"] == row["group"]) else "completed"
            workflows[run] = {"check_suite_id": row["group"],
                              "event": "pull_request", "id": run,
                              "status": status}
            actions.setdefault("runs", {})[str(run)] = {
                "id": run, "run_attempt": first["attempt"],
                "status": status, "updated_at": first["ended"],
                "head_sha": sha,
            }
        model.setdefault("checks", {})[sha] = {
            "check_runs": check_runs,
            "workflow_runs": list(workflows.values()),
        }
        self.f.save_model(model)

    def unit_of(self, name: str) -> int:
        return next(row["run_id"] for row in
                    self.f.read_model()["actions"]["jobs"].values()
                    if row["name"] == name)

    def attempt_of(self, name: str) -> int:
        return self.f.read_model()["actions"]["runs"][
            str(self.unit_of(name))]["run_attempt"]

    def rerun_requests(self) -> list[tuple[int, str]]:
        return [
            (int(c["arguments"][1].split("/")[-2]), c["account"])
            for c in self.f.read_model()["calls"]
            if c["arguments"][:1] == ["api"]
            and c["arguments"][1].endswith("/rerun-failed-jobs")
        ]

    def check_reads(self, since: int) -> list:
        return [c for c in self.f.read_model()["calls"][since:]
                if "/check-runs" in " ".join(c["arguments"])
                or "SquadChecks" in json.dumps(c["body"])]

    def other_status(self, sha: str | None = None) -> None:
        model = self.f.read_model()
        model["checks"][sha or self.head]["statuses"] = [{
            "context": "ci/external", "state": "failure",
            "creator": {"login": "github-actions"},
            "target_url": "https://ci.example/build/1",
        }]
        self.f.save_model(model)

    def refuse(self, name: str, status: int, message: str) -> None:
        self.f.settings(rerun_refusal={
            str(self.unit_of(name)): {"status": status, "message": message}
        })

    def drop(self, name: str) -> None:
        self.f.settings(call_failures={
            f"POST /repos/MagiLand/trial/actions/runs/{self.unit_of(name)}"
            "/rerun-failed-jobs": "unexpected end of JSON input",
        })

    def set_url(self, name: str, url: str) -> None:
        model = self.f.read_model()
        for row in model["checks"][self.head]["check_runs"]:
            if row["name"] == name:
                row["html_url"] = url
        self.f.save_model(model)

    def fail_unit_read(self, name: str, message: str) -> None:
        self.f.settings(call_failures={
            f"GET /repos/MagiLand/trial/actions/runs/{self.unit_of(name)}":
            f"gh: {message} (HTTP 403)",
        })

    def check_name(self, name: str) -> str:
        return name

    def unit_of_failed(self, name: str) -> int:
        model = self.f.read_model()
        failed = {row["id"] for row in model["checks"][self.head]["check_runs"]
                  if row["name"] == name and row["conclusion"] == "failure"}
        return next(row["run_id"] for row in model["actions"]["jobs"].values()
                    if row["id"] in failed)

    def set_run(self, run: int, **fields) -> None:
        model = self.f.read_model()
        model["actions"]["runs"][str(run)].update(fields)
        self.f.save_model(model)

    # REV-11 of PR #213: two workflow runs each with a job of one name.
    def test_a_new_failure_of_a_shared_name_names_its_own_check(
            self) -> None:
        self.seed([job("shared", ended=ENDED)])
        with self.on_second_checks_read(lambda: self.seed([
                job("shared", ended=ENDED),
                job("shared", ended=ENDED, group=2)])):
            status, _, err = self.cli_on_clock(10_000, "--wait", "300")
        self.assert_refused_at_once(status, err)
        self.assertEqual(err, (
            "error: no rerun sent: these checks failed after the command's"
            " first read: shared (https://github.com/MagiLand/trial/actions"
            "/runs/502/job/11)\n"))

    def test_a_recovered_check_of_a_shared_name_names_only_itself(
            self) -> None:
        self.seed([job("shared", ended=ENDED),
                   job("shared", ended=ENDED, group=2)])
        with self.on_second_checks_read(lambda: self.seed([
                job("shared", ended=ENDED),
                job("shared", result="success", ended=ENDED, group=2)])):
            status, _, err = self.cli_on_clock(10_000, "--wait", "300")
        self.assert_refused_at_once(status, err)
        self.assertEqual(err, (
            "error: no rerun sent: these checks stopped failing while the"
            " checks were read: shared (workflow run 502 at attempt 1);"
            " read the checks again\n"))

    # REV-4 of PR #213.
    def test_a_run_read_in_two_states_sends_nothing(self) -> None:
        self.seed([job("a", attempt=2, ended=ENDED), job("b")])

        def hook(forge) -> None:
            read = forge.rerun_unit

            def then_attempt_three(check, sha):
                found = read(check, sha)
                self.set_run(501, run_attempt=3)
                return found

            forge.rerun_unit = then_attempt_three

        refused, _ = self.on_clock(10_000, forge_hook=hook)
        self.assertIsInstance(refused, GateError)
        self.assertIn("workflow run 501 changed while the checks were read"
                      " (attempt 2, then 3)", str(refused))
        self.assertEqual(self.rerun_requests(), [])

    # REV-6 of PR #213.
    def test_a_run_restarted_by_another_still_gets_its_request(self) -> None:
        self.seed([job("a", group=1, ended=ENDED),
                   job("b", group=2, ended=ENDED)])

        def hook(forge) -> None:
            send = forge.rerun

            def rerun(unit):
                send(unit)
                # A person reruns the second run meanwhile.
                self.set_run(502, run_attempt=2, status="queued")

            forge.rerun = rerun

        failed, _ = self.on_clock(10_000, forge_hook=hook)
        self.assertIsInstance(failed, AgentSquadError)
        self.assertIn("the forge accepted 1 rerun request before the request"
                      " for workflow run 502 failed", str(failed))
        self.assertIn("This workflow is already running", str(failed))
        self.assertEqual([unit for unit, _ in self.rerun_requests()],
                         [501, 502])

    # Criterion 2.
    def test_one_request_per_workflow_run_in_order_of_run_id(self) -> None:
        self.seed([job("b", group=2), job("a", group=1),
                   job("c", group=2)])
        result = self.rerun()
        self.assertEqual([unit for unit, _ in self.rerun_requests()],
                         [501, 502])
        self.assertEqual(result["reruns"], [
            {"id": 501, "attempt": 2}, {"id": 502, "attempt": 2},
        ])

    # Criterion 7.
    def test_wait_counts_from_the_run_not_the_check_run(self) -> None:
        # A job cancelled again without a runner keeps the earlier
        # attempt's completed_at; the run's updated_at decides.
        self.seed([job("unit", attempt=2, ended=ENDED)])
        model = self.f.read_model()
        model["checks"][self.head]["check_runs"][0]["completed_at"] = (
            "2026-11-30T22:00:00Z")
        self.f.save_model(model)
        refused, _ = self.on_clock(299)
        self.assertIsInstance(refused, GateError)
        self.assertTrue(str(refused).startswith("not yet: 1 seconds"))
        self.assertEqual(self.rerun_requests(), [])

    # Criterion 8.
    def test_a_run_that_has_not_completed_is_not_yet(self) -> None:
        self.seed([job("unit"), job("macos", result="pending",
                                    running=True)])
        refused = self.rerun(expected=4)["error"]
        self.assertEqual(refused,
                         "error: not yet: workflow run 501 has not completed")
        self.assertEqual(self.rerun_requests(), [])

    def test_wait_sends_once_the_run_has_completed(self) -> None:
        self.seed([job("unit", ended=ENDED),
                   job("macos", result="pending", running=True,
                       ended=ENDED)])

        def complete() -> None:
            # Each read reads the checks twice (REV-7 of PR #213).
            if len(self.check_reads(0)) == 4:
                # A job that now fails as well would be refused (REV-1
                # of PR #213), so this one passes.
                self.seed([job("unit", ended=ENDED),
                           job("macos", result="success", ended=ENDED)])

        result, clock = self.on_clock(10_000, wait=300, on_sleep=complete)
        self.assertEqual(result["waited_seconds"], 20)
        self.assertEqual(result["reruns"], [{"id": 501, "attempt": 2}])

    # Criterion 11.
    def test_return_waits_until_the_higher_attempt_shows(self) -> None:
        self.seed([job("unit", ended=ENDED)])
        self.f.settings(rerun_lag=2)
        result, clock = self.on_clock(10_000)
        self.assertEqual(result["reruns"], [{"id": 501, "attempt": 2}])
        self.assertEqual(self.f.read_model()["settings"]["stale_run_reads"],
                         2)
        self.assertEqual(clock.sleeps, [2.0, 2.0])

    def test_reruns_not_visible_in_time_exit_one(self) -> None:
        self.seed([job("unit", ended=ENDED)])
        self.f.settings(rerun_lag=1000)
        failed, clock = self.on_clock(10_000)
        self.assertIsInstance(failed, AgentSquadError)
        self.assertNotIsInstance(failed, GateError)
        self.assertEqual(
            str(failed),
            "the forge accepted the reruns of workflow run 501, but they are"
            " not visible yet after 60 seconds; a passed result read now may"
            " be wrong",
        )
        self.assertEqual(sum(clock.sleeps), RERUN_CONFIRM_LIMIT)
        self.assertEqual(len(self.rerun_requests()), 1)

    # Criterion 5.
    def test_a_job_whose_log_answers_404_is_rerunnable(self) -> None:
        self.seed([job("unit")])
        self.f.settings(log_status={"10": 404})
        self.assertEqual(self.rerun()["reruns"], [{"id": 501, "attempt": 2}])
        self.assertFalse([c for c in self.f.read_model()["calls"]
                          if c["arguments"][1].endswith("/logs")])


class ForgejoRerunTests(RerunMixin, unittest.TestCase):
    adapter = Forgejo
    fixture = ForgejoFixture
    unit_name = "job"

    def seed(self, jobs: list[dict], sha: str | None = None) -> None:
        """Group g is run 70 + g with run number g; the jobs are numbered
        from 20 in order, each at its position in its run."""
        sha = sha or self.head
        model = self.f.read_model()
        actions = model.setdefault("actions", {})
        runs = {run["id"]: run for run in actions.get("runs", [])
                if run["commit_sha"] != sha}
        listed = actions.setdefault("jobs", {})
        statuses = []
        for index, row in enumerate(jobs):
            run = 70 + row["group"]
            runs[run] = {"id": run, "index_in_repo": row["group"],
                         "commit_sha": sha}
            rows = listed.setdefault(str(run), [])
            if index == 0 or not any(
                    r["group"] == row["group"] for r in jobs[:index]):
                rows.clear()
            position = len(rows)
            state = ("pending" if row["running"] or row["result"] == "pending"
                     else row["result"])
            rows.append({
                "id": 20 + index, "run_id": run, "name": row["name"],
                "attempt": row["attempt"], "needs": row["needs"],
                "status": "running" if row["running"] else state,
            })
            statuses.append({
                "id": 1 + index,
                "context": f"Tests / {row['name']} (pull_request)",
                "status": state, "description": "",
                "target_url":
                f"/MagiLand/trial/actions/runs/{row['group']}/jobs/{position}",
                "creator": None,
                "created_at": row["ended"], "updated_at": row["ended"],
            })
        actions["runs"] = list(runs.values())
        model.setdefault("checks", {})[sha] = statuses
        self.f.save_model(model)

    def jobs(self) -> list[dict]:
        return [row for rows in
                self.f.read_model()["actions"]["jobs"].values()
                for row in rows]

    def unit_of(self, name: str) -> int:
        return next(row["id"] for row in self.jobs() if row["name"] == name)

    def attempt_of(self, name: str) -> int:
        return next(row["attempt"] for row in self.jobs()
                    if row["name"] == name)

    def rerun_requests(self) -> list[tuple[int, str]]:
        return [
            (int(c["path"].split("/")[-2]),
             c["Authorization"].removeprefix("token fake-token-"))
            for c in self.f.read_model()["calls"]
            if c["method"] == "POST" and c["path"].endswith("/rerun")
        ]

    def check_reads(self, since: int) -> list:
        return [c for c in self.f.read_model()["calls"][since:]
                if "/status" in c["path"]]

    def other_status(self, sha: str | None = None) -> None:
        model = self.f.read_model()
        model["checks"][sha or self.head].append({
            "id": 99, "context": "ci/external", "status": "failure",
            "description": "", "target_url": "https://ci.example/build/1",
            "creator": {"login": "ci-bot"},
            # Fixed times, so that two calls write the same status
            # (REV-13 of PR #213).
            "created_at": ENDED, "updated_at": ENDED,
        })
        self.f.save_model(model)

    def refuse(self, name: str, status: int, message: str) -> None:
        self.f.settings(call_failures={
            f"POST /repos/MagiLand/trial/actions/jobs/{self.unit_of(name)}"
            "/rerun": {"status": status, "message": message},
        })

    def drop(self, name: str) -> None:
        self.f.settings(call_failures={
            f"POST /repos/MagiLand/trial/actions/jobs/{self.unit_of(name)}"
            "/rerun": "drop",
        })

    # Criterion 3.
    def set_url(self, name: str, url: str) -> None:
        model = self.f.read_model()
        for row in model["checks"][self.head]:
            if row["context"] == f"Tests / {name} (pull_request)":
                row["target_url"] = url
        self.f.save_model(model)

    def fail_unit_read(self, name: str, message: str) -> None:
        run = next(row["run_id"] for row in self.jobs() if row["name"] == name)
        self.f.settings(call_failures={
            f"GET /repos/MagiLand/trial/actions/runs/{run}/jobs":
            {"status": 403, "message": message},
        })

    def check_name(self, name: str) -> str:
        return f"Tests / {name} (pull_request)"

    def unit_of_failed(self, name: str) -> int:
        return next(row["id"] for row in self.jobs()
                    if row["name"] == name and row["status"] == "failure")

    def set_job(self, name: str, **fields) -> None:
        model = self.f.read_model()
        for rows in model["actions"]["jobs"].values():
            for row in rows:
                if row["name"] == name:
                    row.update(fields)
        self.f.save_model(model)

    # REV-7 of PR #213: the job fails again, at attempt 2, after its
    # attempt-1 status was read and before its job record is.
    def test_a_job_that_fails_again_during_the_read_waits_its_turn(
            self) -> None:
        self.seed([job("unit", ended=ENDED)])
        read = Forgejo.checks
        calls = [0]

        def checks_then_fail_again(forge, sha):
            found = read(forge, sha)
            calls[0] += 1
            if calls[0] == 1:
                self.set_job("unit", attempt=2)
                model = self.f.read_model()
                model["checks"][self.head][0]["updated_at"] = (
                    "2026-12-01T00:09:59Z")
                self.f.save_model(model)
            return found

        with patch.object(Forgejo, "checks", checks_then_fail_again):
            status, _, err = self.cli_on_clock(600)
        self.assertEqual(status, 4, err)
        self.assertEqual(err, (
            "error: no rerun sent: these checks failed after the command's"
            f" first read: {self.check_name('unit')} (job"
            f" {self.unit_of('unit')} at attempt 2)\n"))
        # The fresh failure of attempt 2 ended one second ago.
        status, _, err = self.cli_on_clock(600)
        self.assertEqual(status, 4, err)
        self.assertTrue(err.startswith("error: not yet: 299 seconds"), err)
        self.assertEqual(self.rerun_requests(), [])
        status, out, err = self.cli_on_clock(899)
        self.assertEqual(status, 0, err)
        self.assertEqual(json.loads(out)["reruns"],
                         [{"id": self.unit_of("unit"), "attempt": 3}])

    # REV-8 of PR #213: the same, in one run that waits.
    def test_a_job_that_fails_again_during_a_waiting_read_is_refused(
            self) -> None:
        self.seed([job("unit", ended=ENDED)])

        def fail_again() -> None:
            self.set_job("unit", attempt=2)
            model = self.f.read_model()
            model["checks"][self.head][0]["updated_at"] = (
                "2026-12-01T00:09:59Z")
            self.f.save_model(model)

        read = Forgejo.checks
        calls = [0]

        def checks(forge, sha):
            found = read(forge, sha)
            calls[0] += 1
            if calls[0] == 1:
                fail_again()
            return found

        with patch.object(Forgejo, "checks", checks):
            status, _, err = self.cli_on_clock(600, "--wait", "300")
        self.assertEqual(status, 4, err)
        self.assertIn("these checks failed after the command's first read:",
                      err)
        self.assertEqual(self.clock.sleeps, [])
        self.assertEqual(self.rerun_requests(), [])

    # REV-4 of PR #213: the job's own record is newer than its status.
    def test_a_job_whose_record_passed_sends_nothing(self) -> None:
        self.seed([job("unit")])
        self.set_job("unit", attempt=2, status="success")
        refused = self.rerun(expected=4)["error"]
        self.assertIn(f"the latest attempt of job {self.unit_of('unit')} no"
                      " longer reads as failed", refused)
        self.assertEqual(self.rerun_requests(), [])

    def test_a_job_whose_record_runs_is_not_yet(self) -> None:
        self.seed([job("unit")])
        self.set_job("unit", attempt=2, status="running")
        refused = self.rerun(expected=4)["error"]
        self.assertTrue(refused.startswith(
            f"error: not yet: job {self.unit_of('unit')} has not completed"),
            refused)
        self.assertEqual(self.rerun_requests(), [])

    def test_independent_failed_jobs_get_a_request_each(self) -> None:
        self.seed([job("b", group=2), job("a", group=1)])
        result = self.rerun()
        self.assertEqual([unit for unit, _ in self.rerun_requests()],
                         [20, 21])
        self.assertEqual(result["reruns"], [
            {"id": 20, "attempt": 2}, {"id": 21, "attempt": 2},
        ])

    def test_a_job_restarted_with_the_job_it_needs_gets_none(self) -> None:
        self.seed([job("build"), job("test", needs=("build",)),
                   job("deploy", result="skipped", needs=("test",))])
        result = self.rerun()
        self.assertEqual([unit for unit, _ in self.rerun_requests()], [20])
        self.assertEqual(result["reruns"], [{"id": 20, "attempt": 2}])
        self.assertEqual(
            [(row["name"], row["attempt"]) for row in self.jobs()],
            [("build", 2), ("test", 2), ("deploy", 2)],
        )

    def test_the_forge_refusals_exit_one(self) -> None:
        for status, message in (
            (400, "job is still running"), (404, "job not found"),
            (403, "token does not have at least one of required scope(s):"
                  " [write:repository]"),
        ):
            with self.subTest(status=status):
                self.seed([job("unit")])
                self.refuse("unit", status, message)
                refused = self.rerun(expected=1)["error"]
                self.assertEqual(
                    refused,
                    "error: the forge accepted no rerun request before the"
                    f" request for job 20 failed: {message}",
                )

    # Criterion 8.
    def test_a_failed_job_is_rerun_while_another_job_runs(self) -> None:
        self.seed([job("unit"), job("slow", result="pending",
                                    running=True)])
        self.assertEqual(self.rerun()["reruns"],
                         [{"id": 20, "attempt": 2}])

    # Criterion 5.
    def test_a_job_whose_log_answers_404_is_rerunnable(self) -> None:
        self.seed([job("unit")])
        self.f.settings(log_status={"20": 404})
        self.assertEqual(self.rerun()["reruns"], [{"id": 20, "attempt": 2}])
        self.assertFalse([c for c in self.f.read_model()["calls"]
                          if c["path"].endswith("/logs")])

    # Criterion 14.
    def test_a_status_time_stays_out_of_the_check_record(self) -> None:
        self.seed([job("unit")])
        checks = self.f.cli("pr", "checks", "--pr", "1")["checks"]
        self.assertEqual(
            [(c["started_at"], c["completed_at"], sorted(c)) for c in checks],
            [(None, None, ["completed_at", "event", "name", "result",
                           "running", "source", "started_at", "state",
                           "url", "waiting_since"])],
        )


if __name__ == "__main__":
    unittest.main()
