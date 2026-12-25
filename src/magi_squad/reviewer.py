"""Reviewer lifecycle, with ownership in linked-worktree Git metadata.

The ownership record identifies resources only. All review authority remains
on the forge; no delivery status or review result is stored here.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile
import time
import uuid

from . import events
from .anchors import (
    PATH_GROUPS,
    group_pathspecs,
    path_diff,
    pathspec_environment,
    raw_records,
)
from .commands import state_for
from .forge import Forge
from .herdr import (
    AGENT_STATES,
    REVIEW_DELIVERY,
    HerdrClient,
    HerdrCommandError,
    HerdrError,
    request_line,
    result_message,
    reviewer_name,
    stopped_message,
)
from .initialization import (
    MagiSquadError,
    GateError,
    Repository,
    RetainedError,
    Worktree,
    decode_json,
    git_output,
    list_worktrees,
)

OWNER_FILE = "agent-squad-owner.json"
SHELL_READY_TIMEOUT_SECONDS = 5.0
# The modes of a file or a symbolic link in a tree: what a base copy can be.
FILE_MODES = ("100644", "100755", "120000")


def git_bytes(root: Path, *arguments: str, data: bytes | None = None,
              env: dict[str, str] | None = None) -> bytes:
    """Git's output on local objects only, read without the variables that
    change a pathspec and without an inherited ``GIT_INDEX_FILE``, so that
    the worktree at ``root`` uses its own index unless ``env`` names
    another (REV-2); a failure raises MagiSquadError."""
    # The subcommand, after any ``-c <key>=<value>``.
    name = next(a for a in arguments if not a.startswith("-") and "=" not in a)
    try:
        result = subprocess.run(
            ["git", *arguments], cwd=root, input=data, shell=False,
            capture_output=True, timeout=45,
            env={
                **{key: value for key, value in pathspec_environment().items()
                   if key != "GIT_INDEX_FILE"},
                **(env or {}),
            },
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise MagiSquadError(f"git {name} failed: {error}") from None
    if result.returncode:
        raise MagiSquadError(
            f"git {name} failed: "
            + (result.stderr.decode("utf-8", "replace").strip()
               or f"git exited {result.returncode}")
        )
    return result.stdout


def nul_fields(output: bytes) -> list[str]:
    return [
        field.decode("utf-8", "surrogateescape")
        for field in output.split(b"\0") if field
    ]


def shown(path: str) -> str:
    """A path for an error line: as it is when it holds only printable
    characters, otherwise quoted with its escapes."""
    return path if path.isprintable() else json.dumps(path)


@dataclass(frozen=True)
class BaseCopies:
    """The replaced paths of a review target (spec §6.8, #202).

    ``in_base`` and ``in_head`` are the replaced paths at which that
    commit holds a file or a symbolic link; ``obstructed`` pairs each
    obstructed path with what stands in its way at the head.
    """

    paths: tuple[str, ...]
    in_base: frozenset[str]
    in_head: frozenset[str]
    obstructed: tuple[tuple[str, str], ...] = ()


def tree_entries(root: Path, commit: str) -> dict[str, str]:
    """Every entry of a commit's tree: path to ``blob`` (a file or a
    symbolic link), ``tree`` (a folder), or ``commit`` (a submodule
    pointer)."""
    found = {}
    for record in nul_fields(
        git_bytes(root, "ls-tree", "-r", "-t", "-z", "--full-tree", commit)
    ):
        meta, path = record.split("\t", 1)
        found[path] = meta.split()[1]
    return found


def base_copies(root: Path, base: str, head: str) -> BaseCopies:
    """The replaced paths of ``base`` and ``head`` and the obstructed
    ones, from the two commits alone (spec §6.8, #202).

    The touched files of the ``instructions`` group come from the path
    check's own diff; a path at which neither commit holds a file or a
    symbolic link, such as a submodule pointer, is not a replaced path.
    A Git failure raises.
    """
    records = raw_records(path_diff(
        root, base, head, "--raw",
        group_pathspecs(PATH_GROUPS["instructions"]),
    ))
    in_base = frozenset(p for old, _, p in records if old in FILE_MODES)
    in_head = frozenset(p for _, new, p in records if new in FILE_MODES)
    paths = tuple(sorted(in_base | in_head))
    if not in_base:
        return BaseCopies(paths, in_base, in_head)
    at_head = tree_entries(root, head)
    kinds = {"blob": "a file or a symbolic link", "commit":
             "a submodule pointer", "tree": "a folder"}
    replaced = set(paths)
    obstructed = []
    for path in sorted(in_base):
        parts = path.split("/")
        for depth in range(1, len(parts)):
            prefix = "/".join(parts[:depth])
            kind = at_head.get(prefix)
            if kind in ("blob", "commit") and prefix not in replaced:
                obstructed.append((path, f"{shown(prefix)} is {kinds[kind]}"
                                   " at the head"))
                break
        kind = at_head.get(path)
        if kind == "commit":
            obstructed.append((path, f"{shown(path)} is a submodule pointer"
                               " at the head"))
        elif kind == "tree":
            kept = sorted(
                entry for entry, entry_kind in at_head.items()
                if entry.startswith(path + "/") and entry_kind != "tree"
                and entry not in replaced
            )
            if kept:
                obstructed.append((path, f"{shown(path)} is a folder at the"
                                   f" head that holds {shown(kept[0])}"))
    return BaseCopies(paths, in_base, in_head, tuple(obstructed))


def worktree_status(path: Path) -> list[str]:
    """The paths that ``git status --porcelain --untracked-files=all``
    lists in a review worktree, each with its two status letters."""
    return nul_fields(git_bytes(
        path, "-c", "status.renames=false", "status", "--porcelain", "-z",
        "--untracked-files=all",
    ))


def skip_worktree_paths(path: Path) -> set[str]:
    """The paths of the ``instructions`` group that carry the
    skip-worktree bit in a worktree's index."""
    return {
        entry[2:] for entry in nul_fields(git_bytes(
            path, "ls-files", "-v", "-z", "--",
            *group_pathspecs(PATH_GROUPS["instructions"]),
        ))
        if entry[:1] in ("S", "s")
    }


def reusable(path: Path, copies: BaseCopies) -> bool:
    """Whether a retained review worktree only differs from the head at
    replaced paths and carries no skip-worktree bit that a preparation
    for another base set (spec §6.8)."""
    return all(
        entry[3:] in copies.paths for entry in worktree_status(path)
    ) and skip_worktree_paths(path) <= set(copies.paths)


def real_folders(tree: Path, path: str, *, strict: bool = False) -> bool:
    """Whether each folder above ``path`` inside ``tree`` is a folder on
    disk that is not a symbolic link; False when one is absent, or, unless
    ``strict``, when one is anything else. With ``strict`` anything else
    in the way raises, since Git's forced checkout would delete it, and so
    does a folder that the file system finds under another spelling,
    since the base's file would land in it (REV-6)."""
    folder = tree
    for part in path.split("/")[:-1]:
        parent, folder = folder, folder / part
        try:
            mode = os.lstat(folder).st_mode
        except FileNotFoundError:
            return False
        if strict and part not in os.listdir(parent):
            raise MagiSquadError(
                f"a folder spelt another way is in the way of {shown(path)}"
                f" on disk"
            )
        if not stat.S_ISDIR(mode):
            if not strict:
                return False
            raise MagiSquadError(
                f"{shown(str(folder.relative_to(tree)))} is in the way of"
                f" {shown(path)} on disk"
            )
    return True


def exact_mode(tree: Path, path: str) -> int | None:
    """The mode of the entry at ``path``, without following a symbolic
    link, when each folder on the way lists that very name; None otherwise.

    The listings keep letter case apart where the file system does not,
    so ``agents.md`` is not found where only ``AGENTS.md`` is, nor
    ``SUB/AGENTS.md`` where only ``sub/AGENTS.md`` is (REV-5)."""
    entry = tree
    for name in path.split("/"):
        try:
            if name not in os.listdir(entry):
                return None
        except (FileNotFoundError, NotADirectoryError):
            return None
        entry = entry / name
    return os.lstat(entry).st_mode


def prepare(tree: Path, base: str, copies: BaseCopies) -> None:
    """Put the base copy of every replaced path into the review worktree
    ``tree`` at the head, and hide them from Git there (spec §6.8).

    Removes each file or link that the base lacks, with each folder that
    this empties, writes the base's file or link where the base has one,
    sets each replaced path's index entry back to the head's, and sets the
    skip-worktree bit on every replaced path that the head tracks. Any
    failure raises MagiSquadError, and so does a result that differs from
    the one that §6.8 describes.
    """
    if copies.obstructed:
        raise MagiSquadError(
            "no base copy can be put in place at "
            + ", ".join(shown(path) for path, _ in copies.obstructed)
        )
    if not copies.paths:
        return
    if git_bytes(tree, "config", "--type=bool", "--default=false",
                 "core.sparseCheckout").strip() == b"true":
        # Without this key Git clears the bit of a file present on disk.
        if git_bytes(tree, "config", "--type=bool", "--default=false",
                     "extensions.worktreeConfig").strip() != b"true":
            raise MagiSquadError(
                "the sparse checkout of this worktree has no configuration"
                " of its own (extensions.worktreeConfig)"
            )
        git_bytes(tree, "config", "--worktree",
                  "sparse.expectFilesOutsideOfPatterns", "true")
    for path in sorted(
        (p for p in copies.paths if p not in copies.in_base),
        key=lambda p: -p.count("/"),
    ):
        if not real_folders(tree, path):
            continue
        target = tree / path
        mode = exact_mode(tree, path)
        if mode is not None and not stat.S_ISDIR(mode):
            target.unlink()
        folder = target.parent
        while folder != tree and not any(folder.iterdir()):
            folder.rmdir()
            folder = folder.parent
    wanted = sorted(copies.in_base)
    for path in wanted:
        if real_folders(tree, path, strict=True):
            # What the file system finds at the path, under any spelling
            # it takes for this one: Git's forced checkout would delete a
            # folder there, or an entry spelt another way (REV-6).
            try:
                found = os.lstat(tree / path).st_mode
            except (FileNotFoundError, NotADirectoryError):
                continue
            if stat.S_ISDIR(found):
                raise MagiSquadError(
                    f"a folder is in the way of {shown(path)} on disk"
                )
            if exact_mode(tree, path) is None:
                raise MagiSquadError(
                    f"an entry spelt another way is in the way of"
                    f" {shown(path)} on disk"
                )
    if wanted:
        with tempfile.TemporaryDirectory() as scratch:
            index = {"GIT_INDEX_FILE": str(Path(scratch) / "index")}
            git_bytes(tree, "read-tree", base, env=index)
            git_bytes(tree, "checkout-index", "--force", "-z", "--stdin",
                      env=index, data=nul_paths(wanted))
    # A staged entry at a replaced path goes back to the head's, and one
    # that the head lacks leaves the index (REV-3); other entries keep
    # what they hold.
    git_bytes(tree, "reset", "-q", "--no-refresh", "--pathspec-from-file=-",
              "--pathspec-file-nul", env={"GIT_LITERAL_PATHSPECS": "1"},
              data=nul_paths(list(copies.paths)))
    tracked = sorted(copies.in_head)
    if tracked:
        git_bytes(tree, "update-index", "--skip-worktree", "-z", "--stdin",
                  data=nul_paths(tracked))
    check_prepared(tree, copies)


def nul_paths(paths: list[str]) -> bytes:
    return b"".join(
        path.encode("utf-8", "surrogateescape") + b"\0" for path in paths
    )


def check_prepared(tree: Path, copies: BaseCopies) -> None:
    """Raise unless the worktree holds the result of a preparation."""
    untracked = copies.in_base - copies.in_head
    unexpected = [
        entry for entry in worktree_status(tree)
        if not (entry[:3] == "?? " and entry[3:] in untracked)
    ]
    missing = set(copies.in_head) - skip_worktree_paths(tree)
    for path in copies.paths:
        mode = exact_mode(tree, path) if real_folders(tree, path) else None
        present = mode is not None and not stat.S_ISDIR(mode)
        if present != (path in copies.in_base):
            unexpected.append(path)
    if unexpected or missing:
        raise MagiSquadError(
            "the base copies are not in place: "
            + ", ".join(shown(p) for p in sorted(set(unexpected) | missing))
        )


@dataclass(frozen=True)
class ReviewWorktree:
    repository: Repository
    name: str
    head: str
    path: Path

    @classmethod
    def for_pr(
        cls, repository: Repository, pr: int, head: str
    ) -> ReviewWorktree:
        name = reviewer_name(pr, head)
        root = repository.resolve_root(repository.configuration.worktree_root)
        return cls(repository, name, head, root / name)

    def metadata_path(self) -> Path:
        """Check the registered detached checkout and its Git back-link."""
        if self.path.is_symlink():
            raise RetainedError(f"worktree path is a symlink: {self.path}")
        worktree = next(
            (
                w
                for w in list_worktrees(self.repository.primary)
                if w.root == self.path
            ),
            None,
        )
        if worktree is None or worktree.branch or worktree.head != self.head:
            raise RetainedError(
                f"not the expected detached squad worktree: {self.path}"
            )
        if git_output(self.path, "rev-parse", "HEAD") != self.head:
            raise RetainedError(f"worktree HEAD changed: {self.path}")
        admin = Path(git_output(self.path, "rev-parse", "--absolute-git-dir"))
        common = Path(
            git_output(
                self.path,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            )
        )
        if (
            common.resolve() != self.repository.common
            or admin.parent.resolve() != self.repository.common / "worktrees"
            or admin.is_symlink()
            or (admin / "gitdir").is_symlink()
            or Path((admin / "gitdir").read_text().strip())
            != self.path / ".git"
        ):
            raise RetainedError(f"worktree Git identity differs: {self.path}")
        return admin / OWNER_FILE

    def identity(self) -> dict:
        return {
            "schema_version": 1,
            "name": self.name,
            "head": self.head,
            "path": str(self.path),
            "common": str(self.repository.common),
        }

    def owner(self) -> dict:
        try:
            metadata = self.metadata_path()
            if metadata.is_symlink():
                raise ValueError("ownership record is a symlink")
            owner = decode_json(metadata.read_text(encoding="utf-8"))
            if not isinstance(owner, dict) or owner != {
                **self.identity(),
                "herdr": owner.get("herdr"),
            }:
                raise ValueError("ownership record does not match the target")
            resource = owner["herdr"]
            if resource is not None and (
                not isinstance(resource, dict)
                or set(resource)
                != {"workspace_id", "pane_id", "terminal_id", "kind"}
                or any(
                    not isinstance(v, str) or not v for v in resource.values()
                )
                or resource["kind"] not in ("claude", "codex")
            ):
                raise ValueError("invalid Herdr ownership record")
            return owner
        except (MagiSquadError, OSError, ValueError) as error:
            raise RetainedError(
                f"cannot prove squad ownership of {self.path}: {error}"
            ) from None

    def save_owner(self, owner: dict, *, initial: bool = False) -> None:
        metadata = self.metadata_path()
        if initial:
            with metadata.open("x", encoding="utf-8") as stream:
                json.dump(owner, stream)
            return
        self.owner()
        descriptor, temporary = tempfile.mkstemp(dir=metadata.parent)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                json.dump(owner, stream)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, metadata)
        finally:
            Path(temporary).unlink(missing_ok=True)

    def create(self, copies: BaseCopies | None = None) -> dict:
        """Create the detached worktree at the head, or reuse an owned one.

        Without ``copies``, as for ``review-worktree create``, only a
        worktree that ``git status`` finds clean is reused. With the base
        copies of ``reviewer launch``, a worktree that differs from the
        head only at replaced paths is reused too (spec §6.8).
        """
        actual = git_output(
            self.repository.primary,
            "rev-parse",
            "--verify",
            f"{self.head}^{{commit}}",
        )
        if actual != self.head:
            raise MagiSquadError("review head must identify a commit exactly")
        registered = any(
            w.root == self.path
            for w in list_worktrees(self.repository.primary)
        )
        if self.path.exists() or self.path.is_symlink() or registered:
            self.owner()
            if (
                git_output(
                    self.path, "status", "--porcelain",
                    "--untracked-files=all",
                )
                if copies is None
                else not reusable(self.path, copies)
            ):
                raise RetainedError(
                    f"review worktree is not clean: {self.path}"
                )
            return {"path": str(self.path), "head": self.head, "reused": True}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        git_output(
            self.repository.primary,
            "worktree",
            "add",
            "--detach",
            str(self.path),
            self.head,
        )
        try:
            self.save_owner({**self.identity(), "herdr": None}, initial=True)
        except (MagiSquadError, OSError, ValueError) as error:
            raise RetainedError(
                f"worktree retained at {self.path}; ownership write failed:"
                f" {error}"
            ) from None
        return {"path": str(self.path), "head": self.head, "reused": False}

    def remove(self) -> dict:
        self.owner()
        git_output(
            self.repository.primary,
            "worktree",
            "remove",
            "--force",
            str(self.path),
        )
        self.verify_removed()
        return {"removed": str(self.path), "head": self.head}

    def verify_removed(self) -> None:
        if any(
            w.root == self.path
            for w in list_worktrees(self.repository.primary)
        ):
            raise RetainedError(f"worktree is still registered: {self.path}")
        if self.path.exists() or self.path.is_symlink():
            raise RetainedError(
                f"worktree path remains after cleanup: {self.path}"
            )


