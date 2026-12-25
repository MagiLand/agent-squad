# Event Store

Every run of the `magi-squad` command appends one event to a file in the
user's state directory. The events let agents measure how the tool is used
across every repository it runs in: how often commands fail or are refused,
how long they take, and how often a loop stops or a merge leaves cleanup
incomplete. `magi-squad events report` reads the files and prints
review-loop figures from them ([Report](#report)). Humans read what those
agents write, and the report, not the files.

An event holds no free text. An event names the command, numbers taken from
the `--pr` and `--issue` options, the exit code, a hash that identifies the
repository without naming it, and, for five commands, an outcome: what the
command's write did, such as a review's verdict and its number of findings.
Every value is a number, a boolean, `null`, or a word from a fixed set the
CLI defines, except the event's random ID, its time, the CLI's version, the
repository hash, the digest of the Reviewer's skill file, and the
Reviewer's model and reasoning-effort level. Those two are the only argument
values stored, and only in the short form that
[Reviewer configuration](#reviewer-configuration) allows. No title, body,
account name, finding ID, or commit ID is stored, no path or branch of the
repository, and no pattern of its configuration. No content of a client
repository leaves that repository through this file.

This is schema version 6. Version 1, introduced by
[#148](https://github.com/MagiLand/magi-squad/issues/148), recorded CLI runs
only; version 2 adds `outcome`
([#184](https://github.com/MagiLand/magi-squad/issues/184)); version 3 adds
`closing_pass` and `deferred` to the outcome of `review post`, and the kind
`closing-pass` to the outcome of `decision post`
([#197](https://github.com/MagiLand/magi-squad/issues/197)); version 4 adds
`merge_hold`, `hold_item`, `paths_fixed`, `paths_instructions`, `paths_ci`,
and `paths_configured` to the outcome of `review post`
([#200](https://github.com/MagiLand/magi-squad/issues/200)); version 5 adds
`findings_unchanged_since_first_pass` to the outcome of `review post`
([#228](https://github.com/MagiLand/magi-squad/issues/228)); version 6 adds
the words `evidence` and `decided` to `disposition`, and `evidence-accepted`
and `decision-applied` to `verification`, in the outcome of `thread reply`
([#225](https://github.com/MagiLand/magi-squad/issues/225)). An outcome
describes a write but is not the record of it: reviews, decisions, and stops
stay on the forge, which remains their record.

## Location

- The directory is `$XDG_STATE_HOME/agent-squad/events/`. When
  `XDG_STATE_HOME` is unset, empty, or a relative path (which the XDG Base
  Directory specification treats as invalid), it is
  `~/.local/state/agent-squad/events/`.
- Each UTC month has one file, `events-<YYYY>-<MM>.jsonl`, named after the
  event's `time`.
- Each line is one event: a JSON object followed by a newline, written with a
  single append to a file opened in append mode.
- The CLI creates the `agent-squad` and `events` directories, and the state
  directory when it is missing, with mode `0700`, and the file with mode
  `0600`. The state directory itself may be reached through a symbolic link;
  a symbolic link at `agent-squad`, at `events`, or at the file is not
  followed, and nothing is recorded.
- Nothing rotates or deletes old files.

## When an event is written

- One event for every run that reaches a command, whether it succeeds,
  fails, or is refused by a gate.
- A usage error (exit code `2`) is recorded. Its `group` and `command` are
  set only where the first arguments are names the CLI defines. Its `role`,
  `pr`, and `issue` are set only when every option was parsed before the
  error was found, such as `pr create --partial` without `--task`.
- A run that ends in an uncaught exception is recorded with exit code `1`,
  and one interrupted with Ctrl-C with `130`.
- `--help` and `--version` are not recorded.
- A run killed by another signal, such as a shell timeout's `SIGTERM`, ends
  without running the recorder and leaves no event.
- Setting `AGENT_SQUAD_EVENTS=off` records nothing and creates no directory.
  Any other value, including an empty one, leaves recording on.

## Fields

Each event has exactly these keys, in this order:

| Field | Value |
| --- | --- |
| `schema_version` | `6` |
| `id` | a random version 4 UUID in its lowercase hyphenated form |
| `time` | UTC time at the end of the run, `YYYY-MM-DDTHH:MM:SS.mmmZ` |
| `tool_version` | the package version, such as `0.7.0` |
| `project` | 16 lowercase hexadecimal characters identifying the configured repository (below); `null` when the run read no configuration |
| `forge` | `github` or `forgejo` from the configuration the run read; `null` when it read none |
| `group` | the command group, one of `init`, `doctor`, `issue`, `skill`, `pr`, `review`, `thread`, `decision`, `stop`, `forge`, `status`, `review-worktree`, `reviewer`, `handoff`, `events`; `null` for a usage error whose first argument is not one of them |
| `command` | the subcommand within `group` as the CLI defines it, such as `merge` for `pr merge`; `null` for `init`, `doctor`, and `status`, which have none, and for a usage error whose second argument is not one |
| `role` | the value given to `--as`, `implementer` or `reviewer`; `null` when `--as` was not given. The role a read command derives by default is not recorded |
| `pr` | the number given to `--pr`, or `null` |
| `issue` | the number given to `--issue`, or `null`. Other numeric options, such as `--from-issue`, are not recorded |
| `exit_code` | the process exit code (§10.1 of the specification) |
| `duration_ms` | wall time in whole milliseconds from the start of the CLI's entry point to the end of the run; Python start-up, module imports, and computing the outcome, which follows the run, are not included |
| `outcome` | an object describing what the run's write did ([Outcomes](#outcomes)); `null` for every other run |

The command names are those of the specification's
[command table](magi-squad-spec.md#102-command-table).

### Project identifier

`project` is the first 16 hexadecimal characters of the SHA-256 digest of
four configured values joined by newlines and encoded as UTF-8: `forge.kind`,
`forge.base_url` (the empty string when the configuration has none, as for
GitHub), `forge.owner`, and `forge.repo`, exactly as written in
`.agent-squad/config.json`. Letter case is kept, so one repository configured
with different letter case yields two identifiers. For example:

```bash
printf 'github\n\nMagiLand\nmagi-squad' | shasum -a 256 | cut -c1-16
# 827f75eaa8300826
```

The configuration is the one the run read. `init` records the configuration
it wrote or found; `skill install` and a usage error read none.

## Outcomes

Five commands record an outcome. Each records it when its write happened,
whatever the exit code, so a run that writes and then fails still describes
its write:

- `review post`: when the run published the review, or found it with
  `--resume`, and the read that decides lists it as a tagged review
  ([Which read decides a review](#which-read-decides-a-review)). This
  includes a run that published the review and then could not post a thread
  root (exit code `1`), whose read right after publishing then decides.
  A `--resume` run that the forge refuses over a pending draft (exit code
  `4`) records none.
- `thread reply`: when the reply was posted.
- `decision post`: when the decision was posted, or an identical Task
  amendment was reused. This includes a run that posted the decision and then
  could not mirror the Task (exit code `3`).
- `stop post`: when the `STOPPED` comment was posted.
- `reviewer launch`: when Herdr started the Reviewer. This includes a run that
  leaves a blocked Reviewer, or one Herdr reports not ready, for
  `reviewer adopt` (exit code `3`), and a run that fails after Herdr
  answered the start.

A refused run (exit code `4`), a usage error, and a run that fails before its
write have `outcome: null`, and so does every other command. A write counts
as happened once the forge, or Herdr, answers it. Forgejo's adapter checks
the answer to each write, and reads back each review and reply: a run whose
write that check refuses, or whose read-back fails (exit code `1`) or is
interrupted with Ctrl-C (exit code `130`), has `outcome: null`, as does a
run interrupted before the forge answered. Its exit code and output stay what
they would otherwise be. Outcomes are best effort
([Reading the events](#reading-the-events)).

Each outcome has exactly these keys, in this order:

| Command | Key | Value |
| --- | --- | --- |
| `review post` | `verdict` | `approved`, `changes_requested`, or `needs_human` |
| `review post` | `blocking` | the number of this review's findings of severity `blocking` |
| `review post` | `optional` | the number of this review's findings of severity `optional` |
| `review post` | `pass` | the review's position among the PR's tagged reviews, counting itself: `1` for the first |
| `review post` | `resumed` | `true` when the run found the review with `--resume`, otherwise `false` |
| `review post` | `diff_lines` | added plus deleted lines of `git diff <base> <head>` |
| `review post` | `diff_lines_since_previous` | added plus deleted lines of `git diff <previous> <head>`; `null` without a previous reviewed head or when it is not an ancestor of `head` |
| `review post` | `findings_on_changed_lines` | how many of this review's findings have an anchored line added or changed since the previous reviewed head; `null` when `diff_lines_since_previous` is |
| `review post` | `findings_unchanged_since_first_pass` | how many of this review's findings have no anchored line added or changed since the previous reviewed head or since the pass-1 head; `null` when `findings_on_changed_lines` is, when the pass-1 head is not an ancestor of `head`, and after a Git error in its own ancestry check or diff |
| `review post` | `closing_pass` | `true` when the read that decides reports a closing pass in force (`closing_pass` in `status`), otherwise `false`; also `true` for a pass that reviewed the whole PR because the previous reviewed head is not an ancestor of `head`, whose `diff_lines_since_previous` is `null` |
| `review post` | `deferred` | the number of this review's findings that the same read reports as deferred |
| `review post` | `merge_hold` | `true` when the review carries a merge hold as `status` reads one, a `## Merge hold` section with text; otherwise `false` |
| `review post` | `hold_item` | the item that the hold names first, read from the first line of its text ([Merge hold](#review-measures)): a number from `1` to `6` when the line begins with `Item <n>:` for that number, the word `task` when it begins with `Task:`; `null` when it begins with anything else, another letter case included, and when the review has no hold |
| `review post` | `paths_fixed` | `true` when the PR touches the `fixed` group of the path check ([Path check](#path-check)), otherwise `false`; `null` when the path check failed |
| `review post` | `paths_instructions` | `true` when the PR touches the `instructions` group, otherwise `false`; `null` when the path check failed |
| `review post` | `paths_ci` | `true` when the PR touches the `ci` group, otherwise `false`; `null` when the path check failed |
| `review post` | `paths_configured` | `true` when the PR touches a file that a pattern of `review_before_merge_paths` matches, otherwise `false`; `null` when the configuration has no pattern, and when the path check failed |
| `thread reply` | `disposition` | `fixed`, `rejected`, `evidence`, `decided`, or `needs-human`, as given; otherwise `null` |
| `thread reply` | `verification` | `fixed`, `rejection-accepted`, `evidence-accepted`, `decision-applied`, or `not-fixed`, as given; otherwise `null` |
| `thread reply` | `rejection` | `not-pursued` for `--not-pursued`, `deferred` for `--deferred-to` (the issue number is not recorded), otherwise `null` |
| `decision post` | `kind` | the kind on the Decision record line: `finding`, `task-approval`, `task-amendment`, `continuation`, `budget`, `hold-release`, `answer`, or `closing-pass`; `null` for a standing merge instruction or its withdrawal |
| `decision post` | `merge_instruction` | `record` or `withdraw`, as given; otherwise `null` |
| `decision post` | `recommendation` | `followed`, `changed`, or `none`, as given; `null` for a standing merge instruction or its withdrawal |
| `decision post` | `budget` | the number given to `--budget`, or `null` |
| `decision post` | `task_amended` | `true` when the decision carries a Task amendment, otherwise `false` |
| `decision post` | `reused` | `true` when the run reused an identical Task amendment instead of posting, otherwise `false` |
| `stop post` | `reason` | `budget`, `repeat`, `scope`, `design`, `ambiguity`, or `judgement` |
| `reviewer launch` | `reviewer_kind` | `claude` or `codex`, from `reviewer.kind` |
| `reviewer launch` | `model` | the model named in `reviewer.start_args`, or `null` ([Reviewer configuration](#reviewer-configuration)) |
| `reviewer launch` | `effort` | the reasoning-effort level named in `reviewer.start_args`, or `null` |
| `reviewer launch` | `reviewer_skill` | the first 16 lowercase hexadecimal characters of the SHA-256 digest of the installed `~/.agents/skills/squad-reviewer/SKILL.md`; `null` when that file cannot be read or is not a regular file |

A `decision post` run that reuses an identical Task amendment describes the
amendment as the forge holds it, not the run's own options. `kind` and
`recommendation` come from the amendment's Decision record line, and are
`null` when it has no line that `status` accepts, as for an amendment posted
before that line existed. `budget` comes from its header.

`closing_pass`, `deferred`, `merge_hold`, and `hold_item` come from the
same read as the other keys of a `review post` outcome, so the rules for a
`null` outcome and for best effort apply to them as to the others. The four
`paths_*` keys come instead from the review's two commits and the
configuration the run read, not from the read that decides, and a failed
path check makes only them `null` ([Path check](#path-check)).

### Which read decides a review

`review post` reads the pull request before it publishes, right after it
publishes, and again after it posts the thread roots: the final read. One
read decides the outcome, the latest of the last two that the run reaches:
the final read, or the read right after publishing when the run ends before
the final read, as when a thread root cannot be posted. The outcome
describes the review as that read shows it. When that read fails, or does
not list the review as a tagged review, as `status` would not, the outcome
is `null`: nothing is rebuilt from the read before publishing, which never
decides. A later `--resume` run whose read lists the review records the
outcome.

### Review measures

- **Previous reviewed head.** The `head` of the latest tagged review before
  this one, among the reviews of the read that decides. So a stranded draft
  that the run submitted counts as an earlier review. For `--resume`, it is
  the latest one before the resumed review. `verdict`, `blocking`,
  `optional`, and `pass` describe the review as the read that decides shows
  it, also for `--resume`.
- **Pass-1 head.** The `head` of the first tagged review among the reviews
  of the same read that decides, also for `--resume` (#228). In pass 2 it is
  the previous reviewed head.
- **A review that does not count.** When the read that decides does not
  accept the review as a tagged review, as `status` would not, it has no
  pass and the outcome is `null`. `review post` refuses before any write a
  review that a draft it would submit first makes invalid, so such a run
  records `null` as a refused run (#187).
- **Line counts.** `diff_lines` and `diff_lines_since_previous` sum the
  added and deleted lines of `git diff --numstat` with the rename detection
  that anchor validation uses. A binary file counts `0`.
- **Git settings.** The same two commits give the same measures whatever
  the repository or the user configures for how Git draws a difference.
  The diffs use the `myers` algorithm with the indent heuristic, and show a
  changed submodule as its commit line, whatever `diff.algorithm`,
  `diff.indentHeuristic` and `diff.submodule` say. Settings that change
  what Git compares still apply, as they do to anchor validation:
  attributes and thresholds that make a file binary, rename limits, and
  ignored submodules.
- **Local objects only.** The diffs and the ancestry checks never fetch.
  They run with `GIT_NO_LAZY_FETCH=1` and an empty `GIT_ALLOW_PROTOCOL`,
  which allows no transport. In a partial clone that lacks the file
  contents of the previous reviewed head, the diff therefore fails instead
  of fetching them, and the outcome is `null`. When the pass-1 head differs
  from the previous reviewed head and only its file contents are missing,
  the diff since the pass-1 head fails instead, and only
  `findings_unchanged_since_first_pass` is `null`. A Git older than 2.45
  ignores the first setting and starts its fetch, which the second stops
  before it reaches the remote.
- **Findings on changed lines.** A finding counts when at least one of its
  anchored lines is added or changed on the head side of
  `git diff <previous> <head>`. For a finding with `start_line`, that is any
  line from `start_line` to `line`. A finding whose thread root the read
  that decides lists is counted at that root's anchor, as the forge kept
  it, which can differ from the anchor the run requested; that includes a
  root already published, as on `--resume`. A finding without a listed root
  counts at the anchor the run requested. When a thread root cannot be
  posted, the read right after publishing decides, so a root that the run
  posted after that read counts at its requested anchor too. Context lines
  never count. The diff runs with Git's default
  `diff.suppressBlankEmpty` and `diff.interHunkContext`, whatever the
  repository sets, and only a line feed ends a patch line, so a carriage
  return inside a source line does not split it. A file whose name holds a
  space, or a character that Git quotes, counts like any other, and the
  anchor check names such a file the same way, without the tab Git adds
  after the name (#186). A file whose name is not valid UTF-8 still counts
  toward the line counts, and no finding is counted on it. Anchor
  validation fixes the same two settings and ends a patch line only at a
  line feed too (#186), but it still follows the repository's settings
  for the diff algorithm, the indent heuristic, and the submodule format.
  This separates findings in fix code from findings in code an earlier
  pass could have reviewed.
- **Findings unchanged since the first pass.** A finding counts in
  `findings_unchanged_since_first_pass` when none of its anchored lines is
  added or changed on the head side of `git diff <previous> <head>` or of
  `git diff <pass-1 head> <head>` (#228). Its anchored lines, and the
  anchor it is counted at, are those of `findings_on_changed_lines`, so a
  finding with `start_line` whose `start_line` alone changed is not
  counted. The diff since the pass-1 head is drawn as the other one is,
  under the same Git settings and from local objects only. A finding on a
  file whose name is not valid UTF-8, which `findings_on_changed_lines`
  never counts, counts as unchanged. Of a later pass's findings, those on
  changed lines were found in code a fix wrote, these were in code that the
  first pass reviewed, and the rest were in code that an earlier fix wrote
  and an earlier pass could have reviewed.
- **Closing pass and deferred findings.** `closing_pass` is `true` when the
  read that decides reports a closing pass in force, that is, a
  `closing-pass` decision with no newer `STOPPED` or Task amendment
  (#197). It says which rules the Reviewer was asked to apply, not what it
  reviewed: a pass in a closing pass whose previous reviewed head is not an
  ancestor of `head` reviews the whole PR and still records `true`.
  `deferred` counts this review's findings that the same read reports as
  deferred; they are optional, so `optional` counts them too.
- **Merge hold.** `merge_hold` and `hold_item` describe the review as the
  read that decides shows it, as `verdict` does, also for `--resume`. The
  hold is read as `status` reads the latest review's: the text of its
  `## Merge hold` section, without the blank lines and spaces around it.
  `hold_item` reads only the first line of that text, so a hold that names
  several items records the first. A review body that `review post` does
  not write, such as one with two `## Merge hold` sections, is not covered.
  No text of the hold is stored (#200).
- **Edge cases.** With no earlier tagged review, or a previous reviewed head
  that is not an ancestor of `head`, `diff_lines_since_previous` and
  `findings_on_changed_lines` are `null`. When the previous reviewed head
  equals `head`, both are `0`. `findings_unchanged_since_first_pass` is
  `null` when `findings_on_changed_lines` is, and when the pass-1 head is
  not an ancestor of `head`; otherwise it is a number. A diff between a
  head and itself has no changed line. So in pass 2, whose previous
  reviewed head is the pass-1 head, it is the number of findings less
  `findings_on_changed_lines`; when the previous reviewed head equals
  `head`, it counts the findings on lines unchanged since the pass-1 head;
  and when both heads equal `head`, it is the number of findings. When the
  pass-1 head equals the previous reviewed head or `head`, no second
  ancestry check or diff runs. A Git error in the outcome's own ancestry
  check or diffs, as opposed to a "not an ancestor" answer, makes the
  whole outcome `null`. When the pass-1 head equals the previous reviewed
  head, only those run, so an error in them makes the whole outcome
  `null` there too. A Git error in the separate ancestry check or diff of a
  pass-1 head that differs from both, such as for objects of the pass-1 head
  that the local repository lacks, as in a partial clone, makes only
  `findings_unchanged_since_first_pass` `null`, and the other keys keep
  their values. A failure of the path check does not make the outcome
  `null` either ([Path check](#path-check)). A Ctrl-C makes the whole
  outcome `null` in every case.

### Path check

The path check compares the files that a review's diff touches with three
built-in groups and with the configured patterns of
`review_before_merge_paths` (§6.6 and §9 of the specification, #200). Its
result is recorded in the four `paths_*` keys and nowhere else: no command
prints it or acts on it, and `events report`, which reads the events that
hold it, leaves the four `paths_*` keys out of its rows ([Report](#report)).

- **Its two commits.** The `--base` and `--head` that `review post` ran
  with, the same two that `diff_lines` measures. A `--resume` run computes
  the keys from its own `--base` and `--head`, with the configuration it
  read.
- **Touched files.** The files that `git diff <base> <head>` lists with
  rename detection off: each file that is added, deleted, or changed in
  content, mode, or type. A renamed file is touched at its old path and at
  its new one.
- **Groups.** A PR touches a group when it touches at least one file of it.
  `fixed` holds every file that `**/.gitattributes` matches, every symbolic
  link (mode `120000` at the base or at the head), and every submodule
  pointer (mode `160000` at the base or at the head). `instructions` holds
  the files that `**/AGENTS.md`, `**/AGENTS.override.md`, `**/CLAUDE.md`,
  `**/CLAUDE.local.md`, `**/.claude/**`, `**/.codex/**`, `**/.agents/**`, or
  `**/.mcp.json` match. `ci` holds the files that `.github/workflows/**`,
  `.forgejo/workflows/**`, `.gitea/workflows/**`, `**/action.yml`, or
  `**/action.yaml` match.
- **Matching.** Git does all the matching. A built-in pattern `<p>` is the
  pathspec `:(top,glob,icase)<p>` and a configured one `:(top,glob)<p>`: every
  pattern is read from the top of the repository, and only the built-in
  patterns ignore letter case.
- **Git settings.** The four values are the same whatever the repository,
  the user, or the environment sets for `diff.relative`, also when the
  command runs in a subfolder, for `diff.ignoreSubmodules` and a
  submodule's `ignore` setting, for `diff.renames`, and for the variables
  `GIT_LITERAL_PATHSPECS`, `GIT_GLOB_PATHSPECS`, `GIT_NOGLOB_PATHSPECS`, and
  `GIT_ICASE_PATHSPECS`. Its diffs run on local objects only, as the other
  measures do.
- **A failed path check.** When a Git command of the path check fails or
  cannot be started, the four `paths_*` keys are `null` and the other keys
  keep their values. This is the one case in which only part of an outcome
  is `null`. `paths_fixed` is `null` only then, which tells a failed path
  check from a repository without configured patterns.
- **Best effort beyond this.** The path check is not guarded against a Git
  older than 2.56.1, the version its matching was probed with, a list of
  patterns too long for one command line, or a repository whose objects are
  missing.

### Reviewer configuration

`model` and `effort` are read from `reviewer.start_args` only, never from a
harness configuration file, profile, or environment variable. No other
element of `reviewer.start_args` is ever recorded, because it can hold a
credential.

| `reviewer.kind` | `model` forms | `effort` forms |
| --- | --- | --- |
| `claude` | `--model X`, `--model=X` | `--effort X`, `--effort=X` |
| `codex` | `--model X`, `--model=X`, `-m X`, `-c model=X`, `--config model=X` | `-c model_reasoning_effort=X`, `--config model_reasoning_effort=X` |

- **Quotes.** For a `-c` or `--config` value, one pair of matching single or
  double quotes around the whole value `X` is removed, so `-c model="o3"`
  records `o3`.
- **When the value is `null`:**
  - the arguments name the setting in none of these forms, including another
    spelling such as `--config=model=X`;
  - they name it more than once, even with the same value, or once in one
    of these forms and again in another spelling of `-c` or `--config`;
  - they select a Codex profile (`-p`, `--profile`) or Claude settings
    (`--settings`) and name the setting nowhere else;
  - after quote removal, the value does not match
    `^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,63}$` in full, which keeps an absolute
    or home-relative path, a space, or any longer text out of the store. A
    relative path that starts with a letter or digit, such as
    `models/x.gguf`, matches and is recorded;
  - any argument is not understood
    ([Reviewer arguments](#reviewer-arguments)), which makes both values
    `null`.

### Reviewer arguments

A form counts only where the harness itself would read it as that option.
In `--append-system-prompt --model=X`, Claude Code takes `--model=X` as the
prompt text, so it is never recorded as a model. The arguments are
therefore read once, from left to right, as the harness reads them. Here an
argument looks like an option when it starts with `-` and is not `-` alone.

- **An option takes the arguments its row below says.** What an option
  takes is never read as a setting, whatever it looks like. A value joined
  to a long option with `=`, as in `--settings=X`, is that option's whole
  value. So, for Codex, is a value joined to a short option that takes
  one, other than `-m` and `-c`, as in `-C.`, `-pfast` or `-C=.`, since
  Codex reads it that way.
- **Where a value is due, the harnesses differ.** Claude Code takes the
  next argument whatever it looks like, `--` included. Codex never takes
  one that looks like an option, `--` included: it reads it as an option or
  as the end of the options, and refuses to start, so both values are
  `null`.
- **`--` ends the options.** What follows it is positional, such as a
  prompt, and is never read.
- **Both values are `null` for arguments after which the harness starts
  no session:** a help or version option before `--`, an option that needs
  a value at the end of the arguments, and, for Claude Code, `--handle-uri`
  anywhere, even after `--`. Claude Code looks for `--handle-uri` before it
  reads its options, and then handles the URI that follows instead of
  starting a session. The harnesses' other refusals are not detected, so
  the values named beside them are still recorded. Examples are a value
  outside an option's choices, such as Claude Code's
  `--output-format bogus` or Codex's `-s bogus`, and, for Claude Code, a
  command name such as `mcp` as the first argument after `--`.
- **Both values are `null` when any argument before `--` is not
  understood.** After such an argument, nothing can say which later
  arguments are options and which are values. That is the case for:
  - an option the table lacks, such as one the harness's `--help` does not
    list or one a later version adds;
  - another spelling of an option: a value joined to Codex's `-m` or `-c`
    (`-mX`, `-m=X`) or to any short option of Claude Code (`-nX`), grouped
    short options (`-pc`), or a value joined to an option
    that takes none, other than Claude Code's `--tmux=classic`, which its
    `--help` documents;
  - a positional argument, such as a prompt or a subcommand.

So name the model and the effort level with the forms above, beside options
from this table only. The table lists every option that the `--help` of
Claude Code 2.1.332 and of Codex CLI 0.172.0 prints for the top-level
command. "An optional value" means the next argument, unless it looks like
an option. "One or more values" means the next argument, as for one value,
and then every argument up to the next one that looks like an option.

| `reviewer.kind` | Takes | Options |
| --- | --- | --- |
| `claude` | no value | `--allow-dangerously-skip-permissions`, `--ax-screen-reader`, `--bg`, `--background`, `--bare`, `--brief`, `--chrome`, `-c`, `--continue`, `--dangerously-skip-permissions`, `--desktop`, `--disable-slash-commands`, `--exclude-dynamic-system-prompt-sections`, `--fork-session`, `--forward-subagent-text`, `--ide`, `--include-hook-events`, `--include-partial-messages`, `--no-chrome`, `--no-session-persistence`, `-p`, `--print`, `--replay-user-messages`, `--restricted`, `--safe-mode`, `--strict-mcp-config`, `--tmux`, `--verbose` |
| `claude` | help or version | `-h`, `--help`, `-v`, `--version` |
| `claude` | one value | `--agent`, `--agents`, `--append-system-prompt`, `--autocompact`, `--debug-file`, `--effort`, `--environment`, `--fallback-model`, `--input-format`, `--json-schema`, `--max-budget-usd`, `--model`, `-n`, `--name`, `--output-format`, `--permission-mode`, `--permission-prompts`, `--plugin-dir`, `--plugin-url`, `--remote-control-session-name-prefix`, `--session-id`, `--setting-sources`, `--settings`, `--system-prompt`, `--system-prompt-snapshot` |
| `claude` | an optional value | `--cloud`, `-d`, `--debug`, `--from-pr`, `--prompt-suggestions`, `--remote-control`, `-r`, `--resume`, `--teleport`, `-w`, `--worktree` |
| `claude` | one or more values | `--add-dir`, `--allowedTools`, `--allowed-tools`, `--betas`, `--disallowedTools`, `--disallowed-tools`, `--file`, `--mcp-config`, `--tools` |
| `codex` | no value | `--strict-config`, `--oss`, `--approve-for-me`, `--dangerously-bypass-approvals-and-sandbox`, `--dangerously-bypass-hook-trust`, `--worktree`, `--search`, `--no-alt-screen`, `--no-daemon` |
| `codex` | help or version | `-h`, `--help`, `-V`, `--version` |
| `codex` | one value | `-c`, `--config`, `--enable`, `--disable`, `--remote`, `--remote-auth-token-env`, `-m`, `--model`, `--local-provider`, `-p`, `--profile`, `-s`, `--sandbox`, `-C`, `--cd`, `--add-dir`, `-a`, `--ask-for-approval` |
| `codex` | one or more values | `-i`, `--image` |

## Reading the events

`events report` applies the rules below that count each write once and
attach a pass to its Reviewer launch ([Report](#report)).

- **Versions.** A version 1 event has no `outcome` key, a version 2
  `review post` outcome has no `closing_pass` or `deferred` key, and a
  version 3 one has none of the six keys that version 4 adds, and a
  version 4 one has no `findings_unchanged_since_first_pass`. A
  `thread reply` outcome before version 6 never holds `evidence`, `decided`,
  `evidence-accepted`, or `decision-applied`. One month's file can hold
  events of every version up to 6, because the version changes with the
  installed CLI. Older events are not rewritten.
- **Closing passes.** To see what a closing pass changes, take the passes to
  approval after a `stop post` event whose `reason` is `budget`, split by the
  `kind` of the first `decision post` event for the same PR that comes after
  it and before the next `stop post` event and whose `kind` is
  `continuation` or `closing-pass`, and the `deferred` counts of the reviews
  after it. A decision on a finding may come between the two. A budget stop
  with no such event belongs to neither group: one that a Task amendment or
  a decision written on the forge lifted, one that a decision on a finding
  lifted before #214, and one that was never continued.
- **Holds and paths.** To see how a list of paths and the agents' holds
  agree, compare `merge_hold` and `hold_item` with the `paths_*` keys of
  the same reviews, one group at a time, and leave out a group that fits a
  repository badly. Read the figures with these limits:
  - They exist only for reviews posted with a CLI of schema version 4 or
    later on that machine. A PR merged outside the loop has no review event.
  - The built-in groups follow from the event's `tool_version`. A change of
    `review_before_merge_paths` is not recorded, so `paths_configured`
    values before and after it are not comparable, and the store cannot say
    when it changed.
  - No agent is told the result, but the configured patterns are in
    `.agent-squad/config.json`, the groups are in the specification, and an
    agent can see a PR's changed files itself. The figures show how the
    lists and the holds agree, not what the agents would have done without
    knowing of the lists.
  - A match is not an item of the review-before-merge rule. A list matches
    a PR that only rewords a listed file, which the rule excludes, and sees
    no item that has no path.
  - `hold_item` is the first item only; a hold can name several.
  - For the `instructions` group the agreement of paths and holds says less
    about what a Reviewer would have decided unprompted, because the
    Reviewer skill names these files (#202).
  - A review of a PR with a deferred finding not verified as fixed must
    carry a hold (#197). Such a hold is not the Reviewer's judgement of the
    rule. `closing_pass` and `deferred` mark the reviews of a closing pass
    and those that defer a finding themselves, not every later review of
    such a PR.
  - The patterns of the `instructions` and `ci` groups come from the
    documentation and source named in §19 of the specification, not from a
    trial. A file that a harness or forge reads under another name is not
    covered.
  - A configured pattern that matches nothing, such as one with braces or a
    mistyped folder, records `false` for every PR without a message. Only
    a leading `/` or `./` is refused.
  - A CLI older than schema version 4 refuses a configuration that has
    `review_before_merge_paths`, as it refuses any field it does not know,
    so while machines that share such a configuration run different
    versions, the older ones post no review and record no outcome for it.
- **Counting each write once.** Count each review once by `project`, `pr`, and
  `outcome.pass`: a `--resume` run repeats the pass of the run that published
  it. A published review whose run recorded `outcome: null` is not counted
  this way until a `--resume` run records an outcome for it. Count each
  decision once by skipping events whose `outcome.reused` is `true`. A Task
  amendment whose run recorded `outcome: null`, and that a rerun then
  reused, is counted zero times this way. Of a review recorded more than
  once, `events report` takes the earliest event.
- **Best effort.** An outcome describes a write as the command saw it: the
  forge's or Herdr's answer, and for `review post` the read that decides.
  It is not guarded against a forge or Herdr whose answer contradicts the
  request or its own later reads, a read that lags behind a write beyond
  the `null` of [Which read decides a review](#which-read-decides-a-review),
  a record that someone else changes while the command runs, or a Git error
  inside the command's own reads. In those cases an outcome may be `null`,
  or describe the write imperfectly. The forge stays the record.
- **Passes.** A pass's `review post` or `stop post` event belongs to the
  latest `reviewer launch` event with an outcome for the same `project` and
  `pr` before it. A launch refused or failed before Herdr started the
  Reviewer has `outcome: null` and starts no pass.
  Pass duration and loop time follow from the `time` of the `reviewer
  launch`, `review post`, and `handoff` events of the same PR.
- **Reviewer rules.** To match a `reviewer_skill` value to a commit of this
  repository, hash `src/magi_squad/skills/squad-reviewer/SKILL.md` at that
  commit, or `src/agent_squad/skills/squad-reviewer/SKILL.md` at a commit from
  before the project's new name (#245):

  ```bash
  git show <commit>:src/magi_squad/skills/squad-reviewer/SKILL.md \
    | shasum -a 256 | cut -c1-16
  ```

## Report

`magi-squad events report [--all-projects] [--since <date>] [--until <date>] [--json]`
is the one command that reads the store
([#198](https://github.com/MagiLand/magi-squad/issues/198)). It prints
review-loop figures: one row per recorded pull request and one set of totals.
It takes no `--as`, `--pr`, or `--issue`. Neither skill runs it: the
Developer does, or an agent the Developer asks. Its figures describe how the
tool is used; they are neither loop state nor forge evidence, and nothing in
the loop reads them.

### Scope

- Without `--all-projects`, the command loads the configuration as the
  repository commands do, and fails as they do outside an initialized
  repository (exit `1`). It reports only the events whose `project` is the
  configured repository's [project identifier](#project-identifier).
- With `--all-projects`, it reads no configuration, runs in any directory,
  and reports the events of every project.
- `<date>` is a calendar date written `YYYY-MM-DD`, read as UTC. `--since`
  keeps the events whose `time` is at or after the start of that day, and
  `--until` those before the start of that day, so one date given to both
  options in two runs splits the store in two, with no event in both. Any
  other value is a usage error (exit `2`). A `--since` that is not earlier
  than the `--until` selects nothing.
- The command reads only the store. It makes no forge or Herdr call and
  creates, changes, and deletes nothing; its own event is appended after
  the report is printed, as every run's is, and is not counted by that run.
  With `AGENT_SQUAD_EVENTS=off` it still reads and prints, and its run is
  not recorded. It exits `0` also when the store is missing or the scope
  selects nothing.

### Reading the store

- The store's directory is the one the recorder writes to
  ([Location](#location)). The report reads every entry of it named
  `events-<YYYY>-<MM>.jsonl`, with four and two digits, in ascending order
  of name, and no other entry.
- A missing state directory, a missing `agent-squad` or `events` directory,
  and an `events` directory without such an entry are an empty store, which
  prints zero counts.
- When the store exists and cannot be read as the recorder writes it, the
  command ends with exit `1` and an `error:` line that names the path, and
  prints nothing on standard output: a symbolic link at the `agent-squad` or
  `events` directory or at an event file, an event file that is not a
  regular file, or a read that the system refuses. A FIFO at an event file
  does not block the command.
- A line ends at a line feed, and an empty line is ignored. A line is an
  event when it is UTF-8 text that parses as JSON, without the `NaN` and
  `Infinity` that JSON lacks, into an object whose `time` is a string. Every
  other line is skipped and counted in `store.skipped_lines`, including text
  after the last line feed of a file, which another process may not have
  finished writing.
- Events are ordered by `time`, compared as text. Events with the same `time`
  keep the order of their files and of their lines.

### What is counted

- The scope is applied first. An event outside the scope does not exist for
  anything below: it is not counted, a pass is not joined to it, and it does
  not complete a pull request.
- A counted event is an event in scope whose `group` and `command` name
  `review post`, `thread reply`, `decision post`, `stop post`, or
  `reviewer launch`, and that has an `outcome` other than `null`. No other
  event is counted, including every version 1 event, which has no `outcome`
  key. An outcome is read by the keys documented above, whatever the event's
  `schema_version`, except that a `review post` outcome without
  `findings_unchanged_since_first_pass`, as every outcome recorded before
  version 5 is, counts as not measured for that key ([The
  object](#the-object)).
- **Reviews.** A review is counted once per `project`, `pr`, and
  `outcome.pass`: the earliest counted `review post` event with those three
  values is the review, and later ones, such as a `--resume` run, are
  ignored.
- **The Reviewer of a review** is the `outcome` of the latest counted
  `reviewer launch` event with the same `project` and `pr` that comes before
  the review's event, or `null` when there is none.
- **Decisions.** A counted `decision post` event whose `outcome.reused` is
  `true` is ignored.
- **Replies and stops.** Each counted `thread reply` and `stop post` event
  counts once. These are replies, not findings: a finding that is answered
  twice counts twice.
- **Words.** For `disposition`, `verification`, `rejection`, `kind`,
  `recommendation`, `merge_instruction`, and `reason`, each string found
  under the key is counted under that string, and `null` is not counted. A
  word is not compared with the CLI's lists, so a word that a later version
  adds is counted without a change to the report.

### The object

The object has exactly these keys, in this order:

| Key | Value |
| --- | --- |
| `store` | `files`, the number of event files read; `events`, the number of lines read as events in those files, before the scope is applied; and `skipped_lines` |
| `scope` | `project`, the project identifier, or `null` with `--all-projects`; `since` and `until`, each the date as given or `null` |
| `pull_requests` | the rows, below |
| `totals` | the totals, below |

`pull_requests` holds one row for each `project` and `pr` that a counted
review, reply, stop, or decision that is not reused names, in ascending
order of `project`, then of `pr`. A Reviewer launch alone names no row. Each
row has exactly these keys, in this order:

| Key | Value |
| --- | --- |
| `project` | the project identifier |
| `pr` | the pull request number |
| `complete` | `true` when the passes of the row's reviews are exactly 1 to n, with n at least 1; otherwise `false` |
| `approved` | `true` when the `verdict` of the review with the highest pass is `approved`; otherwise `false` |
| `passes` | the highest pass among the row's reviews, or `null` without a review |
| `first_approval` | the lowest pass whose `verdict` is `approved`, or `null` |
| `reviews` | the row's reviews in ascending order of pass, each an object with `time` and `tool_version` from the review's event, `reviewer` (above), and `outcome`, the stored outcome object unchanged, including a key that a later schema version adds, except that the four `paths_*` keys are left out |
| `replies` | `count`, the number of the row's replies, and `disposition`, `verification`, and `rejection`, each an object that gives the count per word |
| `decisions` | `count`, the number of the row's decisions that are not reused, and `kind`, `recommendation`, and `merge_instruction`, each an object that gives the count per word |
| `stops` | `count`, and `reason`, an object that gives the count per word |

A row without a review has `complete: false`, `approved: false`, and an
empty `reviews` list. In an object that gives counts per word, the words are
in ascending order, and a word that was not found is absent. A row does not
show the result of the [path check](#path-check): the store keeps the four
`paths_*` keys, and the report leaves them out. A key that a later change
adds to the path check appears in the rows until its own issue decides
otherwise.

`totals` has exactly these keys, in this order:

- `pull_requests`, an object with:
  - `recorded`: the number of rows;
  - `complete`: the rows with `complete: true`;
  - `approved`: the rows with both `complete: true` and `approved: true`.
    The next three keys describe these rows only;
  - `passes`: an object that gives, per value of `passes` written as a
    decimal string, the number of those rows, in ascending order of the
    number;
  - `mean_passes`: the mean of `passes` over those rows, as a JSON number,
    or `null` when there is none. The exact mean is rounded to two decimal
    places, half to even: 13 passes over 8 rows give `1.62`, and 173 over
    40 give `4.32`;
  - `approved_before_last_pass`: the number of those rows whose
    `first_approval` is lower than `passes`.
- `reviews`, an object over the reviews of every row, complete or not, with:
  - `first_pass`: `reviews`, `blocking`, and `optional`, which are the
    number of reviews with pass 1 and the sums of their `blocking` and
    `optional`;
  - `later_passes`: the same three keys for the reviews with a pass above 1,
    then `measured_reviews`, `measured_findings`, and
    `findings_on_changed_lines`. A review is measured when its
    `findings_on_changed_lines` is not `null`. The three keys give the
    number of measured reviews, the sum of their `blocking` and `optional`,
    and the sum of their `findings_on_changed_lines`. Then come
    `first_pass_measured_reviews`, `first_pass_measured_findings`,
    `first_pass_measured_on_changed_lines`, and
    `findings_unchanged_since_first_pass` (#228): the number of these
    reviews whose `findings_unchanged_since_first_pass` is a number, the sum
    of their `blocking` and `optional`, the sum of their
    `findings_on_changed_lines`, and the sum of their
    `findings_unchanged_since_first_pass`. A review whose outcome lacks the
    key, as every outcome recorded before version 5 does, is not measured
    for these four and may still be measured for the three before them. Over
    the reviews measured for the new key, the findings on lines changed
    since the pass-1 head and not since the previous reviewed head are
    `first_pass_measured_findings` less the other two sums. No event is
    filled in afterwards.
- `replies`, `decisions`, and `stops`: the same keys as in a row, each the
  sum over the rows.

The object holds no path, name, title, or other text beyond what events
hold. A pull request counts as approved from its last recorded pass: the
store does not record whether it merged.

### Output

With `--json`, the command prints the object as one line. Without it, it
prints these four lines and then the same object indented by two spaces:

```text
Pull requests: <recorded> recorded, <complete> complete, <approved> approved.
Approved by pass 1: <a> of <approved>. By pass 2: <b> of <approved>.
Five or more passes: <c> of <approved>. Mean: <mean> passes.
Later passes: reviews <reviews>, findings <findings>; on lines changed since the previous reviewed head: <changed> of <measured> measured; unchanged since the first pass: <unchanged> of <first-measured> measured.
```

`<a>`, `<b>`, and `<c>` are the numbers of approved rows of
`totals.pull_requests` whose `passes` is 1, at most 2, and at least 5.
`<mean>` is `mean_passes` with two decimal places, such as `3.00`; when it is
`null`, the third line ends `Mean: none.` instead. `<reviews>` is the
`reviews` of `later_passes`, `<findings>` the sum of its `blocking` and
`optional`, `<changed>` its `findings_on_changed_lines`, `<measured>` its
`measured_findings`, `<unchanged>` its `findings_unchanged_since_first_pass`,
and `<first-measured>` its `first_pass_measured_findings`. The words do not
change with the numbers.

### Publishing figures

A row names a pull request by its number under its repository's project
identifier, and anyone who knows a repository's forge, owner, and name can
compute that identifier. So before figures of a repository that is not
public leave the machine, for example in an issue of another repository,
reduce them to totals.

### Best effort

The CLI is the only writer of the store. The checks named above are the only
ones the report makes on what the store holds. For an event that passes them
and whose keys or values are still not those documented here, for a store
that changes while it is read, and for a clock that moved backwards between
two runs, what the report prints, and whether it ends with an error instead,
is not specified. As for the outcomes themselves, the figures serve
statistics, and nothing reads them as authority.

## Rules

- `events report` is the only command that reads the store, and it reads it
  for reporting only ([Report](#report)). Nothing in the store is ever
  authority for any decision. Loop state is derived from the PR, Git, and
  Herdr alone (§3.2 of the specification), and the forge remains the record
  of reviews, decisions, and stops.
- A store that cannot be written, for any reason, changes neither the exit
  code nor the output of the command; the event is lost.
- An outcome never changes a command. Computing it makes no forge or Herdr
  call beyond the command's own, and no fetch from a remote: it runs only
  read-only `git` commands (`diff` and `merge-base`) on local objects. Any
  error while computing it, such as a failing `git diff`, records
  `outcome: null` and leaves the exit code, standard output, and standard
  error unchanged. There are two exceptions: a failed path check makes only
  the four `paths_*` keys `null` ([Path check](#path-check)), and a Git
  error in the separate ancestry check or diff of the pass-1 head makes
  only `findings_unchanged_since_first_pass` `null`
  ([Review measures](#review-measures)). A Ctrl-C while the outcome is
  computed, the path check and the pass-1 measure included, makes the whole
  outcome `null` and leaves the command unchanged in the same way, and a
  Ctrl-C while the event is written can lose the event instead: either way
  the command has already finished. Recording never writes to or flushes
  standard output or standard error, so waiting for a slow reader of the
  output, and a Ctrl-C during that wait, come after recording, as they
  would with recording off. Computing the outcome can therefore delay, by
  the time its `git` commands take, output the command left buffered, such
  as output to a pipe, and the traceback Python prints when a Ctrl-C ends
  the command. With `AGENT_SQUAD_EVENTS=off`, no outcome is computed: no
  extra `git` process runs and the skill file is not read.
- `doctor` reports the store's path in an `event store` row: `pass` when it
  is writable, a warning when it is not (never a failure), or `pass` naming
  `AGENT_SQUAD_EVENTS=off` when recording is disabled. The check creates the
  directories and the month's file, as the run's own event would.
- Nothing is sent anywhere. Copying events between machines and a readable
  project alias are later work.

## Tests

The automated suite never writes to a user's store. `tests/__init__.py` sets
`AGENT_SQUAD_EVENTS=off` for in-process calls, and the forge fixtures run
the CLI with `XDG_STATE_HOME` inside their temporary directory. Only the
tests of this feature point the store at a temporary directory of their own.
The report's tests read stores that they write in temporary directories.
