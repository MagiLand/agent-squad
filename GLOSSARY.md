# Magi Squad

Magi Squad carries an issue from implementation through review to merge with
two agents, an Implementer and a Reviewer, under the Developer's authority.

## Language

**Loop state**:
The Task, pull request, review, decision, stop, budget, and CI state that Agent
Squad derives for the review loop. It is the only source of authority over what
the loop does next.
_Avoid_: forge state, PR state (for the whole of it)

**Forge evidence**:
Anything an agent reads from the forge beyond loop state, such as a job's log
or a pull request's files. It may inform a finding, a fix, or a report, but it
never changes the Task, never stands in for loop state, and never decides what
to do next; where it disagrees with loop state, loop state governs and the
disagreement is reported.
_Avoid_: forge data, forge state

**Owner**:
The configured Implementer that an issue and its pull request belong to, by the record in the issue's worktree; with one configured name it is always that Implementer. Review requests name the owner, and only the owner receives the results and acts on them.
_Avoid_: assignee, holder

**Rerun**:
A request that makes the forge run failed jobs again at the same commit, without a new push. The Implementer sends one only when the evidence shows that the change did not cause the failure.
_Avoid_: retry, re-trigger

**Early start**:
A review that may begin while the head's checks are still pending, by the repository's setting or by the Developer's recorded permission for that head. The merge still waits for the checks or for an accepted local CI run.
_Avoid_: parallel review, optimistic review

**Local CI run**:
A run of the repository's own check script on the Developer's machine, at the exact head of a pull request, which may stand in for checks that no runner has taken.
_Avoid_: local tests, CI bypass

**Reach**:
The functions, loops, or steps that a limit in an acceptance criterion binds, and what may still happen outside them.
_Avoid_: scope (which is what the Task covers), coverage

**Disposition**:
The Implementer's recorded answer to a finding: fixed by a commit, rejected as wrong or already satisfied, answered with evidence supplied afterwards, settled by a Developer decision, or sent to the Developer.
_Avoid_: response, resolution

**Closing pass**:
A review pass that verifies the fixes and reviews only the changes since the previous reviewed head, by the Developer's recorded choice at a budget stop.
_Avoid_: narrow pass, fix-only review, final pass

**Deferred finding**:
A finding that a closing pass raises outside those changes and that would otherwise block. It is optional and is tracked in a follow-up issue.
_Avoid_: postponed finding, backlog finding

**Event store**:
The record, kept outside every repository, of one content-free event per run of the CLI, from which the use of the tool is measured. It is neither loop state nor forge evidence: nothing in it decides what the loop does.
_Avoid_: log, telemetry, history

**Path check**:
The comparison of the files a pull request touches with fixed groups of files and with a repository's own patterns. Its result is recorded in the event store and is not loop state: it holds nothing and no agent reads it.
_Avoid_: path rule, path hold, policy

**Base copy**:
The base's version of an instruction file, placed in the review worktree where the pull request changes that file. The Reviewer's session starts with it, and the pull request's version is what the Reviewer reviews.
_Avoid_: neutral profile, clean worktree

**Reader**:
A sub-agent that the Reviewer starts inside its own session, without that session's conversation, to read a change for one concern and report what it finds. It is part of the Reviewer and not a role: it has no forge identity, posts nothing, and decides nothing.
_Avoid_: sub-reviewer, specialist reviewer, second reviewer