def resource_detail(worktree: ReviewWorktree, resource: dict) -> str:
    return (
        f"{worktree.path}; workspace={resource.get('workspace_id', 'unknown')}"
        f" pane={resource.get('pane_id', 'unknown')}"
    )


def agent_state(agent: dict) -> str:
    if not isinstance(agent, dict):
        raise HerdrError("Herdr response has no agent object")
    state = agent.get("agent_status")
    if state not in AGENT_STATES:
        raise HerdrError(f"Herdr returned an invalid agent state: {state!r}")
    return state


def resource_objects(snapshot: dict, key: str) -> list[dict]:
    """Reject incomplete inventories before considering resource deletion."""
    values = snapshot.get(key)
    if not isinstance(values, list) or any(
        not isinstance(value, dict) for value in values
    ):
        raise HerdrError(f"Herdr snapshot has no valid {key} array")
    return values


def verify_agent(agent: dict, worktree: ReviewWorktree, resource: dict) -> str:
    """Bind startup/delivery responses to the owned terminal and target."""
    observed = agent_state(agent)
    expected = {
        "name": worktree.name,
        "agent": resource["kind"],
        "cwd": str(worktree.path),
        **{k: resource[k] for k in ("workspace_id", "pane_id", "terminal_id")},
    }
    if any(agent.get(k) != v for k, v in expected.items()):
        raise RetainedError("Herdr returned an unexpected Reviewer identity")
    return observed


