"""Recorded read mappings, bounded HTTP transport, and private token files."""

from contextlib import redirect_stderr, redirect_stdout
from dataclasses import replace
from email.message import Message
from io import BytesIO, StringIO
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, call, patch
from urllib.error import HTTPError

from tests._support import (
    ADVICE, add_src_to_path, assert_parts_in_order, between,
)
from tests.unit.test_conventions import config

add_src_to_path()

from tests.fixtures.fake_forgejo import (  # noqa: E402
    Handler, recorded_hunks, recording,
)
from agent_squad.initialization import (  # noqa: E402
    Configuration,
    ConfigurationError,
    Repository,
    Worktree,
)
from agent_squad.forgejo import (  # noqa: E402
    TEXT_MEDIA_TYPE,
    Forgejo,
    hunk_anchor,
    parse_comments,
    parse_evidence,
    parse_pullrequest,
    parse_review,
    read_token,
)
from agent_squad.forge import (  # noqa: E402
    ForgeError, ForgeUnavailable, MergeRefused,
)


def forgejo_config():
    data = config().to_dict()
    data["forge"].update(
        kind="forgejo", base_url="https://forge.example/sub/path"
    )
    for role in ("implementer", "reviewer"):
        data[role]["token_file"] = "/outside/" + role + ".token"
    return Configuration.from_dict(data)


class URLConfigurationTests(unittest.TestCase):
    def test_trailing_slash_normalized_without_losing_instance_prefix(
        self,
    ) -> None:
        data = forgejo_config().to_dict()
        data["forge"]["base_url"] = "https://forge.example/sub/path///"
        self.assertEqual(Configuration.from_dict(data).forge.base_url,
                         "https://forge.example/sub/path")
        self.assertEqual(data["forge"]["base_url"],
                         "https://forge.example/sub/path///")

    def test_valid_urls_and_kind_specific_fields(self) -> None:
        for url in (
            "https://forge.example/sub/path",
            "http://127.0.0.1:1234",
            "http://localhost:1234",
            "http://[::1]:1234",
        ):
            with self.subTest(url=url):
                data = forgejo_config().to_dict()
                data["forge"]["base_url"] = url
                self.assertEqual(
                    Configuration.from_dict(data).forge.base_url, url
                )
        for group, key in (
            ("forge", "base_url"),
            ("implementer", "token_file"),
            ("reviewer", "token_file"),
        ):
            with self.subTest(group=group):
                data = forgejo_config().to_dict()
                del data[group][key]
                with self.assertRaisesRegex(ConfigurationError, key):
                    Configuration.from_dict(data)
                data = config().to_dict()
                for value in ("/outside/token", None):
                    data[group][key] = value
                    with self.assertRaisesRegex(ConfigurationError, key):
                        Configuration.from_dict(data)

    def test_refuses_unsafe_or_malformed_base_urls(self) -> None:
        for url in (
            "http://forge.example",
            "http://127.0.0.2",
            "http://localhost.evil",
            "https://forge.example?x=1",
            "https://forge.example#anchor",
            "https://forge.example?",
            "https://forge.example#",
            "/relative",
            "https://user:private@forge.example",
            "ftp://localhost",
            "https://",
            "https://forge.example:bad",
            "https://forge.example:99999",
            "https://forge.example\n",
            "https://forge.example\\evil",
        ):
            with self.subTest(url=url):
                data = forgejo_config().to_dict()
                data["forge"]["base_url"] = url
                with self.assertRaisesRegex(
                    ConfigurationError,
                    "forge.base_url",
                ) as caught:
                    Configuration.from_dict(data)
                self.assertNotIn("private", str(caught.exception))


class TokenFileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.worktree = self.root / "checkout"
        self.worktree.mkdir()
        self.token = self.root / "private.token"
        self.token.write_text("synthetic-token\n")
        self.token.chmod(0o600)
        self.repo = Repository(
            self.worktree,
            self.worktree,
            self.worktree / ".git",
            forgejo_config(),
        )
        trees = patch(
            "agent_squad.forgejo.list_worktrees",
            return_value=(Worktree(self.worktree, "a" * 40, "main"),),
        )
        self.trees = trees.start()
        self.addCleanup(trees.stop)

    def read(self, path: Path | str | None = None) -> str:
        cfg = self.repo.configuration
        repo = replace(
            self.repo,
            configuration=replace(
                cfg,
                implementer=replace(
                    cfg.implementer, token_file=str(path or self.token)
                ),
            ),
        )
        return read_token(repo, "implementer")

    def test_private_modes_and_revalidation_on_each_read(self) -> None:
        for mode in (0o600, 0o400):
            self.token.chmod(mode)
            self.assertEqual(self.read(), "synthetic-token")
        for mode in (0o640, 0o604):
            self.token.chmod(mode)
            with self.assertRaisesRegex(
                ForgeError,
                "no group or other permissions",
            ):
                self.read()
        self.token.chmod(0o600)
        self.token.write_text("changed-token")
        self.assertEqual(self.read(), "changed-token")
        self.trees.return_value += (Worktree(self.root, "a" * 40, None),)
        with self.assertRaisesRegex(
            ForgeError,
            "outside repository worktrees",
        ):
            self.read()

    def test_refuses_paths_and_aliases_inside_any_worktree(self) -> None:
        inside = self.worktree / "secret"
        inside.write_text("synthetic-token")
        inside.chmod(0o600)
        link = self.root / "symlink"
        link.symlink_to(self.token)
        alias = self.root / "alias"
        alias.symlink_to(self.worktree, target_is_directory=True)
        for path in (
            "relative",
            self.root / "missing",
            self.root,
            link,
            inside,
            alias / "secret",
        ):
            with (
                self.subTest(path=path),
                self.assertRaisesRegex(
                    ForgeError,
                    "absolute regular file outside repository worktrees",
                ),
            ):
                self.read(path)
        second = self.root / "linked"
        second.mkdir()
        file = second / "token"
        file.write_text("synthetic-token")
        file.chmod(0o600)
        self.trees.return_value += (Worktree(second, "a" * 40, None),)
        with self.assertRaisesRegex(
            ForgeError,
            "outside repository worktrees",
        ):
            self.read(file)

    def test_refuses_empty_multiline_and_nonregular_files_without_contents(
        self,
    ) -> None:
        for content in (
            "",
            "\n",
            " \n",
            "private\nsecond\n",
            "private\n\n",
            "private\x00",
        ):
            self.token.write_text(content)
            with self.assertRaisesRegex(
                ForgeError,
                "one non-empty line",
            ) as caught:
                self.read()
            self.assertNotIn("private", str(caught.exception))
        import os

        fifo = self.root / "fifo"
        os.mkfifo(fifo, 0o600)
        with self.assertRaisesRegex(ForgeError, "absolute regular file"):
            self.read(fifo)


class TextMediaTypeTests(unittest.TestCase):
    """The whole Content-Type field of a Forgejo log answer (#176)."""

    def test_one_text_type_with_well_formed_parameters_is_accepted(
        self,
    ) -> None:
        for field in (
            "text/plain", "Text/Plain; charset=utf-8",
            'text/plain;charset="utf-8, x";format=fixed',
            'text/x-log ; a="b\\"c" ;',
            # Empty parameter slots are allowed (RFC 9110 §5.6.6).
            "text/plain;;", "text/plain; ; charset=utf-8 ;",
        ):
            with self.subTest(field=field):
                self.assertIsNotNone(TEXT_MEDIA_TYPE.fullmatch(field))

    def test_other_fields_are_refused(self) -> None:
        for field in (
            "", "text/", "application/zip", "unsupported",
            "text/plain; charset=utf-8, application/zip",
            "text/plain, application/zip", 'text/plain; charset="x',
            "text/plain; charset", "text/plain; charset =utf-8",
            # Only ASCII folds to "text" (REV-11).
            "\u0074\u0065\u0078\u0074/plain".replace("t", "\u0442", 1),
        ):
            with self.subTest(field=field):
                self.assertIsNone(TEXT_MEDIA_TYPE.fullmatch(field))

    def test_refusal_takes_linear_time(self) -> None:
        # REV-15: whitespace between empty slots had two owners, so each
        # extra "; " made a late failure two to four times slower. The
        # fields grow step by step and no subTest is used, so the first
        # slow one ends the test before a longer one can run on.
        for field in (
            *("text/plain" + "; " * pairs + ";\x00"
              for pairs in range(16, 40, 2)),
            "text/plain" + "; " * 100_000 + ";\x00",
            "text/plain; a=" + "b" * 100_000 + "\x00",
            'text/plain; a="' + "\\\\" * 50_000 + "\x00",
        ):
            start = time.monotonic()
            self.assertIsNone(TEXT_MEDIA_TYPE.fullmatch(field))
            self.assertLess(time.monotonic() - start, 0.5, len(field))


class TransportTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path("/repository")
        self.forge = Forgejo(
            Repository(root, root, root / ".git", forgejo_config()),
            "implementer",
            timeout=0.25,
        )
        token = patch(
            "agent_squad.forgejo.read_token", return_value="synthetic-secret"
        )
        self.read_token = token.start()
        self.addCleanup(token.stop)
        self.open = Mock()
        self.forge._opener.open = self.open

    @staticmethod
    def response(value):
        return BytesIO(json.dumps(value).encode())

    def test_path_prefix_headers_encoding_timeout_and_reads_skip_verification(
        self,
    ) -> None:
        self.open.return_value = self.response(
            {"name": "issue/name", "commit": {"id": "a" * 40}},
        )
        self.assertEqual(self.forge.branch_head("issue/name"), "a" * 40)
        request = self.open.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "https://forge.example/sub/path/api/v1/repos/org/repo/branches/"
            "issue%2Fname",
        )
        self.assertEqual(
            request.get_header("Authorization"), "token synthetic-secret"
        )
        self.assertEqual(request.get_header("Accept"), "application/json")
        self.assertEqual(self.open.call_args.kwargs["timeout"], 0.25)
        self.assertEqual(self.open.call_count, 1)

    def test_http_status_message_and_redaction_on_captured_failure(
        self,
    ) -> None:
        for status in (401, 403, 404, 409, 422):
            message = 'Exact message: "unchanged".'
            self.open.side_effect = HTTPError(
                "url",
                status,
                "reason",
                {},
                self.response({"message": message}),
            )
            with (
                self.subTest(status=status),
                self.assertRaises(ForgeError) as caught,
            ):
                self.forge.api("/user")
            self.assertEqual(caught.exception.status, status)
            self.assertEqual(str(caught.exception), message)
        self.open.side_effect = HTTPError(
            "url",
            401,
            "reason",
            {},
            self.response({"message": "bad synthetic-secret\nsecond line"}),
        )
        stdout, stderr = StringIO(), StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            with self.assertRaises(ForgeError) as caught:
                self.forge.api("/user")
        self.assertEqual(str(caught.exception), "bad [redacted] second line")
        self.assertNotIn(
            "synthetic-secret",
            str(caught.exception) + stdout.getvalue() + stderr.getvalue(),
        )

    def test_timeout_invalid_json_and_transport_errors_never_leak_token(
        self,
    ) -> None:
        for error in (
            TimeoutError("synthetic-secret"),
            ValueError("synthetic-secret"),
        ):
            self.open.side_effect = error
            with self.assertRaises(ForgeUnavailable) as caught:
                self.forge.api("/user")
            self.assertNotIn("synthetic-secret", str(caught.exception))
            # No answer arrived: the call is named without a status (#180).
            self.assertIsNone(caught.exception.status)
            assert_parts_in_order(self, str(caught.exception), (
                "Forgejo", "GET", "/user", "a read", "without an HTTP status",
                "request failed or timed out", ADVICE,
            ))
        self.open.side_effect = None
        for value in (
            b"bad json synthetic-secret",
            b'{"synthetic-secret":1,"synthetic-secret":2}',
            b"\xff",
        ):
            self.open.return_value = BytesIO(value)
            with self.assertRaisesRegex(ForgeError, "invalid JSON"):
                self.forge.api("/user")

    def test_5xx_answers_name_the_call_and_keep_their_status(self) -> None:
        """#180: the forge's message is the text; none without one."""
        for status, body, text in (
            (503, {"message": "Service Unavailable"}, "Service Unavailable"),
            (500, {"message": "boom synthetic-secret"}, "boom [redacted]"),
            (502, {}, None),
            (599, b"<html>gateway</html>", None),
        ):
            self.open.side_effect = HTTPError(
                "url", status, "reason", {},
                BytesIO(body) if isinstance(body, bytes)
                else self.response(body),
            )
            with self.subTest(status=status), \
                    self.assertRaises(ForgeUnavailable) as caught:
                self.forge.api("/repos/org/repo/pulls/1?page=2")
            message = str(caught.exception)
            self.assertEqual(caught.exception.status, status)
            parts = ["Forgejo", "GET", "/repos/org/repo/pulls/1", "a read",
                     f"HTTP {status}", ADVICE]
            if text is not None:
                parts.insert(5, text)
            else:
                self.assertNotRegex(
                    between(message, f"HTTP {status}", ADVICE), r"\w")
            assert_parts_in_order(self, message, parts)
            self.assertNotIn("page=2", message)
            self.assertNotIn("synthetic-secret", message)
            self.assertNotIn("gateway", message)
        # A 4xx answer keeps its message (#180).
        self.open.side_effect = HTTPError(
            "url", 499, "reason", {}, self.response({}))
        with self.assertRaises(ForgeError) as caught:
            self.forge.api("/user")
        self.assertNotIsInstance(caught.exception, ForgeUnavailable)
        self.assertEqual(str(caught.exception), "HTTP 499")

    def test_a_message_that_reads_like_the_status_is_kept(self) -> None:
        """#180 REV-4: whether the forge gave a message decides the text,
        not what the message says, on an ordinary and a raw read."""
        headers = Message()
        headers["Content-Type"] = "application/json"
        for read in (lambda: self.forge.api("/repos/org/repo/pulls/1"),
                     lambda: self.forge.raw_get("pulls/1")):
            self.open.side_effect = HTTPError(
                "url", 503, "reason", headers,
                self.response({"message": "HTTP 503"}),
            )
            with self.subTest(read=read), \
                    self.assertRaises(ForgeUnavailable) as caught:
                read()
            assert_parts_in_order(self, str(caught.exception), (
                "Forgejo", "GET", "/repos/org/repo/pulls/1", "a read",
                "HTTP 503", "HTTP 503", ADVICE,
            ))

    def test_a_raw_4xx_message_like_its_status_keeps_its_form(self) -> None:
        """REV-8: outside the covered statuses, a message that reads like
        the status still gives way to the text body, as before #180."""
        headers = Message()
        headers["Content-Type"] = "text/plain"
        self.open.side_effect = HTTPError(
            "url", 404, "reason", headers,
            self.response({"message": "HTTP 404"}),
        )
        with self.assertRaises(ForgeError) as caught:
            self.forge.raw_get("pulls/1")
        self.assertNotIsInstance(caught.exception, ForgeUnavailable)
        self.assertEqual((str(caught.exception), caught.exception.status),
                         ('HTTP 404: {"message": "HTTP 404"}', 404))

    def test_write_failing_without_status_is_sent_once(self) -> None:
        """#180: the CLI never repeats a call, a read or a write."""
        self.open.side_effect = [
            self.response({"login": "DEV"}),
            self.response({"version": "16.0.3"}),
            TimeoutError("timed out"),
        ]
        with self.assertRaises(ForgeUnavailable) as caught:
            self.forge.api("/repos/org/repo/issues/1/comments",
                           method="POST", body={"body": "x"})
        assert_parts_in_order(self, str(caught.exception), (
            "Forgejo", "POST", "/repos/org/repo/issues/1/comments", "a write",
            "without an HTTP status",
        ))
        self.assertEqual(self.open.call_count, 3)

    def test_version_read_failing_without_status_keeps_its_message(self):
        """#180: the check before a write names the version read."""
        for failure in (
            TimeoutError("timed out"),
            HTTPError("url", 503, "reason", {}, self.response({})),
        ):
            self.forge._verified_token = self.forge._version = None
            self.open.side_effect = [self.response({"login": "DEV"}), failure]
            with self.subTest(failure=type(failure).__name__), \
                    self.assertRaises(ForgeUnavailable) as caught:
                self.forge.api("/repos/org/repo/issues/1/comments",
                               method="POST", body={"body": "x"})
            assert_parts_in_order(self, str(caught.exception), (
                "Forgejo", "GET", "/version", "a read", ADVICE,
            ))
        # Any other failure of that read is still reported as before.
        self.forge._verified_token = self.forge._version = None
        self.open.side_effect = [
            self.response({"login": "DEV"}),
            HTTPError("url", 404, "reason", {}, self.response({})),
        ]
        with self.assertRaises(ForgeError) as caught:
            self.forge.api("/repos/org/repo/issues/1/comments",
                           method="POST", body={"body": "x"})
        self.assertEqual((str(caught.exception), caught.exception.status),
                         ("cannot read forge version", 404))

    def test_mutation_verifies_once_checks_floor_and_never_retries(
        self,
    ) -> None:
        self.open.side_effect = [
            self.response({"login": "DEV"}),
            self.response({"version": "16.0.3"}),
            HTTPError(
                "url",
                409,
                "reason",
                {},
                self.response({"message": "head changed"}),
            ),
            self.response({"ok": True}),
        ]
        with self.assertRaises(ForgeError) as caught:
            self.forge.api("/mutation", method="POST", body={"value": 1})
        self.assertEqual(caught.exception.status, 409)
        self.assertEqual(self.open.call_count, 3)
        self.forge.api("/mutation", method="POST", body={})
        self.assertEqual(self.open.call_count, 4)
        self.assertEqual(
            [c.args[0].get_method() for c in self.open.call_args_list],
            ["GET", "GET", "POST", "POST"],
        )
        self.assertEqual(self.read_token.call_count, 2)

    def test_identity_mismatch_and_old_version_prevent_mutation(self) -> None:
        for responses, message in (
            ([{"login": "wrong"}], "does not match"),
            ([{"login": "dev"}, {"version": "15.0.9"}], "16.0.0"),
        ):
            with self.subTest(message=message):
                self.forge._verified_token = None
                self.open.reset_mock()
                self.open.side_effect = [self.response(r) for r in responses]
                with self.assertRaisesRegex(ForgeError, message):
                    self.forge.api("/mutation", method="POST", body={})
                self.assertTrue(
                    all(
                        c.args[0].get_method() == "GET"
                        for c in self.open.call_args_list
                    )
                )

    def test_version_numeric_comparison_and_development_suffix(self) -> None:
        for version, accepted in (
            ("16.0.3", True),
            ("16.0.0", True),
            ("15.0.9", False),
            ("16.0.0-dev-753+gitea-1.22.0", True),
            ("9.99.99", False),
            ("100.0.0", True),
        ):
            with self.subTest(version=version):
                self.open.return_value = self.response({"version": version})
                if accepted:
                    self.assertEqual(self.forge.version(), version)
                else:
                    with self.assertRaisesRegex(ForgeError, "at least 16.0.0"):
                        self.forge.version()

    def test_branch_rule_visibility_and_repository_push_permission(
        self,
    ) -> None:
        for status in (403, 404, 500):
            self.open.side_effect = HTTPError(
                "url",
                status,
                "reason",
                {},
                self.response({"message": "unavailable"}),
            )
            if status == 500:
                with self.assertRaises(ForgeError):
                    self.forge.branch_rules("main")
            else:
                self.assertEqual(
                    self.forge.branch_rules("main"),
                    {"visibility": "not visible"},
                )
        self.open.side_effect = None
        value = recording("009-setup-repository-author.json")
        value["full_name"] = "org/repo"
        for permission, expected in (
            ({"admin": False, "push": True, "pull": True}, "write"),
            ({"admin": True, "push": True, "pull": True}, "admin"),
            ({"admin": False, "push": False, "pull": True}, "read"),
        ):
            value["permissions"] = permission
            self.open.return_value = self.response(value)
            self.assertEqual(self.forge.repository_permission(), expected)

    def test_branch_lookup_finds_match_on_later_page(self) -> None:
        unrelated = {"head": {"ref": "other"}}
        match = {"head": {"ref": "feature"}, "state": "closed"}
        self.open.side_effect = [
            self.response([unrelated] * 50), self.response([match]),
            self.response([]),
        ]
        self.assertEqual(self.forge.branch_prs("feature"), [match])
        self.assertEqual(
            [c.args[0].full_url.rsplit("/", 1)[1]
             for c in self.open.call_args_list],
            [f"pulls?state=all&limit=50&page={page}" for page in (1, 2, 3)],
        )

    def test_branch_lookup_does_not_accept_partial_pagination(self) -> None:
        for first_branch in ("other", "feature"):
            for failure in ("http", "object", "json", "identity"):
                with self.subTest(first_branch=first_branch, failure=failure):
                    page = {
                        "http": HTTPError(
                            "url", 503, "reason", {},
                            self.response({"message": "page unavailable"}),
                        ),
                        "object": self.response({"items": []}),
                        "json": BytesIO(b"invalid JSON"),
                        "identity": self.response([{"head": {}}]),
                    }[failure]
                    self.open.reset_mock()
                    self.open.side_effect = [
                        self.response([{"head": {"ref": first_branch}}] * 50),
                        page, self.response([]),
                    ]
                    with self.assertRaises(ForgeError):
                        self.forge.branch_prs("feature")
                    # Rows are checked once every page is read (#168).
                    self.assertEqual(self.open.call_count,
                                     3 if failure == "identity" else 2)


