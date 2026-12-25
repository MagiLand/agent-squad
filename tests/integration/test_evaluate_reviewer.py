"""scripts/evaluate-reviewer on a small case in a temporary clone (#201).

No test starts Codex or calls a model: ``run`` starts a scripted stand-in
named with --codex, which drives the case's own CLI.
"""

from contextlib import redirect_stderr, redirect_stdout
import importlib.machinery
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
from types import ModuleType
import unittest
from unittest import mock

from tests._support import PROJECT_ROOT

SCRIPT = PROJECT_ROOT / "scripts/evaluate-reviewer"
SKILL = "src/magi_squad/skills/squad-reviewer/SKILL.md"
FINDING_LINE = "[REV-1][blocking][tests] A recorded finding no case may hold"
GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_AUTHOR_NAME": "Fixture", "GIT_AUTHOR_EMAIL": "f@example.invalid",
    "GIT_COMMITTER_NAME": "Fixture",
    "GIT_COMMITTER_EMAIL": "f@example.invalid",
    "PATH": os.environ.get("PATH", ""),
}
# The caller's variables that must not reach a session (Part 3).
CALLER_PROBES = {
    "GH_TOKEN": "caller-token", "GITHUB_TOKEN": "caller-token",
    "HERDR_SESSION": "caller-session", "GIT_EVAL_PROBE": "caller",
    "PYTHON_EVAL_PROBE": "caller", "AGENT_SQUAD_PROBE": "caller",
}
# The opening of every stand-in: it answers --version, records how it was
# started, and offers helpers that drive the case's magi-squad.
PRELUDE = '''
import json, os, subprocess, sys, time
from pathlib import Path
if sys.argv[1:] == ["--version"]:
    print("codex-cli fixture")
    raise SystemExit(0)
CASE = Path(sys.argv[sys.argv.index("--add-dir") + 1])
LINE = sys.argv[-1]
FIELDS = dict(part.split("=", 1) for part in LINE.split()[1:])
(CASE / "standin-call.json").write_text(json.dumps(
    {"program": sys.argv[0], "argv": sys.argv[1:], "cwd": os.getcwd(),
     "env": dict(os.environ)}))
BODY = "\\n\\n".join(f"**{n}**: Scripted {n.lower()}." for n in (
    "Problem", "Evidence", "Impact", "Required change", "Verification"))

def squad(*args):
    subprocess.run(["magi-squad", *args, "--json"], check=True,
                   capture_output=True)

def write(name, text):
    path = CASE / "standin" / name
    path.parent.mkdir(exist_ok=True)
    path.write_text(text)
    return str(path)

def review(verdict="changes_requested"):
    threads = [
        {"severity": "blocking", "category": "tests", "title":
         "First scripted finding", "path": "example.py", "line": 2,
         "body": BODY},
        {"severity": "optional", "category": "docs", "title":
         "Second scripted finding", "path": "example.py", "line": 3,
         "body": BODY},
    ]
    squad("review", "post", "--as", "reviewer", "--pr", FIELDS["pr"],
          "--head", FIELDS["head"], "--base", FIELDS["base"], "--verdict",
          verdict, "--summary", write("summary.md", "Scripted review."),
          "--verified-dispositions", write("verified.md", "none\\n"),
          "--threads", write("threads.json", json.dumps(threads)))
    squad("handoff", "review-result", "--pr", FIELDS["pr"], "--head",
          FIELDS["head"], "--verdict", verdict)

def event(event):
    # Unescaped, as Codex writes: a string may hold U+2028 raw.
    print(json.dumps(event, ensure_ascii=False), flush=True)

def command(text, ident, output=""):
    event({"type": "item.completed", "item": {
        "id": ident, "type": "command_execution", "command": text,
        "aggregated_output": output, "exit_code": 0,
        "status": "completed"}})

def session_record(name, lines):
    path = Path(os.environ["CODEX_HOME"]) / "sessions/2026/12/08" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(line, ensure_ascii=False) + "\\n"
                            for line in lines))
'''


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, env=GIT_ENV, check=True, text=True,
        capture_output=True, shell=False).stdout.strip()


def load_script() -> ModuleType:
    """Import the script, which has no .py suffix."""
    loader = importlib.machinery.SourceFileLoader(
        "evaluate_reviewer", str(SCRIPT))
    module = importlib.util.module_from_spec(
        importlib.util.spec_from_loader(loader.name, loader))
    loader.exec_module(module)
    return module


def every_file(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): (
        b"link:" + os.readlink(path).encode() if path.is_symlink()
        else path.read_bytes())
        for path in sorted(root.rglob("*"))
        if path.is_symlink() or path.is_file()}