def open_reviewer(worktree: ReviewWorktree, client: HerdrClient) -> dict:
    """Record the workspace before starting a process, allowing recovery."""
    owner = worktree.owner()
    result = client.open_worktree(
        worktree.repository.primary, worktree.path, worktree.name
    )
    workspace = result.get("workspace", {})
    pane = result.get("root_pane", {})
    checkout = result.get("worktree", {})
    if not all(isinstance(v, dict) for v in (workspace, pane, checkout)):
        raise RetainedError(f"malformed Herdr resources for {worktree.path}")
    resource = {
        "workspace_id": workspace.get("workspace_id"),
        "pane_id": pane.get("pane_id"),
        "terminal_id": pane.get("terminal_id"),
        "kind": worktree.repository.configuration.reviewer.kind.value,
    }
    try:
        if (
            checkout.get("path") != str(worktree.path)
            or workspace.get("label") != worktree.name
            or pane.get("cwd") != str(worktree.path)
            or pane.get("workspace_id") != resource["workspace_id"]
            or any(not isinstance(v, str) or not v for v in resource.values())
        ):
            raise HerdrError("Herdr opened an unexpected worktree or pane")
        if (
            result.get("already_open") is not False
            and owner["herdr"] != resource
        ):
            raise RetainedError("existing Herdr workspace is not squad-owned")
        worktree.save_owner({**owner, "herdr": resource})
        # This also rejects a pre-existing workspace that gained another pane.
        verify_workspace(worktree, client, resource, allow_shell=True)
        return resource
    except (MagiSquadError, OSError, ValueError) as error:
        raise RetainedError(
            f"{error}; resources retained:"
            f" {resource_detail(worktree, resource)}"
        ) from None