class BranchLookupTests(unittest.TestCase):
    def test_unrelated_closed_pr_with_deleted_base_does_not_block_lookup(
        self,
    ) -> None:
        row = recording("061-e7-merged-pr.json")
        row["head"]["ref"] = "feature/unrelated-history"
        row["base"]["sha"] = ""
        forge = SimpleNamespace(
            prefix="/repos/example/project",
            _all_pages=Mock(return_value=[row]),
        )
        self.assertEqual(Forgejo.branch_prs(forge, "feature/new-work"), [])
        forge._all_pages.assert_called_once_with(
            "/repos/example/project/pulls?state=all"
        )

    def test_commit_metadata_is_not_required_for_branch_identity(self) -> None:
        for state in ("open", "closed"):
            for field in ("base.sha", "head.sha", "merge_base",
                          "merge_commit_sha"):
                for value in ("", None, "invalid"):
                    for branch in ("feature", "other"):
                        with self.subTest(state=state, field=field,
                                          value=value, branch=branch):
                            row = recording("061-e7-merged-pr.json")
                            row.update(state=state, merged=state == "closed")
                            row["head"]["ref"] = branch
                            parent, key = (row, field)
                            if "." in field:
                                group, key = field.split(".")
                                parent = row[group]
                            if value is None:
                                parent.pop(key)
                            else:
                                parent[key] = value
                            forge = SimpleNamespace(
                                prefix="/repos/example/project",
                                _all_pages=lambda path: [row],
                            )
                            matches = Forgejo.branch_prs(forge, "feature")
                            self.assertEqual(
                                matches, [row] if branch == "feature" else []
                            )
                            if matches:
                                self.assertIs(matches[0], row)

    def test_head_ref_is_compared_exactly_including_pull_refs(self) -> None:
        pull_ref = recording("061-e7-merged-pr.json")["head"]["ref"]
        self.assertEqual(pull_ref, "refs/pull/1/head")
        rows = [{"head": {"ref": ref}} for ref in (
            pull_ref, "Feature", "feature/child", "feature",
        )]
        forge = SimpleNamespace(prefix="/repos/example/project",
                                _all_pages=lambda path: rows)
        self.assertEqual(Forgejo.branch_prs(forge, "feature"), [rows[-1]])
        self.assertEqual(Forgejo.branch_prs(forge, pull_ref), [rows[0]])

    def test_malformed_identity_is_never_skipped(self) -> None:
        cases = [
            (None, "pull request"), ([], "pull request"),
            ("invalid", "pull request"), ({}, "pull request head"),
            ({"head": None}, "pull request head"),
            ({"head": []}, "pull request head"),
            ({"head": "feature"}, "pull request head"),
            ({"head": {}}, "head.ref"),
        ] + [({"head": {"ref": value}}, "head.ref")
             for value in ("", None, 1, True, [], {})]
        for row, message in cases:
            with self.subTest(row=row):
                forge = SimpleNamespace(
                    prefix="/repos/example/project",
                    _all_pages=lambda path: [{"head": {"ref": "other"}}, row],
                )
                with self.assertRaisesRegex(ForgeError, message):
                    Forgejo.branch_prs(forge, "feature")