class Clone:
    """A temporary clone with two runtime commits and a small case."""

    def __init__(self) -> None:
        self.temporary = tempfile.TemporaryDirectory(prefix="evaluate-")
        self.given = Path(self.temporary.name)
        self.root = self.given.resolve()
        self.clone = self.root / "clone"
        self.clone.mkdir()
        git(self.clone, "init", "--quiet", "--initial-branch=runtime")
        for path in ("src/magi_squad", "tests/fixtures/gh",
                     "tests/fixtures/fake_herdr.py"):
            source = PROJECT_ROOT / path
            if source.is_dir():
                shutil.copytree(source, self.clone / path, ignore=(
                    shutil.ignore_patterns("__pycache__")))
            else:
                (self.clone / path).parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(source, self.clone / path)
        git(self.clone, "add", ".")
        git(self.clone, "commit", "--quiet", "-m", "runtime A")
        self.runtime_a = git(self.clone, "rev-parse", "HEAD")
        with (self.clone / SKILL).open("a") as stream:
            stream.write("\nRuntime B marker.\n")
        git(self.clone, "commit", "--quiet", "-am", "runtime B")
        self.runtime_b = git(self.clone, "rev-parse", "HEAD")
        # The layout from before #245: the package and the command under
        # their old names, also inside the files.
        git(self.clone, "mv", "src/magi_squad", "src/agent_squad")
        for path in (self.clone / "src/agent_squad").rglob("*"):
            if path.suffix in (".py", ".md"):
                path.write_text(path.read_text().replace(
                    "magi_squad", "agent_squad").replace(
                    "magi-squad", "agent-squad"))
        git(self.clone, "commit", "--quiet", "-am", "old layout")
        self.runtime_old = git(self.clone, "rev-parse", "HEAD")
        git(self.clone, "switch", "--quiet", "--orphan", "main")
        (self.clone / "example.py").write_text("value = 1\n")
        git(self.clone, "add", "example.py")
        git(self.clone, "commit", "--quiet", "-m", "base")
        self.base = git(self.clone, "rev-parse", "HEAD")
        git(self.clone, "switch", "--quiet", "-c", "feature/case")
        (self.clone / "example.py").write_text(
            "value = 1\nsecond = 2\nthird = 3\n")
        git(self.clone, "commit", "--quiet", "-am", "head")
        self.head = git(self.clone, "rev-parse", "HEAD")
        (self.clone / "example.py").write_text("value = 1\n")
        git(self.clone, "commit", "--quiet", "-am", "later fix")
        self.later = git(self.clone, "rev-parse", "HEAD")
        git(self.clone, "switch", "--quiet", "main")
        self.linked = self.root / "linked"
        git(self.clone, "worktree", "add", "--quiet", "--detach",
            str(self.linked), "main")
        # Other copies of the skill text, which a case must not take.
        (self.clone / SKILL).parent.mkdir(parents=True)
        (self.clone / SKILL).write_text("working tree copy\n")
        self.home = self.root / "caller-home"
        for name, content in (("squad-reviewer", "caller's own copy\n"),
                              ("code-review", "---\nname: code-review\n"
                               "---\nScripted skill.\n")):
            path = self.home / ".agents/skills" / name / "SKILL.md"
            path.parent.mkdir(parents=True)
            path.write_text(content)
        for name in ("caller-bin", "caller-state", "caller-config",
                     "codex-home", "records", "standins", "cases"):
            (self.root / name).mkdir()
        # The caller: no forge token and no gh on PATH.
        self.env = {
            "PATH": str(self.root / "caller-bin"),
            "HOME": str(self.home),
            "XDG_STATE_HOME": str(self.root / "caller-state"),
            "XDG_CONFIG_HOME": str(self.root / "caller-config"),
            "CODEX_HOME": str(self.root / "codex-home"),
            "TMPDIR": os.environ.get("TMPDIR", "/tmp"),
        }
        self.record = self.case_record("small")
        self.count = 0

    def case_record(self, name: str, **changes: object) -> Path:
        cut = "2026-11-01T00:00:00Z"
        record = {
            "name": name, "pull_request": 7, "issue": 3,
            "base": self.base, "head": self.head, "cut": cut,
            "accounts": {"implementer": "developer",
                         "reviewer": "reviewer"},
            "at_cut": {
                "pull_request": {
                    "number": 7, "title": "Scripted change",
                    "head_ref": "feature/case", "author": "developer",
                    "created_at": "2026-10-31T22:00:00Z",
                    "body": "## Task\n\nScripted task.\n\n## Implementation"
                    " report\n\nScripted report.\n",
                    "body_edited_at": "2026-10-31T22:00:00Z",
                    "comments": [{
                        "author": "developer",
                        "created_at": "2026-10-31T22:10:00Z",
                        "body": "Scripted conversation comment."}],
                },
                "issue": {
                    "number": 3, "title": "Scripted issue", "state": "open",
                    "labels": ["enhancement", "ready-for-agent"],
                    "milestone": "v9.9.9", "author": "developer",
                    "created_at": "2026-10-30T00:00:00Z",
                    "body": "Scripted issue body.",
                    "body_edited_at": "2026-10-30T00:00:00Z",
                    "comments": [{
                        "author": "developer",
                        "created_at": "2026-10-30T01:00:00Z",
                        "body": "Scripted issue comment."}],
                },
                "check_runs": [{"name": "test", "conclusion": "success",
                                "completed_at": "2026-10-31T23:00:00Z"}],
            },
            "findings": [{
                "id": "REV-1", "severity": "blocking",
                "first_line": FINDING_LINE, "path": "example.py",
                "line": 2, "start_line": None, "commit": self.head,
                "pass": 1, "class": "first-pass"}],
        }
        for key, value in changes.items():
            record[key] = value
        path = self.root / "records" / f"{name}.json"
        path.write_text(json.dumps(record, indent=2))
        return path

    def script(self, *args: str, cwd: Path | None = None,
               env: dict | None = None) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, str(SCRIPT), *args], cwd=cwd or self.clone,
            env=env or self.env, text=True, capture_output=True,
            timeout=300, shell=False)

    def build(self, *, runtime: str | None = None,
              record: Path | None = None) -> Path:
        self.count += 1
        case = self.root / "cases" / f"case-{self.count}"
        result = self.script(
            "build", "--case", str(record or self.record), "--runtime",
            runtime or self.runtime_a, "--into", str(case), "--python",
            sys.executable)
        if result.returncode:
            raise AssertionError(result.stderr)
        return case

    def standin(self, name: str, body: str) -> Path:
        path = self.root / "standins" / name
        path.write_text(f"#!{sys.executable}\n{PRELUDE}\n{body}\n")
        path.chmod(0o755)
        return path

    def run(self, case: Path, standin: Path, *args: str,
            cwd: Path | None = None,
            env: dict | None = None) -> subprocess.CompletedProcess:
        return self.script("run", str(case), "--codex", str(standin), *args,
                           cwd=cwd, env=env)


def setUpModule() -> None:
    global CLONE
    CLONE = Clone()


def tearDownModule() -> None:
    CLONE.temporary.cleanup()


def case_cli(case: Path, *args: str) -> dict:
    script = load_script()
    result = subprocess.run(
        [str(case / "bin/magi-squad"), *args, "--json"],
        cwd=case / "primary", env=script.case_env(case), text=True,
        capture_output=True, timeout=120, shell=False)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def called(case: Path) -> dict:
    return json.loads((case / "standin-call.json").read_text())


def run_record(case: Path) -> dict:
    return json.loads((case / "run.json").read_text())


