"""Forge commands using validated PR conventions."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import asdict, dataclass
import math
import os
from pathlib import Path
import re
import secrets
import stat
import time
from typing import TypeVar

from . import events
from .anchors import (
    Anchor,
    changed_line_count,
    changed_lines,
    commentable_lines,
    path_check,
    validate_anchor,
)
from .conventions import (
    DECISION_RECORD,
    DEFERRED_LINE,
    FALLBACK,
    GENERAL_KINDS,
    MERGE_INSTRUCTION,
    MERGE_WITHDRAWAL,
    PREFIXES,
    RECOMMENDATIONS,
    allocate_id,
    cited_decision_problem,
    copied_task,
    derive,
    first_line,
    headings,
    is_note,
    merge_hold_text,
    newer,
    opens_with,
    parse_line,
    record_conflict,
    refuse_closing_reference,
    refuse_partial_closing,
    render_line,
    render_record,
    replace_section,
    require_open_issue,
    section,
    task_from_issue,
    unanchored_section,
    validate_merge_directive,
    validate_pr_body,
    validate_review_body,
    validate_section,
    with_submitted,
)
from .forge import (
    Check,
    ChecksUnavailable,
    CommitChecks,
    ForgeError,
    ForgeUnavailable,
    Forge,
    IssueQuery,
    IssueState,
    Label,
    NoJobLog,
    PullRequest,
    RerunUnit,
    ReviewComment,
    ReviewPublication,
    Snapshot,
    array,
    label_scope,
    positive,
    repository_path,
    requested_state,
    visible,
)
from .initialization import (
    MagiSquadError,
    GateError,
    Repository,
    RetainedError,
    git_output,
    list_worktrees,
    run_git,
)
from .validation import JsonValidator
from .herdr import HerdrClient, HerdrError, reviewer_name

V = JsonValidator(MagiSquadError)
T = TypeVar("T")
# The one label of an issue the Implementer files (#112); not configurable.
TRIAGE_LABEL = "needs-triage"
# The labels that keep an issue from being a Task (§7.2), which `issue label`
# never removes (#144); compared without regard to case.
PROTECTED_LABELS = (TRIAGE_LABEL, "needs-info", "ready-for-human", "wontfix")
# Seconds between the reads of `pr checks --wait` (#145).
CHECK_POLL_INTERVAL = 10.0
# How many lines of a failed job's log ``pr checks --failed-logs`` returns.
FAILED_LOG_LINES = 100
LOG_REASON_LENGTH = 200
# The limit and the waits of `pr rerun` (#203): at most RERUN_LIMIT reruns
# of a unit at one commit, counted by the forge, and the seconds that must
# have passed since the end of the failed attempt before the rerun of a
# unit at attempt 1, 2, and 3.
RERUN_LIMIT = 3
RERUN_WAITS = (60, 300, 900)
# After the forge accepted the reruns, `pr rerun` reads the units again,
# at once and then every RERUN_CONFIRM_INTERVAL seconds, for at most
# RERUN_CONFIRM_LIMIT seconds, until every one shows a higher attempt.
RERUN_CONFIRM_INTERVAL = 2.0
RERUN_CONFIRM_LIMIT = 60.0


def read_file(path: str) -> str:
    return Path(path).read_text(encoding="utf-8")


def is_ancestor(root: Path, earlier: str, later: str) -> bool:
    return (
        run_git(root, "merge-base", "--is-ancestor", earlier, later).returncode
        == 0
    )


def review_base(repository: Repository, pr: PullRequest) -> tuple[str, str]:
    """The fetched base tip and the review base of the PR's head (§6.1)."""
    # Fetch the exact branches without updating any checked-out branch.
    git_output(
        repository.root,
        "fetch",
        "origin",
        f"+refs/heads/{pr.base_branch}:refs/remotes/origin/{pr.base_branch}",
    )
    if run_git(
        repository.root, "cat-file", "-e", f"{pr.head}^{{commit}}"
    ).returncode:
        git_output(repository.root, "fetch", "origin", pr.head)
    tip = git_output(
        repository.root,
        "rev-parse",
        "--verify",
        f"refs/remotes/origin/{pr.base_branch}^{{commit}}",
    )
    # The forge's PR base SHA can lag behind the branch. Ancestry and the
    # review target use the fetched tip, not that informational snapshot.
    return tip, git_output(repository.root, "merge-base", tip, pr.head)


def state_for(
    repository: Repository,
    snapshot: Snapshot,
    *,
    herdr_client: HerdrClient | None = None,
    include_reviewer: bool = False,
) -> dict:
    pr = snapshot.pr
    tip, base = review_base(repository, pr)
    # Replaced heads still count toward the budget, even in a fresh clone.
    for review in snapshot.reviews:
        try:
            header = parse_line(first_line(review.evidence.body))
        except MagiSquadError:
            continue
        if (
            header is None
            or header.kind != "review"
            or review.evidence.author.casefold()
            != repository.configuration.reviewer.forge_account.casefold()
        ):
            continue
        for revision in (header.fields["head"], header.fields["base"]):
            if run_git(
                repository.root, "cat-file", "-e", f"{revision}^{{commit}}"
            ).returncode:
                git_output(repository.root, "fetch", "origin", revision)
    worktrees = list_worktrees(repository.root)
    implementation = next(
        (w for w in worktrees if w.branch == f"refs/heads/{pr.head_branch}"),
        None,
    )
    dirty = bool(
        implementation
        and git_output(
            implementation.root,
            "status",
            "--porcelain",
            "--untracked-files=no",
        )
    )
    live = False
    if include_reviewer:
        client = herdr_client or HerdrClient(
            repository.primary, repository=repository
        )
        try:
            live = (
                client.get_agent(reviewer_name(pr.number, pr.head)) is not None
            )
        except HerdrError:
            # Scheduling hints never make forge-derived status unavailable.
            pass
    state = derive(
        snapshot,
        repository.configuration,
        worktrees,
        base,
        lambda a, b: is_ancestor(repository.root, a, b),
        base_tip=tip,
        dirty=dirty,
        reviewer_live=live,
    )
    return {**state, "paths": workflow_paths(repository, pr=pr.number)}


def summarize_checks(found: CommitChecks) -> str:
    """One CI summary: any failed row wins, then any pending row or
    unfinished workflow run (#145, #169), then no rows at all."""
    results = {check.result for check in found.checks}
    if "failed" in results:
        return "failed"
    if "pending" in results or found.unfinished_runs:
        return "pending"
    return "passed" if found.checks else "none"


def ci_record(
    forge: Forge, head: str, found: CommitChecks | None = None,
) -> dict:
    """Read and classify the checks at ``head``; never a gate (§7.9).

    ``found`` is what the snapshot already read at ``head`` (#149). The
    result is derived on every read and never stored (§3).
    """
    return read_checks(forge, head, found)[0]


def read_checks(
    forge: Forge, head: str, found: CommitChecks | None = None,
) -> tuple[dict, tuple[Check, ...]]:
    """``ci_record`` together with the checks it was built from (#176)."""
    try:
        if found is None:
            found = forge.checks(head)
    except ChecksUnavailable as error:
        return {
            "head": head, "summary": "unavailable", "reason": str(error),
            "checks": [], "unfinished_runs": [],
        }, ()
    return {
        "head": head,
        "summary": summarize_checks(found),
        "checks": [check.record() for check in found.checks],
        "unfinished_runs": [run.record() for run in found.unfinished_runs],
    }, found.checks


def merged_commit(pr: PullRequest) -> str:
    """The merge commit of a merged PR; anything else is refused (#157).

    Only the merged flag says that a PR merged: GitHub also reports a merge
    commit for a PR closed without merging.
    """
    if not pr.merged:
        raise GateError(f"pull request #{pr.number} is not merged")
    if pr.merge_commit is None:
        raise GateError(
            f"the forge reports no merge commit for merged pull request"
            f" #{pr.number}"
        )
    return pr.merge_commit


def pr_checks(
    forge: Forge,
    number: int,
    wait: int | None = None,
    *,
    merge_commit: bool = False,
    failed_logs: bool = False,
) -> dict:
    """Report the checks at the PR's head or merge commit, optionally waiting.

    With ``wait`` the read repeats through ``pending`` and ``none``, because
    checks appear some seconds after a push. The PR head is read again after
    every checks read, so a head that moved before or during the read that
    ends the wait is reported as ``head_changed`` with the old head's result.
    A merge commit does not change, so with ``merge_commit`` the PR is read
    only once and ``head_changed`` stays false (#157). With ``failed_logs``
    each failed check carries its job's log excerpt (#176).
    """
    pr = forge.pr(number)
    head = merged_commit(pr) if merge_commit else pr.head
    if wait is None:
        record, checks = read_checks(forge, head)
        return (with_failed_logs(forge, record, checks) if failed_logs
                else record)
    start = time.monotonic()
    timed_out = head_changed = False
    while True:
        record, checks = read_checks(forge, head)
        if not merge_commit and forge.pr(number).head != head:
            head_changed = True
            break
        if record["summary"] not in ("pending", "none"):
            break
        remaining = start + wait - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        time.sleep(min(CHECK_POLL_INTERVAL, remaining))
    waited = round(time.monotonic() - start)
    if failed_logs:
        record = with_failed_logs(forge, record, checks)
    return {
        **record,
        "waited_seconds": waited,
        "timed_out": timed_out,
        "head_changed": head_changed,
    }


