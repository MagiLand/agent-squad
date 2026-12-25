"""The Implementer that owns an issue or a pull request, and the two commands
that set it: ``issue start`` and ``issue reassign`` (spec §5.2, #128)."""

from __future__ import annotations

from pathlib import Path
from typing import TypedDict

from .forge import Forge
from .initialization import (
    GateError,
    MagiSquadError,
    Repository,
    RetainedError,
    Worktree,
    git_output,
    list_worktrees,
    run_git,
)
from .merging import (
    entry_remains,
    implementation_records,
    linked_record,
    named_implementations,
    new_implementation,
    ownership_lock,
    read_implementation,
    write_implementation,
)


class UnfinishedIssue(TypedDict):
    """A started issue whose worktree is still there."""

    issue: int
    # Null while the issue has no pull request.
    pr: int | None
    worktree: str


def configured_names(repository: Repository) -> tuple[str, ...]:
    return repository.configuration.implementer.agent_names


def issue_worktree(repository: Repository, issue: int) -> Path:
    root = repository.resolve_root(repository.configuration.worktree_root)
    return root / f"issue-{issue}"


def registered_worktree(
    repository: Repository, path: Path,
) -> Worktree | None:
    return next(
        (w for w in list_worktrees(repository.primary) if w.root == path),
        None,
    )


def reassign_command(issue: int, name: str = "<name>") -> str:
    return (
        f"magi-squad issue reassign --as implementer --issue {issue}"
        f" --to {name}"
    )


def recorded_owner(repository: Repository, record: Path) -> str:
    """The owner that a record gives when several names are configured."""
    owner = read_implementation(repository, record)
    name = owner.get("implementer")
    if name in configured_names(repository):
        return name
    reason = (
        "is version 1 and names no Implementer" if name is None
        else f"names {name!r}, which is not a configured Implementer"
    )
    raise MagiSquadError(
        f"issue #{owner['issue']} has no owner: its ownership record {record}"
        f" {reason}; on the Developer's instruction, run"
        f" {reassign_command(owner['issue'])}"
    )


def issue_owner(repository: Repository, issue: int) -> str:
    """The owner of a started issue. Without one the error exits 1, and a
    record that is not valid exits 3."""
    names = configured_names(repository)
    if len(names) == 1:
        return names[0]
    path = issue_worktree(repository, issue)
    if registered_worktree(repository, path) is None:
        raise MagiSquadError(
            f"issue #{issue} has no owner: no worktree is registered at"
            f" {path}"
        )
    record = linked_record(repository, path)
    if not entry_remains(record):
        raise MagiSquadError(
            f"issue #{issue} has no owner: its worktree {path} has no"
            " ownership record; on the Developer's instruction, run"
            f" {reassign_command(issue)}"
        )
    return recorded_owner(repository, record)


def pr_owner(repository: Repository, pr: int) -> str:
    """The owner of a pull request, with the errors of ``issue_owner``."""
    names = configured_names(repository)
    if len(names) == 1:
        return names[0]
    found = [record for _, _, record in named_implementations(repository, pr)]
    if len(found) != 1:
        raise MagiSquadError(
            f"PR #{pr} has no owner: " + (
                "several ownership records name it: "
                + ", ".join(map(str, found)) if found
                else "no ownership record of a worktree under the worktree"
                " root names it"
            ) + "; the Developer inspects the worktrees"
        )
    return recorded_owner(repository, found[0])


def reported_pr_owner(repository: Repository, pr: int) -> str | None:
    """The owner as ``status`` reports it: null in place of an error."""
    try:
        return pr_owner(repository, pr)
    except (MagiSquadError, OSError):
        return None


def reported_issue_owner(repository: Repository, issue: int) -> str | None:
    """The owner as ``issue view`` reports it: null in place of an error,
    and null for an issue that has not started."""
    try:
        path = issue_worktree(repository, issue)
        if registered_worktree(repository, path) is None:
            return None
        return issue_owner(repository, issue)
    except (MagiSquadError, OSError):
        return None