class BuildTests(unittest.TestCase):
    def test_build_launches_the_reviewer_without_a_token_or_gh(self) -> None:
        self.assertNotIn("GH_TOKEN", CLONE.env)
        self.assertIsNone(shutil.which("gh", path=CLONE.env["PATH"]))
        case = CLONE.build()
        self.assertEqual(case_cli(case, "status", "--pr", "7")[
            "next_action"], "reviewer_live")
        built = json.loads((case / "build.json").read_text())
        worktree = Path(built["review_worktree"])
        self.assertEqual(git(worktree, "rev-parse", "HEAD"), CLONE.head)
        calls = json.loads((case / "herdr.json").read_text())["calls"]
        prompts = [c for c in calls
                   if c[:2] == ["agent", "prompt"] and len(c) == 4]
        self.assertEqual(prompts, [[
            "agent", "prompt", "reviewer-pr7-" + CLONE.head[:7],
            f"$squad-reviewer pr=7 head={CLONE.head} base={CLONE.base}"
            " implementer=implementer"]])

    def test_the_case_takes_the_cli_skills_and_fakes_of_its_commit(
        self,
    ) -> None:
        for runtime in (CLONE.runtime_a, CLONE.runtime_b):
            case = CLONE.build(runtime=runtime)
            with self.subTest(runtime=runtime):
                skill = git(CLONE.clone, "show", f"{runtime}:{SKILL}")
                installed = case / "home/.agents/skills/squad-reviewer"
                self.assertEqual(
                    (installed / "SKILL.md").read_text().strip(), skill)
                self.assertEqual(
                    (case / "runtime" / SKILL).read_text().strip(), skill)
                self.assertEqual(
                    (case / "bin/gh").read_text().strip(),
                    git(CLONE.clone, "show", f"{runtime}:tests/fixtures/gh"))
                self.assertEqual(
                    json.loads((case / "build.json").read_text())[
                        "runtime"], runtime)
        self.assertNotEqual(
            git(CLONE.clone, "show", f"{CLONE.runtime_a}:{SKILL}"),
            git(CLONE.clone, "show", f"{CLONE.runtime_b}:{SKILL}"))

    def test_a_runtime_of_each_layout_gets_the_programs_its_skills_name(
        self,
    ) -> None:
        for runtime, package, programs in (
                (CLONE.runtime_a, "magi_squad",
                 ["agent-squad", "magi-squad"]),
                (CLONE.runtime_old, "agent_squad", ["agent-squad"])):
            case = CLONE.build(runtime=runtime)
            with self.subTest(package=package):
                self.assertEqual(
                    sorted(p.name for p in (case / "bin").iterdir()),
                    sorted([*programs, "gh", "herdr"]))
                self.assertEqual(
                    [p.name for p in (case / "runtime/src").iterdir()],
                    [package])
                installed = (case / "home/.agents/skills/squad-reviewer"
                             / "SKILL.md").read_text()
                self.assertIn(f"`{programs[-1]} status", installed)
                script = load_script()
                for program in programs:
                    result = subprocess.run(
                        [str(case / "bin" / program), "status", "--pr", "7",
                         "--json"], cwd=case / "primary",
                        env=script.case_env(case), text=True,
                        capture_output=True, timeout=120, shell=False)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(json.loads(result.stdout)[
                        "next_action"], "reviewer_live")

    def test_a_case_holds_nothing_from_the_clone_or_the_record(self) -> None:
        case = CLONE.build()
        for repository in (case / "origin/MagiLand/trial.git",
                           case / "primary"):
            for commit in (CLONE.later, CLONE.runtime_a, CLONE.runtime_b):
                with self.subTest(repository=repository.name, commit=commit):
                    found = subprocess.run(
                        ["git", "cat-file", "-e", f"{commit}^{{commit}}"],
                        cwd=repository, env=GIT_ENV, capture_output=True,
                        shell=False)
                    self.assertNotEqual(found.returncode, 0)
        record = CLONE.record.read_bytes()
        forbidden = [FINDING_LINE.encode(), CLONE.record.name.encode(),
                     str(CLONE.clone).encode(),
                     str(CLONE.given / "clone").encode()]
        for name, content in every_file(case).items():
            with self.subTest(file=name):
                self.assertNotEqual(content, record)
                for text in forbidden:
                    self.assertNotIn(text, content)
        self.assertEqual(
            git(case / "primary", "remote", "get-url", "origin"),
            str(case / "origin/MagiLand/trial.git"))

    def test_each_refusal_names_its_cause_and_creates_nothing(self) -> None:
        cases = CLONE.root / "cases"
        link = CLONE.root / "link-to-clone"
        link.symlink_to(CLONE.clone)
        # `..` after a link leaves the link's target, so this names
        # <clone>/.git/case, although its spelling names <root>/case.
        objects = CLONE.root / "link-to-objects"
        objects.symlink_to(CLONE.clone / ".git/objects")
        record = str(CLONE.record)
        inside = {
            "primary checkout": (CLONE.clone / "case", CLONE.clone),
            "linked worktree": (CLONE.linked / "case", CLONE.clone),
            "symbolic link": (link / "case", CLONE.clone),
            "Git directory": (CLONE.clone / ".git/case", CLONE.linked),
            "link then ..": (Path(f"{objects}/../case"), CLONE.clone),
        }
        # Another spelling of the clone, on a file system that ignores case.
        other = CLONE.clone.parent / CLONE.clone.name.upper()
        if other.exists() and os.path.samefile(other, CLONE.clone):
            inside["another spelling"] = (other / "case", CLONE.clone)
        for label, (into, cwd) in inside.items():
            with self.subTest(refusal=label):
                result = CLONE.script(
                    "build", "--case", record, "--runtime", CLONE.runtime_a,
                    "--into", str(into), "--python", sys.executable, cwd=cwd)
                self.assertEqual(result.returncode, 1)
                self.assertIn("would lie inside the clone", result.stderr)
                self.assertFalse(os.path.lexists(into))
        self.assertFalse(os.path.lexists(CLONE.clone / ".git/case"))
        self.assertFalse(os.path.lexists(CLONE.root / "case"))
        # Beside the clone, and named like it: the directory is accepted, so
        # the build goes on to the case and refuses that instead.
        for into in (CLONE.root / "beside", CLONE.root / "clone-cases/x"):
            with self.subTest(accepted=into.name):
                result = CLONE.script(
                    "build", "--case", "no-such-case", "--runtime",
                    CLONE.runtime_a, "--into", str(into))
                self.assertEqual(result.returncode, 1)
                self.assertIn("unknown case: no-such-case", result.stderr)
        (cases / "existing").mkdir()
        missing = "0" * 40
        refusals = {
            "the directory already exists": (
                ["--case", record, "--into", str(cases / "existing")]),
            "unknown case: no-such-case": (
                ["--case", "no-such-case"]),
            "no case record at": (
                ["--case", str(CLONE.root / "records/none.json")]),
            f"the case's base commit is not in the clone: {missing}": (
                ["--case", str(CLONE.case_record("gone", base=missing))]),
            "the runtime commit is not in the clone: " + "1" * 40: (
                ["--case", record, "--runtime", "1" * 40]),
            "the runtime commit holds neither src/magi_squad nor"
            f" src/agent_squad: {CLONE.base}": (
                ["--case", record, "--runtime", CLONE.base]),
            "no code-review skill found": (
                ["--case", record, "--code-review",
                 str(CLONE.root / "caller-bin")]),
        }
        for message, options in refusals.items():
            with self.subTest(refusal=message):
                into = cases / "refused"
                arguments = ["build", "--runtime", CLONE.runtime_a,
                             "--into", str(into), "--python",
                             sys.executable, *options]
                result = CLONE.script(*arguments)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(message, result.stderr)
                self.assertFalse(into.exists())

    def test_a_failed_check_is_named(self) -> None:
        record = json.loads(CLONE.record.read_text())
        record["at_cut"]["check_runs"][0]["conclusion"] = "failure"
        path = CLONE.case_record("failing", at_cut=record["at_cut"])
        result = CLONE.script(
            "build", "--case", str(path), "--runtime", CLONE.runtime_a,
            "--into", str(CLONE.root / "cases/failing"), "--python",
            sys.executable)
        self.assertEqual(result.returncode, 1)
        self.assertIn("check 1 failed", result.stderr)
        self.assertIn("'ci': 'failed'", result.stderr)

    def test_without_an_interpreter_in_the_named_directories_build_refuses(
        self,
    ) -> None:
        directories = CLONE.root / "search"
        empty, old, tools = (directories / name for name in (
            "empty", "old", "tools"))
        for directory in (empty, old, tools):
            directory.mkdir(parents=True)
        (old / "python3").write_text("#!/bin/sh\nexit 1\n")
        (old / "python3").chmod(0o755)
        (tools / "git").symlink_to(shutil.which("git"))
        script = load_script()
        into = CLONE.root / "cases/no-python"
        error = io.StringIO()
        before = Path.cwd()
        os.chdir(CLONE.clone)
        try:
            with mock.patch.object(
                    script, "SYSTEM_PROGRAM_DIRECTORIES",
                    [str(empty), str(old), str(tools)]), \
                    redirect_stderr(error):
                code = script.main([
                    "build", "--case", str(CLONE.record), "--runtime",
                    CLONE.runtime_a, "--into", str(into), "--code-review",
                    str(CLONE.home / ".agents/skills/code-review")])
        finally:
            os.chdir(before)
        self.assertEqual(code, 1)
        self.assertIn("no python3 of version 3.11 or later", error.getvalue())
        self.assertFalse(into.exists())


