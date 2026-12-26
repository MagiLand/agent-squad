# Magi Squad

Independent review for coding agents.

Magi Squad coordinates an Implementer and an independent Reviewer through
Herdr. The forge pull request carries the Task, reviews, findings, dispositions,
Developer decisions, and approval. Each review identifies an exact commit and
runs in a fresh detached worktree, which holds the base's copy of each
instruction file that the PR changes, such as `AGENTS.md` or a file below
`.claude/`. Starting an issue authorizes routine work through merge; higher-risk PRs wait
for the Developer's review before merging.

The long-term goal of Magi Squad is to reliably achieve a high degree of
automation in software development. "Reliably" governs the order of work: a
step is automated only once an independent check exists for what that step
produces, and the Developer keeps authority over requirements, risk, and
release.

The implementation follows the [Magi Squad specification](docs/magi-squad-spec.md)
for GitHub and Forgejo, with separate Implementer and Reviewer accounts. The
package version is `0.10.0`; the protocol tag remains `AGENT_SQUAD/0.5.0`.
Release readiness depends on the recorded checks and human-operated trials.
See [workflow verification](docs/workflow-verification.md) for deterministic
coverage and the recorded live-trial evidence.

## Install and prepare a repository

Requirements: Python 3.11 or later, Git, Herdr, Codex CLI,
Claude Code, and the installed `code-review` skill. Both agent integrations in
Herdr must be current. GitHub repositories also require GitHub CLI (`gh`).
On GitHub, authenticate `gh` as two different GitHub accounts, one for the
Implementer and one for the Reviewer; the Reviewer account needs write
permission on the consuming repository.
The Python package has no runtime dependencies outside the standard library.

Codex Reviewer delivery after startup is [verified on Herdr client and server
0.9.3 with Codex CLI 0.159.2](docs/verification/2026-09-30-issue-100.md).
Check the running server with `herdr status server`: updating the client does
not replace a running server. Resolve first-launch folder trust as a person
before expecting unattended reviews. This evidence does not establish a
minimum Herdr version, and `doctor` does not enforce a version cutoff.

Install from this checkout into your Python environment:

```bash
python -m pip install .
magi-squad --version
magi-squad skill install
```

The version is `0.10.0`. Skill installation copies the two role skills into
`~/.agents/skills` for Codex and links them from `~/.claude/skills` for Claude
Code. `--codex` selects the copies only; `--claude` selects the links only.
An existing differing file or link is refused. Inspect the difference before
using `--force` to replace it. Installation does not install `code-review`.

Start your interactive Implementer inside Herdr in the consuming repository's
primary checkout. Its live agent name must match `implementer.agent_name`
(default `implementer`) and its kind must match `implementer.kind`.
Start it with `herdr agent start`, which gives it that name: a name given with
`herdr agent rename` to an agent you launched by hand is cleared when the agent
begins a new session (`/new`), while an agent started with `agent start` keeps
its name.

Open a shell pane in the primary checkout; its shell holds the pane ID in
`$HERDR_PANE_ID`. Herdr starts an agent only in a pane whose shell is at its
prompt, so run the command from another shell, substituting the configured name,
the kind (`codex` or `claude`), and that pane ID:

```bash
herdr agent start implementer --kind codex --pane <pane-id>
```

Native agent arguments go after `--`. To start the agent from its own pane,
detach the start call. For example, this optional zsh helper starts the agent
in the calling pane, passes any further arguments to the agent after `--`, and
detaches the start call with its output in a log file:

```zsh
hagent() {
  local name="$1"
  local kind="$2"
  shift 2
  herdr agent start "$name" \
    --kind "$kind" \
    --pane "$HERDR_PANE_ID" \
    -- "$@" \
    >/tmp/herdr-agent-start-"$name".log 2>&1 &!
}
```

Running `hagent implementer codex` in that pane starts the default
Implementer there.

Several Implementers can work in one repository at the same time, each on its
own issues, branches, and pull requests. In `.agent-squad/config.json`, which
`magi-squad init` below creates, replace `implementer.agent_name` with the list
`implementer.agent_names`; give exactly one of the two fields:

```json
"implementer": {
  "agent_names": ["implementer-a", "implementer-b"],
  "kind": "codex",
  "forge_account": "<login>"
}
```

All of them have the same kind and share the one Implementer account. Start
each one in its own pane of the same Herdr session, with the command above and
its own name. A name is permanent; begin a new agent session (`/new`) in the
pane for each issue. The Implementer whose name is recorded for an issue is
its owner: requests for a review name the owner, and results go to it. When you add
a name, an issue keeps the owner in its record as long as that name stays
configured. An issue without a recorded owner, such as one that was started
before v1.0.0, needs `magi-squad issue reassign`: tell an Implementer to run it.