def verify_workspace(
    worktree: ReviewWorktree,
    client: HerdrClient,
    resource: dict,
    *,
    allow_shell: bool = True,
) -> dict:
    """Verify isolation and the original terminal, including after exit."""
    workspace = client.workspace(resource["workspace_id"])
    registration = workspace.get("worktree")
    if registration is not None and not isinstance(registration, dict):
        raise RetainedError(
            "Herdr workspace has an invalid worktree registration"
        )
    if (
        workspace.get("workspace_id") != resource["workspace_id"]
        or workspace.get("label") != worktree.name
        or workspace.get("tab_count") != 1
        or workspace.get("pane_count") != 1
        or (
            registration is not None
            and (
                registration.get("checkout_path") != str(worktree.path)
                or registration.get("repo_root")
                != str(worktree.repository.primary)
                or registration.get("is_linked_worktree") is not True
            )
        )
    ):
        raise RetainedError(
            "workspace identity or isolation cannot be verified"
        )
    snapshot = client.snapshot()
    panes = [
        p
        for p in resource_objects(snapshot, "panes")
        if p.get("workspace_id") == resource["workspace_id"]
    ]
    tabs = [
        t
        for t in resource_objects(snapshot, "tabs")
        if t.get("workspace_id") == resource["workspace_id"]
    ]
    if len(panes) != 1 or len(tabs) != 1:
        raise RetainedError(
            "workspace does not contain exactly one tab and pane"
        )
    pane = panes[0]
    if (
        pane.get("pane_id") != resource["pane_id"]
        or pane.get("terminal_id") != resource["terminal_id"]
        or pane.get("tab_id") != tabs[0].get("tab_id")
        or workspace.get("active_tab_id") != tabs[0].get("tab_id")
        or pane.get("cwd") != str(worktree.path)
    ):
        raise RetainedError(
            "workspace no longer contains the original Reviewer pane"
        )
    occupants = [
        a
        for a in resource_objects(snapshot, "agents")
        if a.get("pane_id") == resource["pane_id"]
    ]
    if occupants:
        if len(occupants) != 1 or (
            occupants[0].get("name") != worktree.name
            or occupants[0].get("agent") != resource["kind"]
            or occupants[0].get("terminal_id") != resource["terminal_id"]
            or occupants[0].get("cwd") != str(worktree.path)
        ):
            raise RetainedError("the Reviewer pane has a different occupant")
    elif not allow_shell or pane.get("agent") is not None:
        raise RetainedError("the Reviewer pane occupant cannot be verified")
    return workspace