class RecordedParserTests(unittest.TestCase):
    def test_full_pr_parsing_still_requires_valid_commit_metadata(
            self) -> None:
        for field in ("base.sha", "head.sha", "merge_base",
                      "merge_commit_sha"):
            for value in ("", None, "invalid"):
                if field == "merge_commit_sha" and value is None:
                    continue  # A merge commit is optional in the full parser.
                with self.subTest(field=field, value=value):
                    row = recording("061-e7-merged-pr.json")
                    parent, key = row, field
                    if "." in field:
                        group, key = field.split(".")
                        parent = row[group]
                    if value is None:
                        parent.pop(key)
                    else:
                        parent[key] = value
                    with self.assertRaisesRegex(ForgeError, field):
                        parse_pullrequest(row)

    def test_request_review_is_skipped_before_empty_sha_validation(
        self,
    ) -> None:
        row = recording("015-setup-requested-reviews.json")[0]
        self.assertEqual(row["commit_id"], "")
        self.assertIsNone(parse_review(row))

    def test_states_dismissal_and_ignored_flags(self) -> None:
        rows = recording("059-e9-after-new-approval.json")
        self.assertTrue(any(r["dismissed"] for r in rows))
        for row in rows:
            if row["state"] == "REQUEST_REVIEW":
                continue
            parsed = parse_review(row)
            changed = dict(
                row, stale=not row["stale"], official=not row["official"]
            )
            self.assertEqual(parse_review(changed), parsed)
            self.assertEqual(parsed.dismissed, row["dismissed"])
        template = recording("022-e2-body-first.json")
        for wire, neutral in (
            ("APPROVED", "approved"),
            ("REQUEST_CHANGES", "changes_requested"),
            ("COMMENT", "commented"),
            ("PENDING", "pending"),
        ):
            self.assertEqual(
                parse_review(dict(template, state=wire)).state, neutral
            )
        with self.assertRaisesRegex(ForgeError, "unknown review state"):
            parse_review(dict(template, state="UNEXPECTED"))

    def test_three_recorded_orders_sort_by_id(self) -> None:
        expected = None
        for i in (1, 2, 3):
            rows = recording(f"{18+i:03d}-e1-comments-order-{i}.json")
            # The live reads were identical; reversal is deliberately
            # synthetic.
            result, _ = parse_comments(list(reversed(rows)), 2)
            self.assertEqual([c.evidence.id for c in result], [3, 4])
            if expected is None:
                expected = result
            self.assertEqual(result, expected)

    def test_empty_hunk_is_unanchored_and_position_is_never_a_line(
        self,
    ) -> None:
        rows = recording("028-e3-comments.json")
        comments, _ = parse_comments(rows, 4)
        self.assertTrue(all(c.line is None for c in comments))
        rows = recording("026-e2-comments.json")
        for row in rows:
            row["position"] = 987654
        comments, _ = parse_comments(rows, 3)
        self.assertEqual([c.line for c in comments], [25, 25, 25])
        self.assertTrue(all(c.line != 987654 for c in comments))

    def test_tag_identifies_root_and_groups_only_same_review_path_position(
        self,
    ) -> None:
        rows = recording("026-e2-comments.json")
        rows[1]["body"] = "[REV-1][blocking][tests] Tagged root"
        rows[1]["resolver"] = {"login": "human"}
        comments, states = parse_comments(list(reversed(rows)), 3)
        self.assertEqual([c.in_reply_to_id for c in comments], [8, None, 8])
        self.assertEqual(
            [(s.root_id, s.resolved) for s in states], [(8, True)]
        )
        rows[2]["position"] += 1
        rows[1].pop("resolver")
        comments, states = parse_comments(rows, 3)
        self.assertIsNone(comments[2].in_reply_to_id)
        self.assertIsNone(states[0].resolved)

    def test_range_uses_last_displayed_new_line_and_extra_count(self) -> None:
        rows = recording("034-e5-comments.json")
        parsed, _ = parse_comments(rows, 7)
        self.assertEqual((parsed[0].start_line, parsed[0].line), (2, 4))
        for hunk in (
            "", "invalid", "@@ -0,0 +1,1 @@\n+one\n+too many",
            "@@ -23,3 +23,2 @@\n a\n b\n-c",
            "@@ -23,3 +23,2 @@\n a\n b\n-c\n"
            "\\ No newline at end of file",
        ):
            with self.subTest(hunk=hunk):
                self.assertEqual(hunk_anchor(hunk, 0), (None, None))
        for hunk in (
            "@@ -23,3 +23,2 @@\n a\n-c\n b",
            "@@ -23,3 +23,2 @@\n a\n-c\n b\n"
            "\\ No newline at end of file",
        ):
            with self.subTest(hunk=hunk):
                self.assertEqual(hunk_anchor(hunk, 0), (24, None))

    def test_recorded_hunks_decode_at_the_line_commented_on(self) -> None:
        # Forgejo 17.0.1 keeps a carriage return, a form feed and U+2028
        # inside a hunk's lines; only a line feed ends one (#186).
        rows = recorded_hunks()
        self.assertEqual(len(rows), 9)
        for row in rows:
            with self.subTest(comment=row["comment"]):
                extra = row["line"] - (row["start_line"] or row["line"])
                self.assertEqual(
                    hunk_anchor(row["diff_hunk"], extra),
                    tuple(row["decoded"]),
                )
        # A final line feed ends the last line rather than adding one.
        self.assertEqual(hunk_anchor("@@ -0,0 +1,2 @@\n+a\n+b\n", 0),
                         (2, None))

    def test_live_base_is_accepted_and_merge_base_is_validated(self) -> None:
        row = recording("017-setup-pr-after-base-push.json")
        self.assertNotEqual(row["merge_base"], row["base"]["sha"])
        parsed = parse_pullrequest(row)
        self.assertEqual(parsed.base, row["base"]["sha"])
        self.assertEqual(parsed.head, row["head"]["sha"])
        self.assertIsNone(parsed.mergeable_state)
        with self.assertRaisesRegex(ForgeError, "merge_base"):
            parse_pullrequest(dict(row, merge_base="short"))
        merged = parse_pullrequest(recording("061-e7-merged-pr.json"))
        self.assertTrue(merged.merged)
        self.assertIsNotNone(merged.merge_commit)

    def test_timestamp_offsets_are_validated_and_reviews_order_by_instant_id(
        self,
    ) -> None:
        root = Path("/repo")
        forge = Forgejo(
            Repository(root, root, root / ".git", forgejo_config()), "reviewer"
        )
        row = recording("022-e2-body-first.json")
        rows = [
            dict(row, id=20, submitted_at="2026-01-01T02:00:00+02:00"),
            dict(row, id=10, submitted_at="2025-12-31T19:00:00-05:00"),
            dict(row, id=5, submitted_at="2026-01-01T00:00:01Z"),
        ]
        with patch.object(forge, "_all_pages", return_value=rows):
            self.assertEqual(
                [r.evidence.id for r in forge.reviews(1)], [10, 20, 5]
            )
        with self.assertRaisesRegex(ForgeError, "offset"):
            parse_evidence(
                dict(row, submitted_at="2026-01-01T00:00:00"), review=True
            )

    def test_body_crlf_and_issue_comments_preserve_content_sorted_by_id(
        self,
    ) -> None:
        rows = recording("065-final-issue-comments.json")
        row = dict(rows[0], body="first\r\nsecond")
        self.assertEqual(parse_evidence(row).body, "first\nsecond")
        root = Path("/repo")
        forge = Forgejo(
            Repository(root, root, root / ".git", forgejo_config()), "reviewer"
        )
        with patch.object(
            forge,
            "api",
            return_value=[dict(row, id=30), dict(row, id=20)],
        ) as api:
            self.assertEqual([c.id for c in forge._conversation(1)], [20, 30])
            self.assertEqual(
                api.call_args.args[0], "/repos/org/repo/issues/1/comments"
            )