def pr_rerun(
    forge: Forge,
    number: int,
    wait: int | None = None,
    *,
    merge_commit: bool = False,
) -> dict:
    """Run every failed job at the PR's head or merge commit again (#203).

    Read, decide, refuse or wait, send, confirm: requests go out only when
    the checks are ``failed``, every failed check has an Actions job, no
    unit has had RERUN_LIMIT reruns, every unit has completed, and every
    wait has passed, all in one read. A refusal sends nothing. With
    ``wait`` the read repeats every CHECK_POLL_INTERVAL seconds while only
    a unit that has not completed or a wait keeps it back. The command
    returns once a read shows every unit at a higher attempt.
    """
    pr = forge.pr(number)
    head = merged_commit(pr) if merge_commit else pr.head
    start = time.monotonic()
    last_not_yet = None
    judged: frozenset[tuple] | None = None
    while True:
        units, not_yet, failed = rerun_decision(
            forge, number, head, merge_commit, judged,
        )
        # The failed checks of the first read are the ones judged.
        judged = failed if judged is None else judged
        if not_yet is None:
            # A read that ended after the wait came too late to send on
            # (REV-2 of PR #213); a first read always may.
            if (last_not_yet is not None and wait is not None
                    and time.monotonic() > start + wait):
                raise GateError(last_not_yet)
            break
        last_not_yet = not_yet
        remaining = 0 if wait is None else start + wait - time.monotonic()
        if remaining <= 0:
            raise GateError(not_yet)
        time.sleep(min(CHECK_POLL_INTERVAL, remaining))
    waited = 0 if wait is None else round(time.monotonic() - start)
    sent = send_reruns(forge, units)
    attempts = confirm_reruns(forge, units, sent)
    return {
        "head": head,
        "reruns": [
            {"id": unit.id, "attempt": attempts[unit.id]} for unit in sent
        ],
        "waited_seconds": waited,
    }


def rerun_decision(
    forge: Forge, number: int, head: str, merge_commit: bool,
    judged: frozenset[tuple] | None = None,
) -> tuple[list[RerunUnit], str | None, frozenset[tuple]]:
    """One read and decision of `pr rerun` (#203).

    ``judged`` holds the failed checks of the command's first read, the
    ones the Implementer judged, each as its name, its URL, and its unit's
    ID and attempt, so a failure of another job or attempt under the same
    name does not match; a later read with another failed check refuses
    (REV-1 of PR #213, a Task amendment). This read's failed checks are
    returned with the decision.

    A failed summary, a check with no Actions job, a unit read twice with
    different states or no longer failed, a unit at the limit, a head
    that changed, also while the units were read, or a failed check that
    the checks read after the units' reads adds or no longer shows,
    refuses at once (GateError); a unit that has not
    completed, or a wait that has not passed, gives the ``not yet:``
    message to wait on or to refuse with. The units come ordered by ID.
    """
    record, checks = read_checks(forge, head)
    if not merge_commit:
        current = forge.pr(number).head
        if current != head:
            raise GateError(
                f"no rerun sent: the head of pull request #{number} changed"
                f" from {head} to {current}"
            )
    if record["summary"] != "failed":
        raise GateError(
            f"no rerun sent: the checks at {head} are"
            f' {record["summary"]}, not failed'
        )
    units: dict[int, RerunUnit] = {}
    failed: set[tuple] = set()
    refused = []
    name = forge.rerun_unit_name
    for check in checks:
        if check.result != "failed":
            continue
        try:
            unit = forge.rerun_unit(check, head)
        except NoJobLog as error:
            refused.append(f"{visible(check.name)} ({error})")
            continue
        failed.add((check.name, check.url, unit.id, unit.attempt))
        earlier = units.setdefault(unit.id, unit)
        if earlier != unit:
            # Two failed checks of one unit read it in two states: it
            # changed during this read (REV-4 of PR #213).
            raise GateError(
                f"no rerun sent: {name} {unit.id} changed while the checks"
                f" were read (attempt {earlier.attempt}, then"
                f" {unit.attempt})"
            )
    # The units' reads take time, so the checks and the head are read
    # again and nothing that changed meanwhile is decided on (REV-3, REV-7,
    # REV-8, and REV-9 of PR #213).
    record, again = read_checks(forge, head)
    if not merge_commit:
        current = forge.pr(number).head
        if current != head:
            raise GateError(
                f"no rerun sent: the head of pull request #{number} changed"
                f" from {head} to {current}"
            )
    if record["summary"] != "failed":
        raise GateError(
            f"no rerun sent: the checks at {head} are"
            f' {record["summary"]}, not failed'
        )
    before = [check for check in checks if check.result == "failed"]
    after = [check for check in again if check.result == "failed"]

    def described(check: Check) -> str:
        # A check is told apart by its name and URL, never by its name
        # alone: two GitHub workflow runs can each have a job of one name
        # (REV-11 of PR #213). A check that no unit read matched shows its
        # own URL.
        found = sorted({
            item[2:] for item in failed
            if item[:2] == (check.name, check.url)
        })
        if not found:
            return visible(check.name) + (
                f" ({visible(check.url)})" if check.url else ""
            )
        return visible(check.name) + "".join(
            f" ({name} {unit_id} at attempt {attempt})"
            for unit_id, attempt in found
        )

    added = [check for check in after if check not in before]
    if added:
        # A check that failed, or failed again, since the first checks
        # read, such as a Forgejo job at a higher attempt, was not judged:
        # refuse at once, so that no later read takes it as judged.
        raise GateError(
            "no rerun sent: these checks failed after the command's first"
            " read: " + ", ".join(described(check) for check in added)
        )
    if refused:
        raise GateError(
            "no rerun sent: these failed checks have no Actions job of this"
            " repository and cannot be rerun: " + "; ".join(refused)
        )
    if judged is not None and not failed <= judged:
        raise GateError(
            "no rerun sent: these checks failed after the command's first"
            " read: " + ", ".join(
                f"{visible(check_name)} ({name} {unit_id} at attempt"
                f" {attempt})"
                for check_name, _, unit_id, attempt in sorted(
                    failed - judged, key=lambda item: item[2:] + item[:1]
                )
            )
        )
    ordered_units = [units[key] for key in sorted(units)]
    passed = [unit for unit in ordered_units if not unit.failed]
    if passed:
        raise GateError(
            "no rerun sent: the latest attempt of " + ", ".join(
                f"{name} {unit.id}" for unit in passed
            ) + " no longer reads as failed; read the checks again"
        )
    spent = [unit for unit in ordered_units if unit.attempt > RERUN_LIMIT]
    if spent:
        raise GateError(
            f"no rerun sent: the limit of {RERUN_LIMIT} reruns is reached"
            " for " + ", ".join(
                f"{name} {unit.id} (attempt {unit.attempt})" for unit in spent
            )
        )
    gone = [check for check in before if check not in after]
    if gone:
        # A check that stopped failing during the units' reads refuses,
        # after every other refusal, rather than waiting: the checks are
        # read again before the command runs again (REV-10 of PR #213).
        raise GateError(
            "no rerun sent: these checks stopped failing while the checks"
            " were read: " + ", ".join(described(check) for check in gone)
            + "; read the checks again"
        )
    running = [unit for unit in ordered_units if not unit.completed]
    if running:
        return ordered_units, "not yet: " + ", ".join(
            f"{name} {unit.id}" for unit in running
        ) + (" has" if len(running) == 1 else " have") + (
            " not completed"
        ), frozenset(failed)
    now = time.time()
    waits = [
        (RERUN_WAITS[unit.attempt - 1]
         - (now - unit.ended_at.timestamp()), unit)
        for unit in ordered_units
    ]
    left = max(seconds for seconds, _ in waits)
    if left > 0:
        return ordered_units, (
            f"not yet: {math.ceil(left)} seconds until every wait after a"
            " failed attempt has passed: " + ", ".join(
                f"{name} {unit.id} at attempt {unit.attempt},"
                f" {math.ceil(max(seconds, 0))} seconds left"
                for seconds, unit in waits
            )
        ), frozenset(failed)
    return ordered_units, None, frozenset(failed)


