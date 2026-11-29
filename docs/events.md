# Event Store

Every run of the `agent-squad` command appends one event to a file in the
user's state directory. The events let agents measure how the tool is used
across every repository it runs in: how often commands fail or are refused,
how long they take, and how often a loop stops or a merge leaves cleanup
incomplete. Humans read what those agents write, not the files.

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
account name, finding ID, or commit ID is stored, and no path or branch of
the repository. No content of a client repository leaves that repository
through this file.

This is schema version 2. Version 1, introduced by
[#148](https://github.com/MagiLand/agent-squad/issues/148), recorded CLI runs
only; version 2 adds `outcome`
([#184](https://github.com/MagiLand/agent-squad/issues/184)). An outcome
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
| `schema_version` | `2` |
| `id` | a random version 4 UUID in its lowercase hyphenated form |
| `time` | UTC time at the end of the run, `YYYY-MM-DDTHH:MM:SS.mmmZ` |
| `tool_version` | the package version, such as `0.7.0` |
| `project` | 16 lowercase hexadecimal characters identifying the configured repository (below); `null` when the run read no configuration |
| `forge` | `github` or `forgejo` from the configuration the run read; `null` when it read none |
| `group` | the command group, one of `init`, `doctor`, `issue`, `skill`, `pr`, `review`, `thread`, `decision`, `stop`, `status`, `review-worktree`, `reviewer`, `handoff`; `null` for a usage error whose first argument is not one of them |
| `command` | the subcommand within `group` as the CLI defines it, such as `merge` for `pr merge`; `null` for `init`, `doctor`, and `status`, which have none, and for a usage error whose second argument is not one |
| `role` | the value given to `--as`, `implementer` or `reviewer`; `null` when `--as` was not given. The role a read command derives by default is not recorded |
| `pr` | the number given to `--pr`, or `null` |
| `issue` | the number given to `--issue`, or `null`. Other numeric options, such as `--from-issue`, are not recorded |
| `exit_code` | the process exit code (§10.1 of the specification) |
| `duration_ms` | wall time in whole milliseconds from the start of the CLI's entry point to the end of the run; Python start-up, module imports, and computing the outcome, which follows the run, are not included |
| `outcome` | an object describing what the run's write did ([Outcomes](#outcomes)); `null` for every other run |

The command names are those of the specification's
[command table](agent-squad-spec.md#102-command-table).

### Project identifier

`project` is the first 16 hexadecimal characters of the SHA-256 digest of
four configured values joined by newlines and encoded as UTF-8: `forge.kind`,
`forge.base_url` (the empty string when the configuration has none, as for
GitHub), `forge.owner`, and `forge.repo`, exactly as written in
`.agent-squad/config.json`. Letter case is kept, so one repository configured
with different letter case yields two identifiers. For example:

```bash
printf 'github\n\nMagiLand\nagent-squad' | shasum -a 256 | cut -c1-16
# bd476f319d518727
```

The configuration is the one the run read. `init` records the configuration
it wrote or found; `skill install` and a usage error read none.

## Outcomes

Five commands record an outcome. Each records it when its write happened,
whatever the exit code, so a run that writes and then fails still describes
its write:

- `review post`: when the run published the review, or found it with
  `--resume`, and the read that decides confirms it
  ([Which read decides a review](#which-read-decides-a-review)). This
  includes a run that published the review and then could not post a thread
  root (exit code `1`), which the read right after publishing then confirms.
  A `--resume` run that the forge refuses over a pending draft (exit code
  `4`) records none.
- `thread reply`: when the reply was posted.
- `decision post`: when the decision was posted, or an identical Task
  amendment was reused. This includes a run that posted the decision and then
  could not mirror the Task (exit code `3`).
- `stop post`: when the `STOPPED` comment was posted.
- `reviewer launch`: when Herdr started the Reviewer. This includes a run that
  leaves a blocked Reviewer, or one Herdr reports not ready, for
  `reviewer adopt` (exit code `3`), and one whose start answer names the
  requested Reviewer in a state this version does not know (exit code `1`).

A refused run (exit code `4`), a usage error, and a run that fails before its
write have `outcome: null`, and so does every other command. A review is
confirmed by what the run reads after publishing it
([Which read decides a review](#which-read-decides-a-review)). Every other
write counts as happened once the forge's answer to it shows the requested
write, even when reading it back then fails for any reason (exit code `1`),
or is interrupted with Ctrl-C (exit code `130`), as Forgejo's reply
read-back can be. A Git error in the token check before that read fails it,
and so does an answer to it that is not a list of comments, such as a
gateway's message. A read-back that completes decides instead of the
answer. The answer, or that read-back, shows a reply when it names the
acting account, the text the run sent, and the finding's thread: on GitHub
its root, and on Forgejo, which groups a thread by the root's review, path,
and position, all three.

A run whose write cannot be confirmed has `outcome: null`: one interrupted
before the forge answered, and one whose answer or read-back shows
something else, such as a reply in another thread, or a Reviewer start
whose answer holds no agent object or names another name, agent,
directory, workspace, pane, or terminal than those requested. Its exit code
and output stay what they would otherwise be.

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
| `thread reply` | `disposition` | `fixed`, `rejected`, or `needs-human`, as given; otherwise `null` |
| `thread reply` | `verification` | `fixed`, `rejection-accepted`, or `not-fixed`, as given; otherwise `null` |
| `thread reply` | `rejection` | `not-pursued` for `--not-pursued`, `deferred` for `--deferred-to` (the issue number is not recorded), otherwise `null` |
| `decision post` | `kind` | the kind on the Decision record line: `finding`, `task-approval`, `task-amendment`, `continuation`, `budget`, `hold-release`, or `answer`; `null` for a standing merge instruction or its withdrawal |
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

### Which read decides a review

`review post` reads the pull request before it publishes, right after it
publishes, and again after it posts the thread roots: the final read. One
read decides the outcome, the latest of the last two that the run reaches:
the final read, or the read right after publishing when the run ends before
the final read, as when a thread root cannot be posted. The read before
publishing never decides. The outcome has values only when the read that
decides agrees with every write of the run:

- The forge's answer to the publication shows the requested state, not a
  draft (`PENDING`), the reviewed head, the acting account, the text the
  run sent, and a new review, not one the run read before publishing. The
  read lists that review with the ID, state, head, account, and text the
  answer showed.
- For each stranded draft that the run submitted before publishing, the
  forge's answer to the submission names that draft and shows it
  submitted, and the read lists the draft as that answer showed it.
- Every ancestry check of that read answered ([Edge cases](#review-measures)).

Otherwise the outcome is `null`, and nothing is rebuilt from the read before
publishing or from the forge's answers alone. That includes:

- a read that decides and fails, such as a final read that fails after the
  roots were posted;
- a read that lags behind the writes, which does not list a review yet or
  still shows a submitted draft as a draft: it cannot tell a lagging read
  from a write the forge did not keep;
- a read that shows a review otherwise than the forge answered it, such as
  another state or text under the same ID;
- an answer that shows another review, such as one GitHub or Forgejo kept
  as a draft;
- a run that reads nothing after publishing, as when Forgejo's read-back of
  the review fails, fails in its token check, is interrupted, or shows
  something else, such as a draft or a review request in the review's
  place.

A later `--resume` run whose read agrees records the outcome. For
`--resume`, the read that decides must list the resumed review as a tagged
review.

### Review measures

- **Previous reviewed head.** The `head` of the latest tagged review before
  this one, among the reviews of the read that decides. So a stranded draft
  that the run submitted counts as an earlier review. For `--resume`, it is
  the latest one before the resumed review. For `--resume`, `blocking`,
  `optional`, and `pass` also describe the resumed review.
- **A review that does not count.** When the read that decides does not
  accept the review as a tagged review, as `status` would not, it has no
  pass and the outcome is `null`, as for an approval with an unsettled
  blocking finding from a draft the run submitted first.
- **Line counts.** `diff_lines` and `diff_lines_since_previous` sum the
  added and deleted lines of `git diff --numstat` with the rename detection
  that anchor validation uses. A binary file counts `0`.
- **Git settings.** The same two commits give the same measures whatever
  the repository or the user configures for how Git draws a difference.
  Both diffs use the `myers` algorithm with the indent heuristic, and show a
  changed submodule as its commit line, whatever `diff.algorithm`,
  `diff.indentHeuristic` and `diff.submodule` say. Settings that change
  what Git compares still apply, as they do to anchor validation:
  attributes and thresholds that make a file binary, rename limits, and
  ignored submodules.
- **Local objects only.** The diffs and the ancestry check never fetch.
  They run with `GIT_NO_LAZY_FETCH=1` and an empty `GIT_ALLOW_PROTOCOL`,
  which allows no transport. In a partial clone that lacks the file
  contents of the previous reviewed head, the diff therefore fails instead
  of fetching them, and the outcome is `null`. A Git older than 2.45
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
  space, or a character that Git quotes, counts like any other. A file
  whose name is not valid UTF-8 still counts toward the line counts, and no
  finding is counted on it. Anchor validation keeps the repository's diff
  settings. This separates findings in fix code from findings in code an
  earlier pass could have reviewed.
- **Edge cases.** With no earlier tagged review, or a previous reviewed head
  that is not an ancestor of `head`, `diff_lines_since_previous` and
  `findings_on_changed_lines` are `null`. When the previous reviewed head
  equals `head`, both are `0`. A Git error, as opposed to a "not an
  ancestor" answer, makes the whole outcome `null`. That includes the
  ancestry checks of the reviews in the read that decides, where a review
  that a failed check leaves out would otherwise change `pass`. The
  command's own reads still leave that review out, as `status` does. An
  error in a read that does not decide changes nothing. The checks of a
  `fixed` disposition's SHA decide only whether that disposition stands,
  never which reviews count, so Git exiting with an error in one, as for a
  SHA that no local object holds, changes nothing. Git that cannot start or
  times out there changes the read as it changes `status`: the read fails,
  or it leaves out the approval the check was for. In the read that
  decides, either gives `null`.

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
  value.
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
  - another spelling of an option: a value joined to a short option (`-mX`,
    `-m=X`), grouped short options (`-pc`), or a value joined to an option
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

- **Versions.** A version 1 event has no `outcome` key. One month's file can
  hold both versions, because the version changes with the installed CLI.
- **Counting each write once.** Count each review once by `project`, `pr`, and
  `outcome.pass`: a `--resume` run repeats the pass of the run that published
  it. A published review whose run recorded `outcome: null` is not counted
  this way until a `--resume` run records an outcome for it. Count each
  decision once by skipping events whose `outcome.reused` is `true`. A Task
  amendment that one run posted without confirming it, which records
  `outcome: null`, and that a rerun then reused is counted zero times this
  way.
- **Passes.** A pass's `review post` or `stop post` event belongs to the
  latest `reviewer launch` event with an outcome for the same `project` and
  `pr` before it. A launch refused or failed before Herdr started the
  Reviewer has `outcome: null` and starts no pass. A launch whose start
  answer holds no agent object, or names another name, agent, directory,
  workspace, pane, or terminal than those requested, has `outcome: null`
  too, although Herdr may have started a Reviewer. If a `reviewer adopt`
  takes that Reviewer over, this rule counts its review under the latest
  earlier launch with an outcome, or under none; to keep that pass
  separate, start it at the `reviewer adopt` event instead.
  Pass duration and loop time follow from the `time` of the `reviewer
  launch`, `review post`, and `handoff` events of the same PR.
- **Reviewer rules.** To match a `reviewer_skill` value to a commit of this
  repository, hash `src/agent_squad/skills/squad-reviewer/SKILL.md` at that
  commit:

  ```bash
  git show <commit>:src/agent_squad/skills/squad-reviewer/SKILL.md \
    | shasum -a 256 | cut -c1-16
  ```

## Rules

- No command reads the store, and nothing in it is ever authority for any
  decision. Loop state is derived from the PR, Git, and Herdr alone (§3.2 of
  the specification), and the forge remains the record of reviews,
  decisions, and stops.
- A store that cannot be written, for any reason, changes neither the exit
  code nor the output of the command; the event is lost.
- An outcome never changes a command. Computing it makes no forge or Herdr
  call beyond the command's own, and no fetch from a remote: it runs only
  read-only `git` commands (`diff` and `merge-base`) on local objects. Any
  error while computing it, such as a failing `git diff`, records
  `outcome: null` and leaves the exit code, standard output, and standard
  error unchanged. So does a Ctrl-C while it is computed, and a Ctrl-C
  while the event is written can lose the event instead: either way the
  command has already finished. Recording never writes to or flushes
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
- Nothing is sent anywhere. Copying events between machines, a report
  command, and a readable project alias are later work.

## Tests

The automated suite never writes to a user's store. `tests/__init__.py` sets
`AGENT_SQUAD_EVENTS=off` for in-process calls, and the forge fixtures run
the CLI with `XDG_STATE_HOME` inside their temporary directory. Only the
tests of this feature point the store at a temporary directory of their own.
