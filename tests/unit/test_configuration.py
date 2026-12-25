"""Schema types, defaults, root boundaries, and atomic configuration writes."""

import copy
from dataclasses import replace
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from tests.unit.test_conventions import config
from magi_squad.initialization import (
    Configuration,
    ConfigurationError,
    Repository,
    Worktree,
    atomic_config,
    decode_json,
    initialize_repository,
    remote_coordinates,
    validate_roots,
)


class ConfigurationTests(unittest.TestCase):
    def test_init_validates_both_token_files_before_git_network_or_api(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            primary = root / "primary"
            primary.mkdir()
            repository = Repository(primary, primary, primary / ".git")
            token = root / "private.token"
            token.write_text("synthetic-token\n")
            token.chmod(0o600)

            def local_git(root, *args):
                self.assertEqual(args, ("remote", "get-url", "origin"))
                return "git@unknown-alias:prefix/Owner/repository.git"

            with (
                patch("magi_squad.initialization.discover_git_worktree",
                      return_value=repository),
                patch("magi_squad.initialization.git_output",
                      side_effect=local_git),
                patch("magi_squad.initialization.list_worktrees",
                      return_value=(Worktree(primary, "a" * 40, "main"),)),
                patch("magi_squad.forgejo.list_worktrees",
                      return_value=(Worktree(primary, "a" * 40, "main"),)),
                patch("magi_squad.forge.make_forge") as factory,
            ):
                for role in ("implementer", "reviewer"):
                    with self.subTest(role=role):
                        paths = {"implementer_token_file": str(token),
                                 "reviewer_token_file": str(token)}
                        paths[role + "_token_file"] = str(root / "missing")
                        with self.assertRaisesRegex(ConfigurationError, role):
                            initialize_repository(
                                primary, implementer_account="dev",
                                reviewer_account="reviewer", forge="forgejo",
                                base_url="https://forge.example/prefix/",
                                **paths,
                            )
                        factory.assert_not_called()
                        self.assertFalse(repository.control_root.exists())

    def test_schema_round_trip_and_optional_developer_accounts(self) -> None:
        value = config().to_dict()
        self.assertEqual(Configuration.from_dict(value), config())
        value.pop("developer_accounts")
        self.assertEqual(Configuration.from_dict(value).developer_accounts, ())

    def test_optional_hold_label_round_trip_and_validation(self) -> None:
        # Absent stays absent, so earlier configurations keep their shape.
        base = config().to_dict()
        self.assertNotIn("pr_hold_label", base)
        self.assertIsNone(Configuration.from_dict(base).pr_hold_label)
        for name in ("no-auto-merge", "hold: train", "a"):
            with self.subTest(name=name):
                data = {**base, "pr_hold_label": name}
                loaded = Configuration.from_dict(data)
                self.assertEqual(loaded.pr_hold_label, name)
                self.assertEqual(loaded.to_dict(), data)
        for value in ("", " hold", "hold ", "\thold", "hold\n", "ho\x00ld",
                      None, 7, ["hold"]):
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    ConfigurationError, "pr_hold_label must"
                ):
                    Configuration.from_dict(
                        {**base, "pr_hold_label": value})

    def test_optional_path_patterns_round_trip_and_validation(self) -> None:
        # Absent stays absent, and an empty array stays an empty array
        # (#200).
        base = config().to_dict()
        self.assertNotIn("review_before_merge_paths", base)
        self.assertIsNone(
            Configuration.from_dict(base).review_before_merge_paths)
        for patterns in ([], ["docs/**"], ["*.md", "{a,b}.md", "a/./b",
                                           "src", ":(exclude)x", " docs"]):
            with self.subTest(patterns=patterns):
                data = {**base, "review_before_merge_paths": patterns}
                loaded = Configuration.from_dict(data)
                self.assertEqual(loaded.review_before_merge_paths,
                                 tuple(patterns))
                self.assertEqual(loaded.to_dict(), data)
        for value, message in (
            ("docs/**", "review_before_merge_paths must be an array"),
            (None, "review_before_merge_paths must be an array"),
            ({"a": "b"}, "review_before_merge_paths must be an array"),
            ([7], r"review_before_merge_paths\[0\] must be a non-empty"),
            (["a", ""], r"review_before_merge_paths\[1\] must be a non-empty"),
            (["a\x00b"], r"review_before_merge_paths\[0\] must not contain"),
            (["/docs/**"], r"review_before_merge_paths\[0\] must not begin"),
            (["ok", "./docs"], r"review_before_merge_paths\[1\] must not"),
        ):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ConfigurationError, message):
                    Configuration.from_dict(
                        {**base, "review_before_merge_paths": value})

    def test_optional_review_start_round_trip_and_validation(self) -> None:
        # Absent stays absent (#235).
        base = config().to_dict()
        self.assertNotIn("review_start", base)
        self.assertIsNone(Configuration.from_dict(base).review_start)
        for value in ("checks_passed", "checks_not_failed"):
            with self.subTest(value=value):
                data = {**base, "review_start": value}
                loaded = Configuration.from_dict(data)
                self.assertEqual(loaded.review_start, value)
                self.assertEqual(loaded.to_dict(), data)
        for value in ("sometimes", "", None, 1, True, "Checks_passed",
                      "checks_passed ", ["checks_passed"], {}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(
                    ConfigurationError,
                    "^review_start must be checks_passed or "
                    "checks_not_failed$",
                ):
                    Configuration.from_dict({**base, "review_start": value})

    def test_optional_local_ci_round_trip_and_validation(self) -> None:
        # Absent stays absent, in the object as well (#236).
        base = config().to_dict()
        self.assertNotIn("local_ci", base)
        self.assertIsNone(Configuration.from_dict(base).local_ci)
        good = {"wait_minutes": 5, "script": "scripts/ci-local"}
        for value in (good, {**good, "wait_minutes": 1, "script": "a..b/c"},
                      {**good, "excluded_paths": []},
                      {**good, "excluded_paths": ["Dockerfile", "ci/**"]}):
            with self.subTest(value=value):
                data = {**base, "local_ci": value}
                loaded = Configuration.from_dict(data)
                self.assertEqual(loaded.local_ci.script, value["script"])
                self.assertEqual(loaded.local_ci.wait_minutes,
                                 value["wait_minutes"])
                self.assertEqual(loaded.to_dict(), data)
        script = "^local_ci.script must be a path from the top"
        paths = r"^local_ci.excluded_paths"
        for value, message in (
            (None, "^local_ci must be a JSON object$"),
            ([], "^local_ci must be a JSON object$"),
            ("scripts/ci", "^local_ci must be a JSON object$"),
            ({"script": "ci"}, "local_ci is missing .*: wait_minutes$"),
            ({"wait_minutes": 5}, "local_ci is missing .*: script$"),
            ({**good, "minutes": 5}, "local_ci has unknown field: minutes$"),
            ({**good, "wait_minutes": 0},
             "^local_ci.wait_minutes must be at least 1$"),
            ({**good, "wait_minutes": -5},
             "^local_ci.wait_minutes must be at least 1$"),
            ({**good, "wait_minutes": True}, "^local_ci.wait_minutes must"),
            ({**good, "wait_minutes": "5"}, "^local_ci.wait_minutes must"),
            ({**good, "wait_minutes": 5.0}, "^local_ci.wait_minutes must"),
            ({**good, "wait_minutes": None}, "^local_ci.wait_minutes must"),
            ({**good, "script": ""}, "^local_ci.script must be a non-empty"),
            ({**good, "script": None}, "^local_ci.script must be a non-empt"),
            ({**good, "script": ["ci"]}, "^local_ci.script must be a non-e"),
            ({**good, "script": "a\x00b"}, "^local_ci.script must not cont"),
            ({**good, "script": "/bin/sh"}, script),
            ({**good, "script": "./ci"}, script),
            ({**good, "script": "../ci"}, script),
            ({**good, "script": "a/../ci"}, script),
            ({**good, "script": "a/.."}, script),
            ({**good, "excluded_paths": None}, paths + " must be an array"),
            ({**good, "excluded_paths": "ci"}, paths + " must be an array"),
            ({**good, "excluded_paths": [""]}, paths + r"\[0\] must be a non"),
            ({**good, "excluded_paths": ["a", "/b"]},
             paths + r"\[1\] must not begin"),
            ({**good, "excluded_paths": ["./b"]},
             paths + r"\[0\] must not begin"),
        ):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ConfigurationError, message):
                    Configuration.from_dict({**base, "local_ci": value})

    def test_unknown_fields_wrong_types_and_limits(self) -> None:
        mutations = [
            ("schema_version", True),
            ("schema_version", 3),
            ("max_review_passes", 0),
            ("max_review_passes", True),
            ("max_review_passes", "3"),
            ("merge_method", "rebase"),
            ("base_branch", "foo..bar"),
            ("base_branch", "two words"),
            ("scratch_root", ""),
            ("worktree_root", "bad\x00path"),
            ("developer_accounts", "dev"),
            ("developer_accounts", ["reviewer"]),
            ("developer_accounts", [None]),
        ]
        for key, value in mutations:
            with (
                self.subTest(key=key, value=value),
                self.assertRaises(ConfigurationError),
            ):
                data = config().to_dict()
                data[key] = value
                Configuration.from_dict(data)
        for parent in (None, "forge", "implementer", "reviewer"):
            with (
                self.subTest(parent=parent),
                self.assertRaises(ConfigurationError),
            ):
                data = config().to_dict()
                (data if parent is None else data[parent])["unknown"] = True
                Configuration.from_dict(data)
        for group, key, value in [
            ("forge", "kind", "unsupported"),
            ("forge", "owner", "a/b"),
            ("forge", "repo", "white space"),
            ("forge", "owner", 1),
            ("implementer", "kind", "other"),
            ("implementer", "agent_name", "Upper"),
            ("reviewer", "forge_account", "DEV"),
            ("reviewer", "start_args", [None]),
            ("reviewer", "start_args", ["bad\x00arg"]),
        ]:
            with (
                self.subTest(group=group, key=key, value=value),
                self.assertRaises(ConfigurationError),
            ):
                data = config().to_dict()
                data[group][key] = value
                Configuration.from_dict(data)

    def test_implementers_are_named_by_exactly_one_field(self) -> None:
        """#128 part 1."""
        def load(**fields: object) -> Configuration:
            data = config().to_dict()
            del data["implementer"]["agent_name"]
            data["implementer"].update(fields)
            return Configuration.from_dict(data)

        for fields, names, written in (
            ({"agent_name": "one"}, ("one",), {"agent_name": "one"}),
            ({"agent_names": ["one"]}, ("one",), {"agent_name": "one"}),
            ({"agent_names": ["b", "a-2_c"]}, ("b", "a-2_c"),
             {"agent_names": ["b", "a-2_c"]}),
        ):
            with self.subTest(accepted=fields):
                loaded = load(**fields)
                self.assertEqual(loaded.implementer.agent_names, names)
                self.assertEqual(loaded.to_dict()["implementer"], {
                    **written, "kind": "codex", "forge_account": "dev"})
                self.assertEqual(
                    Configuration.from_dict(loaded.to_dict()), loaded)
        for fields, message in (
            ({"agent_name": "a", "agent_names": ["b"]},
             "exactly one of agent_name and agent_names"),
            ({}, "exactly one of agent_name and agent_names"),
            ({"agent_names": []}, "agent_names must hold at least one name"),
            ({"agent_names": ["a", "b", "a"]}, "agent_names repeats .* 'a'"),
            ({"agent_names": ["a", "B"]}, "agent_names is invalid: 'B'"),
            ({"agent_names": ["a", "x" * 33]}, "agent_names is invalid"),
            ({"agent_name": "a b"}, "agent_name is invalid: 'a b'"),
            ({"agent_names": "a"}, "agent_names must be an array"),
            ({"agent_names": ["a", 1]}, r"agent_names\[1\] must be"),
        ):
            with self.subTest(refused=fields), self.assertRaisesRegex(
                ConfigurationError, "implementer.*" + message
            ):
                load(**fields)

    def test_schema_one_refuses_migration(self) -> None:
        with self.assertRaisesRegex(
            ConfigurationError, "move config.json aside"
        ):
            Configuration.from_dict({"schema_version": 1})

    def test_remote_coordinates(self) -> None:
        for url in [
            "git@github.com:Owner/repo.git",
            "git@github-alias:Owner/repo.git",
            "ssh://git@github-alias/Owner/repo.git",
            "https://github.com/Owner/repo.git",
            "https://github.com/prefix/Owner/repo",
            "/fixture/Owner/repo.git",
        ]:
            with self.subTest(url=url):
                self.assertEqual(remote_coordinates(url), ("Owner", "repo"))
        with self.assertRaises(ConfigurationError):
            remote_coordinates("nopath")

    def test_root_boundaries_overlap_and_writability(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            primary = Path(temporary).resolve() / "primary"
            primary.mkdir()
            sibling = Path(temporary).resolve() / "linked"
            sibling.mkdir()
            repo = Repository(primary, primary, primary / ".git", config())
            trees = (
                Worktree(primary, "a" * 40, "refs/heads/main"),
                Worktree(sibling, "a" * 40, None),
            )
            with patch(
                "magi_squad.initialization.list_worktrees", return_value=trees
            ):
                validate_roots(repo, writable=True)
                for first, second in [
                    (".agent-squad/worktrees", ".agent-squad/worktrees/sub"),
                    (".agent-squad", ".agent-squad/scratch"),
                    ("unexcluded", ".agent-squad/scratch"),
                    (str(sibling / "unexcluded"), ".agent-squad/scratch"),
                ]:
                    with (
                        self.subTest(first=first, second=second),
                        self.assertRaises(ConfigurationError),
                    ):
                        validate_roots(
                            replace(
                                repo,
                                configuration=replace(
                                    config(),
                                    worktree_root=first,
                                    scratch_root=second,
                                ),
                            )
                        )
                external = Path(temporary) / "external"
                validate_roots(
                    replace(
                        repo,
                        configuration=replace(
                            config(), worktree_root=str(external)
                        ),
                    ),
                    writable=True,
                )
                self.assertTrue(external.is_dir())
                (primary / ".agent-squad/scratch-alias").symlink_to(
                    primary / ".agent-squad/worktrees",
                    target_is_directory=True,
                )
                with self.assertRaises(ConfigurationError):
                    validate_roots(
                        replace(
                            repo,
                            configuration=replace(
                                config(),
                                scratch_root=".agent-squad/scratch-alias",
                            ),
                        )
                    )

    def test_atomic_config_preserves_existing_and_cleans_temporary(
        self,
    ) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / "config.json"
            with patch(
                "magi_squad.initialization.os.replace",
                side_effect=OSError("injected"),
            ):
                with self.assertRaises(OSError):
                    atomic_config(path, config())
            self.assertEqual(list(path.parent.iterdir()), [])
            atomic_config(path, config())
            original = path.read_bytes()
            with self.assertRaises(ConfigurationError):
                atomic_config(path, replace(config(), max_review_passes=5))
            self.assertEqual(path.read_bytes(), original)
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_strict_json_rejects_duplicate_keys_and_nonfinite_values(
        self,
    ) -> None:
        for text in ['{"a": 1, "a": 2}', '{"a": NaN}', '{"a": Infinity}']:
            with self.assertRaises(ValueError):
                decode_json(text)


class LegacyIdentityKeyTests(unittest.TestCase):
    """v0.6.x wrote identity_mode and approver_accounts into every config."""

    REMOVED = "single-identity mode was removed in v0.7.0"

    def test_v061_dual_configuration_loads_unchanged(self) -> None:
        for legacy in (
            {"identity_mode": "dual", "approver_accounts": []},
            {"identity_mode": "dual"},
            {"approver_accounts": []},
        ):
            with self.subTest(legacy=legacy):
                data = config().to_dict()
                data.update(legacy)
                loaded = Configuration.from_dict(data)
                self.assertEqual(loaded, config())
                self.assertNotIn("identity_mode", loaded.to_dict())
                self.assertNotIn("approver_accounts", loaded.to_dict())

    def test_single_identity_values_are_refused_with_one_message(
        self,
    ) -> None:
        single = config().to_dict()
        single.update(identity_mode="single", approver_accounts=["human"])
        single["reviewer"]["forge_account"] = "DEV"
        values = [("identity_mode", value) for value in (
            "single", "unknown", "Dual", None, True, [],
        )] + [("approver_accounts", value) for value in (
            ["human"], ["dev"], [""], "human", None,
        )]
        for key, value in values:
            with self.subTest(key=key, value=value):
                data = config().to_dict()
                data[key] = value
                with self.assertRaisesRegex(ConfigurationError, (
                    self.REMOVED + "; move config.json aside and rerun"
                    " magi-squad init with two accounts$"
                )):
                    Configuration.from_dict(data)
        with self.assertRaisesRegex(ConfigurationError, self.REMOVED):
            Configuration.from_dict(single)

    def test_equal_role_accounts_are_refused(self) -> None:
        data = config().to_dict()
        data["reviewer"]["forge_account"] = "DEV"
        with self.assertRaisesRegex(
            ConfigurationError,
            "^Implementer and Reviewer accounts must differ$",
        ):
            Configuration.from_dict(data)