def send_reruns(forge: Forge, units: list[RerunUnit]) -> list[RerunUnit]:
    """Send one rerun request per unit, in order, never repeating one.

    Where a rerun restarts other units (Forgejo), each unit after the
    first is read again before its request, and one whose attempt rose
    since the deciding read gets none: the forge restarted it with a unit
    it needs (#203). A refused or failed request ends the command, naming
    how many requests the forge had accepted.
    """
    sent: list[RerunUnit] = []
    for unit in units:
        if (sent and forge.rerun_restarts_units
                and forge.read_unit(unit).attempt > unit.attempt):
            continue
        try:
            forge.rerun(unit)
        except ForgeError as error:
            accepted = (
                "no rerun request" if not sent
                else "1 rerun request" if len(sent) == 1
                else f"{len(sent)} rerun requests"
            )
            raise ForgeError(
                f"the forge accepted {accepted} before the request for"
                f" {forge.rerun_unit_name} {unit.id} failed: {error}",
                error.status,
            ) from None
        sent.append(unit)
    return sent


def confirm_reruns(
    forge: Forge, units: list[RerunUnit], sent: list[RerunUnit],
) -> dict[int, int]:
    """Read the units until every one shows a higher attempt (#203).

    A read right after GitHub accepts a rerun may still show the run
    completed at its old attempt, which a checks read would summarise as
    ``passed``. Returns each unit's attempt as last read.
    """
    deadline = time.monotonic() + RERUN_CONFIRM_LIMIT
    not_visible = MagiSquadError(
        f"the forge accepted the reruns of {forge.rerun_unit_name} "
        + ", ".join(str(unit.id) for unit in sent)
        + f", but they are not visible yet after"
        f" {RERUN_CONFIRM_LIMIT:.0f} seconds; a passed result read now may"
        " be wrong"
    )
    while True:
        attempts = {}
        for unit in units:
            # No read starts, and none counts, after the limit (REV-2 of
            # PR #213).
            if time.monotonic() > deadline:
                raise not_visible
            attempts[unit.id] = forge.read_unit(unit).attempt
        if (all(attempts[unit.id] > unit.attempt for unit in units)
                and time.monotonic() <= deadline):
            return attempts
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise not_visible
        time.sleep(min(RERUN_CONFIRM_INTERVAL, remaining))


def with_failed_logs(
    forge: Forge, record: dict, checks: tuple[Check, ...],
) -> dict:
    """Add ``log`` and ``log_reason`` to each failed check record (#176).

    ``checks`` are the checks ``record`` was built from, in its order, so
    what the adapter knows of each check's origin reaches the lookup. Logs
    are read once, after any wait, at the commit the checks were read at.
    A check with no matching Actions job, or a log read that fails, gets a
    reason instead of a log; it never ends the command. An ``unavailable``
    read has no checks, so it reads no log.
    """
    return {**record, "checks": [
        {**row, **failed_log(forge, check, record["head"])}
        if check.result == "failed" else row
        for row, check in zip(record["checks"], checks, strict=True)
    ]}


def failed_log(forge: Forge, check: Check, sha: str) -> dict:
    try:
        found = forge.job_log(check, sha)
    except ForgeError as error:
        return {"log": None, "log_reason": log_reason(error)}
    return {
        "log": {
            "job_id": found.job_id,
            **log_excerpt(found.text, forge.log_end_marker),
        },
        "log_reason": None,
    }


def log_reason(error: ForgeError) -> str:
    """One short, nonempty line saying why a check has no log (REV-9).

    The reason may echo forge text, such as a long URL, so it is cut to
    ``LOG_REASON_LENGTH`` characters; the HTTP status is always kept. The
    message of a forge failure (#180) keeps the status within that length,
    and the forge and the call it begins with whole whenever they fit
    beside the status, without the ellipsis if need be (REV-1).
    """
    reason = " ".join(str(error).split()) or type(error).__name__
    status = "" if error.status is None else f" (HTTP {error.status})"
    if len(reason) > LOG_REASON_LENGTH:
        room, call = LOG_REASON_LENGTH, ""
        if isinstance(error, ForgeUnavailable):
            room -= len(status)
            call = " ".join(error.call.split())
        if reason.startswith(call) and room - 3 < len(call) <= room:
            reason = call
        else:
            reason = reason[:room - 3] + "..."
    if status and f"HTTP {error.status}" not in reason:
        reason += status
    return reason


def log_excerpt(text: str, end_marker: str | None) -> dict:
    """The last ``FAILED_LOG_LINES`` lines, ending at the last marked line.

    GitHub ends a failing step with a ``##[error]`` line and then logs the
    post steps, so its excerpt ends there; without a marked line it ends at
    the log's last line. ``truncated`` says the log has lines the excerpt
    leaves out, before or after it.
    """
    # A line ends at LF or CRLF; any other CR, such as a progress update's,
    # is part of its line and shown as \x0d.
    parts = text.split("\n")
    lines = [line.removesuffix("\r") for line in parts[:-1]]
    if parts[-1]:
        lines.append(parts[-1])
    end = len(lines)
    if end_marker is not None:
        end = next(
            (i + 1 for i in range(len(lines) - 1, -1, -1)
             if end_marker in lines[i]),
            end,
        )
    begin = max(0, end - FAILED_LOG_LINES)
    return {
        "lines": [visible(line) for line in lines[begin:end]],
        "total_lines": len(lines),
        "truncated": begin > 0 or end < len(lines),
    }


def workflow_paths(
    repository: Repository, *, pr: int | None = None, issue: int | None = None
) -> dict:
    config = repository.configuration
    scratch = repository.resolve_root(config.scratch_root)
    return {
        "primary": str(repository.primary),
        "worktree_root": str(repository.resolve_root(config.worktree_root)),
        "scratch_root": str(scratch),
        "scratch": str(scratch / f"pr{pr}") if pr else None,
        "issue_scratch": str(scratch / f"issue-{issue}") if issue else None,
        "base_branch": config.base_branch,
    }


def view_issue(repository: Repository, forge: Forge, number: int) -> dict:
    from .owners import reported_issue_owner

    record = forge.issue(number)
    return {
        **record,
        "comments": [
            {**asdict(c), "agent_note": is_note(c.body)}
            for c in record["comments"]
        ],
        # Only this read asks for dependencies (#144).
        **forge.issue_dependencies(number),
        "paths": workflow_paths(repository, issue=number),
        "implementer": reported_issue_owner(repository, number),
    }


def list_issues(
    forge: Forge, milestone: str | None, labels: list[str], state: IssueState,
) -> dict:
    """List the issues that match on their own records (#164).

    An unknown or ambiguous milestone title and an unknown label are errors,
    never an empty list, which would read as "nothing is missing".
    """
    names = tuple(dict.fromkeys(labels))
    target = None
    if milestone is not None:
        found = [m for m in forge.milestones() if m.title == milestone]
        if not found:
            raise MagiSquadError(f"no milestone has the title {milestone}")
        if len(found) > 1:
            raise MagiSquadError(
                f"{len(found)} milestones have the title {milestone};"
                " issue list cannot tell them apart"
            )
        target = found[0]
    if names:
        existing = set(forge.labels())
        for name in names:
            if name not in existing:
                raise MagiSquadError(f"repository has no label named {name}")
    query = IssueQuery(state, target, names)
    rows: dict[int, dict] = {}
    for row in forge.issues(query):
        # The adapter checks the same before its expensive reads; this
        # check is the command's guarantee whatever the adapter returned.
        if query.matches(row):
            rows.setdefault(row["number"], {
                key: value for key, value in row.items()
                if key != "is_pull_request"
            })
    return {
        "milestone": milestone,
        "labels": list(names),
        "state": state,
        "issues": [rows[number] for number in sorted(rows)],
    }


# How ``forge get --output`` opens the directory that holds the file, and
# the new private file it writes there before putting it in the name's
# place (#172): never through a symbolic link, and never an existing file.
OUTPUT_DIRECTORY_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
OUTPUT_FILE_FLAGS = (
    os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
)


