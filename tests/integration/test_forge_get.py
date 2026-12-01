"""The read-only `forge get` command on each fake forge (#172)."""

import json
import subprocess
import sys
import unittest

from tests._support import assert_parts_in_order
from tests.forge_support import ForgeFixture, ForgejoFixture

from agent_squad.forge import FAILURE_ADVICE

ZIP = "504b03041b000d0a00ff"
REFUSED = (
    "https://api.github.com/repos/MagiLand/trial/pulls",
    "pulls://x",
    "mailto:x",
    "/repos/MagiLand/trial/pulls",
    "pulls/../hooks",
    "./pulls",
    "pulls/%2e%2e/x",
    "pulls/%2E",
    "contents/a%2Fb",
    "contents/a%5cb",
    "contents\\a",
    "pulls#top",
    "pulls/1?x=1#top",
    "pulls/\x01",
    "pulls/\x7f",
    "actions/secrets",
    "actions/secrets/NAME",
    "actions/Variables",
    "hooks",
    "keys",
    "actions/runners/registration-token",
    "actions/runners/remove-TOKEN",
    "%73ecrets",
)


class ForgeGetContract:
    """The same contract on each fake forge; subclasses name the fixture."""

    fixture: type = ForgeFixture

    def setUp(self) -> None:
        self.f = self.fixture()
        self.addCleanup(self.f.close)
        self.f.initialize()
        self.scratch = self.f.repo / ".agent-squad/review-scratch"
        self.scratch.mkdir(parents=True, exist_ok=True)
        self.serve(
            **{
                "pulls/7": {"text": '{"number": 7, "title": "t\\u001b"}\n'},
                "actions/jobs/3/logs": {
                    "content_type": "text/plain; charset=utf-8",
                    "text": "a\x1b[31mb\x07\r\n\tc\x00\n",
                },
                "actions/runs/1/logs": {
                    "content_type": "application/zip", "hex": ZIP,
                },
            }
        )

    def serve(self, **raw: dict) -> None:
        model = self.f.read_model()
        model.setdefault("raw", {}).update(raw)
        self.f.save_model(model)

    def get(self, *args: str, role: str = "reviewer", **env: str):
        return subprocess.run(
            [sys.executable, "-m", "agent_squad", "forge", "get",
             "--as", role, *args],
            cwd=self.f.repo, env={**self.f.env, **env}, capture_output=True,
            timeout=90, shell=False,
        )

    def calls(self) -> int:
        return len(self.f.read_model()["calls"])

    def requests(self, start: int) -> list[dict]:
        """The forge requests sent since ``start``, as recorded."""
        raise NotImplementedError

    def identity(self, request: dict) -> str:
        raise NotImplementedError

    def test_a_json_answer_prints_unchanged_as_the_named_role(self) -> None:
        for role, account in (("reviewer", "reviewer"),
                              ("implementer", "developer")):
            with self.subTest(role=role):
                start = self.calls()
                result = self.get("pulls/7", role=role)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout, b'{"number": 7, "title": "t\\u001b"}\n'
                )
                self.assertEqual(result.stderr, b"")
                [request] = self.requests(start)
                self.assertEqual(self.identity(request), account)

    def test_control_characters_are_made_visible(self) -> None:
        result = self.get("actions/jobs/3/logs")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"a\\x1b[31mb\\x07\\x0d\n\tc\\x00\n")

    def test_json_output_holds_the_visible_text(self) -> None:
        result = self.get("actions/jobs/3/logs", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            json.loads(result.stdout),
            {"text": "a\\x1b[31mb\\x07\\x0d\n\tc\\x00\n"},
        )

    def test_output_writes_the_bytes_unchanged(self) -> None:
        # The earlier file shares its data with an entry outside
        # scratch_root, which keeps its content (REV-1).
        outside = self.f.root / "outside"
        outside.mkdir()
        (outside / "shared").write_bytes(b"older and longer content")
        target = self.scratch / "logs.zip"
        target.hardlink_to(outside / "shared")
        result = self.get("actions/runs/1/logs", "--output", str(target))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(target.read_bytes(), bytes.fromhex(ZIP))
        self.assertEqual((outside / "shared").read_bytes(),
                         b"older and longer content")
        self.assertEqual(sorted(p.name for p in self.scratch.iterdir()),
                         ["logs.zip"])
        self.assertIn(b"Wrote 10 bytes (application/zip)", result.stdout)
        # A relative path, and a text answer, are written as served.
        nested = self.scratch / "nested"
        nested.mkdir()
        result = self.get(
            "actions/jobs/3/logs", "--output",
            ".agent-squad/review-scratch/nested/../job.log",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            (self.scratch / "job.log").read_bytes(),
            b"a\x1b[31mb\x07\r\n\tc\x00\n",
        )

    def test_refused_paths_send_no_request(self) -> None:
        start = self.calls()
        for path in REFUSED:
            with self.subTest(path=path):
                result = self.get(path)
                self.assertEqual(result.returncode, 1)
                self.assertTrue(
                    result.stderr.startswith(b"error: forge get "),
                    result.stderr,
                )
                self.assertEqual(result.stdout, b"")
        self.assertEqual(self.calls(), start)

    def test_output_outside_scratch_root_is_refused_before_a_request(
        self,
    ) -> None:
        outside = self.f.root / "outside"
        outside.mkdir()
        (self.scratch / "linked").symlink_to(outside)
        (self.scratch / "file-link").symlink_to(outside / "file")
        (outside / "fifo-free").write_text("unchanged")
        (self.scratch / "directory").mkdir()
        start = self.calls()
        for output, reason in (
            (outside / "x.zip", "inside scratch_root"),
            (self.f.repo / "x.zip", "inside scratch_root"),
            (self.scratch / ".." / "x.zip", "inside scratch_root"),
            (self.scratch / "linked/x.zip", "inside scratch_root"),
            (self.scratch / "file-link", "regular file"),
            (self.scratch / "directory", "regular file"),
            (self.scratch / "missing/x.zip", "cannot place --output"),
            (self.scratch / "x.zip/..", "must name a file"),
            (str(self.scratch) + "/", "must name a file"),
        ):
            with self.subTest(output=output):
                result = self.get(
                    "actions/runs/1/logs", "--output", str(output)
                )
                self.assertEqual(result.returncode, 1)
                self.assertIn(reason.encode(), result.stderr)
                self.assertEqual(result.stdout, b"")
        self.assertEqual(self.calls(), start)
        self.assertEqual(sorted(p.name for p in outside.iterdir()),
                         ["fifo-free"])
        self.assertFalse((self.f.repo / "x.zip").exists())

    def test_each_declared_json_or_text_type_prints(self) -> None:
        self.serve(**{
            "issues/1": {"content_type": 'text/plain; title="a, b"',
                         "text": "quoted\n"},
            "issues/2": {"content_type": "application/problem+json",
                         "text": '{"title": "t"}'},
            "issues/3": {"content_type": "text/plain; charset=ISO-8859-1",
                         "hex": "636166e90a"},
            "issues/4": {"content_type": "text/plain; charset=utf-8",
                         "hex": "61ff620a"},
        })
        for path, printed in (
            ("issues/1", b"quoted\n"),
            ("issues/2", b'{"title": "t"}'),
            ("issues/3", "café\n".encode()),
            # A byte the charset cannot decode is shown, never replaced.
            ("issues/4", b"a\\xffb\n"),
        ):
            with self.subTest(path=path):
                result = self.get(path)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, printed)

    def test_text_in_a_charset_the_cli_cannot_decode_is_refused(
        self,
    ) -> None:
        self.serve(**{"issues/5": {
            "content_type": "text/plain; charset=x-unknown", "text": "x",
        }})
        result = self.get("issues/5")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"charset x-unknown", result.stderr)
        self.assertIn(b"--output", result.stderr)

    def test_a_binary_answer_without_output_prints_nothing(self) -> None:
        self.serve(**{
            "actions/runs/5/logs": {"content_type": "application/zip",
                                    "text": ""},
            "actions/runs/2/logs": {"content_type": None, "text": "{}"},
            "actions/runs/3/logs": {
                "content_type": ["application/json", "application/json"],
                "text": "{}",
            },
            "actions/runs/4/logs": {
                "content_type": "application/json, text/plain", "text": "{}",
            },
        })
        for path, named in (
            ("actions/runs/1/logs", b"application/zip"),
            # Empty, but declared binary (REV-5).
            ("actions/runs/5/logs", b"application/zip"),
            ("actions/runs/2/logs", b"content type none"),
            ("actions/runs/3/logs", b"application/json, application/json"),
            ("actions/runs/4/logs", b"application/json, text/plain"),
        ):
            with self.subTest(path=path):
                result = self.get(path)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"")
                self.assertIn(named, result.stderr)

    def test_an_empty_success_answer_prints_nothing(self) -> None:
        self.serve(**{"collaborators/someone": {
            "status": 204, "content_type": None, "text": "",
        }})
        result = self.get("collaborators/someone")
        self.assertEqual((result.returncode, result.stdout), (0, b""))

    def test_a_failure_names_the_status_and_hides_the_token(self) -> None:
        self.serve(**{
            "pulls/9": {
                "status": 404,
                "text": '{"message": "Not Found fake-token-reviewer\\u001b"}',
            },
            "pulls/10": {
                "status": 500, "content_type": "text/plain",
                "text": "boom\r\n fake-token-reviewer \x1b[31m\n",
            },
            "pulls/11": {
                "status": 502, "content_type": "text/html",
                "text": "<p>gateway</p>",
            },
            "pulls/12": {
                "status": 500, "content_type": "application/octet-stream",
                "hex": "626f6f6d",
            },
            # The token lies across the length limit (REV-7).
            "pulls/13": {
                "status": 503, "content_type": "text/plain",
                "text": "a\r\n" + "b" * 188 + " fake-token-reviewer end",
            },
        })
        for path, status in (("pulls/9", b"404"), ("pulls/10", b"500")):
            with self.subTest(path=path):
                result = self.get(path)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stdout, b"")
                self.assertIn(b"HTTP " + status, result.stderr)
                self.assertNotIn(b"fake-token", result.stderr)
                self.assertNotIn(b"\x1b", result.stderr)
        result = self.get("pulls/9")
        self.assertIn(b"Not Found [redacted]\\x1b", result.stderr)
        # A 4xx answer keeps #172's form (#180).
        self.assertNotIn(FAILURE_ADVICE.encode(), result.stderr)
        # A plain-text body is the forge's explanation (REV-7); no other
        # type's body is shown. A 5xx answer names the call (#180).
        result = self.get("pulls/10")
        assert_parts_in_order(self, result.stderr, (
            b"GET /repos/MagiLand/trial/pulls/10", b"a read", b"HTTP 500",
            b"boom [redacted] \\x1b[31m", FAILURE_ADVICE.encode(),
        ))
        for path in ("pulls/11", "pulls/12"):
            with self.subTest(path=path):
                result = self.get(path)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn(b"gateway", result.stderr)
                self.assertNotIn(b"boom", result.stderr)
        result = self.get("pulls/13")
        self.assertEqual((result.returncode, result.stdout), (1, b""))
        assert_parts_in_order(self, result.stderr, (
            b"GET /repos/MagiLand/trial/pulls/13", b"a read", b"HTTP 503",
            b": a " + b"b" * 188 + b" [redacted. ", FAILURE_ADVICE.encode(),
        ))
        self.assertNotIn(b"fake-", result.stderr)