def placed_directory(path: str) -> tuple[os.stat_result, str, tuple[str, ...]]:
    """Where a directory is, as the operating system reads its spelling.

    Returns the identity of the deepest directory on ``path`` that exists,
    the spelling that names it, and the names below it that do not exist.
    Every question is put to the operating system on the spelling as
    reported; no path is resolved or normalized here, because a reading
    worked out in this process can skip what the system would refuse and
    end somewhere else.

    Only a final name is ever set aside, and only when the system reports
    that name itself as absent: the directory that would hold it is then
    the spelling without it. Everything else raises: any other error, a
    path that exists and is not a directory, a symbolic link that leads to
    a missing path, and ``.`` or ``..`` below a missing name (#175).
    """
    spelling = path
    absent: list[str] = []
    while True:
        try:
            status = os.stat(spelling)
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISDIR(status.st_mode):
                raise ValueError(f"{spelling} is not a directory")
            return status, spelling, tuple(reversed(absent))
        # A trailing separator would make the system follow a final link.
        entry = spelling.rstrip("/")
        above, name = os.path.split(entry)
        if name in ("", ".", ".."):
            raise ValueError(f"{spelling} is below a path that is missing")
        try:
            os.lstat(entry)
        except FileNotFoundError:
            absent.append(name)
            spelling = above
        else:
            raise ValueError(f"{entry} leads to a path that is missing")


def directory_in_checkout(
    path: str, label: str,
    checkout: tuple[os.stat_result, str, tuple[str, ...]],
) -> bool:
    """Whether a directory that Herdr reports is the checkout or lies below
    it; a directory that cannot be placed keeps every resource.

    ``checkout`` is the checkout's own place from placed_directory(). The
    directory is inside when it, or a directory above it, is the same
    directory as the checkout. The directories above it are read from the
    operating system as ``<spelling>/..``, ``<spelling>/../..`` and so on
    until the root answers for its own parent, so neither a symbolic link,
    a ``..`` nor another letter case in the spelling is interpreted here.
    Under a checkout that is gone, the directory is inside when it lies in
    the same existing directory under the checkout's missing names (#175).
    """
    home, _, home_absent = checkout
    try:
        current, spelling, absent = placed_directory(path)
        if home_absent:
            return os.path.samestat(current, home) and (
                absent[:len(home_absent)] == home_absent
            )
        while not os.path.samestat(current, home):
            spelling = f"{spelling}/.."
            above = os.stat(spelling)
            if os.path.samestat(above, current):
                return False
            current = above
        return True
    except (OSError, ValueError) as error:
        raise RetainedError(
            f"cannot resolve {label} {path}: {error}"
        ) from None


def remove_unused_checkout(worktree: ReviewWorktree, snapshot: dict) -> dict:
    """Remove an owned checkout that nothing in the Herdr inventory uses.

    Every directory the inventory reports counts when it is the checkout
    or lies below it: the checkout and the repository root of a workspace's
    worktree registration, and the working directory of a pane or an
    agent, both its own and that of its foreground process (#175).
    """
    try:
        checkout = placed_directory(str(worktree.path))
    except (OSError, ValueError) as error:
        raise RetainedError(
            f"cannot resolve review worktree {worktree.path}: {error}"
        ) from None

    def inside(entry: dict, fields: tuple[str, ...], label: str) -> bool:
        return any(
            isinstance(entry.get(field), str)
            and Path(entry[field]).is_absolute()
            and directory_in_checkout(entry[field], label, checkout)
            for field in fields
        )

    for workspace in resource_objects(snapshot, "workspaces"):
        registration = workspace.get("worktree") or {}
        if not isinstance(registration, dict):
            raise RetainedError("Herdr worktree inventory is invalid")
        if registration.get("checkout_path") == str(worktree.path) or inside(
            registration, ("checkout_path", "repo_root"),
            "Herdr worktree registration",
        ):
            raise RetainedError(
                "an unowned Herdr workspace still uses this worktree"
            )
    for key, occupant in (("panes", "pane"), ("agents", "agent")):
        for entry in resource_objects(snapshot, key):
            if inside(
                entry, ("cwd", "foreground_cwd"),
                f"Herdr {occupant} directory",
            ):
                raise RetainedError(
                    f"an unowned Herdr {occupant} still uses this worktree"
                )
    return worktree.remove()