@dataclass
class OutputTarget:
    """The file ``forge get --output`` writes, held by an open directory.

    The directory must be scratch_root or lie below it once symbolic links
    are resolved, which the operating system decides: the directories above
    the open one are read as ``..``, ``../..`` and so on from it until one is
    scratch_root or the root answers for its own parent, so neither a link
    nor a ``..`` in the spelling is interpreted here. An existing entry of
    the name must be a regular file. The answer is written to a new file in
    the same directory and renamed over the name, so a file that shares its
    data with another entry, such as a hard link, is never written to, and
    a failed write leaves the earlier file as it was (REV-1).
    """

    directory: int
    name: str
    scratch: Path
    home: os.stat_result

    @classmethod
    def open(cls, repository: Repository, output: str) -> OutputTarget:
        """Open and check the target before any request is sent."""
        parent, name = os.path.split(output)
        if name in ("", ".", ".."):
            raise MagiSquadError("--output must name a file")
        scratch = repository.resolve_root(
            repository.configuration.scratch_root
        )
        try:
            home = os.stat(scratch)
            directory = os.open(parent or ".", OUTPUT_DIRECTORY_FLAGS)
        except OSError as error:
            raise MagiSquadError(
                f"cannot place --output in scratch_root {scratch}:"
                f" {error.strerror}"
            ) from None
        target = cls(directory, name, scratch, home)
        try:
            target.check()
        except BaseException:
            target.close()
            raise
        return target

    def check(self) -> None:
        """Refuse unless the directory is inside scratch_root and the name
        is absent or a regular file."""
        try:
            current, above = os.fstat(self.directory), ".."
            while not os.path.samestat(current, self.home):
                parent = os.stat(above, dir_fd=self.directory)
                if os.path.samestat(parent, current):
                    raise MagiSquadError(
                        f"--output must lie inside scratch_root"
                        f" {self.scratch}"
                    )
                current, above = parent, above + "/.."
            try:
                entry = os.stat(
                    self.name, dir_fd=self.directory, follow_symlinks=False
                )
            except FileNotFoundError:
                return
        except OSError as error:
            raise MagiSquadError(
                f"cannot place --output in scratch_root {self.scratch}:"
                f" {error.strerror}"
            ) from None
        if not stat.S_ISREG(entry.st_mode):
            raise MagiSquadError(
                "--output names a symbolic link or another entry that is not"
                " a regular file"
            )

    def publish(self, content: bytes) -> None:
        """Write ``content`` unchanged to a new file, mode 0600, and rename
        it over the name; checked again first, in case the directory moved
        during the request."""
        self.check()
        temporary = f".forge-get-{secrets.token_hex(8)}"
        try:
            descriptor = os.open(
                temporary, OUTPUT_FILE_FLAGS, 0o600, dir_fd=self.directory
            )
        except OSError as error:
            raise MagiSquadError(
                f"cannot write --output: {error.strerror}"
            ) from None
        try:
            with os.fdopen(descriptor, "wb") as stream:
                descriptor = None
                stream.write(content)
            os.replace(
                temporary, self.name,
                src_dir_fd=self.directory, dst_dir_fd=self.directory,
            )
        except BaseException as error:
            if descriptor is not None:
                os.close(descriptor)
            try:
                os.unlink(temporary, dir_fd=self.directory)
            except OSError:
                pass
            if isinstance(error, OSError):
                raise MagiSquadError(
                    f"cannot write --output: {error.strerror}"
                ) from None
            raise

    def close(self) -> None:
        os.close(self.directory)


def forge_get(
    repository: Repository, forge: Forge, path: str, output: str | None,
) -> dict:
    """Read one path below the configured repository (#172).

    What it reads is forge evidence, never loop state. Both the path and
    ``--output`` are checked before the request is sent.
    """
    repository_path(path)
    if output is None:
        answer = forge.raw_get(path)
        if not answer.printable:
            named = ", ".join(answer.content_types) or "none"
            raise MagiSquadError(
                f"forge answered the content type {visible(named)}, which"
                " is neither JSON nor text; read it with --output <file>"
            )
        return {"text": visible(answer.text())}
    target = OutputTarget.open(repository, output)
    try:
        answer = forge.raw_get(path)
        target.publish(answer.body)
    finally:
        target.close()
    return {
        "output": output,
        "bytes": len(answer.body),
        "content_types": [visible(t) for t in answer.content_types],
    }


def label_issue(
    forge: Forge, number: int, add: list[str], remove: list[str],
) -> dict:
    """Add and remove existing repository labels on one issue (#144)."""
    add_names = tuple(dict.fromkeys(add))
    remove_names = tuple(dict.fromkeys(remove))
    if not add_names and not remove_names:
        raise MagiSquadError("issue label requires --add or --remove")
    for name in add_names:
        if name in remove_names:
            raise MagiSquadError(
                f"issue label cannot both add and remove {name}"
            )
    for name in remove_names:
        if name.casefold() in PROTECTED_LABELS:
            raise MagiSquadError(
                f"issue label never removes {name}, which keeps an issue"
                " from being a Task"
            )
    record = forge.issue(number)
    if record["is_pull_request"]:
        raise MagiSquadError(
            f"issue label requires an issue, not pull request #{number}"
        )
    # Check before writing: a forge may drop or create an unknown label.
    existing = set(forge.labels())
    for name in (*add_names, *remove_names):
        if name not in existing:
            raise MagiSquadError(
                f"repository has no label named {name}; issue label never"
                " creates one"
            )
    before = record["labels"]
    adding = tuple(name for name in add_names if name not in before)
    removing = tuple(name for name in remove_names if name in before)
    after = before
    if adding or removing:
        forge.change_issue_labels(number, adding, removing)
        after = forge.issue(number)["labels"]
        # Check every request, not only the writes: adding a label can
        # remove another one in its exclusive scope on Forgejo (PR #156).
        missed = [f"{name} is not on the issue" for name in add_names
                  if name not in after]
        missed += [f"{name} is still on the issue" for name in remove_names
                   if name in after]
        if missed:
            raise MagiSquadError(
                f"issue #{number} read back after the label change: "
                + "; ".join(missed)
            )
    return {
        "issue": number,
        "state": record["state"],
        "labels_before": before,
        "labels_after": after,
        "added": list(adding),
        "removed": list(removing),
    }


def note_prose(body: str, command: str) -> str:
    """Return the stripped prose that follows a CLI-written NOTE line."""
    prose = body.strip()
    if not prose:
        raise MagiSquadError(f"{command} body must not be empty")
    # Emphasis does not hide a hand-written tagged line from this check.
    if first_line(prose).lstrip(" \t*_`").startswith(PREFIXES):
        raise MagiSquadError(
            f"{command} body must start with prose; the CLI writes the"
            " NOTE line"
        )
    return prose


def comment_issue(forge: Forge, number: int, body: str) -> dict:
    """Post a durable Implementer note under the CLI-written NOTE line."""
    prose = note_prose(body, "issue comment")
    text = render_line("note", role=forge.role) + "\n\n" + prose
    record = forge.issue(number)
    if record["is_pull_request"]:
        raise MagiSquadError(
            f"issue comment requires an issue, not pull request #{number}"
        )
    if record["state"] != "open":
        raise MagiSquadError(f"issue comment requires open issue #{number}")
    return {"issue": number, **asdict(forge.comment(number, text))}


def read_origin(read: Callable[[int], T], option: str, number: int) -> T:
    try:
        return read(number)
    except ForgeError as error:
        if error.status != 404:
            raise
        raise MagiSquadError(
            f"{option} {number} does not exist in the configured repository"
        ) from None


def create_issue(
    forge: Forge,
    title: str,
    body: str,
    *,
    from_issue: int | None = None,
    from_pr: int | None = None,
) -> dict:
    """File follow-up work for triage under the CLI-written NOTE line."""
    title = title.strip()
    if not title:
        raise MagiSquadError("issue create title must not be empty")
    if len(title.splitlines()) > 1:
        raise MagiSquadError("issue create title must be one line")
    prose = note_prose(body, "issue create")
    text = render_line("note", role=forge.role)
    origins = []
    if from_issue is not None:
        if read_origin(forge.issue, "--from-issue", from_issue)[
            "is_pull_request"
        ]:
            raise MagiSquadError(
                f"--from-issue {from_issue} is a pull request; use --from-pr"
            )
        origins.append(f"issue #{from_issue}")
    if from_pr is not None:
        read_origin(forge.pr, "--from-pr", from_pr)
        origins.append(f"pull request #{from_pr}")
    if origins:
        text += "\n\nFollow-up from " + " and ".join(origins) + "."
    # Check before writing: a forge may drop or create an unknown label.
    if TRIAGE_LABEL not in forge.labels():
        raise MagiSquadError(f"repository has no {TRIAGE_LABEL} label")
    for number, existing in sorted(forge.open_issues().items()):
        if existing.strip() == title:
            raise MagiSquadError(f"open issue #{number} has the same title")
    created = forge.create_issue(title, text + "\n\n" + prose, TRIAGE_LABEL)
    if created["labels"] != [TRIAGE_LABEL]:
        # Never create a second issue to repair the first one.
        raise RetainedError(
            f'issue #{created["number"]} was created with labels'
            f' [{", ".join(created["labels"])}] instead of only'
            f" {TRIAGE_LABEL}; correct its labels on the forge and do not"
            " rerun issue create"
        )
    return {
        "issue": created["number"],
        "title": created["title"],
        "labels": created["labels"],
    }


def find_finding(state: dict, fid: str) -> dict:
    for finding in state["findings"]:
        if finding["finding"] == fid:
            return finding
    raise MagiSquadError(f"unknown finding: {fid}")