def unfinished_issues(
    repository: Repository, name: str,
) -> list[UnfinishedIssue]:
    """The issues that an Implementer has started and not finished: those
    with a valid record of this owner. A valid record is in the Git
    directory of the worktree ``<worktree_root>/issue-<N>``, and Git
    registers a worktree for as long as it has that directory."""
    names = configured_names(repository)
    found: list[UnfinishedIssue] = []
    for record in implementation_records(repository):
        try:
            owner = read_implementation(repository, record)
        except RetainedError:
            continue
        if name == (
            names[0] if len(names) == 1 else owner.get("implementer")
        ):
            found.append({
                "issue": owner["issue"], "pr": owner["pr"],
                "worktree": owner["path"],
            })
    return sorted(found, key=lambda entry: entry["issue"])


def chosen_name(repository: Repository, to: str | None) -> str:
    names = configured_names(repository)
    listed = ", ".join(names)
    if to is None:
        if len(names) > 1:
            raise MagiSquadError(
                f"--to is required, because several Implementers are"
                f" configured: {listed}"
            )
        return names[0]
    if to not in names:
        raise MagiSquadError(
            f"--to {to!r} names no configured Implementer; configured:"
            f" {listed}"
        )
    return to


def local_branch(repository: Repository, branch: str) -> bool:
    ref = f"refs/heads/{branch}"
    result = run_git(
        repository.primary, "show-ref", "--verify", "--quiet", ref
    )
    if result.returncode not in (0, 1):
        raise MagiSquadError(result.stderr.strip())
    return result.returncode == 0


def refuse_branch(repository: Repository, branch: str) -> None:
    """Refuse a name that is not valid, the base branch, or one in use."""
    # Git also expands forms such as @{-1}; only a plain name comes back
    # unchanged.
    checked = run_git(
        repository.primary, "check-ref-format", "--branch", branch
    )
    if checked.returncode or checked.stdout.rstrip("\n") != branch:
        raise MagiSquadError(f"--branch is not a valid branch name: {branch}")
    if branch == repository.configuration.base_branch:
        raise MagiSquadError(f"--branch is the base branch: {branch}")
    if local_branch(repository, branch):
        raise MagiSquadError(f"the branch {branch} exists already")
    ref = f"refs/heads/{branch}"
    remote = git_output(
        repository.primary, "ls-remote", "--heads", "origin", ref
    )
    # A branch name can hold characters at which split() would divide it.
    if any(line.split("\t")[1:] == [ref] for line in remote.split("\n")):
        raise MagiSquadError(f"the branch {branch} exists already on origin")


def refuse_started(repository: Repository, issue: int, path: Path) -> None:
    """Refuse an issue whose worktree path is taken."""
    if registered_worktree(repository, path) is None:
        if entry_remains(path):
            raise MagiSquadError(
                f"{path} exists already and is not a registered worktree"
            )
        return
    message = f"issue #{issue} has started: its worktree is {path}"
    try:
        recorded = entry_remains(linked_record(repository, path))
    except (MagiSquadError, OSError) as error:
        raise MagiSquadError(f"{message}; {error}") from None
    if not recorded:
        message += (
            "; it has no ownership record; on the Developer's instruction,"
            f" run {reassign_command(issue)}"
        )
    raise MagiSquadError(message)


