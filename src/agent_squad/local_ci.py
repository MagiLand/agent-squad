"""A local CI run in place of checks that no runner takes (#236).

`pr local-ci` runs the repository's own script on a clean checkout of the
pull request's exact head and records the result as one comment. The script
is the pull request's code, run with the Developer's access (spec §4.4).
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import hashlib
import os
from pathlib import Path
import platform
import re
import secrets
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unicodedata

from .anchors import (
    BUILTIN_MAGIC, PATH_GROUPS, group_pathspecs, path_diff,
    pathspec_environment,
)
from .commands import (
    FAILED_LOG_LINES, log_excerpt, read_checks, review_base, workflow_paths,
)
from .conventions import render_line
from .forge import Check, Forge, PullRequest, visible
from .initialization import (
    AgentSquadError, GateError, LocalCIConfiguration, Repository,
    list_worktrees, run_git,
)
from .merging import owned_implementation

# Names inside the per-PR scratch directory. The checkout's name is fixed, so
# that a run finds what an interrupted one left.
LOCK_NAME = "local-ci.lock"
CHECKOUT_NAME = "local-ci-checkout"
MARK_NAME = "agent-squad-local-ci"
# A longer line of the comment's excerpt is cut there.
EXCERPT_WIDTH = 400
# Git may copy a large repository; the script itself has no limit.
CLONE_TIMEOUT = 900
TOKEN_VARIABLES = (
    "GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN",
    "GITHUB_ENTERPRISE_TOKEN",
)
# The variables that point Git at a repository other than the one of its
# working directory. With one of them set, the clone's checkout or the
# script's own Git commands would act on the Developer's repository, and
# ``search_path`` would look at another repository than Git does.
REPOSITORY_VARIABLES = (
    "GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR", "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_NAMESPACE", "GIT_PREFIX",
)


@contextmanager
def plain_git(start: Path) -> Iterator[dict[str, str]]:
    """Keep this command's own Git calls apart from the change.

    It covers the whole command, which is called in ``start``, and gives the
    environment for the script: the Developer's own, less the tokens.

    Git, and every other program, is looked for outside the checkouts of the
    repository, and Git runs no hook. A replacement ref or a graft of the
    Developer's repository shows Git another commit than the one an ID names,
    and the clone has neither: a change to the script could be hidden from
    the refusals and still run.
    """
    before = dict(os.environ)
    script = script_environment()
    try:
        # Only ``git config`` obeys GIT_CONFIG, so ``without_hooks`` would
        # read other settings than the Git calls after it.
        for name in (*REPOSITORY_VARIABLES, "GIT_CONFIG"):
            os.environ.pop(name, None)
        os.environ.update({
            "PATH": search_path(start),
            "GIT_NO_REPLACE_OBJECTS": "1",
            # A path that cannot exist: Git comments on a file that does.
            "GIT_GRAFT_FILE": f"{os.devnull}/none",
        })
        os.environ.update(without_hooks(start, os.environ))
        yield script
    finally:
        os.environ.clear()
        os.environ.update(before)


def without_hooks(
    start: Path, environment: Mapping[str, str],
) -> dict[str, str]:
    """What ``environment`` needs so that Git runs no hook and no monitor.

    A setting may name either by a path that leads into a checkout of the
    change, as Husky's does. Since 2.54 Git also has hooks that its settings
    define, which ``core.hooksPath`` leaves on; each that the settings in
    ``start`` define is turned off by name.
    """
    result = run_git(
        start, "config", "-z", "--name-only", "--get-regexp",
        r"^hook\..*\.command$", environment=environment,
    )
    # 1: no such setting.
    if result.returncode not in (0, 1):
        raise AgentSquadError(
            "cannot read Git's settings: " + result.stderr.strip())
    settings = [("core.hooksPath", os.devnull), ("core.fsmonitor", "false")]
    settings += [
        (key.removesuffix("command") + "enabled", "false")
        for key in sorted(set(result.stdout.split("\0")) - {""})
    ]
    # Git has just read the number.
    count = int(environment.get("GIT_CONFIG_COUNT") or 0)
    variables = {"GIT_CONFIG_COUNT": str(count + len(settings))}
    for number, (key, value) in enumerate(settings, count):
        variables[f"GIT_CONFIG_KEY_{number}"] = key
        variables[f"GIT_CONFIG_VALUE_{number}"] = value
    # The settings of an outer ``git -c`` win over those variables.
    outer = environment.get("GIT_CONFIG_PARAMETERS")
    if outer:
        variables["GIT_CONFIG_PARAMETERS"] = " ".join((outer, *(
            f"{git_quoted(key)}={git_quoted(value)}"
            for key, value in settings
        )))
    return variables


def git_quoted(text: str) -> str:
    """``text`` as Git quotes it in GIT_CONFIG_PARAMETERS."""
    return "'" + text.replace("'", "'\\''") + "'"


def search_path(start: Path) -> str:
    """PATH without its relative entries and without the checkouts of the
    repository around ``start``, which can hold programs of the change, nor
    an entry whose ``git`` or ``gh`` is a link into one."""
    try:
        own = next(common_directories(start), None)
    except (OSError, RuntimeError, ValueError) as error:
        raise AgentSquadError(
            f"cannot read the Git directory of {start}: {error}") from None
    if own is None:
        # Then no entry can be told from a checkout, and nothing can be done.
        raise AgentSquadError("a non-bare Git worktree is required")
    # An empty value would mean the current directory.
    return os.pathsep.join(
        entry for entry in os.get_exec_path()
        if os.path.isabs(entry) and not any(
            in_checkout(Path(entry, name), own) for name in ("", "git", "gh"))
    ) or os.defpath


def in_checkout(path: Path, own: Path) -> bool:
    """Whether ``path`` lies in a checkout of the repository ``own``, or
    in one that a local CI run made. When that cannot be told, it does."""
    try:
        path = path.resolve()
        return any(
            part.casefold().startswith(CHECKOUT_NAME) for part in path.parts
        ) or any(
            common.samefile(own) for common in common_directories(path)
        )
    # Python before 3.13 raises RuntimeError for a link to itself.
    except (OSError, RuntimeError, ValueError):
        return True


def common_directories(path: Path) -> Iterator[Path]:
    """The Git common directory of each checkout around ``path``, the
    innermost first, read without Git: which Git to run depends on it."""
    path = path.resolve()
    for parent in (path, *path.parents):
        git = parent / ".git"
        try:
            found = os.stat(git)
        except (FileNotFoundError, NotADirectoryError):
            continue
        if not stat.S_ISDIR(found.st_mode):
            # A linked worktree has a file that names its own directory.
            git = parent / read_pointer(git).removeprefix("gitdir:").strip()
            try:
                git /= read_pointer(git / "commondir").strip()
            except FileNotFoundError:
                # A submodule, or a directory given by --separate-git-dir.
                pass
        yield git


@dataclass(frozen=True)
class Reason:
    """Why the command may not run now."""

    kind: str
    message: str


@dataclass(frozen=True)
class Log:
    """What the comment says about a run's full log."""

    lines: int
    sha256: str
    excerpt: tuple[str, ...]