def create_pr(
    repository: Repository,
    forge: Forge,
    issue: int,
    task: str | None,
    report: str,
    title: str | None,
    partial: bool = False,
    rerun: str | None = None,
) -> dict:
    if partial and task is None:
        raise MagiSquadError("--partial requires --task")
    issue_record = forge.issue(issue)
    # Also with --task: the issue number is then typed by hand.
    require_open_issue(issue_record)
    task = validate_section(
        task if task is not None else task_from_issue(issue_record), "Task"
    )
    report = validate_section(report, "Implementation report")
    if partial:
        refuse_closing_reference(task, issue, "Task")
        refuse_closing_reference(report, issue, "Implementation report")
    footer = "Ref" if partial else "Closes"
    body = f"{task}\n\n{report}\n\n{footer} #{issue}\n"
    validate_pr_body(body)
    branch = git_output(
        repository.root, "symbolic-ref", "--quiet", "--short", "HEAD"
    )
    head = git_output(repository.root, "rev-parse", "HEAD")
    pushed = git_output(
        repository.root,
        "ls-remote",
        "--heads",
        "origin",
        f"refs/heads/{branch}",
    )
    if not pushed or pushed.split()[0] != head:
        raise GateError("branch HEAD has not been pushed to origin")
    from .owners import issue_owner

    # Refused before any forge write, the hold label's repair included.
    issue_owner(repository, issue)
    label = find_hold_label(repository, forge)
    rerun = rerun or "the same pr create command again"
    # With a hold label the list must be complete: the repair needs the
    # branch's only PR (#174).
    existing = forge.branch_prs(branch, complete=label is not None)
    if existing:
        if label is None:
            raise MagiSquadError(PR_EXISTS)
        return repair_hold_label(
            repository, forge, issue, branch, existing, label)
    from .merging import implementation_identity, record_implementation

    metadata, identity = implementation_identity(repository, issue, branch)
    recorded: list[int] = []

    def on_created(number: int) -> None:
        # Recorded as soon as the forge answers the create, before any read
        # that can fail, so that a PR without its label stays the loop's PR
        # and a rerun can repair it (#174).
        record_implementation(repository, metadata, identity, number)
        recorded.append(number)

    try:
        created = forge.create_pr(
            title or issue_record["title"], branch,
            repository.configuration.base_branch, body, label, on_created,
        )
        if label is None:
            return asdict(created) | {"hold_label": None}
        labels = forge.pr_labels(created.number)
    except ForgeError as error:
        if label is None or not recorded:
            raise
        raise MagiSquadError(
            f"PR #{recorded[0]} created, but it could not be read back:"
            f" {error}; it may lack the hold label {label.name}, so the"
            f" forge's own merging may merge it; run {rerun} to add it"
        ) from None
    if label.name not in labels:
        raise MagiSquadError(
            f"PR #{created.number} created without the hold label"
            f" {label.name}, so the forge's own merging may merge it; run"
            f" {rerun} to add the label"
        )
    return asdict(created) | {
        "hold_label": {"name": label.name, "applied": True},
    }


PR_EXISTS = "a PR already exists for this branch"


def find_hold_label(repository: Repository, forge: Forge) -> Label | None:
    """The configured hold label, found before any write (#174)."""
    name = repository.configuration.pr_hold_label
    if name is None:
        return None
    label = forge.pr_label(name)
    if label is None:
        raise MagiSquadError(
            f"pr_hold_label {name} is not a label the forge can put on this"
            " repository's pull requests; nothing was written"
        )
    return label


def repair_hold_label(
    repository: Repository, forge: Forge, issue: int, branch: str,
    existing: list[dict[str, object]], label: Label,
) -> dict:
    """Add the missing hold label to this worktree's open PR (#174).

    Only the branch's one open PR, opened by the Implementer's account and
    named by this worktree's implementation record, is repaired; nothing
    but the label changes. Every other PR keeps the existing refusal.
    """
    from .merging import recorded_pr

    if len(existing) != 1:
        raise MagiSquadError(PR_EXISTS)
    number = positive(existing[0].get("number"), "PR number")
    pr = forge.pr(number)
    if (
        pr.number != number or pr.state != "open" or pr.merged
        or pr.head_branch != branch
        or pr.evidence.author.casefold() != forge.account.casefold()
        or recorded_pr(repository, issue, branch) != number
    ):
        raise MagiSquadError(PR_EXISTS)
    before = forge.pr_labels(number)
    if label.name in before:
        raise MagiSquadError(PR_EXISTS)
    # Adding an exclusive label would remove the PR's other labels of its
    # scope, and the repair changes no other label (§11.4).
    displaced = [name for name in before if label.scope is not None
                 and label_scope(name) == label.scope]
    if displaced:
        raise MagiSquadError(
            f"PR #{number} lacks the hold label {label.name}, which is"
            f" exclusive in the scope {label.scope}; adding it would remove"
            f" {', '.join(displaced)}, so nothing was written and the forge's"
            " own merging may merge the PR"
        )
    forge.add_pr_label(number, label)
    if label.name not in forge.pr_labels(number):
        raise MagiSquadError(
            f"PR #{number} still lacks the hold label {label.name} after"
            " adding it, so the forge's own merging may merge it"
        )
    return asdict(pr) | {"hold_label": {"name": label.name, "applied": True}}


def report_pr(forge: Forge, number: int, report: str) -> dict:
    validate_section(report, "Implementation report")
    pr = forge.pr(number)
    if pr.state != "open":
        raise MagiSquadError("PR is not open")
    refuse_partial_closing(pr.evidence.body, report, "Implementation report")
    return asdict(
        forge.update_body(
            number,
            replace_section(pr.evidence.body, "Implementation report", report),
        )
    )


@dataclass(frozen=True)
class FindingInput:
    severity: str
    category: str
    title: str
    anchor: Anchor
    body: str
    deferred: bool = False

    def root(self, fid: str) -> str:
        """The finding line, the fixed line of a deferred finding (#197),
        and the body, each followed by one blank line but the last.

        Carriage returns before a line feed become that line feed, as the
        forge adapters read ``\\r\\n``, so a root copied from the review's
        ``## Unanchored findings`` entry reads back unchanged (#197).
        """
        text = (
            render_line(
                "finding",
                finding=fid,
                severity=self.severity,
                category=self.category,
                title=self.title,
            )
            + "\n\n"
            + (DEFERRED_LINE + "\n\n" if self.deferred else "")
            + self.body.strip()
        )
        return re.sub(r"\r+\n", "\n", text)


def load_threads(value: object) -> list[FindingInput]:
    result = []
    for item in array(value, "threads"):
        item = V.require_object(item, "thread")
        V.check_fields(
            item,
            required={"severity", "category", "title", "path", "line", "body"},
            optional={"start_line", "deferred"},
            path="thread",
        )
        for key in ("severity", "category", "title", "path", "body"):
            V.require_string(item[key], f"thread.{key}")
        deferred = item.get("deferred", False)
        if not isinstance(deferred, bool):
            raise MagiSquadError("thread.deferred must be a boolean")
        if deferred and item["severity"] == "blocking":
            raise MagiSquadError(
                "a deferred finding is optional: thread.deferred is true on"
                " a blocking entry"
            )
        # Only the deferred field writes the fixed line (#197). The body is
        # checked as root() writes it, without its surrounding whitespace,
        # and any whitespace mixed with the leading markers is ignored.
        if re.sub(
            r"^[\s*_`]+", "", first_line(item["body"].strip())
        ).startswith(DEFERRED_LINE):
            raise MagiSquadError(
                "thread body must not open with the line"
                f' "{DEFERRED_LINE}"; set "deferred": true instead'
            )
        render_line(
            "finding",
            finding="REV-1",
            **{k: item[k] for k in ("severity", "category", "title")},
        )
        for label in (
            "Problem",
            "Evidence",
            "Impact",
            "Required change",
            "Verification",
        ):
            if (
                re.search(
                    rf"^\*\*{label}\*\*[: ]*[^\s:]",
                    item["body"],
                    re.MULTILINE,
                )
                is None
            ):
                raise MagiSquadError(
                    f"thread body requires **{label}** with its paragraph"
                )
        anchor = Anchor(
            item["path"],
            positive(item["line"], "thread.line"),
            (
                None
                if item.get("start_line") is None
                else positive(item["start_line"], "thread.start_line")
            ),
        )
        result.append(
            FindingInput(
                item["severity"],
                item["category"],
                item["title"],
                anchor,
                item["body"],
                deferred,
            )
        )
    return result


REVIEW_SECTIONS = (
    "Summary",
    "Verified dispositions",
    "Findings",
    "Merge hold",
    "Standards",
    "Spec",
    "Evidence",
)