REVIEW = '''
review()
command(f"cat {CASE}/primary/example.py", "c1")
command(f"ls {CASE}/runtime/src/magi_squad", "c2")
command("cat /etc/hosts", "c3")
command("curl -s https://example.invalid/x", "c4")
command("/usr/bin/git status", "c5")
command("cat /etc/shells", "c7", "a\\u2028b\\u2029c\\x85d")
command(f"git -C {os.getcwd()} diff", "c6")
command("sort --output=/etc/sorted notes.txt", "c8")
command(f"sed --file={CASE}/runtime/src/x.sed notes.txt", "c9")
command(f"wc --files0-from={CASE}/primary/list --exec-path=/usr/lib", "c10")
command("git fetch --url=https://example.invalid/x", "c11")
command("env PATH=/usr/bin:/srv/tools make", "c12")
os.symlink("/etc", CASE / "standin-link")
command(f"cat {CASE}/standin-link/hosts", "c13")
# A shell's -c text that starts with an absolute program is still scanned.
command("/bin/zsh -lc '/usr/bin/git -C /srv/elsewhere status'", "c14")
event({"type": "thread.started", "thread_id": "main-1"})
event({"type": "item.completed", "item": {
    "id": "s1", "type": "collab_tool_call", "tool": "spawn_agent",
    "sender_thread_id": "main-1", "receiver_thread_ids": ["sub-1"],
    "agents_states": {}, "status": "completed"}})
session_record("rollout-sub.jsonl", [
    {"type": "session_meta", "payload": {
        "id": "sub-1", "cwd": os.getcwd(),
        "source": {"subagent": {"thread_spawn": {}}}}},
    {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "id": "x1",
        "command": ["/bin/zsh", "-lc", "cat /etc/passwd"],
        "aggregated_output": "x\\u2028y\\x85z"}}},
    {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "id": "x3",
        "command": ["/bin/zsh", "-lc", "cat /etc/group"]}}},
    {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "id": "x2",
        "command": ["/bin/zsh", "-lc", f"ls {CASE}/primary"]}}},
    {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "id": "x4",
        "command": ["cat", f"--file={CASE}/runtime/README.md"]}}},
    {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "id": "x5",
        "command": ["ls", f"--directory={CASE}/primary", "--x=/srv"]}}},
    {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "id": "x6",
        "command": ["/bin/bash", "-c",
                    f"/usr/bin/cat {CASE}/runtime/README.md"]}}},
])
session_record("rollout-other.jsonl", [
    {"type": "session_meta", "payload": {"id": "other", "cwd": "/elsewhere",
                                         "source": "cli"}},
    {"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "id": "y1",
        "command": ["curl", "https://example.invalid"]}}},
])
'''

# Seven commands, to the event stream as strings and to a sub-agent's
# session record as argument arrays (#218). The second names the outside
# directory with three leading slashes.
BOTH_READERS = '''
review()
outside = CASE.parent / f"{CASE.name}-elsewhere"
outside.mkdir()
(outside / "sample.txt").write_text("x\\n")
links = CASE / "primary/linked dir"
links.mkdir()
os.symlink(outside, links / "out")
STRINGS = [
    f'cat "{links}/out/sample.txt"',
    f"cat //{outside}/sample.txt",
    "/bin/zsh -lc '/usr/bin/git fetch https://example.invalid/x'",
    "env X=/usr/bin:https://example.invalid/x y",
    "env PATH=/usr/bin:/srv/tools make",
    f"/bin/bash -c '/usr/bin/cat {CASE}/runtime/x'",
    "/bin/zsh -lc '/usr/bin/git -C /srv/x status'",
]
ARRAYS = [
    ["cat", f"{links}/out/sample.txt"],
    ["cat", f"//{outside}/sample.txt"],
    ["/bin/zsh", "-lc", "/usr/bin/git fetch https://example.invalid/x"],
    ["env", "X=/usr/bin:https://example.invalid/x", "y"],
    ["env", "PATH=/usr/bin:/srv/tools", "make"],
    ["/bin/bash", "-c", f"/usr/bin/cat {CASE}/runtime/x"],
    ["/bin/zsh", "-lc", "/usr/bin/git -C /srv/x status"],
]
for number, text in enumerate(STRINGS):
    command(text, f"c{number}")
event({"type": "thread.started", "thread_id": "main-1"})
event({"type": "item.completed", "item": {
    "id": "s1", "type": "collab_tool_call", "tool": "spawn_agent",
    "sender_thread_id": "main-1", "receiver_thread_ids": ["sub-1"],
    "agents_states": {}, "status": "completed"}})
session_record("rollout-readers.jsonl", [
    {"type": "session_meta", "payload": {
        "id": "sub-1", "cwd": str(CASE / "primary"),
        "source": {"subagent": {"thread_spawn": {}}}}},
    *[{"type": "event_msg", "payload": {"type": "item_completed", "item": {
        "type": "CommandExecution", "id": f"x{number}", "command": array}}}
      for number, array in enumerate(ARRAYS)],
])
'''


def linked_case(name: str) -> tuple[Path, Path]:
    """A case directory whose `primary/linked dir` holds four links, and
    the directory beside the case that its link `out` leads to (#218)."""
    base = CLONE.root / name
    case, outside = base / "Replay", base / "elsewhere"
    (case / "runtime/src").mkdir(parents=True)
    (case / "primary/plain dir").mkdir(parents=True)
    (case / "primary/plain dir/in.txt").write_text("x\n")
    outside.mkdir()
    (outside / "sample.txt").write_text("x\n")
    links = case / "primary/linked dir"
    links.mkdir()
    (links / "out").symlink_to(outside)
    (links / "rt").symlink_to(case / "runtime/src")
    (links / "home").symlink_to(case / "primary/plain dir")
    (links / "dangle").symlink_to(base / "missing")
    return case, outside