@dataclass(frozen=True)
class Run:
    """How the script ended: a negative ``status`` names a signal."""

    status: int
    started: str
    ended: str
    log: Path


def pr_local_ci(
    repository: Repository, forge: Forge, number: int,
    environment: dict[str, str], *, check: bool = False,
) -> dict:
    """Run the configured script at the PR's head and post its result.

    With ``check`` nothing runs and the reasons against a run are reported.
    The caller is in ``plain_git``, which gives the script's ``environment``.
    """
    pr = read_pr(forge, number)
    scratch = Path(workflow_paths(repository, pr=number)["scratch"])
    reasons = refusals(repository, forge, pr, scratch)
    if check:
        return {
            "head": pr.head,
            "eligible": not reasons,
            "reasons": [
                {"kind": r.kind, "message": r.message} for r in reasons
            ],
        }
    if reasons:
        raise GateError(refusal_text(reasons))
    config = repository.configuration.local_ci
    if scratch.is_symlink():
        raise AgentSquadError(f"scratch directory is a symlink: {scratch}")
    scratch.mkdir(parents=True, exist_ok=True)
    lock = take_lock(scratch)
    if lock is None:
        raise GateError(refusal_text([already_running(number)]))
    try:
        return run_locked(
            forge, pr, config, repository.configuration.implementer
            .forge_account, Checkout(
                scratch / CHECKOUT_NAME, repository.primary, lock),
            environment,
        )
    finally:
        os.close(lock)