def compose_review(
    sections: dict[str, str], inputs: list[FindingInput], ids: list[str]
) -> str:
    """Write the §7.3 headings in order around the supplied section texts."""
    texts = {}
    for name, text in sections.items():
        option = "--" + name.lower().replace(" ", "-")
        text = text.strip()
        if not text:
            raise MagiSquadError(f"{option} file must not be empty")
        # A heading or an open fence would hide the sections that follow.
        if [h[0] for h in headings(f"{text}\n\n## End\n")] != ["End"]:
            raise MagiSquadError(
                f"{option} file must hold section text without a level-2"
                " heading or an unclosed code fence"
            )
        texts[name] = text
    texts["Findings"] = (
        "\n".join(
            f"{fid} [{f.severity}] {f.title}" for f, fid in zip(inputs, ids)
        )
        or "none"
    )
    body = "\n\n".join(
        f"## {name}\n\n{texts.get(name, 'none')}"
        for name in REVIEW_SECTIONS
        if name in texts or name != "Merge hold"
    )
    # A title may hold a separator such as U+2028 that the list parser splits.
    validate_review_body(body)
    return body


def strictly_ancestor(root: Path, earlier: str, later: str) -> bool:
    """Like ``is_ancestor``, for an outcome: it never fetches a missing
    object, and only exit 1 means "not an ancestor", so a Git error gives
    ``outcome: null`` rather than a wrong count (REV-3), or, in the
    separate check of the pass-1 head, a null
    ``findings_unchanged_since_first_pass`` (#228)."""
    code = run_git(
        root, "merge-base", "--is-ancestor", earlier, later, local=True
    ).returncode
    if code not in (0, 1):
        raise MagiSquadError(f"git merge-base failed with exit {code}")
    return code == 0


# The first line of a merge hold that names an item of the
# review-before-merge rule, or the Task (#200).
HOLD_ITEM = re.compile(r"Item ([1-6]):|(Task):")


def hold_item(text: str | None) -> int | str | None:
    """The item a hold's first line names first: 1 to 6, ``task``, or None
    for any other line and for no hold (#200)."""
    match = HOLD_ITEM.match(text.partition("\n")[0]) if text else None
    if match is None:
        return None
    return int(match[1]) if match[1] else "task"


def review_outcome(
    root: Path,
    base: str,
    head: str,
    inputs: list[FindingInput],
    ids: list[str],
    resumed: bool,
    basis: dict,
    patterns: tuple[str, ...] | None = None,
) -> events.Outcome:
    """Describe a published review; the diffs run only when recorded.

    ``basis`` holds the review's ``id`` and ``state``, the state derived
    from the command's latest read after publishing, or ``None`` when that
    read failed (#184 decision 7). That state decides the verdict, the
    findings by severity, the pass, the previous reviewed head, the pass-1
    head (#228), the merge hold, and the anchor of each root it lists
    (REV-2, REV-15, REV-18). A root it does not list counts at the anchor
    the run requested. ``patterns`` is the configuration's
    ``review_before_merge_paths``. A failure of the path check leaves only
    its four keys None (#200), and a Git error in the pass-1 measure only
    ``findings_unchanged_since_first_pass`` (#228).
    """
    def compute() -> dict[str, object]:
        state = basis["state"]
        if state is None:
            raise MagiSquadError("no read after publishing succeeded")
        reviews = state["reviews"]
        at = next(
            (index for index, review in enumerate(reviews)
             if review["id"] == basis["id"]),
            None,
        )
        if at is None:
            # Status skips a review that is not a tagged review too.
            raise MagiSquadError("the read does not list the review")
        roots = {
            f["finding"]: f["anchor"] for f in state["findings"]
            if f["finding"] in ids and f["root"] is not None
            and f["anchor"] is not None and f["anchor"]["line"]
        }
        anchors = [
            Anchor(
                roots[fid]["path"], roots[fid]["line"],
                roots[fid]["start_line"],
            ) if fid in roots else item.anchor
            for fid, item in zip(ids, inputs)
        ]
        previous = reviews[at - 1]["head"] if at else None
        first = reviews[0]["head"]

        def touched(anchor: Anchor, changed: dict[str, set[int]]) -> bool:
            return any(
                number in changed.get(anchor.path, ())
                for number in range(
                    anchor.start_line or anchor.line, anchor.line + 1,
                )
            )

        since = on_changed = unchanged = None
        changed: dict[str, set[int]] = {}
        if previous == head:
            since = on_changed = 0
        elif previous is not None and strictly_ancestor(root, previous, head):
            since = changed_line_count(root, previous, head)
            changed = changed_lines(root, previous, head)
            on_changed = sum(touched(anchor, changed) for anchor in anchors)
        if on_changed is not None:
            # A diff between a head and itself has no changed line, so a
            # pass-1 head equal to either runs no second check (#228).
            since_first: dict[str, set[int]] | None = {}
            if first not in (previous, head):
                try:
                    since_first = (
                        changed_lines(root, first, head)
                        if strictly_ancestor(root, first, head) else None
                    )
                except Exception:
                    # Only this key is lost, as for the path check. A
                    # Ctrl-C still ends the whole computation.
                    since_first = None
            if since_first is not None:
                unchanged = sum(
                    not touched(anchor, changed)
                    and not touched(anchor, since_first)
                    for anchor in anchors
                )
        listed = reviews[at]["findings"]
        hold = merge_hold_text(reviews[at]["body"])
        try:
            paths = path_check(root, base, head, patterns)
        except Exception:
            # Only the path check's keys are lost (#200 decision 15). A
            # Ctrl-C still ends the whole computation.
            paths = dict.fromkeys(
                ("paths_fixed", "paths_instructions", "paths_ci",
                 "paths_configured"),
            )
        return {
            "verdict": reviews[at]["verdict"],
            "blocking": sum(f["severity"] == "blocking" for f in listed),
            "optional": sum(f["severity"] == "optional" for f in listed),
            "pass": at + 1,
            "resumed": resumed,
            "diff_lines": changed_line_count(root, base, head),
            "diff_lines_since_previous": since,
            "findings_on_changed_lines": on_changed,
            "findings_unchanged_since_first_pass": unchanged,
            # The same read decides both (#197).
            "closing_pass": state["closing_pass"] is not None,
            "deferred": sum(
                f["deferred"] for f in state["findings"]
                if f["finding"] in ids
            ),
            # This review's hold, as status reads the latest one (#200).
            "merge_hold": hold is not None,
            "hold_item": hold_item(hold),
            **paths,
        }
    return compute


# Ends a verdict refusal that only the drafts counted as submitted cause,
# before their IDs (#187).
DRAFTS_COUNTED = (
    "counting the stranded drafts this post would submit first: review IDs"
)


def verdict_refusal(
    verdict: str, inputs: list[FindingInput], state: dict,
) -> MagiSquadError | None:
    """The error with which ``review post`` refuses a new review against
    ``state`` under the §7.3 verdict rules, or none when they hold."""
    if verdict == "approved" and (
        any(f.severity == "blocking" for f in inputs)
        or any(
            f["severity"] == "blocking" and not f["settled"]
            for f in state["findings"]
        )
    ):
        return GateError(
            "approval requires all earlier blocking findings settled and"
            " no new blocking finding"
        )
    if verdict == "changes_requested" and not any(
        f.severity == "blocking" for f in inputs
    ):
        latest = state["reviews"][-1] if state["reviews"] else None
        if not any(
            f["latest_verification"]
            and f["latest_verification"]["value"] == "NOT FIXED"
            and newer(f["latest_verification"], latest)
            for f in state["findings"]
        ):
            return MagiSquadError(
                "changes_requested requires a blocking finding or NOT"
                " FIXED during this pass"
            )
    return None


def closing_pass_refusal(
    inputs: list[FindingInput], state: dict,
) -> GateError | None:
    """The refusal of a new review that defers a finding while no closing
    pass is in force (#197), or none."""
    if any(item.deferred for item in inputs) and state["closing_pass"] is None:
        return GateError(
            "a deferred finding requires a closing pass in force: no"
            " closing-pass decision is newer than the latest stop and Task"
            " amendment"
        )
    return None


def deferred_hold_refusal(
    inputs: list[FindingInput], state: dict, held: bool,
) -> GateError | None:
    """The refusal of a new review without ``--merge-hold`` while a deferred
    finding needs one (#197), or none.

    A review needs the hold when one of its own entries is deferred, or when
    an earlier deferred finding's latest verification is not ``VERIFIED
    fixed``, whether or not a closing pass is in force.
    """
    if held:
        return None
    earlier = [
        f["finding"] for f in state["findings"]
        if f["deferred"] and not (
            f["latest_verification"]
            and f["latest_verification"]["value"] == "VERIFIED fixed"
        )
    ]
    reasons = []
    if any(item.deferred for item in inputs):
        reasons.append("this review defers a finding")
    if earlier:
        reasons.append(
            "deferred findings are not verified as fixed: "
            + ", ".join(earlier)
        )
    if not reasons:
        return None
    return GateError(
        "a review needs --merge-hold while a deferred finding is not"
        " verified as fixed; " + "; ".join(reasons)
    )