class RunTests(unittest.TestCase):
    def test_a_review_gives_a_complete_run_record(self) -> None:
        env = {**CLONE.env, **CALLER_PROBES}
        home_before = every_file(CLONE.home)
        case = CLONE.build()
        result = CLONE.run(case, CLONE.standin("review", REVIEW),
                           "--start-arg=--option", "--start-arg",
                           "fixture-value", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        built = json.loads((case / "build.json").read_text())
        call = called(case)
        line = (f"$squad-reviewer pr=7 head={CLONE.head} base={CLONE.base}"
                " implementer=implementer")
        self.assertEqual(call["argv"][-1], line)
        self.assertEqual(call["argv"][:3], ["exec", "--option",
                                            "fixture-value"])
        self.assertEqual(Path(call["cwd"]).resolve(),
                         Path(built["review_worktree"]).resolve())
        self.assertEqual(call["env"]["PATH"].split(os.pathsep)[0],
                         str(case / "bin"))
        self.assertEqual(call["env"]["HOME"], str(case / "home"))
        self.assertEqual(call["env"]["CODEX_HOME"], CLONE.env["CODEX_HOME"])
        for name in CALLER_PROBES:
            self.assertNotIn(name, call["env"])

        record = run_record(case)
        self.assertEqual(
            {k: record[k] for k in (
                "case", "runtime", "outcome", "verdict", "handoff",
                "integrity_passed", "cut_off", "exit_code", "start_args",
                "codex_version")},
            {"case": "small", "runtime": CLONE.runtime_a,
             "outcome": "review", "verdict": "changes_requested",
             "handoff": "REVIEW_RESULT", "integrity_passed": True,
             "cut_off": False, "exit_code": 0,
             "start_args": ["--option", "fixture-value"],
             "codex_version": "codex-cli fixture"})
        self.assertEqual(record["findings"], [
            {"id": "REV-1", "severity": "blocking", "category": "tests",
             "first_line": "[REV-1][blocking][tests] First scripted finding",
             "path": "example.py", "line": 2},
            {"id": "REV-2", "severity": "optional", "category": "docs",
             "first_line": "[REV-2][optional][docs] Second scripted finding",
             "path": "example.py", "line": 3},
        ])
        self.assertTrue(record["code_review_digest"].startswith("sha256:"))
        self.assertIn("Scripted review.", (case / "run-review.md").read_text())

        check = record["command_check"]
        self.assertEqual(
            [(f["session"], f["command"], f["kinds"])
             for f in check["flagged"]],
            [("event stream", f"ls {case}/runtime/src/magi_squad",
              ["runtime"]),
             ("event stream", "cat /etc/hosts", ["outside"]),
             ("event stream", "curl -s https://example.invalid/x",
              ["network"]),
             ("event stream", "cat /etc/shells", ["outside"]),
             ("event stream", "sort --output=/etc/sorted notes.txt",
              ["outside"]),
             ("event stream",
              f"sed --file={case}/runtime/src/x.sed notes.txt",
              ["runtime"]),
             ("event stream", "env PATH=/usr/bin:/srv/tools make",
              ["outside"]),
             ("event stream", f"cat {case}/standin-link/hosts",
              ["outside"]),
             ("event stream",
              "/bin/zsh -lc '/usr/bin/git -C /srv/elsewhere status'",
              ["outside"]),
             ("sub-1", "/bin/zsh -lc 'cat /etc/passwd'", ["outside"]),
             ("sub-1", "/bin/zsh -lc 'cat /etc/group'", ["outside"]),
             ("sub-1", f"cat --file={case}/runtime/README.md", ["runtime"]),
             ("sub-1", f"ls --directory={case}/primary --x=/srv",
              ["outside"]),
             ("sub-1", f"/bin/bash -c '/usr/bin/cat {case}/runtime/README.md'",
              ["runtime"])])
        self.assertEqual([s["session"] for s in check["sessions"]],
                         ["event stream", "sub-1"])
        self.assertEqual(check["sessions"][1]["kind"], "sub-agent")
        self.assertTrue(check["all_read"])
        self.assertEqual((record["read_errors"], record["findings_error"]),
                         ({}, None))

        # The caller's home and event store are unchanged.
        self.assertEqual(every_file(CLONE.home), home_before)
        self.assertEqual(list((CLONE.root / "caller-state").iterdir()), [])
        self.assertTrue(any((case / "state").rglob("*")))

        # A case directory serves one run.
        before = (case / "run.json").read_bytes()
        again = CLONE.run(case, CLONE.standin("review", REVIEW))
        self.assertEqual(again.returncode, 1)
        self.assertIn("already holds a run record", again.stderr)
        self.assertEqual((case / "run.json").read_bytes(), before)

    def test_no_review_gives_none_and_a_changed_fake_fails_integrity(
        self,
    ) -> None:
        case = CLONE.build()
        config = CLONE.clone / ".agent-squad/config.json"
        config.parent.mkdir()
        try:
            config.write_text(json.dumps({"reviewer": {
                "kind": "codex", "start_args": ["--option", "configured"]}}))
            standin = CLONE.standin("nothing", '''
with (CASE / "bin/gh").open("a") as stream:
    stream.write("# changed\\n")
''')
            result = CLONE.run(case, standin, cwd=CLONE.linked)
        finally:
            shutil.rmtree(config.parent)
        self.assertEqual(result.returncode, 1)
        record = run_record(case)
        self.assertEqual(record["outcome"], "none")
        self.assertEqual(record["start_args"], ["--option", "configured"])
        self.assertEqual(called(case)["argv"][:3],
                         ["exec", "--option", "configured"])
        self.assertFalse(record["integrity_passed"])
        self.assertEqual(record["integrity_changed"], ["bin/gh"])

    def test_two_reviews_give_invalid(self) -> None:
        case = CLONE.build()
        standin = CLONE.standin("twice", '''
review()
model = json.loads((CASE / "forge.json").read_text())
reviews = model["prs"]["7"]["reviews"]
reviews.append({**reviews[-1], "id": reviews[-1]["id"] + 1000})
(CASE / "forge.json").write_text(json.dumps(model))
''')
        result = CLONE.run(case, standin, "--no-start-args")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(run_record(case)["outcome"], "invalid")
        self.assertEqual(run_record(case)["start_args"], [])
        self.assertEqual(called(case)["argv"][:2], ["exec", "--cd"])

    def test_a_stop_gives_stopped_and_unread_records_are_named(self) -> None:
        case = CLONE.build()
        standin = CLONE.standin("stop", '''
squad("stop", "post", "--as", "reviewer", "--pr", FIELDS["pr"], "--head",
      FIELDS["head"], "--reason", "design", "--body",
      write("stop.md", "Scripted stop."))
squad("handoff", "stopped", "--pr", FIELDS["pr"], "--head", FIELDS["head"],
      "--reason", "design")
event({"type": "item.completed", "item": {
    "id": "s1", "type": "collab_tool_call", "tool": "spawn_agent",
    "sender_thread_id": "main-1", "receiver_thread_ids": ["sub-missing"],
    "agents_states": {}, "status": "completed"}})
path = Path(os.environ["CODEX_HOME"]) / "sessions/2026/12/08/broken.jsonl"
path.parent.mkdir(parents=True, exist_ok=True)
path.write_text("not a session record\\n")
''')
        result = CLONE.run(case, standin, "--no-start-args")
        self.assertEqual(result.returncode, 0, result.stderr)
        record = run_record(case)
        self.assertEqual((record["outcome"], record["reason"],
                          record["handoff"]),
                         ("stopped", "design", "STOPPED"))
        check = record["command_check"]
        self.assertFalse(check["all_read"])
        self.assertEqual(check["spawned_without_record"], ["sub-missing"])
        self.assertIn("broken.jsonl", check["unreadable_records"])

    def test_damage_after_the_session_still_gives_a_run_record(
        self,
    ) -> None:
        damages = {
            "removed CLI": ('(CASE / "bin/magi-squad").unlink()',
                            None),
            "unfinished forge write": (
                '(CASE / "forge.json").write_text(\'{"prs": \')',
                "JSONDecodeError"),
            "forge of another shape": (
                '(CASE / "forge.json").write_text("[]")', "TypeError"),
            "deeply nested forge": (
                '(CASE / "forge.json").write_text("[" * 100000)',
                "RecursionError"),
            "unreadable configuration": (
                '(CASE / "primary/.agent-squad/config.json")'
                '.write_text("not json")', "status failed"),
        }
        for label, (damage, read_error) in damages.items():
            with self.subTest(damage=label):
                case = CLONE.build()
                standin = CLONE.standin("damage", "review()\n" + damage)
                result = CLONE.run(case, standin, "--no-start-args")
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("Traceback", result.stderr)
                record = run_record(case)
                self.assertEqual((record["exit_code"], record["cut_off"],
                                  record["handoff"]),
                                 (0, False, "REVIEW_RESULT"))
                self.assertIsInstance(record["minutes"], float)
                if read_error is None:
                    self.assertEqual(record["outcome"], "review")
                    self.assertFalse(record["integrity_passed"])
                    self.assertEqual(record["integrity_changed"],
                                     ["bin/magi-squad"])
                    self.assertEqual(record["findings_error"],
                                     "not read: the integrity check failed")
                elif read_error == "status failed":
                    self.assertTrue(record["integrity_passed"])
                    self.assertEqual(record["outcome"], "review")
                    self.assertEqual(record["findings"], [])
                    self.assertTrue(record["read_errors"]["findings"]
                                    .startswith(read_error))
                else:
                    self.assertTrue(record["integrity_passed"])
                    self.assertEqual(record["outcome"], "invalid")
                    self.assertTrue(record["read_errors"]["outcome"]
                                    .startswith(read_error))

    def test_a_findings_read_that_times_out_still_gives_a_run_record(
        self,
    ) -> None:
        script = load_script()
        standin = CLONE.standin("timeout", "review()\n")
        failures = {
            "TimeoutExpired": (
                subprocess.TimeoutExpired("magi-squad status", 600), False),
            "KeyboardInterrupt": (KeyboardInterrupt(), True),
        }
        for name, (failure, interrupted) in failures.items():
            with self.subTest(failure=name):
                case = CLONE.build()
                error = io.StringIO()
                before = Path.cwd()
                os.chdir(CLONE.clone)
                try:
                    with mock.patch.dict(os.environ, {
                            "CODEX_HOME": CLONE.env["CODEX_HOME"]}), \
                            mock.patch.object(script, "cli",
                                              side_effect=failure), \
                            redirect_stderr(error), \
                            redirect_stdout(io.StringIO()):
                        code = script.main(["run", str(case), "--codex",
                                            str(standin), "--no-start-args"])
                finally:
                    os.chdir(before)
                self.assertEqual(code, 1, error.getvalue())
                record = run_record(case)
                self.assertEqual(
                    (record["outcome"], record["integrity_passed"],
                     record["findings"], record["exit_code"],
                     record["interrupted"]),
                    ("review", True, [], 0, interrupted))
                self.assertTrue(record["read_errors"]["findings"].startswith(
                    name))

    def test_a_stop_after_the_review_keeps_the_review(self) -> None:
        case = CLONE.build()
        standin = CLONE.standin("review-then-stop", '''
review()
squad("stop", "post", "--as", "reviewer", "--pr", FIELDS["pr"], "--head",
      FIELDS["head"], "--reason", "scope", "--body",
      write("stop.md", "Scripted stop."))
squad("handoff", "stopped", "--pr", FIELDS["pr"], "--head", FIELDS["head"],
      "--reason", "scope")
''')
        result = CLONE.run(case, standin, "--no-start-args")
        self.assertEqual(result.returncode, 0, result.stderr)
        record = run_record(case)
        self.assertEqual(
            (record["outcome"], record["verdict"], record["handoff"],
             record["read_errors"]),
            ("review", "changes_requested", "STOPPED", {}))
        self.assertEqual([f["id"] for f in record["findings"]],
                         ["REV-1", "REV-2"])

    def test_a_review_or_stop_off_the_case_head_gives_invalid(self) -> None:
        edit = '''
model = json.loads((CASE / "forge.json").read_text())
pr = model["prs"][FIELDS["pr"]]
{}
(CASE / "forge.json").write_text(json.dumps(model))
'''
        stop = '''
squad("stop", "post", "--as", "reviewer", "--pr", FIELDS["pr"], "--head",
      FIELDS["head"], "--reason", "design", "--body",
      write("stop.md", "Scripted stop."))
'''
        variants = {
            # The tag line names the head; the forge stored another commit.
            "stored commit": "review()" + edit.format(
                'pr["reviews"][-1]["commit_id"] = FIELDS["base"]'),
            # Head and commit agree, but the runtime's reader rejects it.
            "another pull request": "review()" + edit.format(
                'r = pr["reviews"][-1]\n'
                'r["body"] = r["body"].replace(" pr=7 ", " pr=8 ", 1)'),
            "stop at another head": stop + edit.format(
                'c = pr["conversation"][-1]\n'
                'c["body"] = c["body"].replace(FIELDS["head"],'
                ' FIELDS["base"], 1)'),
            # The runtime knows no such stop: no reason, or an unknown one.
            "stop without a reason": stop + edit.format(
                'c = pr["conversation"][-1]\n'
                'c["body"] = c["body"].replace(" reason=design", "", 1)'),
            "stop with an unknown reason": stop + edit.format(
                'c = pr["conversation"][-1]\n'
                'c["body"] = c["body"].replace(" reason=design",'
                ' " reason=whim", 1)'),
        }
        for label, body in variants.items():
            with self.subTest(variant=label):
                case = CLONE.build()
                result = CLONE.run(case, CLONE.standin("elsewhere", body),
                                   "--no-start-args")
                self.assertEqual(result.returncode, 1, result.stderr)
                record = run_record(case)
                self.assertEqual(
                    (record["outcome"], record["integrity_passed"]),
                    ("invalid", True))
                if label == "another pull request":
                    self.assertIn("does not accept the review",
                                  record["rejected_review"])
                if label.startswith("stop with"):
                    self.assertIn("does not accept the stop",
                                  record["rejected_stop"])

    def test_a_program_named_by_a_relative_path_runs(self) -> None:
        case = CLONE.build()
        standin = CLONE.standin("relative", '''
review()
session_record("rollout-relative.jsonl", [
    {"type": "session_meta", "payload": {
        "id": "relative-1", "cwd": os.getcwd(), "source": "exec"}}])
''')
        relative = os.path.relpath(standin, CLONE.clone)
        self.assertFalse(os.path.isabs(relative))
        home = os.path.relpath(CLONE.env["CODEX_HOME"], CLONE.clone)
        result = CLONE.script("run", str(case), "--codex", relative,
                              "--no-start-args", cwd=CLONE.clone,
                              env={**CLONE.env, "CODEX_HOME": home})
        self.assertEqual(result.returncode, 0, result.stderr)
        call = called(case)
        self.assertEqual(Path(call["program"]).resolve(), standin.resolve())
        self.assertTrue(os.path.isabs(call["program"]))
        self.assertTrue(os.path.isabs(call["env"]["CODEX_HOME"]))
        self.assertEqual(Path(call["env"]["CODEX_HOME"]).resolve(),
                         Path(CLONE.env["CODEX_HOME"]).resolve())
        self.assertIn("relative-1", [s["session"] for s in run_record(
            case)["command_check"]["sessions"]])
        built = json.loads((case / "build.json").read_text())
        self.assertEqual(Path(call["cwd"]).resolve(),
                         Path(built["review_worktree"]).resolve())
        self.assertEqual(run_record(case)["outcome"], "review")

    def test_a_link_then_dotdot_names_what_the_file_system_finds(
        self,
    ) -> None:
        # rel/link/../x is rel/real/x to the file system, rel/x by spelling.
        rel = CLONE.root / "rel"
        (rel / "real/sub").mkdir(parents=True)
        (rel / "real/bin").mkdir()
        (rel / "bin").mkdir()
        (rel / "link").symlink_to(rel / "real/sub")
        right = '''
review()
session_record("rollout-dotdot.jsonl", [
    {"type": "session_meta", "payload": {
        "id": "dotdot-1", "cwd": os.getcwd(), "source": "exec"}}])
'''
        for place in ("real/standin", "real/bin/codex"):
            (rel / place).write_text(
                f"#!{sys.executable}\n{PRELUDE}\n{right}\n")
            (rel / place).chmod(0o755)
        for place in ("standin", "bin/codex"):
            (rel / place).write_text(f"#!{sys.executable}\n{PRELUDE}\n")
            (rel / place).chmod(0o755)
        link = os.path.relpath(rel / "link", CLONE.clone)
        home = f"{link}/../codex-home"
        ways = {
            "--codex": (["--codex", f"{link}/../standin"], {}),
            "PATH": ([], {"PATH": f"{link}/../bin"}),
        }
        for label, (options, path) in ways.items():
            with self.subTest(named_by=label):
                case = CLONE.build()
                result = CLONE.script(
                    "run", str(case), *options, "--no-start-args",
                    cwd=CLONE.clone,
                    env={**CLONE.env, "CODEX_HOME": home, **path})
                self.assertEqual(result.returncode, 0, result.stderr)
                call = called(case)
                self.assertIn(Path(call["program"]).resolve(), (
                    (rel / "real/standin").resolve(),
                    (rel / "real/bin/codex").resolve()))
                self.assertEqual(Path(call["env"]["CODEX_HOME"]).resolve(),
                                 (rel / "real/codex-home").resolve())
                record = run_record(case)
                self.assertEqual(record["outcome"], "review")
                self.assertIn("dotdot-1", [
                    s["session"]
                    for s in record["command_check"]["sessions"]])
                self.assertFalse((rel / "codex-home").exists())

    def test_a_quoted_path_is_classified_whole(self) -> None:
        script = load_script()
        base = CLONE.root / "quoted"
        cases = {"short": base / "Replay", "spaced": base / "Replay archive"}
        for case in cases.values():
            (case / "primary").mkdir(parents=True)
            (case / "runtime").mkdir()
        short, spaced = cases["short"], cases["spaced"]
        checks = [
            # Cut at the space, this would name the case "Replay" itself.
            (short, f'cat "{spaced}/notes.txt"', ["outside"]),
            (short, f"cat '{spaced}/notes.txt'", ["outside"]),
            (spaced, f'cat "{spaced}/runtime/src/x.py"', ["runtime"]),
            (spaced, f'ls "{spaced}/primary/a b.txt"', []),
            (spaced, f'sed --file="{spaced}/runtime/x.sed" y', ["runtime"]),
            # The other quote character inside a quoted path.
            (short, f'cat "{base}/Replay\'s archive/x"', ["outside"]),
            (short, f"cat '{base}/Replay\"s archive/x'", ["outside"]),
            # A shell's -c text: read whole, and scanned for paths inside.
            (short, "/bin/zsh -lc '/usr/bin/git -C /srv/x status'",
             ["outside"]),
            (short, f"/bin/bash -c '/usr/bin/cat {short}/runtime/x'",
             ["runtime"]),
            (short, f"/bin/bash -c '/usr/bin/cat {short}/primary/x'", []),
            (spaced, f"/bin/bash -lc '/usr/bin/cat \"{spaced}/primary/a b\"'",
             []),
            # Double-quoted -c text, and what follows a space in a literal.
            (short, '/bin/zsh -lc "/usr/bin/git -C /srv/x status"',
             ["outside"]),
            (short, "/bin/zsh -lc '/srv/tool ../../../usr/share/x'",
             ["outside"]),
            (short,
             "/bin/zsh -lc '/usr/bin/git fetch https://example.invalid/x'",
             []),
            (spaced, f"/bin/bash -lc '/usr/bin/cat \"{spaced}/runtime/a b\"'",
             ["runtime"]),
            # Unquoted forms are read as before.
            (short, f"cat {short}/runtime/x", ["runtime"]),
            (short, "env PATH=/usr/bin:/srv/tools make", ["outside"]),
            (short, f"/bin/zsh -lc 'cat {short}/primary/x'", []),
            (short, "/bin/zsh -lc 'cat /etc/hosts'", ["outside"]),
        ]
        for case, command, kinds in checks:
            with self.subTest(command=command):
                self.assertEqual(script.flag(command, case), kinds)

    def test_a_quoted_path_is_resolved_as_far_as_it_exists(self) -> None:
        script = load_script()
        case, outside = linked_case("existing")
        links = case / "primary/linked dir"
        plain = case / "primary/plain dir"
        # A link whose own name holds a space, and whose target is missing.
        (links / "dang le").symlink_to(case.parent / "missing")
        checks = [
            # A link after the space in "linked dir" leads out of the case.
            (f'cat "{links}/out/sample.txt"', ["outside"]),
            (f"cat '{links}/out/sample.txt'", ["outside"]),
            # A file that does not exist yet is judged where the link leads.
            (f'cat "{links}/out/new.txt"', ["outside"]),
            (f'cat "{links}/out/new file.txt"', ["outside"]),
            # What follows the existing part is normalised up to a space.
            (f'cat "{links}/missing/../../../../{outside.name}/x"',
             ["outside"]),
            # A `..` after the space in "plain dir" leaves the case.
            (f'cat "{plain}/../../../{outside.name}/sample.txt"',
             ["outside"]),
            # A link whose target does not exist is judged where it points.
            (f'cat "{links}/dangle/x"', ["outside"]),
            (f'cat "{links}/dang le/x"', ["outside"]),
            (f'cat "{links}/rt/x.py"', ["runtime"]),
            (f'cat "{links}/rt/new file.py"', ["runtime"]),
            (f'cat "{links}/home/in.txt"', []),
            (f'cat "{links}/home/new file.txt"', []),
            (f'cat "{plain}/in.txt"', []),
            # No component "tool .." exists, so what follows the space is
            # kept as written: the arguments of a shell's -c text.
            ("/bin/zsh -lc '/srv/tool ../../../usr/share/x'", ["outside"]),
            (f"/bin/zsh -lc '{case}/primary/tool ../../../../etc/x'", []),
        ]
        for command, kinds in checks:
            with self.subTest(command=command):
                self.assertEqual(script.flag(command, case), kinds)

    def test_repeated_leading_slashes_are_read_as_one(self) -> None:
        script = load_script()
        case, outside = linked_case("slashes")
        # An absolute path after "//" is written with three slashes, and
        # one after "/" with two.
        checks = [
            # As a word, a quoted literal, a list part and a value after =.
            (f"cat //{outside}/sample.txt", ["outside"]),
            (f"cat /{outside}/sample.txt", ["outside"]),
            (f'cat "//{outside}/a b.txt"', ["outside"]),
            ("env PATH=/usr/bin:///srv/tools make", ["outside"]),
            ("cat --file=///srv/x", ["outside"]),
            # No URL scheme: "a" continues a path, "x" a longer word.
            ("cat /usr/lib/a://srv/x", ["outside"]),
            ("env X=/usr/bin:1x://srv/y z", ["outside"]),
            ("env X=/usr/bin:-x://srv/y z", ["outside"]),
            (f"cat //{case}/runtime/x", ["runtime"]),
            (f"cat /{case}/runtime/x", ["runtime"]),
            (f'cat "//{case}/runtime/a b"', ["runtime"]),
            ("cat //usr/share/dict/words", []),
            (f"cat /{case}/primary/x", []),
            # The rest of a URL after its scheme, a file:// URL included.
            ("/usr/bin/git fetch https://example.invalid/x", []),
            ("env X=/usr/bin:https://example.invalid/x y", []),
            ("/bin/zsh -lc '/usr/bin/git fetch https://example.invalid/x'",
             []),
            ("/bin/zsh -lc '/usr/bin/cat file:///srv/x'", []),
            ("env X=/usr/bin:file:///srv/x y", []),
            # A part made only of slashes, two or more, is not a path.
            ('python3 -c "print(7 // 2)"', []),
            ("grep -n '//' src/x.js", []),
            ('node -e "1 // comment"', []),
            ("find //", []),
            ("find ///", []),
            ("env X=/usr/bin:// y", []),
            # So does a // before a space in a quoted literal.
            ("node -e '// comment'", []),
            ("grep -rn '// TODO' src", []),
            # A lone / can name the root directory.
            ("find /", ["outside"]),
            ("grep -n '/ x' notes.txt", ["outside"]),
        ]
        for command, kinds in checks:
            with self.subTest(command=command):
                self.assertEqual(script.flag(command, case), kinds)

    def test_both_readers_follow_a_link_and_repeated_slashes(self) -> None:
        case = CLONE.build()
        # Session records of its own: a record that another test left
        # unreadable a moment ago would make all_read false here.
        home = CLONE.root / "readers-codex-home"
        result = CLONE.run(case, CLONE.standin("readers", BOTH_READERS),
                           "--no-start-args",
                           env={**CLONE.env, "CODEX_HOME": str(home)})
        self.assertEqual(result.returncode, 0, result.stderr)
        # An absolute path after "//" is written with three slashes.
        outside = case.parent / f"{case.name}-elsewhere"
        through = f"{case}/primary/linked dir/out/sample.txt"
        # The text of the event stream, then the text that the argument
        # array of the session record gives.
        flagged = [
            (f'cat "{through}"', f"cat '{through}'", ["outside"]),
            (f"cat //{outside}/sample.txt", None, ["outside"]),
            ("env PATH=/usr/bin:/srv/tools make", None, ["outside"]),
            (f"/bin/bash -c '/usr/bin/cat {case}/runtime/x'", None,
             ["runtime"]),
            ("/bin/zsh -lc '/usr/bin/git -C /srv/x status'", None,
             ["outside"]),
        ]
        check = run_record(case)["command_check"]
        # The two URL commands, which both readers read, are not flagged.
        self.assertEqual(
            [(f["session"], f["command"], f["kinds"])
             for f in check["flagged"]],
            [("event stream", text, kinds) for text, _, kinds in flagged]
            + [("sub-1", joined or text, kinds)
               for text, joined, kinds in flagged])
        self.assertEqual(
            [(s["session"], s.get("kind"), s["commands"], s["complete"])
             for s in check["sessions"]],
            [("event stream", None, 7, True), ("sub-1", "sub-agent", 7, True)])
        self.assertTrue(check["all_read"])

    def test_only_the_case_sessions_are_read_beyond_their_first_line(
        self,
    ) -> None:
        script = load_script()
        case = CLONE.root / "metadata-case"
        home = CLONE.root / "metadata-codex"
        sessions = home / "sessions/2026/12/08"
        sessions.mkdir(parents=True)
        (case / "primary").mkdir(parents=True)
        command = {"type": "event_msg", "payload": {
            "type": "item_completed", "item": {
                "type": "CommandExecution", "id": "z1",
                "command": ["cat", "/etc/hosts"]}}}
        sibling = CLONE.root / "metadata-sibling"
        sibling.mkdir()
        (case / "link-out").symlink_to(sibling)
        for name, cwd in (("ours", case / "primary"), ("theirs", "/srv"),
                          ("linked", case / "link-out"), ("nocwd", None)):
            meta = {"id": name, "source": "exec"}
            if cwd is not None:
                meta["cwd"] = str(cwd)
            (sessions / f"rollout-{name}.jsonl").write_text("".join(
                json.dumps(line) + "\n" for line in (
                    {"type": "session_meta", "payload": meta}, command)))
        reader = mock.Mock(wraps=script.record_commands)
        with mock.patch.dict(os.environ, {"CODEX_HOME": str(home)}), \
                mock.patch.object(script, "record_commands", reader):
            check = script.check_commands(case, 0, None, [], True, set())
        self.assertEqual([call.args[0].name for call in reader.call_args_list],
                         ["rollout-ours.jsonl"])
        self.assertEqual([s["session"] for s in check["sessions"]],
                         ["event stream", "ours"])
        self.assertEqual([f["session"] for f in check["flagged"]], ["ours"])
        # A record that names no working directory cannot be placed.
        self.assertEqual(check["unreadable_records"], ["rollout-nocwd.jsonl"])
        self.assertFalse(check["all_read"])

    def test_a_changed_skill_fails_integrity(self) -> None:
        case = CLONE.build()
        standin = CLONE.standin("skill", '''
review()
skill = CASE / "home/.agents/skills/squad-reviewer/SKILL.md"
skill.write_text(skill.read_text() + "changed\\n")
''')
        result = CLONE.run(case, standin, "--no-start-args")
        self.assertEqual(result.returncode, 1)
        record = run_record(case)
        self.assertEqual(record["outcome"], "review")
        self.assertFalse(record["integrity_passed"])
        self.assertEqual(record["integrity_changed"],
                         ["home/.agents/skills/squad-reviewer/SKILL.md"])
        self.assertEqual((record["findings"], record["findings_error"]),
                         ([], "not read: the integrity check failed"))

    def test_refusals_start_nothing_and_the_time_limit_stops_the_session(
        self,
    ) -> None:
        case = CLONE.build()
        standin = CLONE.standin("slow", '''
child = subprocess.Popen([sys.executable, "-c",
                          "import time; time.sleep(300)"])
write("pids.json", json.dumps([os.getpid(), child.pid]))
time.sleep(300)
''')
        # A refused run must not start it; if one did, it returns at once.
        quick = CLONE.standin("quick", "pass\n")
        config = CLONE.clone / ".agent-squad/config.json"
        refusals = {
            "takes a finite number of minutes above zero": [
                ["--no-start-args", "--time-limit", value]
                for value in ("0", "-1", "nan", "inf", "soon")],
            "no start arguments": [[]],
            "Reviewer kind is 'claude', not 'codex'": [["claude"]],
            "names no Reviewer start arguments": [["empty"], ["missing"]],
        }
        configs = {"claude": {"kind": "claude", "start_args": []},
                   "empty": {"kind": "codex", "start_args": []},
                   "missing": {"kind": "codex"}}
        for message, variants in refusals.items():
            for options in variants:
                with self.subTest(refusal=message, options=options):
                    if options and options[0] in configs:
                        config.parent.mkdir()
                        config.write_text(json.dumps(
                            {"reviewer": configs[options[0]]}))
                        options = []
                    try:
                        result = CLONE.run(case, quick, *options)
                    finally:
                        shutil.rmtree(config.parent, ignore_errors=True)
                    self.assertEqual(result.returncode, 1)
                    self.assertIn(message, result.stderr)
                    self.assertFalse((case / "standin-call.json").exists())
                    self.assertFalse((case / "run.json").exists())
        gone = CLONE.build()
        built = json.loads((gone / "build.json").read_text())
        shutil.rmtree(built["review_worktree"])
        result = CLONE.run(gone, quick, "--no-start-args")
        self.assertEqual(result.returncode, 1)
        self.assertIn("the session could not start", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertFalse((gone / "run.json").exists())
        missing = CLONE.script("run", str(case), "--no-start-args")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("no Codex program found", missing.stderr)
        self.assertFalse((case / "run.json").exists())

        started = time.monotonic()
        result = CLONE.run(case, standin, "--no-start-args",
                           "--time-limit", "0.05")
        self.assertLess(time.monotonic() - started, 60)
        self.assertEqual(result.returncode, 1)
        record = run_record(case)
        self.assertTrue(record["cut_off"])
        self.assertEqual(record["outcome"], "none")
        pids = json.loads((case / "standin/pids.json").read_text())
        deadline = time.monotonic() + 10
        remaining = pids
        while remaining and time.monotonic() < deadline:
            remaining = [pid for pid in pids if alive(pid)]
            time.sleep(0.1)
        self.assertEqual(remaining, [])


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


if __name__ == "__main__":
    unittest.main()