def read_pr(forge: Forge, number: int) -> PullRequest:
    pr = forge.pr(number)
    if pr.number != number:
        raise AgentSquadError(
            f"the forge answered with pull request #{pr.number} instead of"
            f" #{number}"
        )
    return pr


def refusals(
    repository: Repository, forge: Forge, pr: PullRequest, scratch: Path,
) -> list[Reason]:
    """Every reason against a run, in the order of spec §10.2's table."""
    config = repository.configuration.local_ci
    found = []
    if config is None:
        found.append(Reason(
            "not_configured", "the configuration has no local_ci",
        ))
    if pr.state != "open":
        found.append(Reason(
            "pr_not_open", f"pull request #{pr.number} is not open",
        ))
    try:
        owned_implementation(repository, pr.number, pr.head_branch, pr.head)
    except AgentSquadError as error:
        found.append(Reason("not_own_pr", str(error)))
    record, checks = read_checks(forge, pr.head)
    late = check_reasons(pr.head, record, checks, config)
    if lock_is_held(scratch):
        late.append(already_running(pr.number))
    try:
        base = review_base(repository, pr)[1]
        found.extend(content_reasons(repository.root, base, pr.head, config))
    except AgentSquadError:
        # The commits of a pull request that is refused anyway, such as a
        # closed one, may be gone; the reasons found so far stand.
        if not found:
            raise
    return found + late


def content_reasons(
    root: Path, base: str, head: str, config: LocalCIConfiguration | None,
) -> list[Reason]:
    """The reasons that lie in the change itself: they hold for the head."""
    reasons = []
    touched = excluded_files(root, base, head, config)
    if touched:
        reasons.append(Reason(
            "excluded_path",
            "the change touches files that rule a local run out: "
            + ", ".join(shown(path) for path in touched),
        ))
    if config is not None and not is_executable(root, head, config.script):
        reasons.append(Reason(
            "script_missing",
            f"{shown(config.script)} is not a regular, executable file of"
            f" {head}",
        ))
    return reasons


def excluded_files(
    root: Path, base: str, head: str, config: LocalCIConfiguration | None,
) -> list[str]:
    """The touched files that rule a local run out, by the rules of §6.6."""

    def names(specs: tuple[str, ...] = ()) -> list[str]:
        output = path_diff(root, base, head, "--name-only", specs)
        return output.split("\0")[:-1]

    touched = set(names(group_pathspecs(PATH_GROUPS["ci"], BUILTIN_MAGIC)))
    if config is not None:
        # On a file system that ignores case, a file whose path differs from
        # the script's only in case would run in its place, and so would a
        # symbolic link in place of one of its directories.
        parts = config.script.split("/")
        paths = {
            folded("/".join(parts[:end])) for end in range(1, len(parts) + 1)
        }
        touched.update(name for name in names() if folded(name) in paths)
        if config.excluded_paths:
            touched.update(names(
                group_pathspecs(config.excluded_paths, "top,glob")
            ))
    return sorted(touched)


def folded(path: str) -> str:
    """``path`` as a file system that ignores case and Unicode composition
    compares it."""
    return unicodedata.normalize(
        "NFD", unicodedata.normalize("NFD", path).casefold()
    )