def close_reviewer(worktree: ReviewWorktree, client: HerdrClient) -> dict:
    """Remove only an owned checkout and its isolated Herdr workspace."""
    owner = worktree.owner()
    resource = owner["herdr"]
    try:
        if resource is None:
            return remove_unused_checkout(worktree, client.snapshot())
        try:
            workspace = verify_workspace(worktree, client, resource)
        except HerdrError:
            # An earlier run may have closed the unregistered workspace and
            # then failed before recording it (#175). Only a fresh inventory
            # without that workspace lets the checkout go, and only while
            # nothing else uses it.
            snapshot = client.snapshot()
            present = [
                w.get("workspace_id")
                for w in resource_objects(snapshot, "workspaces")
            ]
            if resource["workspace_id"] in present or any(
                not isinstance(ident, str) or not ident for ident in present
            ):
                raise
            return {
                **remove_unused_checkout(worktree, snapshot), **resource,
                "workspace": "already closed",
            }
        if workspace.get("worktree") is None:
            client.close_workspace(resource["workspace_id"])
            # Record the confirmed closure before removing the checkout: a
            # retry after a failed removal then takes the path above, which
            # no longer looks up the closed workspace but still refuses a
            # workspace or pane that uses the checkout (#175).
            try:
                worktree.save_owner({**worktree.identity(), "herdr": None})
                removed = remove_unused_checkout(worktree, client.snapshot())
            except (MagiSquadError, OSError, ValueError) as error:
                raise RetainedError(
                    f"Herdr workspace {resource['workspace_id']} closed;"
                    f" then {error}"
                ) from None
            # Name the closed workspace too (#175).
            return {**removed, **resource}
        removed = client.remove_worktree(resource["workspace_id"])
        if (
            removed.get("path") != str(worktree.path)
            or removed.get("workspace_id") != resource["workspace_id"]
        ):
            raise RetainedError(
                "Herdr reported removal of an unexpected resource"
            )
        worktree.verify_removed()
        return {"removed": str(worktree.path), **resource}
    except (MagiSquadError, OSError, ValueError) as error:
        raise RetainedError(
            f"{error}; resources retained or cleanup incomplete:"
            f" {resource_detail(worktree, resource or {})}"
        ) from None


def pr_review_worktrees(
    pr: int, root: Path, worktrees: Iterable[Worktree]
) -> list[Worktree]:
    """Select the registered worktrees that have a Reviewer name of the PR.

    Only a worktree directly in the worktree root counts. The name selects
    candidates and proves nothing: ReviewWorktree checks Git and Herdr
    ownership before anything is removed.
    """
    return [
        w for w in worktrees
        if w.root.parent == root and re.fullmatch(
            rf"reviewer-pr{pr}-[0-9a-f]{{7}}", w.root.name
        )
    ]


def recorded_head(pr: int, path: Path) -> str | None:
    """The commit that a review worktree's ownership record names.

    Only for naming a Reviewer that launch leaves: nothing is closed on
    the word of this read. The answer is a full SHA that stands for the
    folder's name, or None, so that a close by hand with it can act on
    this worktree and on no other (#216).
    """
    try:
        record = Path(
            git_output(path, "rev-parse", "--absolute-git-dir")
        ) / OWNER_FILE
        if record.is_symlink():
            return None
        owner = decode_json(record.read_text(encoding="utf-8"))
        if not isinstance(owner, dict) or owner.get("name") != path.name:
            return None
        head = owner.get("head")
        if isinstance(head, str) and reviewer_name(pr, head) == path.name:
            return head
    except (MagiSquadError, OSError, ValueError):
        pass
    return None


def close_other_reviewers(
    current: ReviewWorktree,
    pr: int,
    client: HerdrClient,
    closed: list[dict],
    retained: list[dict],
) -> None:
    """Close the Reviewers of the PR's other heads, as close_reviewer does.

    Each one goes through every check of close_reviewer, working or not.
    One that it refuses or fails for is left as it leaves it and recorded
    with the reason, and the next one is tried (#216). Both lists are
    filled one entry at a time and in the order of the names, so that a
    launch that fails later can still name what happened here.
    """
    repository = current.repository
    root = repository.resolve_root(repository.configuration.worktree_root)
    for found in sorted(
        pr_review_worktrees(
            pr, root, list_worktrees(repository.primary)
        ),
        key=lambda w: w.root.name,
    ):
        if found.root.name == current.name:
            continue
        entry = {"name": found.root.name, "head": found.head}
        try:
            review = ReviewWorktree.for_pr(repository, pr, found.head)
            if review.path != found.root:
                # Another commit is checked out than the name stands for.
                # The entry never gives that commit as its head: a close
                # by hand with it would act on another Reviewer (#216).
                entry = {
                    **entry,
                    "head": recorded_head(pr, found.root),
                    "checked_out": found.head,
                }
                raise RetainedError(
                    f"review path/HEAD mismatch: {found.root}"
                )
            closed.append({**entry, **close_reviewer(review, client)})
        except (MagiSquadError, OSError, ValueError) as error:
            retained.append(
                {**entry, "path": str(found.root), "reason": str(error)}
            )