class MutationContractTests(unittest.TestCase):
    def forge(self):
        forge = object.__new__(Forgejo)
        forge.account = "reviewer"
        forge.prefix = "/repos/owner/repo"
        forge.api = Mock()
        return forge

    def test_issue_creation_sends_the_label_id_and_checks_the_response(
        self,
    ):
        forge = self.forge()
        forge.account = "developer"
        labels = [{"id": i, "name": f"label-{i}"} for i in range(1, 51)]
        created = {
            "id": 70, "number": 7, "title": "T", "state": "open",
            "body": "Body", "user": {"login": "Developer"},
            "created_at": "2026-01-01T00:00:00Z",
            "labels": [{"id": 51, "name": "needs-triage"}],
        }
        forge.api.side_effect = [
            labels, [{"id": 51, "name": "needs-triage"}], [], created,
        ]
        record = forge.create_issue("T", "Body", "needs-triage")
        self.assertEqual(
            [c.args[0] for c in forge.api.call_args_list],
            ["/repos/owner/repo/labels?limit=50&page=1",
             "/repos/owner/repo/labels?limit=50&page=2",
             "/repos/owner/repo/labels?limit=50&page=3",
             "/repos/owner/repo/issues"],
        )
        self.assertEqual(forge.api.call_args.kwargs, {
            "method": "POST",
            "body": {"title": "T", "body": "Body", "labels": [51]},
        })
        self.assertEqual(
            (record["number"], record["labels"], record["comments"]),
            (7, ["needs-triage"], ()),
        )
        for field, value in (
            ("user", {"login": "reviewer"}), ("body", "Other"),
            ("title", "Other"),
        ):
            with self.subTest(field=field):
                forge.api.side_effect = [
                    [{"id": 51, "name": "needs-triage"}], [],
                    {**created, field: value},
                ]
                with self.assertRaisesRegex(
                    ForgeError, "^issue 7 created; response mismatch$"
                ):
                    forge.create_issue("T", "Body", "needs-triage")
        forge.api.reset_mock()
        forge.api.side_effect = [[{"id": 52, "name": "Needs-Triage"}], []]
        with self.assertRaisesRegex(
            ForgeError, "^repository has no needs-triage label$"
        ):
            forge.create_issue("T", "Body", "needs-triage")
        self.assertEqual(forge.api.call_args_list, [
            call("/repos/owner/repo/labels?limit=50&page=1"),
            call("/repos/owner/repo/labels?limit=50&page=2"),
        ])

    def test_dependencies_read_pages_until_an_empty_one(self):
        forge = self.forge()

        def row(number, full_name="owner/repo", state="open"):
            return {"number": number, "title": f"T{number}", "state": state,
                    "repository": {"full_name": full_name}}

        # F16 GetIssueBlocks slices the whole list by page and limit before
        # it drops unreadable issues and never caps limit, so one request
        # holds every readable blocked issue (PR #156 REV-1). The blocked-by
        # list is paged in the database and keeps a row per blocker.
        forge.api.side_effect = [
            [row(i) for i in range(1, 70)] + [row(70, "other/x", "closed")],
            [row(i) for i in range(71, 121)], [row(121)], [],
        ]
        found = forge.issue_dependencies(5)
        self.assertEqual(
            [c.args[0] for c in forge.api.call_args_list],
            ["/repos/owner/repo/issues/5/blocks?limit=2147483647&page=1",
             "/repos/owner/repo/issues/5/dependencies?limit=50&page=1",
             "/repos/owner/repo/issues/5/dependencies?limit=50&page=2",
             "/repos/owner/repo/issues/5/dependencies?limit=50&page=3"],
        )
        self.assertEqual(len(found["blocks"]), 70)
        self.assertEqual(found["blocks"][-1], {
            "number": 70, "title": "T70", "state": "closed",
            "repository": "other/x",
        })
        self.assertEqual(len(found["blocked_by"]), 51)
        self.assertEqual(found["blocked_by"][-1], {
            "number": 121, "title": "T121", "state": "open",
            "repository": "owner/repo",
        })
        # An empty blocks answer is a known-empty list.
        forge.api.reset_mock()
        forge.api.side_effect = [[], []]
        self.assertEqual(forge.issue_dependencies(5),
                         {"blocks": [], "blocked_by": []})
        # A server that ignores the page would otherwise never end.
        forge.api.reset_mock()
        forge.api.side_effect = [[], [row(1)], [row(1)]]
        with self.assertRaisesRegex(
            ForgeError, "dependencies.* repeated a page"
        ):
            forge.issue_dependencies(5)

    def test_hidden_or_refused_dependency_lists_are_null(self):
        forge = self.forge()
        visible = {"number": 3, "title": "T", "state": "closed",
                   "repository": {"full_name": "owner/repo"}}
        hidden = {"number": 0, "title": "HIDDEN", "state": "open",
                  "repository": None}
        forge.api.side_effect = [[visible], [visible, hidden], []]
        self.assertEqual(forge.issue_dependencies(5), {
            "blocks": [{"number": 3, "title": "T", "state": "closed",
                        "repository": "owner/repo"}],
            "blocked_by": None,
        })
        for status in (401, 403, 404):
            with self.subTest(status=status):
                forge.api.side_effect = [[], ForgeError("refused", status)]
                self.assertEqual(forge.issue_dependencies(5),
                                 {"blocks": [], "blocked_by": None})
        for failure, row in (
            (ForgeError("server", 500), None),
            (None, {**visible, "repository": None}),
            (None, {**visible, "state": ""}),
        ):
            with self.subTest(failure=failure, row=row):
                forge.api.side_effect = [failure] if failure else [[row], []]
                with self.assertRaises(ForgeError):
                    forge.issue_dependencies(5)

    def test_label_changes_add_by_id_and_remove_by_encoded_name(self):
        forge = self.forge()
        forge.api.side_effect = [
            [{"id": 41, "name": "ready-for-agent"},
             {"id": 46, "name": "a/b c"}],
            [], {}, None, None,
        ]
        forge.change_issue_labels(
            5, ("a/b c", "ready-for-agent"), ("12", "stale"))
        self.assertEqual(
            [(c.args, c.kwargs) for c in forge.api.call_args_list], [
                (("/repos/owner/repo/labels?limit=50&page=1",), {}),
                (("/repos/owner/repo/labels?limit=50&page=2",), {}),
                (("/repos/owner/repo/issues/5/labels",),
                 {"method": "POST", "body": {"labels": [46, 41]}}),
                (("/repos/owner/repo/issues/5/labels/12",),
                 {"method": "DELETE"}),
                (("/repos/owner/repo/issues/5/labels/stale",),
                 {"method": "DELETE"}),
            ])
        forge.api.reset_mock()
        forge.api.side_effect = [[{"id": 41, "name": "ready-for-agent"}], []]
        with self.assertRaisesRegex(
            ForgeError, "^repository has no Ready label$"
        ):
            forge.change_issue_labels(5, ("Ready",), ("stale",))
        self.assertEqual(forge.api.call_args_list, [
            call("/repos/owner/repo/labels?limit=50&page=1"),
            call("/repos/owner/repo/labels?limit=50&page=2"),
        ])
        forge.api.reset_mock()
        forge.api.side_effect = None
        forge.change_issue_labels(5, (), ("x y",))
        forge.api.assert_called_once_with(
            "/repos/owner/repo/issues/5/labels/x%20y", method="DELETE")

    def test_open_issues_ask_for_issues_and_skip_pull_requests(self):
        forge = self.forge()
        row = {"number": 3, "title": " Same ", "pull_request": None}
        forge.api.side_effect = [[
            row, {**row, "number": 4, "pull_request": {"merged": False}},
        ], []]
        self.assertEqual(forge.open_issues(), {3: " Same "})
        self.assertEqual(forge.api.call_args_list, [
            call("/repos/owner/repo/issues?state=open&type=issues"
                 f"&limit=50&page={page}") for page in (1, 2)
        ])
        forge.api.side_effect = [[{"id": 1, "name": "bug"}], []]
        self.assertEqual(forge.labels(), ("bug",))
        for ident in (0, "1", None):
            with self.subTest(ident=ident):
                forge.api.side_effect = [[{"id": ident, "name": "bug"}], []]
                with self.assertRaisesRegex(ForgeError, "label.id"):
                    forge.labels()

    def test_single_line_and_range_payload_and_duplicate_starts(self):
        from agent_squad.forge import Anchor
        from agent_squad.forgejo import anchor_payload

        self.assertEqual(anchor_payload(Anchor("a.py", 4)), {
            "path": "a.py", "new_position": 4, "extra_lines_count": 0,
        })
        self.assertEqual(anchor_payload(Anchor("a.py", 4, 2)), {
            "path": "a.py", "new_position": 2, "extra_lines_count": 2,
        })
        forge = self.forge()
        with self.assertRaisesRegex(ForgeError, "duplicate"):
            forge.validate_anchors((Anchor("a.py", 2), Anchor("a.py", 4, 2)))
        forge.api.assert_not_called()

    def test_review_readback_requires_state_author_head_body_and_identity(
        self,
    ) -> None:
        from agent_squad.forge import ReviewPublication, ReviewState

        wire = recording("022-e2-body-first.json")
        publication = ReviewPublication(
            wire["commit_id"], ReviewState.COMMENTED, "body", "durable", (),
            "b" * 40,
        )
        wire.update(user={"login": "reviewer"}, body="durable")
        forge = self.forge()
        for override in ({"state": "PENDING"}, {"user": {"login": "other"}},
                         {"commit_id": "a" * 40}, {"body": "changed"},
                         {"id": wire["id"] + 1}, {"dismissed": True}):
            with self.subTest(override=override):
                forge.api.side_effect = [wire, wire | override]
                with self.assertRaisesRegex(ForgeError,
                                            f"review {wire['id']} published"):
                    forge.post_review(1, publication)
        forge.api.side_effect = [wire, wire]
        self.assertEqual(forge.post_review(1, publication).state,
                         ReviewState.COMMENTED)
        payload = forge.api.call_args_list[-2].kwargs["body"]
        self.assertNotIn("comments", payload)
        self.assertEqual(payload["event"], "COMMENT")
        self.assertEqual(payload["body"], "durable")

    def test_no_draft_is_submitted_before_a_review(self):
        # #187: prepare_review refuses a pending draft, so the verdict rules
        # count none as submitted, whoever owns it.
        from agent_squad.forge import Evidence, Review, ReviewState

        forge = self.forge()
        forge.reviews = Mock()
        drafts = tuple(
            Review(Evidence(ident, author, "time", "draft"), "a" * 40,
                   ReviewState.PENDING)
            for ident, author in ((20, "REVIEWER"), (21, "reviewer"),
                                  (22, "other"))
        )
        self.assertEqual(forge.drafts_to_submit(drafts), ())
        self.assertEqual(forge.drafts_to_submit(drafts, discard_draft=20), ())
        forge.api.assert_not_called()
        forge.reviews.assert_not_called()

    def test_pending_gate_and_named_discard_recheck(self):
        from agent_squad.forge import Evidence, Review, ReviewState
        from agent_squad.initialization import GateError

        forge = self.forge()
        pending = Review(Evidence(20, "REVIEWER", "time", "draft"),
                         "a" * 40, ReviewState.PENDING)
        forge.reviews = Mock(return_value=(pending,))
        with self.assertRaisesRegex(GateError, "pending_draft.*20"):
            forge.prepare_review(1, reviews=())
        forge.api.assert_not_called()
        with self.assertRaisesRegex(ForgeError, "not a PENDING"):
            forge.prepare_review(1, reviews=(), discard_draft=21)
        forge.api.assert_not_called()
        forge.reviews.side_effect = [(pending,), (replace(
            pending, evidence=replace(pending.evidence, id=21)),)]
        with self.assertRaisesRegex(GateError, "pending_draft.*21"):
            forge.prepare_review(1, reviews=(), discard_draft=20)
        forge.api.assert_called_once_with(
            "/repos/owner/repo/pulls/1/reviews/20", method="DELETE",
        )

    def test_branch_identity_guard_and_absence(self):
        forge = self.forge()
        forge.api.side_effect = ForgeError("absent", 404)
        forge.delete_branch("feat/topic", "a" * 40)
        self.assertEqual(forge.api.call_count, 1)
        self.assertIn("feat%2Ftopic", forge.api.call_args.args[0])
        for data in ({"name": "wrong", "commit": {"id": "a" * 40}},
                     {"name": "feat/topic", "commit": {"id": "b" * 40}}):
            forge.api.reset_mock()
            forge.api.side_effect = None
            forge.api.return_value = data
            with self.assertRaises(ForgeError):
                forge.delete_branch("feat/topic", "a" * 40)
            self.assertEqual(forge.api.call_count, 1)

    def merge_after_answer(self, answer: ForgeError, read: object):
        """Send one merge that Forgejo answers with ``answer``; ``read`` is
        the PR the read that follows returns, or the error it raises."""
        forge = self.forge()
        forge.api.side_effect = answer
        forge.pr = (Mock(side_effect=read) if isinstance(read, Exception)
                    else Mock(return_value=read))
        try:
            return forge.merge(1, "a" * 40, "merge"), None
        except ForgeError as error:
            return None, error
        finally:
            # The request is unchanged, and only one read of the PR follows.
            forge.api.assert_called_once_with(
                "/repos/owner/repo/pulls/1/merge", method="POST",
                body={"Do": "merge", "head_commit_id": "a" * 40,
                      "delete_branch_after_merge": True},
            )
            if answer.status is None:
                forge.pr.assert_not_called()
            else:
                forge.pr.assert_called_once_with(1)

    def test_error_answer_for_an_unmerged_pr_is_a_refusal(self):
        """#142: the read, not the status, makes the refusal."""
        unmerged = SimpleNamespace(merged=False, merge_commit=None)
        for status in (400, 403, 404, 405, 409, 422, 500, 502):
            with self.subTest(status=status):
                result, error = self.merge_after_answer(
                    ForgeError("head out of date", status), unmerged)
                self.assertIsNone(result)
                self.assertIs(type(error), MergeRefused)
                self.assertEqual(error.status, status)
                self.assertEqual(str(error), "head out of date")

    def test_error_answer_after_a_completed_merge_returns_the_merge(self):
        """#142: F16 answers 403 or 500 when the deletion after a merge
        fails; the merge is used and the answer is reported."""
        merged = SimpleNamespace(merged=True, merge_commit="b" * 40)
        for status, message in ((403, "the head branch is protected"),
                                (500, ""), (502, "bad gateway")):
            with self.subTest(status=status):
                result, error = self.merge_after_answer(
                    ForgeError(message, status), merged)
                self.assertIsNone(error)
                self.assertEqual(result, {
                    "sha": "b" * 40, "message": "merge confirmed",
                    "answer": {"status": status, "message": message},
                })
        forge = self.forge()
        forge.api.return_value = None
        forge.pr = Mock(return_value=merged)
        self.assertEqual(forge.merge(1, "a" * 40, "merge"),
                         {"sha": "b" * 40, "message": "merge confirmed"})

    def test_unknown_outcomes_after_an_error_answer_drop_the_status(self):
        protected = ForgeError("the head branch is protected", 403)
        for read, expected in (
            (ForgeError("read failed", 403),
             "merge answered 403: the head branch is protected;"
             " confirmation failed: read failed; re-read the PR"),
            (SimpleNamespace(merged=True, merge_commit=None),
             "merge answered 403: the head branch is protected;"
             " merge not confirmed; re-read the PR"),
        ):
            with self.subTest(read=read):
                result, error = self.merge_after_answer(protected, read)
                self.assertIsNone(result)
                self.assertIs(type(error), ForgeError)
                self.assertIsNone(error.status)
                self.assertEqual(str(error), expected)
        _, error = self.merge_after_answer(
            ForgeError("", 500), ForgeError("read failed", 404))
        self.assertTrue(str(error).startswith(
            "merge answered 500; confirmation failed"))
        # No answer arrived, so nothing is read and nothing is classified.
        timeout = ForgeError("forge request failed or timed out")
        _, error = self.merge_after_answer(timeout, None)
        self.assertIs(error, timeout)

    def test_failed_branch_delete_is_decided_by_a_fresh_read(self):
        """#120: a deletion by anyone else after the read answers 500."""
        endpoint = "/repos/owner/repo/branches/feat%2Ftopic"
        present = {"name": "feat/topic", "commit": {"id": "a" * 40}}
        forge = self.forge()
        forge.api.side_effect = [
            present, ForgeError("absent branch deletion", 500),
            ForgeError("absent", 404),
        ]
        with patch("time.sleep") as sleep:
            forge.delete_branch("feat/topic", "a" * 40)
        sleep.assert_not_called()
        self.assertEqual(
            [(c.args[0], c.kwargs.get("method", "GET"))
             for c in forge.api.call_args_list],
            [(endpoint, "GET"), (endpoint, "DELETE"), (endpoint, "GET")],
        )
        forge.api.reset_mock()
        forge.api.side_effect = [
            present, ForgeError("absent branch deletion", 500), present,
        ]
        with self.assertRaises(ForgeError) as caught:
            forge.delete_branch("feat/topic", "a" * 40)
        self.assertEqual(str(caught.exception), "absent branch deletion")
        self.assertEqual(caught.exception.status, 500)
        self.assertEqual(forge.api.call_count, 3)

    def test_failed_merge_confirmation_cannot_look_like_a_refused_post(self):
        forge = self.forge()
        for status in (403, 404, 409, 422):
            forge.pr = Mock(side_effect=ForgeError("read failed", status))
            with self.assertRaises(ForgeError) as caught:
                forge.merge(1, "a" * 40, "merge")
            self.assertIsNone(caught.exception.status)
            self.assertIn("merge submitted; confirmation failed",
                          str(caught.exception))

    def test_usable_recovery_root_keeps_original_unanchored_evidence(self):
        rows = recording("026-e2-comments.json")
        original = dict(rows[0], id=10, body="[REV-1] original",
                        diff_hunk="")
        recovered = dict(original, id=11, diff_hunk="@@ -0,0 +2 @@\n+line")
        reply = dict(recovered, id=12, body="DISPOSITION rejected\nEvidence")
        comments, _ = parse_comments(
            [reply, recovered, original], original["pull_request_review_id"],
        )
        self.assertEqual([c.evidence.id for c in comments], [10, 11, 12])
        self.assertIsNone(comments[0].line)
        self.assertEqual(comments[1].line, 2)
        self.assertEqual(comments[2].in_reply_to_id, 11)


class FixtureBranchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.handler = Handler.__new__(Handler)
        self.handler.server = SimpleNamespace(path_prefix="")
        self.handler.path = "/api/v1/repos/MagiLand/trial/pulls/1"
        self.handler.command = "GET"
        self.refs = {"main": "a" * 40, "topic": "b" * 40}
        self.handler.git = Mock(side_effect=self.git)
        self.model = {
            "origin": "/synthetic/origin.git",
            "settings": {},
            "prs": {"1": {
                "state": "open", "merged": False,
                "head": {"ref": "topic", "sha": self.refs["topic"]},
                "base": {"ref": "main", "sha": self.refs["main"]},
            }},
        }

    def git(self, model: dict, *args: str, **kwargs: object) -> str:
        if args[0] == "for-each-ref":
            self.assertEqual(args[2], "refs/heads/")
            return "\n".join(f"refs/heads/{k} {v}"
                             for k, v in self.refs.items())
        if args[0] == "update-ref":
            self.refs.pop(args[2].removeprefix("refs/heads/"))
        if args[0] == "rev-parse":
            return "c" * 40
        if args[0] == "push":
            source, branch = args[2].split(":")
            name = branch.removeprefix("refs/heads/")
            if source:
                self.refs[name] = "c" * 40
            else:
                del self.refs[name]
        return ""

    def dispatch(self, body: object = None) -> tuple[int, object]:
        return self.handler.dispatch(
            self.model, "token fake-token-developer", body,
        )

    def lookups(self) -> int:
        return sum(call.args[1] == "for-each-ref"
                   for call in self.handler.git.call_args_list)

    def test_open_pr_uses_one_lookup_and_next_request_refreshes(self) -> None:
        status, first = self.dispatch()
        self.assertEqual(status, 200)
        self.assertEqual(self.lookups(), 1)
        self.assertEqual(first["base"]["sha"], "a" * 40)
        self.refs["main"] = "d" * 40
        status, second = self.dispatch()
        self.assertEqual(status, 200)
        self.assertEqual(second["base"]["sha"], "d" * 40)
        self.assertEqual(self.lookups(), 2)
        self.assertIsNone(self.handler.branch(self.model, "missing"))
        self.assertEqual(self.lookups(), 2)

    def test_branch_delete_invalidates_snapshot(self) -> None:
        self.handler.path = "/api/v1/repos/MagiLand/trial/branches/topic"
        self.handler.command = "DELETE"
        self.assertEqual(self.dispatch(), (204, None))
        self.assertIsNone(self.handler.branch(self.model, "topic"))
        self.assertEqual(self.lookups(), 2)

    def test_ignored_delete_preserves_snapshot(self) -> None:
        self.model["settings"]["branch_delete_ignored"] = True
        self.handler.path = "/api/v1/repos/MagiLand/trial/branches/topic"
        self.handler.command = "DELETE"
        self.assertEqual(self.dispatch(), (204, None))
        self.assertEqual(self.handler.branch(self.model, "topic"), "b" * 40)
        self.assertEqual(self.lookups(), 1)

    def test_merge_push_invalidates_snapshot_with_or_without_deletion(
        self,
    ) -> None:
        for delete in (False, True):
            with self.subTest(delete=delete):
                self.setUp()
                self.handler.path += "/merge"
                self.handler.command = "POST"
                self.assertEqual(self.dispatch({
                    "Do": "merge", "head_commit_id": "b" * 40,
                    "delete_branch_after_merge": delete,
                }), (200, None))
                self.assertEqual(self.lookups(), 1)
                self.assertEqual(
                    self.handler.branch(self.model, "main"), "c" * 40,
                )
                self.assertEqual(
                    self.handler.branch(self.model, "topic"),
                    None if delete else "b" * 40,
                )
                self.assertEqual(self.lookups(), 2)