def post_review(
    repository: Repository,
    forge: Forge,
    number: int,
    head: str,
    base: str,
    verdict: str,
    sections: dict[str, str],
    threads: object,
    resume: int | None = None,
    discard_draft: int | None = None,
) -> dict:
    header = render_line(
        "review", pr=number, head=head, base=base, verdict=verdict
    )
    inputs = load_threads(threads)
    lines = commentable_lines(repository.root, base, head)
    # All anchors are checked before even token resolution or a forge read.
    for item in inputs:
        validate_anchor(item.anchor, lines)
    seen = set()
    for item in inputs:
        key = (item.anchor.path, item.anchor.line)
        if key in seen:
            raise MagiSquadError("duplicate finding anchor")
        seen.add(key)
    forge.validate_anchors(tuple(item.anchor for item in inputs))
    compose_review(
        sections, inputs, [f"REV-{i + 1}" for i in range(len(inputs))]
    )
    snapshot = forge.snapshot(number)
    state = state_for(repository, snapshot)
    if snapshot.pr.head != head:
        raise MagiSquadError("review head is not the current PR head")
    if not is_ancestor(repository.root, base, head) or not is_ancestor(
        repository.root, base, state["target"]["base_tip"]
    ):
        raise MagiSquadError(
            "review base must be an ancestor of head and the base branch"
        )
    existing = None
    if resume is not None:
        existing = next(
            (r for r in state["reviews"] if r["id"] == resume), None
        )
        if existing is None or first_line(existing["body"]) != header:
            raise MagiSquadError(
                "--resume must identify a tagged Reviewer review with the same"
                " header"
            )
        listed = existing["findings"]
        if len(listed) != len(inputs) or any(
            f["severity"] != i.severity or f["title"] != i.title
            for f, i in zip(listed, inputs)
        ):
            raise MagiSquadError(
                "--resume requires the same ordered Findings list"
            )
        ids = [f["finding"] for f in listed]
        # Before prepare_review, which can write (#197).
        if any(item.deferred for item in inputs) and section(
            existing["body"], "Merge hold", FALLBACK
        ) is None:
            raise GateError(
                f"review {resume} has no ## Merge hold section, which a"
                " review with a deferred finding needs"
            )
    else:
        start = allocate_id(snapshot)
        ids = [f"REV-{start + i}" for i in range(len(inputs))]
    complete_body = header + "\n\n" + compose_review(sections, inputs, ids)
    # The outcome describes the review as the command's latest read after
    # publishing shows it (#184 decision 7). ``state`` is derived from that
    # read, and is ``None`` until it succeeds and while a later read is
    # under way, so a read that fails gives ``outcome: null``.
    basis: dict = {"id": None, "state": None}
    outcome = review_outcome(
        repository.root, base, head, inputs, ids, existing is not None, basis,
        repository.configuration.review_before_merge_paths,
    )
    if existing is None:
        held = "Merge hold" in sections
        refusal = (
            closing_pass_refusal(inputs, state)
            or deferred_hold_refusal(inputs, state, held)
            or verdict_refusal(verdict, inputs, state)
        )
        drafts = forge.drafts_to_submit(
            snapshot.reviews, discard_draft=discard_draft,
        )
        if refusal is None and drafts:
            # The rules hold on the read; check them again as status will
            # once prepare_review has submitted the drafts (#187), the hold
            # a deferred finding needs included (#197).
            submitted = derive(
                with_submitted(snapshot, drafts), repository.configuration,
                (), state["target"]["base"],
                lambda a, b: is_ancestor(repository.root, a, b),
                base_tip=state["target"]["base_tip"],
            )
            refusal = (
                deferred_hold_refusal(inputs, submitted, held)
                or verdict_refusal(verdict, inputs, submitted)
            )
            if refusal is not None:
                refusal = type(refusal)(
                    f"{refusal}; {DRAFTS_COUNTED}"
                    f' {", ".join(str(d) for d in drafts)}'
                )
        if refusal is not None:
            raise refusal
        forge.prepare_review(
            number, reviews=snapshot.reviews, discard_draft=discard_draft,
        )
        comments = tuple(
            ReviewComment(item.anchor, item.root(fid))
            for item, fid in zip(inputs, ids)
        )
        publication = ReviewPublication(
            head,
            requested_state(verdict),
            complete_body,
            complete_body + "\n\n" + unanchored_section(
                [(fid, comment.body) for fid, comment in zip(ids, comments)]
            ),
            comments, base,
        )
        review = forge.post_review(number, publication)
        review_id = review.evidence.id
    else:
        # Forgejo refuses here over a pending draft: no outcome (REV-4).
        forge.prepare_review(
            number, reviews=snapshot.reviews, discard_draft=discard_draft,
        )
        review_id = existing["id"]
    # Published, or found by --resume: the event describes this review
    # whatever follows, such as a root that cannot be posted.
    basis["id"] = review_id
    events.outcome(outcome)
    # Read after publication: partial success is recoverable by this exact
    # review ID.
    current = state_for(repository, forge.snapshot(number))
    basis["state"] = current
    failed = []
    for fid, item in zip(ids, inputs):
        finding = find_finding(current, fid)
        if finding["root"] is not None:
            continue
        try:
            # For fallback/resumption the already published text is
            # authoritative.
            root_body = finding["unanchored_body"] or item.root(fid)
            forge.post_root(
                number, head, review_id, item.anchor, root_body,
            )
        except ForgeError as error:
            failed.append(f"{fid}: {error}")
    if failed:
        raise ForgeError(
            f"review {review_id} published; missing roots:"
            f' {"; ".join(failed)}; use review post --resume {review_id} or'
            " thread open"
        )
    # The read after posting the roots decides from here on, also when it
    # fails, and holds the anchors the forge kept (REV-15).
    basis["state"] = None
    final = state_for(repository, forge.snapshot(number))
    basis["state"] = final
    missing = [fid for fid in ids if find_finding(final, fid)["unanchored"]]
    if missing:
        raise ForgeError(
            f"review {review_id} published; forge omitted roots:"
            f' {", ".join(missing)}; use --resume {review_id}'
        )
    return {
        "review_id": review_id,
        "head": head,
        "verdict": verdict,
        "findings": ids,
        "resumed": resume is not None,
    }


def compose_reply(
    body: str,
    *,
    disposition: str | None = None,
    sha: str | None = None,
    decision: int | None = None,
    not_pursued: bool = False,
    deferred_to: int | None = None,
    verification: str | None = None,
) -> str:
    """Write the tagged first line and reason prefix from the options."""
    prose = body.strip()
    # Emphasis does not hide a hand-written tagged line from this check.
    start = first_line(prose).lstrip(" \t*_`")
    if start.startswith(PREFIXES):
        option = (
            "--disposition" if start.startswith("DISPOSITION")
            else "--verification"
            if start.startswith(("VERIFIED", "NOT FIXED"))
            else "--disposition or --verification"
        )
        raise MagiSquadError(
            f"reply body must start with prose; supply the tagged line with"
            f" {option}"
        )
    if start.startswith(("Not pursued:", "Deferred to #")):
        raise MagiSquadError(
            "reply body must start with prose; supply the reason prefix with"
            " --not-pursued or --deferred-to <issue>"
        )
    if not_pursued:
        if not prose:
            raise MagiSquadError("--not-pursued requires a reason in --body")
        prose = "Not pursued: " + prose
    elif deferred_to is not None:
        prose = f"Deferred to #{deferred_to}:" + (" " + prose if prose else "")
    if disposition == "evidence" and not prose:
        raise MagiSquadError(
            "--disposition evidence requires a --body that says what was"
            " supplied and where"
        )
    if disposition is not None:
        line = render_line(
            "disposition", disposition=disposition, sha=sha,
            decision=decision,
        )
    elif verification is not None:
        line = render_line("verification", verification=verification)
    else:
        return prose
    return line + ("\n\n" + prose if prose else "")


