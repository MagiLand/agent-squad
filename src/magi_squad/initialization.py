"""Git discovery and schema 2 configuration;

no review state is stored locally.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import urlsplit

from . import events
from .validation import JsonValidator

CONTROL_DIRECTORY_NAME = ".agent-squad"
REVIEW_DIRECTORY_NAME = ".agent-squad-review"
LOCAL_EXCLUDE_PATTERNS = (".agent-squad/", ".agent-squad-review/")


class MagiSquadError(Exception):
    """An actionable command failure."""


class ConfigurationError(MagiSquadError):
    """An invalid configuration."""


class GateError(MagiSquadError):
    """An action refused by the review protocol (exit 4)."""


class RetainedError(MagiSquadError):
    """Resources retained, or a published Task mirror to repair (exit 3)."""


class AgentKind(StrEnum):
    CLAUDE = "claude"
    CODEX = "codex"


V = JsonValidator(ConfigurationError)


def decode_json(content: str) -> object:
    """Read strict JSON, including duplicate-key and non-finite rejection."""

    def pairs(items: list[tuple[str, object]]) -> dict[str, object]:
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError(f"duplicate JSON field: {key}")
            result[key] = value
        return result

    def constant(value: str) -> None:
        raise ValueError(f"invalid JSON constant: {value}")

    return json.loads(
        content, object_pairs_hook=pairs, parse_constant=constant
    )


@dataclass(frozen=True)
class ForgeConfiguration:
    kind: str
    owner: str
    repo: str
    base_url: str | None = None


@dataclass(frozen=True)
class ImplementerConfiguration:
    # One permanent Herdr agent name for each Implementer (spec §9, #128).
    # ``agent_name`` in the file means a list of one.
    agent_names: tuple[str, ...]
    kind: AgentKind
    forge_account: str
    token_file: str | None = None


@dataclass(frozen=True)
class ReviewerConfiguration:
    kind: AgentKind
    start_args: tuple[str, ...]
    forge_account: str
    token_file: str | None = None


@dataclass(frozen=True)
class LocalCIConfiguration:
    """The fallback for checks that no runner takes (spec §9, #236)."""

    wait_minutes: int
    # A path from the top of the repository.
    script: str
    # Patterns of the kind review_before_merge_paths holds; None: absent.
    excluded_paths: tuple[str, ...] | None = None


@dataclass(frozen=True)
class Configuration:
    schema_version: int
    forge: ForgeConfiguration
    implementer: ImplementerConfiguration
    reviewer: ReviewerConfiguration
    developer_accounts: tuple[str, ...]
    base_branch: str
    max_review_passes: int
    merge_method: str
    worktree_root: str
    scratch_root: str
    # The label pr create puts on every PR it opens (#174); None: no label.
    pr_hold_label: str | None = None
    # The path check's own patterns (spec §6.6, #200); None: field absent.
    review_before_merge_paths: tuple[str, ...] | None = None
    # When a review may start (spec §9, #235); None: field absent.
    review_start: str | None = None
    # When a local run may stand in for the forge's CI; None: field absent.
    local_ci: LocalCIConfiguration | None = None

    @classmethod
    def from_dict(cls, value: object) -> Configuration:
        data = V.require_object(value, "configuration")
        if data.get("schema_version") == 1:
            raise ConfigurationError(
                "schema 1 is unsupported; move config.json aside and rerun "
                "magi-squad init with both accounts"
            )
        V.check_fields(
            data,
            required={
                "schema_version",
                "forge",
                "implementer",
                "reviewer",
                "base_branch",
                "max_review_passes",
                "merge_method",
                "worktree_root",
                "scratch_root",
            },
            optional={
                "developer_accounts", "identity_mode", "approver_accounts",
                "pr_hold_label", "review_before_merge_paths",
                "review_start", "local_ci",
            },
            path="configuration",
        )
        if V.require_int(data["schema_version"], "schema_version") != 2:
            raise ConfigurationError("schema_version must equal 2")
        forge = V.require_object(data["forge"], "forge")
        V.check_fields(
            forge, required={"kind", "owner", "repo"},
            optional={"base_url"}, path="forge",
        )
        if forge["kind"] not in ("github", "forgejo"):
            raise ConfigurationError("forge.kind must be github or forgejo")
        for key in ("owner", "repo"):
            text = V.require_string(forge[key], f"forge.{key}")
            if re.search(r"[/\s]", text):
                raise ConfigurationError(
                    f"forge.{key} cannot contain / or whitespace"
                )
        implementer = V.require_object(data["implementer"], "implementer")
        reviewer = V.require_object(data["reviewer"], "reviewer")
        V.check_fields(
            implementer,
            required={"kind", "forge_account"},
            optional={"agent_name", "agent_names", "token_file"},
            path="implementer",
        )
        V.check_fields(
            reviewer,
            required={"kind", "start_args", "forge_account"},
            optional={"token_file"},
            path="reviewer",
        )
        if forge["kind"] == "forgejo":
            forge = {
                **forge, "base_url": validate_base_url(forge.get("base_url")),
            }
            for label, role in (
                ("implementer", implementer), ("reviewer", reviewer),
            ):
                V.require_absolute_path(
                    role.get("token_file"), f"{label}.token_file",
                )
        else:
            for data_part, key, label in (
                (forge, "base_url", "forge.base_url"),
                (implementer, "token_file", "implementer.token_file"),
                (reviewer, "token_file", "reviewer.token_file"),
            ):
                if key in data_part:
                    raise ConfigurationError(
                        f"{label} is only allowed when forge.kind is forgejo"
                    )
        names = validate_agent_names(implementer)
        kinds = [
            V.require_enum(role["kind"], f"{label}.kind", AgentKind)
            for label, role in [
                ("implementer", implementer),
                ("reviewer", reviewer),
            ]
        ]
        accounts = [
            V.require_string(role["forge_account"], f"{label}.forge_account")
            for label, role in [
                ("implementer", implementer),
                ("reviewer", reviewer),
            ]
        ]
        # v0.6.x init wrote both keys into every configuration; only their
        # dual-mode values remain accepted.
        if (
            data.get("identity_mode", "dual") != "dual"
            or data.get("approver_accounts", []) != []
        ):
            raise ConfigurationError(
                "single-identity mode was removed in v0.7.0; move config.json"
                " aside and rerun magi-squad init with two accounts"
            )
        if accounts[0].casefold() == accounts[1].casefold():
            raise ConfigurationError(
                "Implementer and Reviewer accounts must differ"
            )
        args = string_list(reviewer["start_args"], "reviewer.start_args")
        developers = string_list(
            data.get("developer_accounts", []), "developer_accounts"
        )
        if any(
            login.casefold() == accounts[1].casefold() for login in developers
        ):
            raise ConfigurationError(
                "developer_accounts must exclude the Reviewer"
            )
        branch = V.require_string(data["base_branch"], "base_branch")
        if re.search(r"\s", branch) or ".." in branch:
            raise ConfigurationError(
                "base_branch cannot contain whitespace or .."
            )
        budget = V.require_int(data["max_review_passes"], "max_review_passes")
        if budget < 1:
            raise ConfigurationError("max_review_passes must be positive")
        method = V.require_string(data["merge_method"], "merge_method")
        if method not in ("merge", "squash"):
            raise ConfigurationError("merge_method must be merge or squash")
        roots = [
            V.require_string(data[key], key)
            for key in ("worktree_root", "scratch_root")
        ]
        # Absent means no label; null is a wrong type like any other.
        hold = (
            validate_label_name(data["pr_hold_label"], "pr_hold_label")
            if "pr_hold_label" in data else None
        )
        paths = (
            validate_path_patterns(
                data["review_before_merge_paths"], "review_before_merge_paths",
            )
            if "review_before_merge_paths" in data else None
        )
        start = data.get("review_start")
        if "review_start" in data and start not in (
            "checks_passed", "checks_not_failed",
        ):
            raise ConfigurationError(
                "review_start must be checks_passed or checks_not_failed"
            )
        local = (
            validate_local_ci(data["local_ci"]) if "local_ci" in data
            else None
        )
        return cls(
            2,
            ForgeConfiguration(**forge),
            ImplementerConfiguration(
                names, kinds[0], accounts[0], implementer.get("token_file"),
            ),
            ReviewerConfiguration(
                kinds[1], args, accounts[1], reviewer.get("token_file"),
            ),
            developers,
            branch,
            budget,
            method,
            *roots,
            hold,
            paths,
            start,
            local,
        )

    def to_dict(self) -> dict[str, object]:
        value = json.loads(json.dumps(asdict(self)))
        for section, field in (
            ("forge", "base_url"), ("implementer", "token_file"),
            ("reviewer", "token_file"),
        ):
            if value[section][field] is None:
                del value[section][field]
        # One name keeps the field that init writes (#128).
        names = value["implementer"].pop("agent_names")
        value["implementer"] = {
            **({"agent_name": names[0]} if len(names) == 1
               else {"agent_names": names}),
            **value["implementer"],
        }
        # Absent, not null: a configuration without the field keeps its
        # earlier shape (#174).
        for field in (
            "pr_hold_label", "review_before_merge_paths", "review_start",
            "local_ci",
        ):
            if value[field] is None:
                del value[field]
        if self.local_ci is not None and self.local_ci.excluded_paths is None:
            del value["local_ci"]["excluded_paths"]
        return value

    def account(self, role: str) -> str:
        if role not in ("implementer", "reviewer"):
            raise ConfigurationError(f"unknown role: {role}")
        return getattr(self, role).forge_account


def validate_agent_names(implementer: dict[str, object]) -> tuple[str, ...]:
    """The Implementers' names, from exactly one of the two fields (§9)."""
    if ("agent_name" in implementer) == ("agent_names" in implementer):
        raise ConfigurationError(
            "implementer requires exactly one of agent_name and agent_names"
        )
    if "agent_name" in implementer:
        label = "implementer.agent_name"
        names = (V.require_string(implementer["agent_name"], label),)
    else:
        label = "implementer.agent_names"
        names = string_list(implementer["agent_names"], label)
        if not names:
            raise ConfigurationError(f"{label} must hold at least one name")
    for name in names:
        if re.fullmatch(r"[a-z][a-z0-9_-]{0,31}", name) is None:
            raise ConfigurationError(f"{label} is invalid: {name!r}")
        if names.count(name) > 1:
            raise ConfigurationError(f"{label} repeats the name {name!r}")
    return names


def validate_local_ci(value: object) -> LocalCIConfiguration:
    """The object ``local_ci`` (spec §9, #236)."""
    data = V.require_object(value, "local_ci")
    V.check_fields(
        data, required={"wait_minutes", "script"},
        optional={"excluded_paths"}, path="local_ci",
    )
    minutes = V.require_int(data["wait_minutes"], "local_ci.wait_minutes")
    if minutes < 1:
        raise ConfigurationError("local_ci.wait_minutes must be at least 1")
    script = V.require_string(data["script"], "local_ci.script")
    if script.startswith(("/", "./")) or ".." in script.split("/"):
        raise ConfigurationError(
            "local_ci.script must be a path from the top of the repository,"
            " which does not begin with / or ./ and has no .. part"
        )
    label = "local_ci.excluded_paths"
    return LocalCIConfiguration(
        minutes, script,
        validate_path_patterns(data["excluded_paths"], label)
        if "excluded_paths" in data else None,
    )


def validate_label_name(value: object, label: str) -> str:
    """A label name as configured: non-empty, no surrounding whitespace,
    and no null byte (#174)."""
    if not isinstance(value, str):
        raise ConfigurationError(f"{label} must be a string")
    if not value or value != value.strip() or "\x00" in value:
        raise ConfigurationError(
            f"{label} must be non-empty, without leading or trailing"
            " whitespace or null bytes"
        )
    return value


def validate_path_patterns(value: object, label: str) -> tuple[str, ...]:
    """Configured patterns of the path check (spec §6.6, #200): non-empty
    strings without null bytes that do not begin with / or ./, which Git
    would match nothing with. Nothing else about a pattern is checked."""
    patterns = string_list(value, label)
    for index, pattern in enumerate(patterns):
        if pattern.startswith(("/", "./")):
            raise ConfigurationError(
                f"{label}[{index}] must not begin with / or ./: a pattern is"
                " read from the top of the repository"
            )
    return patterns


def validate_base_url(value: object) -> str:
    """Validate the explicitly configured API origin and instance prefix."""
    message = "invalid forge.base_url: "
    if not isinstance(value, str) or not value:
        raise ConfigurationError(message + "an absolute URL is required")
    try:
        parts = urlsplit(value)
        valid_port = parts.port is None or parts.port > 0
        host = parts.hostname
    except ValueError:
        raise ConfigurationError(message + "invalid host or port") from None
    if (
        not host or not parts.netloc or not valid_port
        or re.search(r"[\s\x00-\x1f\x7f]", value)
        or "\\" in value
    ):
        raise ConfigurationError(message + "an absolute URL is required")
    if parts.username is not None or parts.password is not None:
        raise ConfigurationError(message + "embedded credentials are refused")
    if "?" in value or "#" in value:
        raise ConfigurationError(message + "query and fragment are refused")
    if parts.scheme != "https" and not (
        parts.scheme == "http" and host in ("127.0.0.1", "::1", "localhost")
    ):
        raise ConfigurationError(
            message + "HTTPS is required except on loopback"
        )
    return value.rstrip("/")


def string_list(value: object, label: str) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigurationError(f"{label} must be an array")
    return tuple(
        V.require_string(item, f"{label}[{i}]") for i, item in enumerate(value)
    )


def local_git_environment() -> dict[str, str]:
    """The environment of a Git process that must not reach a remote.

    In a partial clone Git fetches a missing object from the remote when a
    command needs it. ``GIT_NO_LAZY_FETCH`` (Git 2.45 and later) makes the
    command fail instead. An earlier Git ignores it, so an empty
    ``GIT_ALLOW_PROTOCOL`` also allows no transport: that fetch then stops
    before it reaches the remote.
    """
    return {**os.environ, "GIT_NO_LAZY_FETCH": "1", "GIT_ALLOW_PROTOCOL": ""}


def run_git(
    root: Path, *arguments: str, local: bool = False,
    environment: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run Git; with ``local`` it never fetches a missing object. Without
    ``environment`` it gets that of this process."""
    try:
        return subprocess.run(
            ["git", *arguments],
            cwd=root,
            shell=False,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45,
            env=local_git_environment() if local else environment,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise MagiSquadError(f"git {arguments[0]} failed: {error}") from None


def git_output(root: Path, *arguments: str) -> str:
    result = run_git(root, *arguments)
    if result.returncode:
        raise MagiSquadError(result.stderr.strip() or result.stdout.strip())
    return result.stdout.rstrip("\n")


@dataclass(frozen=True)
class Worktree:
    root: Path
    head: str
    branch: str | None


def list_worktrees(root: Path) -> tuple[Worktree, ...]:
    fields: dict[str, str] = {}
    result = []
    for line in git_output(
        root, "worktree", "list", "--porcelain", "-z"
    ).split("\0"):
        if not line:
            if "worktree" in fields:
                result.append(
                    Worktree(
                        Path(fields["worktree"]).resolve(),
                        fields.get("HEAD", ""),
                        fields.get("branch"),
                    )
                )
            fields = {}
        else:
            key, _, value = line.partition(" ")
            fields[key] = value
    return tuple(result)


@dataclass(frozen=True)
class Repository:
    root: Path
    primary: Path
    common: Path
    configuration: Configuration | None = None
    # Startup facts only; later decisions must call list_worktrees afresh.
    discovered_worktrees: tuple[Worktree, ...] = ()

    @property
    def control_root(self) -> Path:
        return self.primary / CONTROL_DIRECTORY_NAME

    @property
    def configuration_path(self) -> Path:
        return self.control_root / "config.json"

    def resolve_root(self, value: str) -> Path:
        return (self.primary / Path(value).expanduser()).resolve()

    def default_role(self) -> str:
        if self.configuration is not None:
            parent = self.resolve_root(self.configuration.worktree_root)
            if self.root.parent == parent and re.fullmatch(
                r"reviewer-pr[1-9][0-9]*-[0-9a-f]{7}", self.root.name
            ):
                return "reviewer"
        return "implementer"


def discover_git_worktree(start: Path) -> Repository:
    result = run_git(
        start, "rev-parse", "--path-format=relative", "--is-bare-repository",
        "--show-toplevel", "--git-common-dir",
    )
    # Git emits the bare flag before --show-toplevel fails in a bare repo.
    if result.stdout.split("\n", 1)[0] == "true":
        raise MagiSquadError("a non-bare Git worktree is required")
    if result.returncode:
        raise MagiSquadError(result.stderr.strip() or result.stdout.strip())
    _, root_text, common_text = result.stdout.rstrip("\n").split("\n", 2)
    # The top-level path is ./ or a sequence of ../ components, so a newline
    # in the directory's name cannot be mistaken for a field separator.
    root = (start / root_text).resolve()
    common = (start / common_text).resolve()
    worktrees = list_worktrees(root)
    if not worktrees:
        raise MagiSquadError("cannot discover the primary worktree")
    return Repository(
        root, worktrees[0].root, common, discovered_worktrees=worktrees,
    )


def validate_roots(
    repository: Repository, *, writable: bool = False,
    worktrees: tuple[Worktree, ...] | None = None,
) -> None:
    config = repository.configuration
    assert config is not None
    roots = [
        repository.resolve_root(config.worktree_root),
        repository.resolve_root(config.scratch_root),
    ]
    if roots[0].is_relative_to(roots[1]) or roots[1].is_relative_to(roots[0]):
        raise ConfigurationError(
            "worktree_root and scratch_root must not overlap"
        )
    for root in roots:
        for worktree in (
            list_worktrees(repository.root) if worktrees is None else worktrees
        ):
            if root.is_relative_to(worktree.root) and not root.is_relative_to(
                worktree.root / CONTROL_DIRECTORY_NAME
            ):
                raise ConfigurationError(
                    "root inside a worktree must be under .agent-squad/:"
                    f" {root}"
                )
        if writable:
            root.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryFile(dir=root) as stream:
                stream.write(b"root write probe")
                stream.flush()


def load_initialized_repository(start: Path) -> Repository:
    repository = discover_git_worktree(start)
    try:
        if (
            repository.control_root.is_symlink()
            or repository.configuration_path.is_symlink()
        ):
            raise ConfigurationError(
                "control root and config.json must not be symlinks"
            )
        config = Configuration.from_dict(
            decode_json(
                repository.configuration_path.read_text(encoding="utf-8")
            )
        )
        events.observe(config.forge)
        repository = replace(repository, configuration=config)
        validate_roots(repository, worktrees=repository.discovered_worktrees)
        validate_token_files(repository)
        return repository
    except (OSError, ValueError, ConfigurationError) as error:
        raise ConfigurationError(f"{error}; run magi-squad init") from None


def validate_token_files(repository: Repository) -> None:
    """Validate both configured files locally before allowing any request."""
    assert repository.configuration is not None
    if repository.configuration.forge.kind == "forgejo":
        from .forge import ForgeError
        from .forgejo import read_token

        for role in ("implementer", "reviewer"):
            try:
                read_token(repository, role)
            except ForgeError as error:
                raise ConfigurationError(str(error)) from None


def remote_coordinates(url: str) -> tuple[str, str]:
    path = urlsplit(url).path if "://" in url else url.split(":", 1)[-1]
    parts = path.rstrip("/").split("/")
    if len(parts) < 2 or not parts[-2] or not parts[-1]:
        raise ConfigurationError(
            "cannot derive owner/repo from origin; use --owner and --repo"
        )
    return parts[-2], parts[-1].removesuffix(".git")


def atomic_config(path: Path, config: Configuration) -> None:
    """Publish configuration only after its temporary write succeeds."""
    descriptor, temporary = tempfile.mkstemp(
        prefix=".config-", dir=path.parent
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(config.to_dict(), stream, indent=2)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        if path.exists() or path.is_symlink():
            raise ConfigurationError(
                "config.json appeared during init; rerun to validate it"
            )
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def initialize_repository(
    start: Path,
    *,
    implementer_account: str,
    reviewer_account: str,
    owner: str | None = None,
    repo: str | None = None,
    base_branch: str | None = None,
    forge: str = "github",
    base_url: str | None = None,
    implementer_token_file: str | None = None,
    reviewer_token_file: str | None = None,
    pr_hold_label: str | None = None,
) -> dict[str, object]:
    from .forge import make_forge

    repository = discover_git_worktree(start)
    url = git_output(repository.root, "remote", "get-url", "origin")
    derived_owner, derived_repo = (
        (owner, repo) if owner and repo else remote_coordinates(url)
    )
    defaults = Configuration.from_dict(
        {
            "schema_version": 2,
            "forge": {
                "kind": forge,
                "owner": owner or derived_owner,
                "repo": (repo or derived_repo).removesuffix(".git"),
                **({"base_url": base_url} if base_url is not None else {}),
            },
            "implementer": {
                "agent_name": "implementer",
                "kind": "codex",
                "forge_account": implementer_account,
                **({"token_file": implementer_token_file}
                   if implementer_token_file is not None else {}),
            },
            "reviewer": {
                "kind": "claude",
                "start_args": [],
                "forge_account": reviewer_account,
                **({"token_file": reviewer_token_file}
                   if reviewer_token_file is not None else {}),
            },
            "developer_accounts": [],
            "base_branch": base_branch or "main",
            "max_review_passes": 3,
            "merge_method": "merge",
            "worktree_root": ".agent-squad/worktrees",
            "scratch_root": ".agent-squad/review-scratch",
            # An empty name is refused, not taken as absent.
            **({"pr_hold_label": pr_hold_label}
               if pr_hold_label is not None else {}),
        }
    )
    exists = (
        repository.configuration_path.exists()
        or repository.configuration_path.is_symlink()
    )
    if exists:
        repository = load_initialized_repository(start)
    else:
        if repository.control_root.is_symlink():
            raise ConfigurationError("control root must not be a symlink")
        repository = Repository(
            repository.root, repository.primary, repository.common, defaults
        )
    config = repository.configuration
    assert config is not None
    validate_roots(repository)
    validate_token_files(repository)
    # No network operation precedes configuration and token-file validation.
    # Git uses the configured origin; API reads use only the explicit API URL.
    refs = git_output(
        repository.root, "ls-remote", "--symref", "origin", "HEAD"
    )
    match = re.search(r"^ref: refs/heads/(.+)\tHEAD$", refs, re.MULTILINE)
    defaults = replace(
        defaults, base_branch=base_branch or (match[1] if match else "main"),
    )
    if not exists:
        config = defaults
        repository = replace(repository, configuration=config)
    remote_branch = git_output(
        repository.root,
        "ls-remote",
        "--heads",
        "origin",
        f"refs/heads/{config.base_branch}",
    )
    if not remote_branch:
        raise ConfigurationError(
            f"base_branch does not exist on origin: {config.base_branch}"
        )
    make_forge(repository, "implementer").repository_record()
    validate_roots(repository, writable=True)
    repository.control_root.mkdir(parents=True, exist_ok=True)
    exclude = repository.common / "info/exclude"
    if exclude.is_symlink():
        raise ConfigurationError("info/exclude must not be a symlink")
    content = exclude.read_text(encoding="utf-8") if exclude.exists() else ""
    missing = [
        p for p in LOCAL_EXCLUDE_PATTERNS if p not in content.splitlines()
    ]
    if missing:
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with exclude.open("a", encoding="utf-8") as stream:
            stream.write(
                ("\n" if content and not content.endswith("\n") else "")
                + "\n".join(missing)
                + "\n"
            )
    if not exists:
        atomic_config(repository.configuration_path, config)
        events.observe(config.forge)
    configured, requested = config.to_dict(), defaults.to_dict()
    # An optional field may be absent from either side (#174).
    differences = {
        k: {"configured": configured.get(k), "default": requested.get(k)}
        for k in [*configured, *(k for k in requested if k not in configured)]
        if configured.get(k) != requested.get(k)
    }
    return {
        "configuration_path": str(repository.configuration_path),
        "created": not exists,
        "differences": differences,
    }