def is_executable(root: Path, head: str, script: str) -> bool:
    # The name is no pattern, and its bytes are compared as Git has them.
    try:
        result = subprocess.run(
            ["git", "--literal-pathspecs", "ls-tree", "-z", "--full-tree",
             head, "--", script],
            cwd=root, shell=False, capture_output=True, timeout=45,
            env=pathspec_environment(),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise AgentSquadError(f"git ls-tree failed: {error}") from None
    if result.returncode:
        raise AgentSquadError(
            result.stderr.decode("utf-8", "replace").strip()
            or f"git ls-tree exited {result.returncode}"
        )
    entry, _, name = result.stdout.removesuffix(b"\0").partition(b"\t")
    return name == os.fsencode(script) and entry.startswith(b"100755 blob ")


def check_reasons(
    head: str, record: dict, checks: tuple[Check, ...],
    config: LocalCIConfiguration | None,
) -> list[Reason]:
    failed = [check.name for check in checks if check.result == "failed"]
    reasons = []
    if failed:
        reasons.append(Reason(
            "check_failed",
            f"these checks at {head} failed: " + ", ".join(map(shown, failed)),
        ))
    if config is None:
        return reasons
    limit = config.wait_minutes * 60
    now = time.time()
    longest = max((
        (now - instant(check.waiting_since), check.name)
        for check in checks if check.waiting_since is not None
    ), default=None)
    if longest is not None and longest[0] >= limit:
        return reasons
    if record["summary"] == "unavailable":
        message = (
            f"the checks at {head} are unavailable ({record['reason']}), so"
            " no check is known to wait for a runner"
        )
    elif longest is None:
        message = f"no check at {head} waits for a runner"
    else:
        message = (
            f"no check at {head} has waited for a runner for"
            f" {duration(limit)}; the longest wait is"
            f" {duration(longest[0])} ({shown(longest[1])})"
        )
    return [*reasons, Reason("not_waiting", message)]


def instant(text: str) -> float:
    return datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def duration(seconds: float) -> str:
    """Whole minutes and seconds, rounded down."""
    minutes, rest = divmod(max(0, int(seconds)), 60)
    if not minutes:
        return f"{rest} s"
    return f"{minutes} min {rest} s" if rest else f"{minutes} min"


def already_running(number: int) -> Reason:
    return Reason(
        "already_running",
        f"another pr local-ci run for pull request #{number} is still going",
    )


def refusal_text(reasons: list[Reason]) -> str:
    if [r.kind for r in reasons] == ["not_waiting"]:
        return f"not yet: {reasons[0].message}"
    return "no local CI run: " + "; ".join(
        f"{r.kind}: {r.message}" for r in reasons
    )


def lock_is_held(scratch: Path) -> bool:
    """Whether a run holds the lock, without creating its file."""
    try:
        descriptor = os.open(
            scratch / LOCK_NAME, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
        )
    except FileNotFoundError:
        return False
    try:
        # A shared lock, so that two probes never refuse each other.
        fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(descriptor)
    return False


def take_lock(scratch: Path) -> int | None:
    """The descriptor that holds the lock; None when another run holds it.

    No process inherits the descriptor, so the lock ends with this process
    even when the script leaves one of its own running.
    """
    descriptor = os.open(
        scratch / LOCK_NAME,
        os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600,
    )
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(descriptor)
        return None
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


@dataclass(frozen=True)
class Checkout:
    """The clone a run works in, which only a run may delete.

    Each run draws a random mark and writes it to the lock file, whose held
    descriptor is ``lock``. A clone is made, and deleted, under a name that
    holds the mark. Only a complete one, with the mark in its ``.git``, is
    ever moved to ``path``. So wherever a run is killed, the next one knows
    what it left, and anything else at ``path`` lacks the mark. An inode
    number would not do: Linux gives that of a deleted directory to the next.
    """

    path: Path
    primary: Path
    lock: int

    def new_mark(self) -> str:
        mark = secrets.token_hex(16)
        os.ftruncate(self.lock, 0)
        os.pwrite(self.lock, mark.encode("ascii"), 0)
        return mark

    def mark(self) -> str | None:
        """The mark of the latest run; None when there is none."""
        # The script can reach this file, and the mark becomes part of a path.
        content = os.pread(self.lock, 64, 0)
        return (content.decode("ascii")
                if re.fullmatch(rb"[0-9a-f]{32}", content) else None)

    def aside(self, mark: str) -> Path:
        return self.path.with_name(f"{self.path.name}-{mark}")

    def is_marked(self, mark: str) -> bool:
        git = self.path / ".git"
        try:
            return (
                all(stat.S_ISDIR(os.lstat(directory).st_mode)
                    for directory in (self.path, git))
                and read_plain(git / MARK_NAME, 64) == mark.encode("ascii")
            )
        except OSError:
            return False

    def put_in_place(self, mark: str) -> None:
        """Move the complete clone from its name with ``mark`` to ``path``."""
        aside = self.aside(mark)
        with open(aside / ".git" / MARK_NAME, "x", encoding="ascii") as file:
            file.write(mark)
        os.rename(aside, self.path)

    def remove(self) -> str | None:
        """Remove what a run left; the reason when something stays."""
        place = self.path
        try:
            mark = self.mark()
            if mark is not None and os.path.lexists(self.aside(mark)):
                place = self.aside(mark)
                self.discard(place)
                place = self.path
            if not os.path.lexists(self.path):
                return None
            if mark is not None and self.is_marked(mark):
                # Before the move, because Git knows a worktree by its path.
                self.refuse_worktrees(self.path)
                os.rename(self.path, self.aside(mark))
                place = self.aside(mark)
                self.discard(place)
                return None
            try:
                # Nothing is lost with an empty directory.
                self.path.rmdir()
            except OSError:
                return (f"{self.path} was not made by this command, so it was"
                        " not removed")
        # A very deep tree exhausts the recursion of ``rmtree``, and Python
        # before 3.13 raises RuntimeError itself for a link to itself.
        except (AgentSquadError, OSError, RuntimeError) as error:
            return f"the checkout {place} could not be removed: {error}"
        return None

    def discard(self, directory: Path) -> None:
        self.refuse_worktrees(directory)
        shutil.rmtree(directory)

    def refuse_worktrees(self, directory: Path) -> None:
        inside = [str(w.root) for w in list_worktrees(self.primary)
                  if contains(directory, w.root)]
        if inside:
            raise AgentSquadError(
                f"{directory} holds a worktree: {', '.join(inside)}"
            )


def read_pointer(path: Path) -> str:
    """The text of a small file of Git's that names a directory."""
    data = read_plain(path.resolve(), 65536)
    if data is None:
        raise OSError(f"{path} is no regular file")
    return os.fsdecode(data)


def read_plain(path: Path, limit: int) -> bytes | None:
    """The start of a regular file; None for a link and for anything else,
    which could name another file or never answer."""
    descriptor = os.open(
        path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
    )
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            return None
        return os.read(descriptor, limit)
    finally:
        os.close(descriptor)


def contains(directory: Path, path: Path) -> bool:
    """Whether ``path`` is ``directory`` or lies in it, however it is spelled.

    On a file system that ignores letter case Git keeps the spelling that a
    worktree was registered with. A directory that cannot be read raises, so
    that nothing is deleted on a guess.
    """
    if path.is_relative_to(directory.resolve()):
        return True
    own = os.stat(directory)
    for parent in (path, *path.parents):
        try:
            if os.path.samestat(own, os.stat(parent)):
                return True
        except (FileNotFoundError, NotADirectoryError):
            continue
    return False


def run_locked(
    forge: Forge, pr: PullRequest, config: LocalCIConfiguration,
    account: str, checkout: Checkout, environment: dict[str, str],
) -> dict:
    """Run the script in a new checkout and post its result; the caller
    holds the lock."""
    problem = checkout.remove()
    if problem is not None:
        raise AgentSquadError(f"cannot make a new checkout: {problem}")
    try:
        clone(checkout, pr.head)
        run = run_script(config.script, checkout.path, pr.head, environment)
    except AgentSquadError as error:
        problem = checkout.remove()
        raise AgentSquadError(
            f"{error}; nothing was posted"
            + (f"; {problem}" if problem is not None else "")
        ) from None
    except BaseException:
        checkout.remove()
        raise
    problem = checkout.remove()
    result = "passed" if run.status == 0 else "failed"
    log = read_log(run.log)
    system = system_text()
    kept = f"the script {result}, and its log is {run.log}" + (
        f"; {problem}" if problem is not None else ""
    )
    try:
        current = read_pr(forge, pr.number)
    except AgentSquadError as error:
        raise AgentSquadError(
            f"nothing was posted, because pull request #{pr.number} could not"
            f" be read again ({kept}): {error}"
        ) from None
    if current.head != pr.head:
        raise GateError(
            f"nothing was posted: the head of pull request #{pr.number}"
            f" changed from {pr.head} to {current.head} ({kept})"
        )
    if current.state != "open":
        raise GateError(
            f"nothing was posted: pull request #{pr.number} is no longer open"
            f" ({kept})"
        )
    body = comment_body(pr.head, result, config.script, system, run, log)
    try:
        comment = forge.comment(pr.number, body)
        if (comment.author.casefold() != account.casefold()
                or comment.body != body):
            raise AgentSquadError(f"comment {comment.id} response mismatch")
    except AgentSquadError as error:
        raise AgentSquadError(
            "the forge did not confirm the comment with the result, so the"
            f" comment may exist ({kept}): {error}"
        ) from None
    return {
        "head": pr.head,
        "result": result,
        "script": config.script,
        "system": system,
        "started_at": run.started,
        "ended_at": run.ended,
        "exit_status": run.status if run.status >= 0 else None,
        "signal": -run.status if run.status < 0 else None,
        "log": {
            "path": str(run.log), "lines": log.lines, "sha256": log.sha256,
        },
        "comment": {"id": comment.id, "created_at": comment.created_at},
        "checkout_left": problem,
        **({"exit_code": 3} if problem is not None else {}),
    }


def script_environment() -> dict[str, str]:
    """The environment without the tokens and Git's own repository."""
    return {
        key: value for key, value in os.environ.items()
        if key not in TOKEN_VARIABLES + REPOSITORY_VARIABLES
    }


def clone(checkout: Checkout, head: str) -> None:
    """Make a repository of its own, detached at ``head``, with a new mark.

    A linked worktree would share the Developer's branches, and the cleanup
    after a merge keeps a scratch directory that holds one (spec §15). The
    clone's remote is removed for the same reason: it is the Developer's
    repository, which a push would reach.
    """
    # As ``plain_git`` has it, but without the tokens: two of these calls run
    # in the checkout.
    environment = script_environment()
    mark, primary = checkout.new_mark(), str(checkout.primary)
    path = str(checkout.aside(mark))
    for root, arguments in (
        (primary, (
            # Without a template, which could bring a file with the mark.
            "clone", "--quiet", "--no-checkout", "--template=",
            "--origin", "origin", "--", primary, path,
        )),
        (path, ("checkout", "--quiet", "--detach", head)),
        (path, ("remote", "remove", "origin")),
    ):
        if root == path:
            # A conditional include can define a hook for the clone alone.
            environment.update(without_hooks(Path(path), environment))
        try:
            result = subprocess.run(
                ["git", *arguments], cwd=root, shell=False,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=CLONE_TIMEOUT,
                env=environment,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise AgentSquadError(
                f"git {arguments[0]} failed: {error}"
            ) from None
        if result.returncode:
            raise AgentSquadError(
                f"cannot make a checkout of {head}: "
                + (result.stderr.strip() or f"git {arguments[0]} exited"
                   f" {result.returncode}")
            )
    try:
        checkout.put_in_place(mark)
    except OSError as error:
        raise AgentSquadError(
            f"cannot make a checkout of {head}: {error}"
        ) from None


def run_script(
    script: str, checkout: Path, head: str, environment: dict[str, str],
) -> Run:
    """Run the script, with no time limit, and keep in a new log file what
    it had printed when it ended. An interrupt ends the script as well."""
    scratch = checkout.parent
    # A process that the script leaves running still holds this file, and
    # may write to it at any time. It never holds the log.
    with tempfile.TemporaryFile(dir=scratch) as output:
        started = utc_now()
        try:
            status = subprocess.run(
                # Relative to the checkout, so that the name the script knows
                # itself by holds no path of this machine.
                [f"./{script}"], cwd=checkout, shell=False,
                stdin=subprocess.DEVNULL, stdout=output,
                stderr=subprocess.STDOUT, env=environment,
            ).returncode
        except OSError as error:
            raise AgentSquadError(
                f"{shown(script)} could not be started:"
                f" {error.strerror or error}"
            ) from None
        ended = utc_now()
        try:
            log = keep_output(output.fileno(), scratch, head)
        except OSError as error:
            raise AgentSquadError(
                f"the script's output could not be kept: {error}"
            ) from None
    return Run(status, started, ended, log)


def keep_output(output: int, scratch: Path, head: str) -> Path:
    """Copy what the file holds now, and nothing written later."""
    size = os.fstat(output).st_size
    descriptor, name = tempfile.mkstemp(
        prefix=f"local-ci-{head}-", suffix=".log", dir=scratch,
    )
    offset = 0
    with open(descriptor, "wb") as log:
        while offset < size:
            part = os.pread(output, min(size - offset, 1 << 20), offset)
            if not part:
                break
            log.write(part)
            offset += len(part)
    return Path(name)


def utc_now() -> str:
    moment = datetime.fromtimestamp(time.time(), timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def read_log(path: Path) -> Log:
    """The log's size, its hash, and its last lines as the comment shows
    them: control characters visible, and long lines cut."""
    digest = hashlib.sha256()
    count = 0
    last: deque[bytes] = deque(maxlen=FAILED_LOG_LINES)
    with path.open("rb") as handle:
        for line in handle:
            digest.update(line)
            count += 1
            last.append(line)
    lines = log_excerpt(
        b"".join(last).decode("utf-8", "replace"), None
    )["lines"]
    return Log(count, digest.hexdigest(), tuple(
        line if len(line) <= EXCERPT_WIDTH
        else line[:EXCERPT_WIDTH] + " [cut]"
        for line in lines
    ))


def comment_body(
    head: str, result: str, script: str, system: str, run: Run, log: Log,
) -> str:
    """The comment that records a run; it names no path of this machine."""
    if run.status >= 0:
        end = f"exit status {run.status}"
    else:
        end = f"ended by signal {-run.status} ({signal_name(-run.status)})"
    count = len(log.excerpt)
    excerpt = "\n".join(log.excerpt)
    # Longer than any run of backticks in the excerpt, so that none of its
    # lines can end the block.
    fence = "`" * max(3, 1 + longest_backticks(excerpt))
    return "\n".join((
        render_line("local_ci", head=head, result=result),
        "",
        f"A local CI run {result} on a clean checkout of {head}.",
        "",
        f"- Script: {code(script)}, {end}",
        f"- Operating system: {system}",
        f"- Started: {run.started}",
        f"- Ended: {run.ended}",
        f"- Full log: `{run.log.name}`, {log.lines} lines, SHA-256"
        f" `{log.sha256}`",
        "",
        f"The last {count} of {log.lines} lines of the log:",
        "",
        fence + "text",
        *([excerpt] if log.excerpt else []),
        fence,
    ))


def signal_name(number: int) -> str:
    try:
        return signal.Signals(number).name
    except ValueError:
        return "unnamed"


def longest_backticks(text: str) -> int:
    return max(map(len, re.findall("`+", text)), default=0)


def code(text: str) -> str:
    """``text`` as inline code, whatever backticks it holds."""
    text = shown(text)
    if "`" not in text:
        return f"`{text}`"
    fence = "`" * (1 + longest_backticks(text))
    return f"{fence} {text} {fence}"


def shown(text: str) -> str:
    """A name for one line of text: no control character, no line break,
    and the bytes of a path that is not UTF-8 as escapes."""
    text = text.encode("utf-8", "surrogateescape").decode(
        "utf-8", "backslashreplace")
    return visible(text).replace("\n", "\\x0a").replace("\t", "\\x09")


def system_text() -> str:
    """The operating system's name and version, and the machine type."""
    name, version = platform.system(), platform.release()
    if name == "Darwin":
        name, version = "macOS", platform.mac_ver()[0] or version
    elif name == "Linux":
        try:
            distribution = platform.freedesktop_os_release()
        except OSError:
            pass
        else:
            # The distribution says more than the kernel's version does.
            name = distribution["NAME"]
            version = distribution.get("VERSION_ID", version)
    return shown(f"{name} {version} ({platform.machine()})")