class GitHubForgeGetTests(ForgeGetContract, unittest.TestCase):
    fixture = ForgeFixture

    def requests(self, start: int) -> list[dict]:
        return [c for c in self.f.read_model()["calls"][start:]
                if c["arguments"][:1] == ["api"]]

    def identity(self, request: dict) -> str:
        return request["account"]

    def test_one_get_with_escape_sequences_and_no_fields(self) -> None:
        start = self.calls()
        self.assertEqual(self.get("pulls/7").returncode, 0)
        calls = self.f.read_model()["calls"][start:]
        [request] = self.requests(start)
        arguments = request["arguments"]
        self.assertEqual(arguments[1], "/repos/MagiLand/trial/pulls/7")
        self.assertEqual(
            arguments[arguments.index("--method") + 1], "GET"
        )
        self.assertIn("--allow-escape-sequences", arguments)
        self.assertIn("--include", arguments)
        for field in ("-f", "-F", "--field", "--raw-field", "--input"):
            self.assertNotIn(field, arguments)
        self.assertEqual(request["GH_TOKEN"], "fake-token-reviewer")
        self.assertEqual(
            [c["arguments"][:2] for c in calls if c["arguments"][0] != "api"],
            [["auth", "token"]],
        )

    def test_a_success_status_counts_only_when_gh_succeeded(self) -> None:
        self.serve(**{"pulls/8": {"text": "{}", "exit": 1}})
        result = self.get("pulls/8")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertIn(b"HTTP 200: gh: scripted failure", result.stderr)

    def test_colour_and_terminal_settings_change_nothing(self) -> None:
        # The fake colours its output under either, like gh (REV-4).
        target = self.scratch / "pull.json"
        for env in ({"CLICOLOR_FORCE": "1", "NO_COLOR": "0"},
                    {"GH_FORCE_TTY": "100%", "CLICOLOR": "1"}):
            with self.subTest(env=env):
                start = self.calls()
                result = self.get("pulls/7", **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(
                    result.stdout, b'{"number": 7, "title": "t\\u001b"}\n'
                )
                result = self.get("pulls/7", "--output", str(target), **env)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(target.read_bytes(),
                                 b'{"number": 7, "title": "t\\u001b"}\n')
                calls = self.f.read_model()["calls"][start:]
                self.assertEqual(
                    {json.dumps(c["display"]) for c in calls},
                    {'{"NO_COLOR": "1", "CLICOLOR": "0"}'},
                )

    def test_gh_placeholders_travel_encoded(self) -> None:
        endpoint = (
            "contents/%7Bowner%7D/%3Arepo/%3Abranch/a:b"
            "?ref=%7Bbranch%7D&b=%3Abranch&c=:branchx"
        )
        self.serve(**{endpoint: {"text": "{}"}})
        start = self.calls()
        result = self.get(
            "contents/{owner}/:repo/:branch/a:b"
            "?ref={branch}&b=:branch&c=:branchx"
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        [request] = self.requests(start)
        self.assertEqual(request["arguments"][1],
                         "/repos/MagiLand/trial/" + endpoint)


class ForgejoForgeGetTests(ForgeGetContract, unittest.TestCase):
    fixture = ForgejoFixture

    def requests(self, start: int) -> list[dict]:
        return self.f.read_model()["calls"][start:]

    def identity(self, request: dict) -> str:
        self.assertEqual(request["method"], "GET")
        self.assertEqual(request["path"],
                         "/api/v1/repos/MagiLand/trial/pulls/7")
        return request["Authorization"].removeprefix("token fake-token-")

    def test_a_redirect_is_not_followed(self) -> None:
        target = ForgejoFixture()
        self.addCleanup(target.close)
        self.f.settings(redirect_to=target.server.base_url + "/api/v1/user")
        start = self.calls()
        result = self.get("pulls/7")
        self.assertEqual(result.returncode, 1)
        self.assertIn(b"HTTP 302", result.stderr)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(len(self.requests(start)), 1)
        self.assertEqual(target.read_model()["calls"], [])


if __name__ == "__main__":
    unittest.main()