CLOSED_AT = "2026-01-02T00:00:00Z"


def forgejo_issue(number, state="closed", milestone="v1", labels=("bug",),
                  pull=False):
    """One F16 issue listing row (#164)."""
    row = {
        "id": 100 + number, "number": number, "title": f"T{number}",
        "state": state, "body": "", "user": {"login": "dev"},
        "created_at": "2026-01-01T00:00:00Z",
        "closed_at": CLOSED_AT if state == "closed" else None,
        "labels": [{"id": i, "name": name} for i, name in enumerate(labels)],
        "milestone": None if milestone is None else {
            "id": 3, "title": milestone, "state": "open"},
    }
    if pull:
        row["pull_request"] = {"merged": True}
    return row


def closed(when=None):
    """The close row F16 writes when the issue closes (#164)."""
    return {"type": "close", "created_at": when or CLOSED_AT}


def pull_ref(number, action="closes", merged=True, full_name="owner/repo"):
    return {"type": "pull_ref", "ref_action": action, "ref_issue": {
        "number": number, "pull_request": {"merged": merged},
        "repository": {"full_name": full_name},
    }}


class IssueListingTests(unittest.TestCase):
    """The Forgejo reads behind ``issue list`` (#164)."""

    def setUp(self):
        from agent_squad.forge import IssueQuery, Milestone

        self.forge = object.__new__(Forgejo)
        self.forge.account = "reviewer"
        self.forge.prefix = "/repos/owner/repo"
        self.forge.api = Mock()
        self.query = IssueQuery
        self.v1 = Milestone(3, "v1", "open")

    def paths(self):
        return [c.args[0] for c in self.forge.api.call_args_list]

    def test_milestones_read_until_an_empty_page(self):
        from agent_squad.forge import Milestone

        # max_response_items below 50 makes every page short.
        self.forge.api.side_effect = [
            [{"id": 3, "title": "v1", "state": "open"}],
            [{"id": 4, "title": "v1", "state": "closed"}], [],
        ]
        self.assertEqual(self.forge.milestones(), (
            Milestone(3, "v1", "open"), Milestone(4, "v1", "closed"),
        ))
        self.assertEqual(self.paths(), [
            "/repos/owner/repo/milestones?limit=50&page=1",
            "/repos/owner/repo/milestones?limit=50&page=2",
            "/repos/owner/repo/milestones?limit=50&page=3",
        ])
        self.forge.api.side_effect = [None]
        with self.assertRaisesRegex(ForgeError, "must be an array"):
            self.forge.milestones()

    def test_listing_sends_no_filter_and_checks_each_record(self):
        query = self.query("closed", self.v1, ("bug", "a,b"))
        self.forge.api.side_effect = [
            [forgejo_issue(9, labels=("bug", "a,b")),
             forgejo_issue(8, labels=("bug",)),
             forgejo_issue(7, milestone="v10", labels=("bug", "a,b")),
             forgejo_issue(6, state="open", labels=("bug", "a,b")),
             forgejo_issue(5, labels=("bug", "a,b"), pull=True)],
            [forgejo_issue(4, labels=("a,b", "bug"))],
            [],
            [pull_ref(12), closed()], None,
            [pull_ref(11), closed()], None,
        ]
        found = self.forge.issues(query)
        self.assertEqual([row["number"] for row in found], [9, 4])
        self.assertEqual(found[0], {
            "number": 9, "title": "T9", "state": "closed",
            "state_reason": None, "labels": ["bug", "a,b"],
            "milestone": "v1", "is_pull_request": False,
            "closed_by": [{"number": 12, "repository": "owner/repo"}],
        })
        self.assertEqual(self.paths(), [
            "/repos/owner/repo/issues?state=closed&type=issues"
            "&limit=50&page=1",
            "/repos/owner/repo/issues?state=closed&type=issues"
            "&limit=50&page=2",
            "/repos/owner/repo/issues?state=closed&type=issues"
            "&limit=50&page=3",
            "/repos/owner/repo/issues/9/timeline?limit=50&page=1",
            "/repos/owner/repo/issues/9/timeline?limit=50&page=2",
            "/repos/owner/repo/issues/4/timeline?limit=50&page=1",
            "/repos/owner/repo/issues/4/timeline?limit=50&page=2",
        ])

    def test_open_issues_need_no_timeline_read(self):
        self.forge.api.side_effect = [
            [forgejo_issue(2, state="open", milestone=None)], [],
        ]
        found = self.forge.issues(self.query("open", None, ()))
        self.assertEqual(found[0]["closed_by"], [])
        self.assertEqual(len(self.paths()), 2)

    def test_timeline_keeps_merged_closing_prs_in_order(self):
        self.forge.api.side_effect = [
            [forgejo_issue(9)], [],
            [{"type": "comment", "body": "closes #9"},
             closed("2026-01-01T12:00:00Z"), {"type": "reopen"},
             {"type": "commit_ref", "ref_commit_sha": "a" * 40},
             pull_ref(30), pull_ref(31, action="none"),
             pull_ref(32, merged=False), pull_ref(5, full_name="x/y")],
            # Rows are dropped after paging, so a page may be short.
            [pull_ref(4), pull_ref(30), closed()],
            [],
        ]
        found = self.forge.issues(self.query("all", None, ()))
        self.assertEqual(found[0]["closed_by"], [
            {"number": 4, "repository": "owner/repo"},
            {"number": 30, "repository": "owner/repo"},
            {"number": 5, "repository": "x/y"},
        ])

    def test_closed_by_is_unknown_unless_the_read_reaches_the_last_close(
        self,
    ):
        # Decision 5 of #164: the close row is written after closed_at is
        # set, so the read must hold a close row at or after closed_at.
        known = [{"number": 7, "repository": "owner/repo"}]
        for name, issue, timeline, expected in (
            ("at closed_at", forgejo_issue(9), [[pull_ref(7), closed()]],
             known),
            ("a second later", forgejo_issue(9),
             [[pull_ref(7), closed("2026-01-02T00:00:01Z")]], known),
            ("same instant, other offset", forgejo_issue(9),
             [[pull_ref(7), closed("2026-01-02T08:00:00+08:00")]], known),
            # Reopened and closed again: only the earlier close was read.
            ("only an earlier close", forgejo_issue(9),
             [[pull_ref(7), closed("2026-01-01T23:59:59Z")]], None),
            ("no close row", forgejo_issue(9), [[pull_ref(7)]], None),
            # A first page of hidden rows only is null, as is the end.
            ("first page null", forgejo_issue(9), [], None),
            # Linked after the last close: still listed once it is read.
            ("linked later", forgejo_issue(9),
             [[closed(), pull_ref(7)]], known),
            # PR #167 REV-1: a reopening read after a close at closed_at
            # shows that close was not the last, in the same second too.
            ("a reopening after the close", forgejo_issue(9),
             [[pull_ref(7), closed(), {"type": "reopen"}]], None),
            ("reopened and closed in one second", forgejo_issue(9),
             [[closed(), {"type": "reopen"}, pull_ref(7), closed()]], known),
            ("reopened, then closed later", forgejo_issue(9),
             [[closed("2026-01-01T12:00:00Z"), {"type": "reopen"}],
              [pull_ref(7), closed()]], known),
        ):
            with self.subTest(name=name):
                self.forge.api.reset_mock()
                self.forge.api.side_effect = [[issue], [], *timeline, None]
                found = self.forge.issues(self.query("closed", None, ()))
                self.assertEqual(found[0]["closed_by"], expected)
        # A close time never recorded is null: unknown, with no read.
        self.forge.api.reset_mock()
        self.forge.api.side_effect = [
            [{**forgejo_issue(9), "closed_at": None}], []]
        found = self.forge.issues(self.query("closed", None, ()))
        self.assertIsNone(found[0]["closed_by"])
        self.assertEqual(len(self.paths()), 2)
        for side_effect, message in (
            ([[{**forgejo_issue(9), "closed_at": "2026-01-02"}], []],
             "issue.closed_at must be ISO 8601"),
            ([[{**forgejo_issue(9), "closed_at": 0}], []],
             "issue.closed_at"),
            ([[forgejo_issue(9)], [], [{"type": "close"}], None],
             "timeline.created_at"),
            ([[forgejo_issue(9)], [], [closed("2026-13-02T00:00:00Z")],
              None], "timeline.created_at must be ISO 8601"),
        ):
            with self.subTest(message=message):
                self.forge.api.reset_mock()
                self.forge.api.side_effect = side_effect
                with self.assertRaisesRegex(ForgeError, message):
                    self.forge.issues(self.query("closed", None, ()))

    def test_refused_timeline_reads_are_null_and_other_failures_fail(self):
        for status in (401, 403, 404):
            with self.subTest(status=status):
                self.forge.api.reset_mock()
                self.forge.api.side_effect = [
                    [forgejo_issue(9)], [], ForgeError("refused", status),
                ]
                found = self.forge.issues(self.query("closed", None, ()))
                self.assertIsNone(found[0]["closed_by"])
        missing = forgejo_issue(9)
        del missing["milestone"]
        for side_effect, message in (
            ([[forgejo_issue(9)], [], ForgeError("server", 500)], "server"),
            ([[missing], []], "issue.milestone is missing"),
            ([[forgejo_issue(9)], [], [pull_ref(1, full_name="")], None],
             "full_name"),
            ([[forgejo_issue(9)], [], [{**pull_ref(1), "ref_issue": None}],
              None], "ref_issue"),
            ([[forgejo_issue(9)], [], [pull_ref(1, merged="yes")], None],
             "merged"),
            ([[forgejo_issue(9)], [], [{"type": None}], None],
             "timeline.type"),
            # Only the timeline's end page may be null.
            ([None], "must be an array"),
            ([[forgejo_issue(9)], [forgejo_issue(9)]], "repeated a page"),
        ):
            with self.subTest(message=message):
                self.forge.api.reset_mock()
                self.forge.api.side_effect = side_effect
                with self.assertRaisesRegex(ForgeError, message):
                    self.forge.issues(self.query("closed", None, ()))

    def test_issue_milestone_is_read_and_checked(self):
        from agent_squad.forgejo import parse_issue

        self.assertEqual(parse_issue(forgejo_issue(1))["milestone"], "v1")
        self.assertIsNone(
            parse_issue(forgejo_issue(1, milestone=None))["milestone"])
        for value in ("v1", {"id": 3}, {"title": None}):
            with self.subTest(value=value):
                with self.assertRaisesRegex(ForgeError, "issue.milestone"):
                    parse_issue({**forgejo_issue(1), "milestone": value})


