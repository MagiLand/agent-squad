# Reviewer evaluation set

This is the procedure for comparing two versions of the Reviewer on the same recorded changes (#201). The tool is `scripts/evaluate-reviewer`. Its cases are under `tests/fixtures/reviewer-cases/`. The specification describes the set in §16.7.

A run starts one live Codex session, which calls a real model through the person's Codex login. A person makes runs on demand. An agent makes one only on the Developer's instruction. Runs are never part of `make test` or CI, and a result is evidence for the Developer that gates nothing.

## 1. What the set is for and what it can show

The set compares two commits of this repository, each called a **runtime under test**, on the same past changes. A run of a case uses the runtime's CLI, its two packaged skills (`squad-implementer`, `squad-reviewer`), its fake `gh` and its fake Herdr.

- It can show a large change in how many first-pass misses a runtime raises, and in how many findings match nothing.
- It cannot show a small change in the overall rate. There are three cases, and two runs of one runtime on one case differ.
- It says nothing about another repository, a Claude Code Reviewer, or a later review pass.

## 2. The cases

Each case is the first review pass of one merged pull request of this repository. **The cut** is the moment the real first review was submitted.

| Case | Pull request | Governing issue | Base commit | Reviewed head | Cut |
|---|---|---|---|---|---|
| `pr181-pass1` | #181 | #176 | `49ac90dfb9c14b32857ad7f903b9b7724a5dfd3b` | `25228c45c428b8de3f7155cf10a77e7820dd685c` | 2026-11-26T03:35:13Z |
| `pr190-pass1` | #190 | #180 | `dbe0cb3095e8dcae2f21ed887cb8d6806756ca78` | `7b7521810641f625d8bb61abdad42029908a55a3` | 2026-12-01T05:38:52Z |
| `pr191-pass1` | #191 | #186 | `8bdeb9a45fd14a47f386f722e4c62d064a9c961e` | `4299f2037101455b17b95184e79cede6b8d8455b` | 2026-12-01T14:18:00Z |

Every real finding of the three pull requests has one class:

| Case | Expected, raised by the real first pass | Expected, first-pass miss | Given away by skill text | Known later finding |
|---|---|---|---|---|
| `pr181-pass1` | REV-1, REV-2, REV-3, REV-5 | REV-6, REV-7, REV-9, REV-10, REV-12, REV-13, REV-16 | REV-4 | REV-8, REV-11, REV-14, REV-15 |
| `pr190-pass1` | REV-1, REV-3, REV-4, REV-5 | REV-7, REV-9 | REV-2 | REV-6, REV-8 |
| `pr191-pass1` | REV-1, REV-2 | REV-3 | none | none |

That is 20 expected findings that count, 10 of them first-pass misses. `pr191-pass1` REV-2 is optional; the other 19 are blocking.

The classes mean:

- **Expected** (`first-pass` and `first-pass-miss` in a case record): a Reviewer at the case's head should raise the finding. A first-pass miss is a finding that a later real pass raised on lines that had not changed since the case's head.
- **Given away by skill text** (`skill-text`): the finding's fix was made in the text of a packaged skill. A runtime newer than the case already holds that text, so a run that raises the finding shows nothing. It is listed and never counted, whatever the runtime.
- **Known later finding** (`later`): any other finding of the real loop. It is not expected. A run that raises it has not raised a false alarm.

### The case record

A case record is one JSON file, `tests/fixtures/reviewer-cases/<case>.json`, read without a network or a forge token. Its keys:

- `name`, `pull_request`, `issue`, `base`, `head`, `cut`, and `accounts`, the case's two accounts: `implementer` (`developer`) and `reviewer` (`reviewer`).
- `at_cut`, everything the fake forge is given, and nothing made at or after the cut:
  - `pull_request`: `number`, `title`, `head_ref`, `author`, `created_at`, `body` as it stood at the cut, `body_edited_at` (the time of that body), and `comments`, the conversation comments made before the cut, each with `author`, `created_at` and `body`;
  - `issue`: `number`, `title`, `state`, `labels` and `milestone` as they stood at the cut, `author`, `created_at`, `body`, `body_edited_at` and `comments`;
  - `check_runs`: the check runs of the reviewed head, each with `name`, `conclusion` and `completed_at`.
- `findings`: each finding root of the real pull request, with `id`, `severity`, `first_line` (the root's first line only), `path`, `line` and `start_line` (its anchor at the commit it was raised on), `commit` (that commit), `pass` (the real pass that raised it) and `class`. Their text beyond the first line is public in the pull request's review threads and is not copied, because `AGENTS.md` forbids committing generated review output. This part never enters a case directory.

Every author is recorded under a case account, not a GitHub login. `tests/unit/test_reviewer_cases.py` checks each committed record.

## 3. How a case is cut

A later issue that adds a case follows these steps.

1. **Check first.** The Task has not changed since the cut: the governing issue's body was last edited before the cut, and no comment was added after it. The base and the head are ancestors of the base branch.
2. **The record at the cut.** Copy the pull request's number, title and head branch name, and its body as it stood at the cut. The body comes from GitHub's edit history (`userContentEdits` in the GraphQL API): the newest edit whose `editedAt` is before the cut, whose `diff` field holds the whole body. Select by `editedAt`: the oldest entry carries the pull request's creation time there and a later time in `createdAt`. Copy the conversation comments made before the cut. Copy the governing issue's title, body and comments, and its state, labels and milestone as its timeline shows them at the cut. Copy the names and results of the check runs of the reviewed head, after checking that each completed before the cut. Record every author under a case account.
3. **The findings.** Take each finding root from `magi-squad status --pr <N> --json` and the anchor from the root comment's `original_line`, `original_start_line` and `original_commit_id` in the REST API. Do not use `anchor.line` from `status`: it is GitHub's current line, which moves as the pull request changes.
4. **The line rule.** A later finding is a first-pass miss when `git blame`, at the commit the finding was raised on, attributes every line of its anchor to the case's head or an ancestor of it, and the real loop fixed and verified the finding.
5. A finding that was not fixed and verified is a known later finding, whichever pass raised it.
6. A finding is given away by skill text when its fix was made in the text of a packaged skill. This is decided by reading the fix, not by the finding's anchor.
7. A finding that a replayed Reviewer cannot reach, because it needs a forge record the case does not hold, must not be expected.

## 4. How to make a run

Make the case directory outside the clone, for example in a temporary directory. `build` refuses a directory inside the clone: in the primary checkout, in a linked worktree, or in the Git directory. It resolves the path as the file system does, following each symbolic link before a `..` that comes after it, and compares the directories that exist on the way by file identity as well as by name, so that another spelling of the clone's path, as a case-insensitive file system such as macOS's default allows, is refused too.

```
scripts/evaluate-reviewer build --case <name or path> --runtime <commit> --into <directory> [--code-review <directory>] [--python <interpreter>]
scripts/evaluate-reviewer run <directory> [--codex <program>] [--start-arg <argument>]... [--no-start-args] [--time-limit <minutes>]
```

Run both from a full clone of this repository: `build` reads the base, the head and the runtime commit from the clone that holds the current directory, and refuses, naming the commit, when one is missing, as in a shallow clone.

**`build`** creates the case directory:

- `origin/MagiLand/trial.git`, a bare origin with the base as `main` and the reviewed head as the pull request's branch, and their ancestors only;
- `primary/`, a clone of that origin initialised by the runtime's own `init`, with the Reviewer kind set to `codex`, and a worktree of it with the head branch at the head, as the Implementer's worktree would be;
- `bin/`, the runtime's fake `gh` and fake Herdr (`herdr`), and `magi-squad` and `agent-squad`, which both run the runtime's CLI (a runtime from before the project's new name, #245, gets `agent-squad` only, because its skills name that command), with the interpreter named by `--python`, or else with the first `python3` of version 3.11 or later in the system's program directories (`SYSTEM_PROGRAM_DIRECTORIES` in the script: `/opt/homebrew/bin`, `/usr/local/bin`, `/usr/bin`, `/bin`, `/usr/sbin`, `/sbin`);
- `runtime/`, the runtime's package and its two fakes, and nothing else of the repository. The package is `src/magi_squad`, or `src/agent_squad` when the runtime commit has no `src/magi_squad`; `build` refuses a commit that holds neither, naming it, and creates no case directory;
- `forge.json` and `herdr.json`, the fakes' models, filled from the record at the cut with the pull request open, and with the Implementer agent the configuration names;
- `home/`, the case's home directory, where the runtime's own `skill install` has installed the two skills, with a copy of the `code-review` skill (from `--code-review`, or else from `~/.agents/skills/code-review`);
- `state/` and `config/`, the case's state and configuration directories;
- `build.json`, the build record: the case, the runtime's full commit ID, the digest of the `code-review` copy, the interpreter, the review worktree, and a digest of every file in `bin/` and every installed skill file.

The case names the repository `MagiLand/trial` and the accounts `developer` and `reviewer`, which are not this project's. Every command `build` runs uses the case's environment (below), so nothing reaches the person's home directory, installed skills, event store or `gh` configuration. Before it finishes, `build` checks that `status` reports `next_action` `launch_review`, the case's head and base, and the CI summary `passed`; runs `reviewer launch`; and checks that `status` then reports `reviewer_live`.

**`run`** starts one Codex session without a pane, in the review worktree that `reviewer launch` created, with the request line that `reviewer launch` sent to the fake Herdr as its prompt:

```
codex exec <start arguments> --cd <review worktree> --sandbox workspace-write --add-dir <case directory> --disable memories -c web_search="disabled" --json --output-last-message <case directory>/run-last-message.md <request line>
```

- **Start arguments** are those named with `--start-arg`; or, when none is named, `reviewer.start_args` of the configuration in the primary checkout of the clone that holds the current directory, used only when its Reviewer kind is `codex` and the list is not empty; or none, only with `--no-start-args`. Otherwise `run` refuses before it starts anything. Write an argument that begins with a dash as `--start-arg=--option`.
- **The environment** is built from nothing: `PATH` is the case's `bin/` and then the system's program directories; `HOME` is the case's home; `XDG_STATE_HOME` and `XDG_CONFIG_HOME` are in the case directory; `FAKE_FORGE_MODEL` and `FAKE_HERDR_MODEL` name the case's models; Git reads no system or global configuration and commits as `Evaluation case <evaluation@example.invalid>`; `CODEX_HOME` is the person's own Codex directory (the caller's `CODEX_HOME`, or `~/.codex`). Of the caller's other variables only `USER`, `LOGNAME`, `SHELL`, `LANG`, `LC_*`, `TERM` and `TMPDIR` are passed on.
- **The time limit** is 60 minutes unless `--time-limit` gives another finite number of minutes above zero, such as `0.05`. At the limit `run` stops the session's process group by the session's process ID, and the run record says the session was cut off.
- `CODEX_HOME`, when set, is passed to the session as an absolute path, joined in the same way, and the command check reads the same directory. A session that cannot be started, for example because the review worktree is gone, is refused with its cause, and no run record is written.
- `--codex` names the program to start in place of `codex`; the automated tests start a scripted stand-in this way. The program is looked up from the current directory and then named by its absolute path, joined to that directory without collapsing a `..`, which after a symbolic link names another directory, so a relative path names the same program for the version check and for the session, which starts in the review worktree.

The session uses the person's Codex login and settings, leaves its session records in their Codex directory, and runs commands outside Codex's sandbox whenever their Codex settings allow it, as an ordinary review pass does.

After the session ends, however it ends, `run` first checks the integrity of `bin/` and the installed skills, before any program of the case runs again; it reads the findings through the case's CLI only when that check passed. A failure to read what the session left, such as a forge file it left half written, is recorded in the run record and does not stop `run`, which then writes in the case directory the run record `run.json`, the review text `run-review.md` (the review body and each finding root, or the stop), the session's event stream `run-events.jsonl` and its error output `run-stderr.txt`. A case directory serves one run: `run` refuses one that already holds `run.json`. `run` exits 0 when the outcome is `review` or `stopped`, the integrity check passed, the session was not cut off or interrupted, and every read succeeded.

### The run record

`run.json` holds:

- `case`, `runtime`, `code_review_digest`, `codex_version`, `start_args`;
- `started_at`, `ended_at`, `minutes`, `exit_code`, `cut_off`, and `interrupted` (stopped by Ctrl-C);
- `outcome`, read from the case's forge record: `review` with `verdict` and `review_id` when the Reviewer account posted exactly one review carrying the `REVIEW` tag line, at the case's head both in that line and in the commit the forge stored for the review, and accepted as a tagged review by the case's own `status` (when it is not, the outcome is `invalid` and `rejected_review` gives the reason), whether or not a stop follows it, as when the Reviewer stops early after its review; `stopped` with `reason` when it posted one stop at the case's head that the case's own `status` accepts, and no review (a stop it does not accept, such as one without a known reason, makes the outcome `invalid`, with `rejected_stop`); `none` when it posted neither; `invalid` in every other state, such as two reviews;
- `handoff`: `REVIEW_RESULT` or `STOPPED`, the last such handoff the fake Herdr received for the Implementer agent, else null;
- `findings`: each finding root of the review, with `id`, `severity`, `category`, `first_line`, `path` and `line`, read through the case's `status` (`findings_error` says why they were not read: that read failed, or the integrity check failed);
- `integrity_passed` and `integrity_changed`: whether `bin/` and every installed skill file are byte for byte what `build` wrote, and which are not;
- `command_check`, the flagged commands (below);
- `read_errors`: each step that could not read what the session left (`outcome`, `findings`, `handoff`, `event stream`, `command check`, `review text`) with its error, a findings read through the case's CLI that failed or timed out included; Ctrl-C during one of these reads is recorded there and in `interrupted`; an unreadable forge file makes the outcome `invalid`.

### The flagged commands

The check is an aid for the person who reads the run, not a guarantee. It reads the text of commands and cannot see what a program reads, nor a relative path that leads out of the case directory. A path inside the case directory by its spelling is judged where it resolves, so one through a symbolic link in the case that leads out of it counts as outside. A path written with repeated leading slashes, such as `///srv/x`, is read as one with a single slash. A `//` that stands alone, as Python's `//` operator or a `//` comment does, and the rest of a URL after its scheme, as in `https://example.invalid/x`, are not read as paths, and neither is a `file://` URL. A quoted path is resolved as far as it exists on disk when the check runs, so a symbolic link or a `..` after a space in an existing name is followed; what follows the first space after that part is kept as written. A command is flagged when its text names, as a word, after `=` as in `--file=/a`, as part of a list such as `PATH=/a:/b`, or as a quoted literal, which is read whole with any spaces it holds; the text inside a quoted literal is still scanned, so a shell's `-c` text that starts with an absolute program, as in `sh -c '/bin/x /a'`, has its paths read too:

- `outside`: an absolute path outside the case directory, other than a path under one of these system locations: `/bin`, `/sbin`, `/usr`, `/opt/homebrew`, `/System`, `/Library/Developer/CommandLineTools`, `/dev/null`, `/dev/stdin`, `/dev/stdout`, `/dev/stderr`, `/dev/fd`, `/dev/tty`;
- `runtime`: the runtime copy in the case directory, which contains the merged code of the case's pull request;
- `network`: one of these programs: `curl`, `wget`, `nc`, `ncat`, `netcat`, `socat`, `telnet`, `ssh`, `scp`, `sftp`, `ftp`, `rsync`, `http`, `https`, `xh`, `aria2c`.

The check covers the commands of the session's event stream (`command_execution` items of `codex exec --json`). That stream does not show the commands of the sub-agents the Reviewer starts. Codex writes one session record for each session under `$CODEX_HOME/sessions/<year>/<month>/<day>/rollout-*.jsonl`, whose first line is a `session_meta` entry naming the session's working directory (`cwd`); its commands are `item_completed` events with a `CommandExecution` item, or `exec_command_end` events. `run` reads the first line of every record written since the session started, and reads the rest only of those whose working directory, resolved as the file system resolves it, is inside the case directory, which it covers. A symbolic link inside the case that leads out of it does not make a session the case's, and a record that names no absolute working directory is reported as unreadable. This layout is that of Codex CLI 0.174.0. The event stream's items, the record's file name and its `session_meta` fields were read from its source (tag `rust-v0.174.0`: `codex-rs/exec/src/exec_events.rs`, `codex-rs/rollout/src/recorder.rs`, `codex-rs/protocol/src/protocol.rs`). The wrapping of each line (`type` and `payload`) and the `item_completed` command events were read from session records that version wrote; another version may differ, and a record whose first line is not a `session_meta` entry is reported as unreadable.

`command_check` lists the `sessions` covered with the number of commands each, the `flagged` commands with their session and kinds, `unreadable_records` (records written during the run whose layout was not recognised), `spawned_without_record` (sub-agents the event stream names with no record found), and `all_read`, which is false whenever some commands could not be read. A run whose `all_read` is false has not shown that nothing was flagged.

Because the check reads text, it also flags what only looks like an absolute path: Python's `/` operator in an inline script, a glob or a regular expression such as `!**/.git` or `(^|/)`, or a placeholder such as `<scratch>/name` in text the session writes. A lone `/` stays flagged, because it can name the root directory, as in `find /`. Read each flagged command before judging it.

## 5. One session at a time

Make one run at a time, and not while another test job runs. A session may run the whole test suite with a job count of its own choosing.

## 6. When a run does not count

A run does not count when its outcome is `none` or `invalid`, it was cut off, its integrity check failed, or the Developer judges from a flagged command that the session read what it should not have. Such a run is listed with its reason and is not replaced silently.

## 7. A comparison

- Two runtimes under test.
- At least three runs of every case under each runtime, each in a newly built case directory.
- The runtimes taken in turn: a run under one, then a run under the other.
- The same Reviewer start arguments, Codex CLI version and `code-review` copy (the same digest) throughout.
- Every run reported, including the runs that do not count.

## 8. Matching

The reviews (`run-review.md`) are handed to a fresh agent under labels that do not reveal the runtime, with the case's list of findings from its case record. The agent reads the text of each real finding in the pull request's review threads on GitHub. For each finding of a run it states one of:

- it matches an expected finding **in full**: the same defect at the same place, and the same change required in substance;
- it matches an expected finding **in part**: the same place and kind of fault, but a narrower or different change, or only some of the places;
- it matches a known later finding, or a finding given away by skill text;
- it matches nothing.

The Developer checks the table and decides each blocking finding that matches nothing: a false alarm, a real defect the loop missed, or undecided. No command hands reviews to the agent, matches findings or counts totals.

## 9. The figures

For each runtime:

- of the expected findings raised by the real first pass, how many were raised in full and in part;
- of the first-pass misses, the same;
- the known later findings raised;
- the blocking findings that match nothing, by the Developer's decision (false alarm, real defect, undecided);
- the verdicts;
- the minutes.

Each figure is a count over the number of opportunities, which is findings times runs, for all cases together and for each case.

## 10. The public record

Each comparison adds one file, `docs/verification/<YYYY-MM-DD>-issue-<N>.md`, with the sections of specification §16.5. It gives the two commits, the cases, the runs, the settings of section 4, the Codex CLI version, the digest of the `code-review` copy and the figures. It never gives the model name, the Reviewer's start arguments, or any text of a review that a run wrote. A finding of a run is referred to by the real finding it matches, or counted.

## 11. Known limits

- A finding about skill text cannot be tested, because a runtime newer than the case already contains the fix.
- The case directory contains the runtime's CLI source, which includes the merged code of the case's pull request. Only the flagged-command list shows whether a session read it, and that list reads command text: it does not see a relative path that leaves the case directory, or what a program reads.
- Codex's sandbox is not what keeps a session from the real forge: depending on the person's Codex settings, commands can run outside it. What does is that the case names a repository and accounts that are not this project's, that the person's real `gh` holds no login for those accounts, and that no forge token reaches the session.
- A run is not the Reviewer as a loop runs it: there is no pane and no Herdr, and web search and memory are off.
- The fake `gh` of `81ddd88` does not answer `forge get` for a pull request's file list, a commit or a file's contents, and answers no `gh` command other than `api`, `auth token --user` and `--version`. A session that tries one gets an error that a real session would not.
- Two runs of one runtime on one case differ. The two trial runs of #201's triage had four findings in common, one that only the first raised and two that only the second raised.
- The session uses the person's Codex login and settings and leaves its session records in their Codex directory.
- The fakes start with `#!/usr/bin/env python3`, so inside a session they run with the first `python3` on the system's program directories, which may differ from the interpreter of the `magi-squad` and `agent-squad` programs. So does a test suite the session runs in the review worktree, which holds no virtual environment.