def start_issue(
    repository: Repository, forge: Forge, issue: int, branch: str,
    to: str | None, *, accept_unfinished: bool = False,
) -> dict:
    """Create the issue's worktree, branch, and ownership record.

    Nothing is created before every check has passed. The command creates
    the directory itself, because only one of two starts of the same issue
    can: ``git worktree add`` alone lets both succeed.
    """
    name = chosen_name(repository, to)
    record = forge.issue(issue)
    if record["number"] != issue:
        raise MagiSquadError(
            f"the forge answered with issue #{record['number']} for"
            f" issue #{issue}"
        )
    if record["is_pull_request"]:
        raise MagiSquadError(f"#{issue} is a pull request, not an issue")
    if record["state"] != "open":
        raise MagiSquadError(f"issue #{issue} is not open")
    # Before the branch: a repeated start names the worktree, not its branch.
    path = issue_worktree(repository, issue)
    refuse_started(repository, issue, path)
    refuse_branch(repository, branch)
    blockers = forge.issue_dependencies(issue)["blocked_by"]
    waiting = [
        f"{b['repository']}#{b['number']}" for b in blockers or ()
        if b["state"] == "open"
    ]
    if waiting:
        raise GateError(
            f"issue #{issue} is blocked by open issues: {', '.join(waiting)}"
        )
    unfinished = unfinished_issues(repository, name)
    if unfinished and not accept_unfinished:
        raise GateError(
            f"Implementer {name!r} owns unfinished issues: " + "; ".join(
                f"#{entry['issue']} ("
                + (f"PR #{entry['pr']}" if entry["pr"] else "no PR")
                + f", {entry['worktree']})" for entry in unfinished
            ) + "; --accept-unfinished starts another one, only on the"
            " Developer's explicit instruction"
        )
    base_branch = repository.configuration.base_branch
    tracking = f"refs/remotes/origin/{base_branch}"
    git_output(
        repository.primary, "fetch", "origin",
        f"+refs/heads/{base_branch}:{tracking}",
    )
    base = git_output(
        repository.primary, "rev-parse", "--verify", f"{tracking}^{{commit}}"
    )
    add_worktree(repository, issue, path, branch, base, name)
    try:
        written = linked_record(repository, path)
        with ownership_lock(written):
            if entry_remains(written):
                raise MagiSquadError("another command has written one")
            write_implementation(written, new_implementation(
                repository, path, branch, issue, name))
    except (MagiSquadError, OSError, ValueError) as error:
        raise RetainedError(
            f"issue #{issue} has started in {path}, but its ownership record"
            f" could not be written: {error}; run"
            f" {reassign_command(issue, name)} to write it"
        ) from None
    return {
        "issue": issue,
        "implementer": name,
        "branch": branch,
        "worktree": str(path),
        "base": base,
        "accepted_unfinished": unfinished,
        # False: the forge did not show which issues block this one.
        "blockers_shown": blockers is not None,
    }


def add_worktree(
    repository: Repository, issue: int, path: Path, branch: str, base: str,
    name: str,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        path.mkdir()
    except FileExistsError:
        raise MagiSquadError(
            f"{path} exists already; another start may have created it"
        ) from None
    try:
        git_output(
            repository.primary, "worktree", "add", "--no-track", "-b",
            branch, str(path), base,
        )
    except MagiSquadError as error:
        # Git may have registered the worktree before it failed, for
        # example when a post-checkout hook fails.
        if registered_worktree(repository, path) is not None:
            raise RetainedError(
                f"git worktree add failed: {error}; the worktree {path} is"
                " registered without an ownership record; inspect it, and"
                f" run {reassign_command(issue, name)} to keep it"
            ) from None
        left = ""
        try:
            path.rmdir()
        except FileNotFoundError:
            pass
        except OSError:
            left += f"; {path} is not empty and stays"
        if local_branch(repository, branch):
            left += (
                f"; the branch {branch} stays, so a new start needs another"
                " branch name"
            )
        raise MagiSquadError(
            f"git worktree add failed: {error}{left}"
        ) from None


def reassign_issue(repository: Repository, issue: int, to: str) -> dict:
    """Record another owner for a started issue; no forge or Herdr call."""
    name = chosen_name(repository, to)
    path = issue_worktree(repository, issue)
    worktree = registered_worktree(repository, path)
    if worktree is None:
        raise MagiSquadError(f"no worktree is registered at {path}")
    if worktree.branch is None:
        raise MagiSquadError(f"no branch is checked out in {path}")
    record = linked_record(repository, path)
    previous = None
    with ownership_lock(record):
        if entry_remains(record):
            owner = read_implementation(repository, record)
            previous = owner.get("implementer")
            changed = previous != name
            owner = {**owner, "schema_version": 2, "implementer": name}
        else:
            owner = new_implementation(
                repository, path, worktree.branch.removeprefix("refs/heads/"),
                issue, name,
            )
            changed = True
        if changed:
            write_implementation(record, owner)
    return {
        "issue": issue,
        "implementer": name,
        # Null: there was no record, or one of version 1.
        "previous": previous,
        "changed": changed,
        "pr": owner["pr"],
        "worktree": str(path),
        "other_unfinished": [
            entry for entry in unfinished_issues(repository, name)
            if entry["issue"] != issue
        ],
    }