def status_row(context, status="success"):
    return {"id": 1, "context": context, "status": status,
            "description": "", "target_url": "", "creator": None}


class PagedReadTests(unittest.TestCase):
    """Every paged list read goes to an empty page (#168).

    A server whose ``max_response_items`` is below 50 serves only short
    pages, so a short page never ends a read.
    """

    def setUp(self) -> None:
        self.forge = object.__new__(Forgejo)
        self.forge.account = "reviewer"
        self.forge.prefix = "/repos/owner/repo"
        self.forge.api = Mock()

    def paths(self):
        return [c.args[0] for c in self.forge.api.call_args_list]

    def reads(self):
        """(name, read, endpoint, two pages, empty page, expected)."""
        label = [{"id": 1, "name": "bug"}, {"id": 2, "name": "wontfix"}]
        issue = [forgejo_issue(9, state="open"),
                 forgejo_issue(8, state="open")]
        review = recording("032-e4-reviews.json")
        pr = [{"head": {"ref": "other"}}, {"head": {"ref": "feature"}}]
        status = [status_row("a"), status_row("b", "failure")]
        # The requested-review row is skipped; five reviews remain.
        review_ids = sorted(
            r.evidence.id for r in map(parse_review, review) if r)
        self.assertEqual(len(review_ids), 5)
        return [
            ("labels", self.forge.labels, "labels",
             [label[:1], label[1:]], [], ("bug", "wontfix")),
            ("_label_ids", self.forge._label_ids, "labels",
             [label[:1], label[1:]], [], {"bug": 1, "wontfix": 2}),
            ("open_issues", self.forge.open_issues,
             "issues?state=open&type=issues",
             [issue[:1], issue[1:]], [], {9: "T9", 8: "T8"}),
            ("reviews",
             lambda: sorted(r.evidence.id for r in self.forge.reviews(1)),
             "pulls/1/reviews", [review[:3], review[3:]], [], review_ids),
            ("branch_prs", lambda: self.forge.branch_prs("feature"),
             "pulls?state=all", [pr[:1], pr[1:]], [], [pr[1]]),
            ("checks",
             lambda: tuple(c.name for c in self.forge.checks("s").checks),
             "commits/s/status",
             [{"statuses": status[:1]}, {"statuses": status[1:]}],
             {"statuses": None, "total_count": 0}, ("a", "b")),
        ]

    def test_each_read_continues_past_a_short_page_to_an_empty_one(self):
        for name, read, endpoint, pages, empty, expected in self.reads():
            with self.subTest(read=name):
                self.forge.api.reset_mock()
                self.forge.api.side_effect = [*pages, empty]
                self.assertEqual(read(), expected)
                separator = "&" if "?" in endpoint else "?"
                self.assertEqual(self.paths(), [
                    f"/repos/owner/repo/{endpoint}{separator}"
                    f"limit=50&page={page}" for page in (1, 2, 3)
                ])

    def test_each_read_fails_a_page_that_repeats_the_previous_one(self):
        for name, read, endpoint, pages, empty, expected in self.reads():
            with self.subTest(read=name):
                self.forge.api.reset_mock()
                self.forge.api.side_effect = [pages[0], pages[0], empty]
                with self.assertRaisesRegex(
                    ForgeError, "repeated a page"
                ) as raised:
                    read()
                # ChecksUnavailable is a ForgeError; a repeated page is a
                # failed read, never an unavailable one.
                self.assertIs(type(raised.exception), ForgeError)
                self.assertEqual(len(self.paths()), 2)

    def test_an_empty_status_list_also_ends_the_checks_read(self):
        self.forge.api.side_effect = [
            {"statuses": [status_row("a")]}, {"statuses": []},
        ]
        found = self.forge.checks("s")
        self.assertEqual([c.name for c in found.checks], ["a"])
        # Forgejo never reports an unfinished run (#169).
        self.assertEqual(found.unfinished_runs, ())
        self.assertEqual(len(self.paths()), 2)

    def test_a_refused_later_status_page_is_still_unavailable(self):
        from agent_squad.forge import ChecksUnavailable

        self.forge.api.side_effect = [
            {"statuses": [status_row("a")]}, ForgeError("refused", 403),
        ]
        with self.assertRaises(ChecksUnavailable):
            self.forge.checks("s")