def other_heads_detail(closed: list[dict], retained: list[dict]) -> str:
    """What a failed launch adds to its error line about other heads."""
    detail = ""
    if closed:
        detail += "; closed Reviewers of other heads: " + ", ".join(
            entry["name"] for entry in closed
        )
    if retained:
        detail += "; left Reviewers of other heads: " + "; ".join(
            f"{entry['name']} ({entry['reason']})" for entry in retained
        )
    return detail


def start_reviewer(
    worktree: ReviewWorktree,
    client: HerdrClient,
    resource: dict,
    args: tuple[str, ...],
) -> dict:
    """Allow a new shell to initialize, retrying only a pre-launch refusal.

    Herdr's agent_pane_busy response means no agent was started. Each bounded
    retry rechecks the original owned workspace. Other failures, blocked
    startup, and prompt delivery are never retried.
    """
    deadline = time.monotonic() + SHELL_READY_TIMEOUT_SECONDS
    while True:
        try:
            return client.start_agent(
                worktree.name,
                worktree.repository.configuration.reviewer.kind,
                resource["pane_id"],
                args,
            )
        except HerdrCommandError as error:
            if error.code != "agent_pane_busy" or time.monotonic() >= deadline:
                raise
            verify_workspace(worktree, client, resource)
            time.sleep(min(0.1, max(0, deadline - time.monotonic())))


def running_owner(
    repository: Repository, pr: int, client: HerdrClient,
) -> str:
    """The Implementer that owns the PR, for a line that names it or goes
    to it (§8.3, §8.5). With several names it must also run in the resolved
    session; with one, that session was found by its name (#128)."""
    from .owners import pr_owner

    name = pr_owner(repository, pr)
    if len(repository.configuration.implementer.agent_names) > 1:
        client.require_running(name)
    return name


def launch(
    repository: Repository,
    forge: Forge,
    pr: int,
    *,
    client: HerdrClient | None = None,
) -> dict:
    client = client or HerdrClient(repository.primary, repository=repository)
    # Refuse before any worktree, scratch directory or Herdr resource exists.
    client.session()
    state = state_for(
        repository,
        forge.snapshot(pr),
        herdr_client=client,
        include_reviewer=True,
    )
    gates = state["gates"]
    refused = [
        name
        for name, active in gates.items()
        if active
        and name != "task_amended"
        and not (
            name == "same_head_requires_no_fix" and gates["task_amended"]
        )
    ]
    if state["pr"]["merged"] or state["pr"]["state"] != "open":
        refused.append("PR is not open")
    if refused:
        raise GateError(
            "reviewer launch refused: "
            + ", ".join(refused)
            + (
                "; a DECISION with budget= is required"
                if gates["budget_exhausted"]
                else ""
            )
            + (
                "; use reviewer adopt or reviewer close"
                if gates["reviewer_live"]
                else ""
            )
        )
    target = state["target"]
    if not git_output(
        repository.primary,
        "diff",
        "--name-only",
        target["base"],
        target["head"],
    ):
        raise GateError("reviewer launch refused: review scope is empty")
    # A failure here exits 1 before anything is created (spec §6.8).
    copies = base_copies(repository.primary, target["base"], target["head"])
    if copies.obstructed:
        raise GateError(
            "reviewer launch refused: no base copy can be put in place at "
            + "; ".join(
                f"{shown(path)} ({reason})"
                for path, reason in copies.obstructed
            )
        )
    implementer = running_owner(repository, pr, client)
    worktree = ReviewWorktree.for_pr(repository, pr, target["head"])
    created = worktree.create(copies)
    config = repository.configuration
    resource = {}
    closed: list[dict] = []
    left: list[dict] = []
    try:
        prepare(worktree.path, target["base"], copies)
        scratch = repository.resolve_root(config.scratch_root) / f"pr{pr}"
        if scratch.is_symlink():
            raise MagiSquadError(f"scratch directory is a symlink: {scratch}")
        scratch.mkdir(parents=True, exist_ok=True)
        # The current head's worktree is ready and Herdr has not opened it
        # yet: a launch refused or failed before this point closes nothing
        # (spec §8.3).
        close_other_reviewers(worktree, pr, client, closed, left)
        client.discover(config.reviewer.kind, role="Reviewer")
        resource = open_reviewer(worktree, client)
        line = request_line(
            config.reviewer.kind,
            pr,
            target["head"],
            target["base"],
            implementer,
        )
        delivery = REVIEW_DELIVERY[config.reviewer.kind]
        if delivery != "agent_prompt":
            raise HerdrError(
                f"unsupported review delivery mechanism: {delivery}"
            )
        # Herdr keeps a Reviewer that is not ready running for adopt (§8.4).
        started_outcome = events.launch_outcome(
            config.reviewer.kind, config.reviewer.start_args
        )
        try:
            started = start_reviewer(
                worktree, client, resource, config.reviewer.start_args
            )
        except HerdrCommandError as error:
            if error.code == "agent_not_ready":
                events.outcome(started_outcome)
            raise
        events.outcome(started_outcome)
        if verify_agent(started.get("agent"), worktree, resource) == "blocked":
            raise RetainedError(
                "Reviewer is blocked; answer in its pane, then adopt"
            )
        client.prompt(worktree.name, line)
        agent = client.inspect_agent(
            worktree.name,
            config.reviewer.kind,
            role="Reviewer",
            worktree=worktree.path,
        )
        observed = verify_agent(agent, worktree, resource)
        if observed == "blocked":
            raise RetainedError(
                "Reviewer is blocked; answer in its pane, then adopt"
            )
        return {
            "name": worktree.name,
            **resource,
            "worktree": str(worktree.path),
            "target": target,
            "delivery": delivery,
            "observed_state": observed,
            "reused": created["reused"],
            "scratch": str(scratch),
            "closed": closed,
            "retained": left,
        }
    except (MagiSquadError, OSError, ValueError) as error:
        retained = isinstance(error, RetainedError) or (
            isinstance(error, HerdrCommandError)
            and error.code == "agent_not_ready"
        )
        cls = RetainedError if retained else HerdrError
        raise cls(
            f"{error}; resources retained:"
            f" {resource_detail(worktree, resource)}"
            f"{other_heads_detail(closed, left)}"
        ) from None