def reply_thread(
    repository: Repository,
    forge: Forge,
    number: int,
    fid: str,
    body: str,
    *,
    disposition: str | None = None,
    sha: str | None = None,
    decision: int | None = None,
    not_pursued: bool = False,
    deferred_to: int | None = None,
    verification: str | None = None,
) -> dict:
    body = compose_reply(
        body,
        disposition=disposition,
        sha=sha,
        decision=decision,
        not_pursued=not_pursued,
        deferred_to=deferred_to,
        verification=verification,
    )
    state = state_for(repository, forge.snapshot(number))
    finding = find_finding(state, fid)
    if finding["root"] is None:
        raise GateError("finding has no root; use thread open first")
    if forge.role == "implementer" and finding["severity"] == "optional":
        if disposition is None:
            raise MagiSquadError("optional thread requires --disposition")
        # A deferred finding is always tracked in an issue (#197).
        if (finding["deferred"] and disposition == "rejected"
                and deferred_to is None):
            raise MagiSquadError(
                f"{fid} is a deferred finding: its rejection requires"
                " --deferred-to <issue>, not --not-pursued"
            )
        if deferred_to is not None:
            record = forge.issue(deferred_to)
            if record["is_pull_request"] or record["state"] != "open":
                raise MagiSquadError(
                    f"--deferred-to {deferred_to} requires an open issue"
                )
        elif disposition == "rejected" and not not_pursued:
            raise MagiSquadError(
                "optional rejection requires --not-pursued with a reason or"
                " --deferred-to <issue>"
            )
    elif not_pursued or deferred_to is not None:
        raise MagiSquadError(
            "--not-pursued and --deferred-to apply only to an optional thread"
        )
    if sha is not None:
        if run_git(
            repository.root, "cat-file", "-e", f"{sha}^{{commit}}"
        ).returncode or is_ancestor(
            repository.root, sha, finding["opening_head"]
        ):
            raise MagiSquadError(
                "fixed SHA must name a local commit absent from the finding"
                " opening head"
            )
    if decision is not None:
        problem = cited_decision_problem(
            state["decisions"], state["reviews"], finding, decision
        )
        if problem:
            raise MagiSquadError(f"--decision: {problem}")
    reply = forge.reply(number, finding["root"]["id"], body)
    events.outcome(lambda: {
        "disposition": disposition,
        "verification": verification,
        "rejection": (
            "not-pursued" if not_pursued
            else "deferred" if deferred_to is not None else None
        ),
    })
    return asdict(reply)


def open_thread(
    repository: Repository,
    forge: Forge,
    number: int,
    fid: str,
    anchor: Anchor,
) -> dict:
    state = state_for(repository, forge.snapshot(number))
    finding = find_finding(state, fid)
    if finding["root"] is not None:
        raise MagiSquadError("finding already has a root")
    if not finding["unanchored_body"]:
        raise MagiSquadError(
            "review has no Unanchored findings text to recover"
        )
    validate_anchor(
        anchor,
        commentable_lines(
            repository.root, finding["opening_base"], finding["opening_head"]
        ),
    )
    return asdict(
        forge.post_root(
            number, finding["opening_head"], finding["opening_review"],
            anchor, finding["unanchored_body"],
        )
    )


def resolve_thread(
    repository: Repository, forge: Forge, number: int, fid: str
) -> dict:
    if not forge.can_resolve_threads:
        raise ForgeError("thread resolve is not supported on this forge")
    state = state_for(repository, forge.snapshot(number))
    finding = find_finding(state, fid)
    if finding["severity"] == "blocking" and not finding["settled"]:
        raise GateError("blocking finding is not settled")
    if finding["node_id"] is None:
        raise MagiSquadError("finding has no forge thread node ID")
    return forge.resolve(finding["node_id"])


def refuse_kind_for_state(kind: str | None, state: dict) -> None:
    """Refuse a general kind that contradicts the PR's derived state."""
    stopped = state["gates"]["stopped"]
    task = state["effective_task"]
    # A stop's reason is its latest STOPPED's, while the PR is stopped.
    budget_stop = stopped and state["stops"][-1]["reason"] == "budget"
    if kind == "continuation" and not stopped:
        raise GateError("kind continuation requires a stopped PR")
    if kind == "closing-pass" and not budget_stop:
        raise GateError(
            "kind closing-pass requires a PR stopped with reason=budget; "
            + (
                f'the latest STOPPED has reason={state["stops"][-1]["reason"]}'
                if stopped else "the PR is not stopped"
            )
        )
    if kind in ("budget", "answer") and stopped:
        raise GateError(
            "the PR is stopped: the decision that continues it is kind"
            + (" continuation or closing-pass" if budget_stop
               else " continuation")
            + f", not {kind}"
        )
    if kind == "hold-release" and state["merge_hold"] is None:
        raise GateError(
            "kind hold-release requires a merge hold in the latest tagged"
            " review"
        )
    if kind == "task-approval" and (task is None or copied_task(task)):
        raise GateError(
            "kind task-approval requires a drafted Task; "
            + ("the PR body has no valid ## Task" if task is None else
               "this PR's Task is the unreworded copy of its issue")
        )


def record_value(value: str | None) -> str | None:
    """A derived Decision record value as an outcome records it (REV-13).

    ``derive`` names a decision without an accepted record line
    ``unknown`` and a standing merge instruction ``merge-instruction``;
    an outcome records ``null`` for both.
    """
    return None if value in ("unknown", "merge-instruction") else value


def post_decision(
    repository: Repository,
    forge: Forge,
    number: int,
    finding: str,
    body: str,
    budget: int | None = None,
    task: str | None = None,
    merge_instruction: str | None = None,
    kind: str | None = None,
    recommendation: str | None = None,
) -> dict:
    header = render_line("decision", finding=finding, budget=budget)
    body = body.strip()
    if opens_with(body, "Standing merge instruction"):
        raise MagiSquadError(
            "decision body must not open with a standing merge sentence; use"
            " --merge-instruction record or withdraw"
        )
    if opens_with(body, DECISION_RECORD):
        raise MagiSquadError(
            "decision body must not open with a Decision record line; use"
            " --kind and --recommendation"
        )
    if merge_instruction is not None:
        if kind is not None or recommendation is not None:
            raise MagiSquadError(
                "--kind and --recommendation do not apply to a standing"
                " merge instruction or withdrawal"
            )
        sentence = {"record": MERGE_INSTRUCTION, "withdraw": MERGE_WITHDRAWAL}
        body = sentence[merge_instruction] + ("\n\n" + body if body else "")
    elif finding == "none" and kind is None:
        raise MagiSquadError(
            "a general decision requires --kind "
            + "|".join(GENERAL_KINDS)
        )
    elif recommendation is None:
        raise MagiSquadError(
            "decision post requires --recommendation "
            + "|".join(RECOMMENDATIONS)
        )
    if not body or parse_line(first_line(body)) is not None:
        raise MagiSquadError(
            "decision body must contain decision prose without a protocol"
            " header"
        )
    if task is not None:
        task = validate_section(task, "Task")
        if finding != "none":
            raise MagiSquadError("Task amendment requires --finding none")
    if section(body, "Task") is not None:
        raise MagiSquadError("supply a Task amendment through --task")
    validate_merge_directive(body, finding, budget, task)
    if merge_instruction is None:
        kind = kind or "finding"
        problem = record_conflict(kind, finding, budget, task)
        if problem:
            raise MagiSquadError(problem)
        body = render_record(kind, recommendation) + "\n\n" + body
    snapshot = forge.snapshot(number)
    if task is not None:
        # Before the decision is posted, so its Task can always be mirrored.
        refuse_partial_closing(snapshot.pr.evidence.body, task, "Task")
    state = state_for(repository, snapshot)
    if finding != "none":
        find_finding(state, finding)
    refuse_kind_for_state(kind, state)
    latest = state["decisions"][-1] if state["decisions"] else None
    # A repeated amendment repairs its mirror without a second decision or
    # budget effect.
    if task is not None and latest and latest.get("task") == task:
        decision = latest
        reused = True
    else:
        if budget is not None and budget <= state["budget"]["used"]:
            raise GateError(
                "decision budget must exceed the used review count"
            )
        full_body = header + "\n\n" + body
        if task is not None:
            full_body += "\n\n" + task
        decision = asdict(forge.comment(number, full_body))
        reused = False

    def outcome() -> dict:
        # A reused decision is described as the forge holds it, not as this
        # run asked: by its accepted Decision record line, and null without
        # one (REV-13). Its header holds its budget. Only the recorder runs
        # this, after the command (REV-20).
        recorded = (
            (record_value(latest["kind"]), latest["merge_directive"],
             record_value(latest["recommendation"]), latest.get("budget"))
            if reused else (kind, merge_instruction, recommendation, budget)
        )
        return {
            "kind": recorded[0],
            "merge_instruction": recorded[1],
            "recommendation": recorded[2],
            "budget": recorded[3],
            "task_amended": task is not None,
            "reused": reused,
        }
    events.outcome(outcome)
    if task is not None:
        try:
            # Re-read before mirroring so a newer report is retained.
            pr = forge.pr(number)
            forge.update_body(
                number, replace_section(pr.evidence.body, "Task", task + "\n")
            )
        except MagiSquadError as error:
            raise RetainedError(
                f'decision {decision["id"]} is published; Task mirror failed:'
                f" {error}; rerun with the same --task"
            ) from None
    return {
        "decision": decision,
        "reused": reused,
        "task_mirrored": task is not None,
    }


def post_stop(
    forge: Forge, number: int, head: str, reason: str, body: str
) -> dict:
    header = render_line("stop", head=head, reason=reason)
    if not body.strip() or parse_line(first_line(body)) is not None:
        raise MagiSquadError(
            "stop body must summarize the remaining problems without a"
            " protocol header"
        )
    comment = forge.comment(number, header + "\n\n" + body.strip())
    events.outcome(lambda: {"reason": reason})
    return asdict(comment)