Herdr can run several named sessions. Magi Squad finds the one running
session in which at least one agent has a configured name and the kind and
works inside this repository, and sends every Herdr call there, whatever
session the calling process inherited. Commands that need Herdr refuse when no
session or more than one matches, so keep all Implementers of a repository in
one session; `doctor` names the session it found, its “Herdr Implementer
session” row warns when no running session holds one of the names, and it has
one “Implementer identity” row for each name.

Then initialize, substituting the two account names:

```bash
magi-squad init --implementer-account <login> --reviewer-account <different-login>
magi-squad doctor
magi-squad doctor --live-reviewer
```

`init` derives the repository and default branch from `origin`, creates
schema 2 configuration at `.agent-squad/config.json`, and adds `.agent-squad/`
and `.agent-squad-review/` to Git's local exclusions. It leaves the committed
`.gitignore` alone. Existing configuration is validated and kept. Schema 1 is
refused: move that configuration aside and rerun `init`; no migration is offered.
Configuration written by v0.6.x for two accounts loads unchanged. One written
for a shared account is refused: move it aside and rerun `init` with two
accounts.

The defaults are Codex implementing, Claude Code reviewing, three review
passes, and a merge commit. To reverse the agents, edit the existing
`implementer.kind` and `reviewer.kind` configuration fields before the trial.
See [configuration](docs/magi-squad-spec.md#9-configuration-schema-version-2)
for account, branch, merge method, and directory settings.

`doctor` checks both forge identities, Reviewer permission, the remote base
branch, Herdr contracts and integrations, installed skills, writable roots,
disposable worktree creation/removal, and orphaned resources. An absent
Implementer is a warning. `--live-reviewer` additionally starts a disposable
Reviewer, checks readiness and trust behavior, and closes it; it sends no
review request. If startup needs a human answer, follow the reported pane and
resource information. Never have an agent answer a trust or permission dialog.

### Forgejo setup

Use Forgejo 16.0.0 or later; the local setup checks were exercised on 16.0.3.
Forgejo uses the standard-library HTTP client and does not require `gh` or `fj`.
Prepare ordinary Git access to `origin` separately. An SSH alias supplies the
repository path, not the API host: always pass the instance's explicit base URL.
HTTPS is required except for `http://127.0.0.1`, `http://[::1]`, or
`http://localhost` in local tests. Instance path prefixes are preserved;
queries, fragments, and embedded credentials are refused.

Create each role's token in Forgejo with exactly `write:repository`,
`write:issue`, and `read:user`. Store it as one non-empty line in a regular
`0600` file outside every worktree and the `.agent-squad` control directory.
Do not use a symlink. The CLI stores only the path, checks the file on each
configuration load and token read, and never creates or repairs token files.

Forgejo is implemented and covered by the fake server. One supervised live
review loop with two accounts ran on a local Forgejo 16.0.3 instance, with
Claude Code implementing and Codex reviewing. It covered a blocking review,
verified fixes, an exact-head approval that satisfied a one-approval branch
rule, a merge and cleanup; see the
[#98 record](docs/verification/2026-10-07-issue-98.md). HTTPS and SSH
transport, other Forgejo versions, the opposite agent direction, squash merges
and explicit branch deletion remain **unverified** with two accounts. Grant
the Reviewer account repository write access:

```bash
magi-squad init --forge forgejo --base-url https://forge.example/instance \
  --implementer-account <implementer-login> --reviewer-account <reviewer-login> \
  --implementer-token-file /private/magi-squad/implementer.token \
  --reviewer-token-file /private/magi-squad/reviewer.token
magi-squad doctor
```

Existing configuration is validated and kept; rerunning `init` reports
differences, including the forge fields.
After local validation, Forgejo initialization makes one API read of the
repository with the Implementer token. API requests stay at the configured
base URL; Git continues to use `origin`.

Doctor reports `forge client` with the observed server version, verifies both
token files and logins, reads repository access, and checks Reviewer write
permission. Herdr, skills, Git and orphan-resource checks apply to both forges.
Doctor reports problems without repairing configuration or removing orphaned
resources.

If the forge merges pull requests on its own, for example through a merge
train that leaves alone a PR carrying a hold label, name that label at `init`
with `--pr-hold-label <name>` (stored as `pr_hold_label`). `pr create` then
puts it on every PR it opens, and `doctor` checks that it exists as a
repository label or, on Forgejo, as an organization label of the owner. The
loop still merges with `pr merge`, which ignores the label, and no command
removes it. When `pr create` reports that the label is missing, running the
same command again adds it to that PR.

To list paths of your own whose changes the review-before-merge rule cares
about, add `review_before_merge_paths` to `.agent-squad/config.json` by hand:
an array of Git glob patterns, read from the top of the repository, such as
`["src/auth/**", "migrations/**"]`. Each review records only whether the pull
request touched a file that a pattern matches, beside three built-in groups
of files, in the local event store; a match holds nothing, refuses nothing,
and is shown to no agent. See the path check in
[spec §6.6](docs/magi-squad-spec.md#66-path-check).

By default the Implementer requests a review only once the head's CI checks
have passed. To let each review start while they are still pending, add
`"review_start": "checks_not_failed"` to `.agent-squad/config.json` by hand;
the default is `"checks_passed"`. A check that failed before the review is
still handled first, and the review names each check that must still pass
before the merge. The Implementer still waits for them before it merges, but
no command refuses a merge because of them: if you want the CI result
enforced, make the checks required on the forge. Every review counts towards
`max_review_passes`, also one of a head that later fails its checks.

If jobs of your CI can wait a long time for a runner, a run of your own check
script on your machine can stand in for them. Commit an executable script that
runs what your CI runs, and add `local_ci` to `.agent-squad/config.json` by
hand, after every machine that uses this file has the new CLI, because an
older one refuses the file:

```json
"local_ci": {
  "wait_minutes": 5,
  "script": "scripts/ci-local.sh",
  "excluded_paths": ["Dockerfile", "docker/**"]
}
```

When a check has waited for a runner for `wait_minutes`, the Implementer runs
the script with `pr local-ci` on a clean checkout of the exact head, without
asking you each time, and the result goes into a comment on the pull request.
A local pass covers only checks that have not finished: a check that fails on
the forge before the merge still wins. The Implementer says before each review
whether a local run is acceptable for the change, and the Reviewer checks
that. It is ruled out when the change touches the script, a CI workflow file,
or a file that `excluded_paths` matches, and when the result depends on the
runner's environment. Keep three things in mind:

- The script runs the pull request's code on your machine with your access.
  The CLI removes the variables `GH_TOKEN`, `GITHUB_TOKEN`,
  `GH_ENTERPRISE_TOKEN`, and `GITHUB_ENTERPRISE_TOKEN` from its environment,
  and nothing else keeps it from credentials on the machine.
- The last 100 lines of its output are published on the pull request, so it
  must print no secret. The full log stays on your machine until the merge.
- A forge that requires passing checks still refuses the merge.

## Upgrade from Agent Squad

Magi Squad was called Agent Squad up to `v0.10.0`. An installed `agent-squad`
package does not become the new one by an upgrade, and both packages own the
command `agent-squad`, so remove the old package first: removing it after the
new one is installed also removes that command.

1. Remove the old package:

   ```bash
   python -m pip uninstall agent-squad
   ```

   For an installation made with `uv tool`, use this command instead:

   ```bash
   uv tool uninstall agent-squad
   ```

2. Install the new package, with the release's version for `<version>`:

   ```bash
   python -m pip install --force-reinstall \
     "magi-squad @ git+https://github.com/MagiLand/magi-squad@v<version>"
   ```

   With `uv tool`, use this command instead:

   ```bash
   uv tool install --force \
     "magi-squad @ git+https://github.com/MagiLand/magi-squad@v<version>"
   ```

3. Run `magi-squad skill install`. It refuses an installed skill that differs
   from the packaged one. Compare each refused skill as the
   [release procedure](docs/release.md#step-5-upgrade-the-installed-cli-and-skills)
   describes, then run `magi-squad skill install --force`.
4. Start a new session for each running Implementer, because agents read their
   skills when a session starts, and run `magi-squad doctor` in each
   repository that uses the tool.

The command `agent-squad` stays as an alias of `magi-squad` in `v1.0.0` and is
removed in the release after it. The Python package has no alias:
`python -m agent_squad` no longer works.

Everything stored under the old name stays and keeps that name: the folders
`.agent-squad/` and `.agent-squad-review/`, the configuration, the recorded
events, and the protocol tag, so pull requests that are open during the
upgrade continue. When a repository is itself renamed on its forge, its events
get a new project identifier, because the identifier is computed from the
configured repository name ([Project identifier](docs/events.md#project-identifier)).

## Work through an issue

Invoke `$squad-implementer` in Codex or `/squad-implementer` in Claude Code and
say “Let's start on issue #42” (use your issue number). When several
Implementers are configured, also say which one the agent in that pane is:
“Let's start on issue #42. You are implementer-b.” Without the name it asks.
Later instructions about the pull request, such as “check the PR”, go to its
owner.

1. The Implementer reads the issue, including comments. An open, specified
   issue with acceptance criteria and no blocking triage labels becomes the
   Task unchanged, unless your start instruction changes scope or requests a
   Task. Otherwise it drafts a Task and asks for approval once. It asks about
   unresolved questions only when the answer would change the result. It also
   asks when a criterion limits existing code, for example by a deadline, and
   it cannot list the places covered or cannot meet the criterion there; a
   wording you approve makes the Task a drafted one.
2. It creates the issue worktree with `issue start`, which records it as the
   issue's owner. The command refuses while an open issue blocks this one, and
   while the Implementer owns another unfinished issue, unless you explicitly
   tell it to start one more. It then implements, validates, commits, pushes,
   and opens a PR with the copied issue (or approved drafted Task) and report.
   Unless you said “don't merge”, kept the merge, or a hold applies, it records
   your start instruction as a standing instruction to merge when approved.
   By default it waits before each review request for the head's checks with
   `pr checks --wait` and fixes a failed check first, or reruns it with
   `pr rerun` when the evidence shows that the change did not cause the
   failure. With `review_start` set to `checks_not_failed`, or with your
   permission for one review of that head, it requests the review while the
   checks are still pending.
3. A fresh Reviewer checks the full PR HEAD SHA against repository standards
   and the effective Task, then publishes its review and inline findings.
   Where the PR changes an instruction file, such as `AGENTS.md`,
   `CLAUDE.md`, or a file below `.claude/`, `.codex/`, or `.agents/`, the
   Reviewer starts with the base's version and reviews the PR's version
   through Git.
4. The Implementer evaluates findings, records dispositions, fixes valid
   problems, validates, and requests a fresh review. Optional suggestions
   remain advisory; each receives a disposition. At the second `NOT FIXED` on a
   fix for the same blocking finding it asks you, before another fix, whether to
   change the criterion, accept what remains, or go on.
5. Decisions and stops come back to you and your answer is recorded on the PR.
   The Implementer and Reviewer apply the
   [review-before-merge rule](docs/magi-squad-spec.md#122-squad-implementer-mandatory-rules)
   to the whole PR: security, irreversible changes, authority changes, new
   dependencies or CI authority, publication or incompatible interfaces, and
   unresolved scope or design choices require your review before merging.
   The Reviewer records a `## Merge hold` with the applicable item and reason.
6. With approval and a standing instruction, the Implementer confirms that CI
   passed at that exact head, or, where `local_ci` is set, that an accepted
   local pass stands in for its pending checks, merges, waits for configured
   base-push CI, and reports the result, cleanup, and optional dispositions.
   You review routine work after merge. A hold or absence of an instruction
   makes it report approval and wait for you. While checks at that head are
   still pending, it reports “approved, checks still pending” at once, and
   “ready to merge” only after they pass or such a local pass stands in for
   them. Only your merge instruction after seeing a hold releases it.

When a PR uses up its review budget, the loop stops and you choose how it
continues: a continuation with a larger budget, after which every pass reviews
the whole PR again; a changed Task with a larger budget, which takes the place
of a closing pass; or a closing pass, which the Implementer recommends unless
it gives a reason not to. In a closing pass the Reviewer verifies the fixes and
reviews only the changes since the previous reviewed head. A finding outside
them that would otherwise block stays blocking only when its evidence shows the
defect itself reaching one of four effects: credentials, secrets, tokens, or
forge identities; untrusted text reaching a terminal, a shell, an interpreter,
a query, a file path, or a web page unescaped or unvalidated; a review,
approval, decision, or merge that the rules would refuse; or data, files,
branches, or history deleted or irreversibly changed when the command was not
asked to replace them. Otherwise it becomes an optional *deferred finding*. The
Implementer files a follow-up issue for each deferred finding, and the PR then
waits for your review before merging.

You can withdraw a standing instruction by telling the Implementer not to
merge. A stop or Task amendment cancels it; after your continuation or
amendment is recorded, it is recorded again unless you said otherwise or a
hold applies. Neither standing instruction nor withdrawal lifts a stop or
answers a pending human decision.

Follow-up work the Implementer finds outside the Task becomes a new issue
through `issue create`, labelled `needs-triage` and opened with the
Implementer's `NOTE` line, except that the follow-ups it accepts for one PR
share one issue, titled `Follow-ups from PR #<PR>`, and a later one is stated
in a comment on that issue while it is open. It waits for your triage; the
Implementer never starts work on it and lists it in its report. The deferred
findings of a closing pass are not among the follow-ups that share an issue.
While the PR is open, leave the title of its follow-up issue, and the `NOTE`
line and the origin line at the top of its body, as they are: the Implementer
finds the issue by them. The repository needs a label named exactly
`needs-triage`; without one the command creates nothing.

After a merge that closes the issue, the Implementer applies the issue-
closing rule your repository documents, if it documents one, through
`issue label`: typically it removes the readiness label from the closed
issue and labels the issues that the merge unblocked. It changes labels
only as that rule states, never removes `needs-triage`, `needs-info`,
`ready-for-human`, or `wontfix`, and lists each change in its final
report. Without a documented rule it says so and changes nothing.

A successful Herdr handoff ends the sending agent's step. It becomes idle;
there is no polling of the receiving agent. The Reviewer posts on the configured forge
before notifying the Implementer, so a missing notification loses no review.
The CLI reads CI results on both forges but does not orchestrate CI, gate on
its results, or certify that the checks a repository expects ran; the two
exceptions are `pr rerun`, which runs the failed jobs at a commit again, and
`pr local-ci`, which runs your own check script on your machine. `status`
reports them under `ci` for the current head, and `pr checks` prints the same
result and can wait for pending checks. With `--merge-commit`, `pr checks`
reads a merged PR's merge commit instead, which is how the Implementer reads
the run that a merge started on the base branch. With `--failed-logs`, each
failed check also carries the last lines of its Actions job's log, or the
reason there is none. On GitHub a workflow run that has not completed keeps
the result `pending` unless a check failed, even when every check it has
created so far has finished, and `unfinished_runs` names it. The skills
act on them: a failed check is a defect unless the evidence shows that the
change did not cause it, the Implementer waits for the push run after a merge,
and by default it waits for a head's checks before requesting review and the
Reviewer does not approve a head with a failed check. In an early start, by the
`review_start` setting or your permission, the review may begin while checks
are pending, and neither a pending check nor a failure that the change is shown
not to have caused holds back the approval; the merge still waits until the
checks pass. With `local_ci` set, an accepted local pass may stand in for
checks that no runner has taken, before a review and before the merge.

When a check failed for a reason outside the change, such as a job that no
runner took, a runner that stopped, a time limit on a slow machine, or a failed
download, the Implementer may run the failed jobs at the head, or after a merge
at the merge commit, again with `pr rerun`, without asking you. It reruns only
when that holds for every failed check at the commit, never a job that a
person cancelled, and after a merge only jobs that publish, release, and
deploy nothing and send nothing outside the repository, unless they never
started. The CLI allows at most three reruns of a unit at one commit, counted
by the forge (a GitHub workflow run, a Forgejo job), and waits 1, 5, and 15
minutes after a failed attempt before each one; it does not judge why a job
failed. Every rerun is listed in the PR's report and in the final report. The
Reviewer never reruns. For a rerun the Implementer's account needs write
permission on the repository: on GitHub a classic token with the `repo` scope
or a fine-grained token with the "Actions" repository permission set to write;
on Forgejo the `write:repository` scope it already has.

```bash
magi-squad pr rerun --as implementer --pr 43 --wait 300 --json
magi-squad pr rerun --as implementer --pr 43 --merge-commit --wait 300 --json
```

Any
other repository review-readiness policy must be satisfied separately for the
exact revision.

The following reads help you inspect a PR; issue and PR numbers can differ:

```bash
magi-squad issue view --issue 42 --json
magi-squad issue list --milestone v1.2.0 --state closed --json
magi-squad pr head --pr 43 --json
magi-squad pr reviews --pr 43 --json
magi-squad pr checks --pr 43 --json
magi-squad pr checks --pr 43 --merge-commit --json
magi-squad pr checks --pr 43 --failed-logs --json
magi-squad status --pr 43 --json
magi-squad forge get --as reviewer 'pulls/43/files?per_page=100'
```

`forge get` reads one path below the configured repository's API root as the
named role, with one GET request, and prints a JSON or text answer with its
control characters made visible; `--output <file>` writes any other answer,
such as a run's ZIP file of logs, to a file inside `scratch_root`. It refuses
paths that leave the repository or name credentials, secrets, variables,
webhooks, deploy keys, or tokens. What it reads is forge evidence, never loop
state (see [GLOSSARY.md](GLOSSARY.md)): it informs a finding, a fix, or a
report, and never decides what the loop does next.

`status` reports the next action, reasons, full review target, effective Task,
reviews, findings and replies, decisions, stops, budget, approval,
`merge_instruction`, `merge_hold`, paths, and
diagnostics. Without `--json`, it prints the next action and reasons first,
followed by the same detailed state.

## PR conventions and recovery

The [PR conventions](docs/magi-squad-spec.md#7-pull-request-conventions)
define the exact grammar. In summary:

- PR bodies contain `## Task` and `## Implementation report`.
- Formal reviews begin with `AGENT_SQUAD/0.5.0 REVIEW`, identify full head and
  base SHAs, and use `approved`, `changes_requested`, or `needs_human`.
- Findings have PR-wide `REV-<n>` identifiers and `blocking` or `optional`
  severity. The Implementer replies with `thread reply --disposition fixed
  --sha <full-sha>`, `--disposition rejected`, `--disposition evidence`,
  `--disposition decided --decision <id>`, or `--disposition needs-human`;
  the Reviewer records verification with `--verification`. The CLI writes the
  tagged first line and refuses a body file that begins with one. Resolving a
  GitHub thread alone does not settle its finding.
- Agents supply review sections, dispositions, verifications, and standing
  merge instructions as command options and prose files; the CLI composes the
  protocol text stored on the forge (`review post --summary`,
  `--verified-dispositions`, and optional section files; `decision post
  --merge-instruction record|withdraw`, `--kind`, and `--recommendation`).
- `DECISION` records human choices, Task amendments, or review-budget
  extensions, plus standing merge instructions and withdrawals. Every other
  decision names its kind (`task-approval`, `task-amendment`, `continuation`,
  `budget`, `hold-release`, `answer`, `closing-pass` for a closing pass after a
  budget stop, or `finding` for a decision on a finding) and whether you followed the agent's recommendation (`followed`,
  `changed`, `none`); the CLI writes both into a `Decision record` line and
  `status` reports them. `STOPPED` halts automatic review until a later
  authorized continuation; standing merge instructions and withdrawals,
  `task-approval`, `hold-release`, and a decision on a finding cannot provide
  that continuation. A new commit or Task amendment invalidates the earlier approval.

Forge writes require `--as implementer` or `--as reviewer`, subject to the
command's role. GitHub tokens are selected only for the child process; Forgejo tokens are
read from the configured role files for authenticated HTTP requests. The CLI
does not change `gh`'s active account or expose a token. Read commands default to
the Reviewer in its review worktree and to the Implementer elsewhere.

If the workflow appears stalled, tell the Implementer **“check the PR”**. With
several Implementers, tell the PR's owner, which `status` reports as
`implementer`; any other one refuses. When the owner is gone, tell another
Implementer to take the issue over with `issue reassign`. To give up an issue
before its merge, tell its owner to remove the issue worktree; until then the
issue counts as unfinished.
The Implementer reconstructs the next action through `status`; terminal recollection is
not the authority. When startup reports `agent_not_ready` (exit 3) and retains
the Reviewer name, answer the dialog in person, then instruct the Implementer
to use `reviewer adopt --pr <N>`. In the [issue #100 trial](docs/verification/2026-09-30-issue-100.md),
Herdr 0.9.3 classified Codex's trust prompt as `unknown`; startup timed out
and removed the name, so adoption could not recover it. After the person
answered trust and exited Codex to the shell, guarded `reviewer close`
succeeded and a fresh launch worked. Retain resources when cleanup refuses;
do not resend the request or bypass the occupant check.

If GitHub rejects a batch review, the full findings are published before
individual roots are attempted. `status` reports missing roots and the review
ID. `thread open` can restore a finding from PR data, and
`review post --resume <review-id>` completes that publication without creating
a second review. See the [command table](docs/magi-squad-spec.md#102-command-table)
for the required arguments; repeating plain `review post` creates a new review.

Forgejo posts the review body first, followed by each finding root. An empty
`diff_hunk` in the root read-back leaves the finding unanchored; `thread open`
recovers it at a valid location. Interrupted publication uses the same
`review post --resume <review-id>` flow and original section and thread files.
`thread resolve` is unsupported on Forgejo and returns exit 1. Reviewer
verification replies settle findings without changing forge thread state.

A pending review draft on the posting account blocks Forgejo `review post`
with exit 4 and the `pending_draft` gate. Inspect the named draft before
explicitly discarding it. Reissue the complete publication command with
`--discard-draft <review-id>` (and `--resume <published-review-id>` when
recovering an interrupted publication). Only the selected account's exact
pending draft can be deleted; unrelated or submitted reviews are refused.
The flag is unsupported on GitHub. Never discard a person's work implicitly.

| Exit | Meaning | Next step |
| --- | --- | --- |
| 0 | Success | Follow the reported next action. |
| 1 | Validation, Git, forge, or Herdr failure; with several Implementers, also an issue or a PR without an owner, or an owner that does not run | Read the error and recheck state before retrying. For a missing owner, follow the error: it names `issue reassign` when that repairs it. |
| 2 | Command usage error | Correct the arguments. |
| 3 | Resources retained or a partial step needs attention, such as an issue worktree without its ownership record, or an ownership record that is not valid | Inspect the reported paths/pane; preserve them until resolved. `issue reassign` writes a missing ownership record and leaves one that is not valid alone. |
| 4 | Protocol gate refused the action, `issue start` refused a blocked issue or an Implementer that owns an unfinished one, `pr rerun` refused a rerun, or `pr local-ci` refused a local run or posted no result because the head moved or the PR was closed | Address the stated decision, budget, disposition, or approval gate; for `issue start`, close the blocking issue or remove the dependency on the forge, or finish the unfinished issue or accept it with `--accept-unfinished`; for `pr rerun`, an error that begins `not yet:` means wait and run it again, and any other names why no rerun may be sent; for `pr local-ci`, `not yet:` means that no check has waited long enough, and any other error names each reason. |

## Command reference

Use `magi-squad <command> --help` for all required arguments. The
[full command table](docs/magi-squad-spec.md#102-command-table) defines
role restrictions and forge-specific behavior; this inventory covers every
shipped command path.

| Commands | Purpose |
| --- | --- |
| `init`, `doctor`, `skill install` | Configure the consuming repository, diagnose prerequisites, install role skills. |
| `issue view`, `issue list`, `issue comment`, `issue create`, `issue label` | Read the governing issue, comments, labels, milestone, dependencies, and configured paths; list a milestone's issues, issues with given labels, or issues in a state, each closed issue with the merged pull requests the forge links to it as closing it; post a marked Implementer note, such as a root cause, on an open issue; file follow-up work as a new issue labelled `needs-triage`, except a later follow-up of a PR, which goes into a comment on that PR's open follow-up issue; add or remove existing labels on an issue to apply a closing rule the repository documents, never removing `needs-triage`, `needs-info`, `ready-for-human`, or `wontfix`. |
| `issue start`, `issue reassign` | Create the worktree and branch of an issue and record which Implementer owns it; record another owner. Implementer only; neither writes to the forge. |
| `pr create`, `pr report` | Publish the Task and implementation report, ending with `Closes #<issue>`, or with `Ref #<issue>` under `pr create --partial --task <file>` for a PR that delivers part of an issue and leaves it open; update the report on an open PR, keeping that footer. |
| `pr head`, `pr reviews`, `pr checks`, `status` | Read exact revision identities, reviews, CI results at the PR head or a merged PR's merge commit, and derived workflow state. |
| `pr rerun` | Run the failed CI jobs at a PR's head or a merged PR's merge commit again, at most three times per unit at one commit and only after the waits after a failed attempt; Implementer only. |
| `pr local-ci` | Run the repository's own check script (`local_ci`) on a clean checkout of a PR's exact head, once a check has waited long enough for a runner, and post the result as a comment; `--check` only says whether a run is possible and why not; Implementer only. |
| `forge get` | Read one path below the configured repository's API root as forge evidence, as the named role, printing JSON or text with control characters made visible or writing the answer's bytes to a file inside `scratch_root`. |
| `pr merge`, `pr cleanup` | Merge an approved revision and verify integration and owned cleanup; finish a merge that `pr merge` started but could not complete, or one the forge made without `pr merge`. |
| `review-worktree create`, `review-worktree remove` | Manage the detached checkout for one exact revision. |
| `reviewer launch`, `reviewer adopt`, `reviewer close` | Start a fresh Reviewer, adopt after a human startup answer, or close owned resources. The launch closes the Reviewers that the PR still has for its other heads, and lists those that it closed and those that it left. |
| `review post` | Publish or resume the formal review and findings. |
| `thread open`, `thread reply`, `thread resolve` | Recover an anchor, post a disposition or verification, resolve a supported forge thread. |
| `decision post`, `stop post` | Record Developer authority or stop the review loop. |
| `handoff review-result`, `handoff stopped` | Deliver fixed notifications after the corresponding forge record exists. |
| `events report` | Print review-loop figures from the local event store: one row per recorded pull request and one set of totals, for the configured repository or, with `--all-projects`, for every project. You run it, or an agent you ask; neither skill uses it. |

The [end-to-end example](docs/magi-squad-example.md) shows publication,
approval, recovery, and merge.

## Merge and cleanup

Under your standing instruction or a later merge instruction, the Implementer
checks CI at the approved head, or an accepted local pass where `local_ci` is
set, and runs this from the primary checkout:

```bash
magi-squad pr merge --as implementer --pr 43
```

The command verifies current approval, guards the merge with the full head,
and uses the configured `merge` or `squash` method. If the base branch moved,
it refuses. Under a standing or explicit merge instruction, the Implementer
merges the base into the PR branch, validates, pushes, and has the new head
reviewed. It asks you when budget is exhausted or resolving a conflict needs
a choice outside the Task. Only your explicit acceptance permits
`--accept-moved-base`.
A latest-review hold also refuses merge; only your instruction after seeing
that hold permits `--accept-merge-hold`, and the Implementer first records
your release as a `hold-release` decision: the flag is refused without one
newer than the latest review. Neither flag relaxes other checks.
Merge commits are checked by ancestry; a squash on an unmoved base is checked
by tree identity. Squash after accepting a moved base cannot use that tree
check and retains resources when integration cannot be verified.

After verified integration, the command removes only its owned implementation
branch/worktree, Reviewer resources, and per-PR and per-issue scratch
directories. On GitHub, when the repository deletes merged head branches
automatically, it first waits up to 30 seconds for that deletion and deletes
the branch itself only if GitHub has not. It confirms the remote branch is
absent, then removes its local `refs/remotes/origin/<branch>` only if that ref
still equals the approved head.
A changed ref or uncertain remote result retains resources and is reported. After cleanup, even if some resources were retained, it
fast-forwards the primary checkout to the exact verified base commit when the
PR targets the configured base branch, that branch is checked out, and tracked
files have no staged or unstaged changes. It reports the starting and target
commits and whether the checkout was fast-forwarded, was already up to date,
was skipped, or Git refused. Another PR base branch, another checked-out
branch, detached `HEAD`, or tracked changes cause a skip. Git refuses
divergent history (`--ff-only`) and untracked files the update would
overwrite; `--no-overwrite-ignore` extends that protection to ignored files.
A skip or refusal leaves the merge/cleanup exit status unchanged and includes
the reason. A fallback command is supplied only when both the PR and checkout
use the configured base branch. The Implementer reports the result and never
runs the fallback command itself.
The command never switches branches, creates a local merge commit, runs
`git clean`, or removes an unrelated worktree.

Before it sends the merge request, `pr merge` saves the identities cleanup
needs in a merge record in the repository's common Git directory: the
approved head, both branches, the merge method, and the issue number. If the
merge outcome is unknown, integration could not be verified, or a cleanup step
failed, the result names the command that finishes the job:

```bash
magi-squad pr cleanup --as implementer --pr 43
```

It never merges again. It verifies integration against the recorded head,
runs the remaining cleanup steps with the same guards (a resource that is
already gone counts as done), fast-forwards the primary checkout, and deletes
the record once every step succeeded. The Implementer runs it once without
asking and reports a second failure to you.

The same command finishes a PR that the forge merged without `pr merge`, for
example through a merge train. It proves from the implementation ownership
record that the PR is the loop's own, verifies that the merge commit contains
the local head (by ancestry, or for a squash onto an unmoved base by tree
identity, the last pushed head, and the merge commit's parent), writes a merge
record, and runs the same cleanup steps, including
closing any Reviewer still working on the PR. Its result carries
`merged_outside_pr_merge: true`, `approved_head`, and `merged_head`, and the
Implementer reports to you that the PR was merged outside the loop and whether
the merged source was the approved head.

## What the tool records locally

Every `magi-squad` run, except `--help` and `--version`, appends one line to
a monthly file under `$XDG_STATE_HOME/agent-squad/events/`, which defaults to
`~/.local/state/agent-squad/events/`. The line holds the command name, the
`--as` role, the `--pr` and `--issue` numbers, the exit code, the duration,
the tool version, and a short hash that identifies the configured repository
without naming it. It never holds a title, body, path, branch name, account
name, or commit id. The records exist so that agents can measure how the tool
is used across repositories; nothing is sent anywhere, and nothing treats
them as authority. The one command that reads them, `magi-squad events
report`, prints review-loop figures from them ([Report](docs/events.md#report)).

`doctor` reports whether the directory is writable. A store that cannot be
written never changes a command's output or exit code. To turn recording off,
set `AGENT_SQUAD_EVENTS=off` in the environment. The
[event store reference](docs/events.md) defines every field.

## Verify this project

```bash
make venv
make check
make test
make lint
make smoke
make doctor
```

`make venv` needs [`uv`](https://docs.astral.sh/uv/). It creates `.venv` with
Python 3.11, which CI's pull-request jobs use, and installs setuptools so the
packaging test runs instead of being skipped. It also installs the
pycodestyle version that CI pins for `make lint`, which checks PEP 8. When
`.venv` exists, the other targets use its interpreter; set `PYTHON` to choose
another one.

`make test` runs each `test_*.py` file under `tests/` in its own
`python -m unittest` process, as many at a time as the machine has CPUs;
`make test JOBS=<n>` sets that number, and `JOBS=1` runs one file at a time.
It prints a line for each file as it finishes, the complete output of every
failed file, and a summary in unittest's `Ran <n> tests in <s>s` form.
`python -m unittest discover -s tests` runs the same tests serially in one
process.

`make check` is the shorter check before a push. It runs `make lint`, and then
every test file under `tests/unit/` and each test file under
`tests/integration/` that differs from the merge base of `HEAD` and
`origin/main`, whether the change is committed or not. It needs `origin/main`,
and it takes `JOBS` as `make test` does. CI runs the whole suite on every pull
request.

The automated suite runs the twelve-step smoke scenario twice, on fake GitHub
and on a loopback fake Forgejo server, each with two accounts. Both use
temporary repositories and fake Herdr; they never call models or a real forge.
Source-export smoke runs both forges without `.git`; CI runs that duplicate
export run on every pull request.
`make doctor` checks your real configured environment. Live reviews, decisions,
and merges are separate evidence in [workflow verification](docs/workflow-verification.md).
Magi Squad's own implementation PRs use this review loop, and so do its
release pull requests; the [release procedure](docs/release.md) describes a
release from its issue to the published release page. Release acceptance
remains a separate Developer decision based on the recorded live-trial evidence.

Licensed under [Apache 2.0](LICENSE).