def adopt(
    repository: Repository,
    forge: Forge,
    pr: int,
    *,
    client: HerdrClient | None = None,
) -> dict:
    client = client or HerdrClient(repository.primary, repository=repository)
    implementer = running_owner(repository, pr, client)
    target = state_for(repository, forge.snapshot(pr))["target"]
    worktree = ReviewWorktree.for_pr(repository, pr, target["head"])
    resource = worktree.owner()["herdr"]
    if resource is None:
        raise RetainedError(f"no owned Herdr Reviewer for {worktree.path}")
    try:
        config = repository.configuration
        agent = client.inspect_agent(
            worktree.name,
            config.reviewer.kind,
            role="Reviewer",
            worktree=worktree.path,
        )
        verify_workspace(worktree, client, resource, allow_shell=False)
        if verify_agent(agent, worktree, resource) == "blocked":
            raise RetainedError(
                "Reviewer is blocked; answer the prompt in its pane"
            )
        client.prompt(
            worktree.name,
            request_line(
                config.reviewer.kind,
                pr,
                target["head"],
                target["base"],
                implementer,
            ),
        )
        observed = verify_agent(
            client.inspect_agent(
                worktree.name,
                config.reviewer.kind,
                role="Reviewer",
                worktree=worktree.path,
            ),
            worktree,
            resource,
        )
        if observed == "blocked":
            raise RetainedError("Reviewer is blocked after delivery")
        return {
            "name": worktree.name,
            **resource,
            "worktree": str(worktree.path),
            "target": target,
            "delivery": "agent_prompt",
            "observed_state": observed,
        }
    except (MagiSquadError, OSError, ValueError) as error:
        cls = RetainedError if isinstance(error, RetainedError) else HerdrError
        raise cls(
            f"{error}; resources retained:"
            f" {resource_detail(worktree, resource)}"
        ) from None


def handoff(
    repository: Repository,
    forge: Forge,
    pr: int,
    head: str,
    *,
    verdict: str | None = None,
    reason: str | None = None,
    client: HerdrClient | None = None,
) -> dict:
    message = (
        result_message(pr, head, verdict)
        if verdict is not None
        else stopped_message(pr, head, reason)
    )
    state = state_for(repository, forge.snapshot(pr))
    key, value, records = (
        ("verdict", verdict, state["reviews"])
        if verdict is not None
        else ("reason", reason, state["stops"])
    )
    if not any(r["head"] == head and r[key] == value for r in records):
        raise MagiSquadError(
            "no matching tagged review or STOPPED exists on the PR"
        )
    client = client or HerdrClient(repository.primary, repository=repository)
    # Read now, so a result reaches the new owner after issue reassign.
    name = running_owner(repository, pr, client)
    client.prompt(name, message)
    return {"pr": pr, "head": head, "target_agent": name, "message": message}


def live_probe(repository: Repository, client: HerdrClient) -> dict:
    """Probe startup and trust without sending a review request."""
    head = git_output(repository.root, "rev-parse", "HEAD")
    name = "reviewer-doctor-" + uuid.uuid4().hex[:12]
    worktree = ReviewWorktree(
        repository,
        name,
        head,
        repository.resolve_root(repository.configuration.worktree_root) / name,
    )
    worktree.create()
    resource = {}
    try:
        resource = open_reviewer(worktree, client)
        config = repository.configuration.reviewer
        try:
            result = start_reviewer(
                worktree, client, resource, config.start_args
            )
            observed = verify_agent(result.get("agent"), worktree, resource)
            blocked = observed == "blocked"
        except HerdrCommandError as error:
            if error.code != "agent_not_ready":
                raise
            observed, blocked = "blocked", True
        close_reviewer(worktree, client)
        return {
            "name": name,
            "head": head,
            "kind": config.kind.value,
            "observed_state": observed,
            "trust_or_permission_prompt": blocked,
            "removed": str(worktree.path),
            **resource,
        }
    except (MagiSquadError, OSError, ValueError) as error:
        raise RetainedError(
            f"live Reviewer probe could not safely finish: {error};"
            f" resources retained: {resource_detail(worktree, resource)}"
        ) from None
