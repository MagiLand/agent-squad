# A reason word on rejected findings

Agent Squad does not record a fixed reason, such as `incorrect`, `intended` or `not-worth-it`, when the Implementer rejects a review finding. Nor does it ask for an assessment on every disposition, `fixed` included, of whether the finding deserved to be raised. The aim of such a word would be to count the Reviewer's false alarms from the event store.

The idea comes from a code reviewer that sorts every answer to its comments into four classes: fixed, wrong, intentional, or didn't matter ([Solving code review at Anthropic](https://claude.dev/blog/solving-code-review-at-anthropic/)). In that setting, the classes are given by the people who answer the comments. In Agent Squad, the answer comes from the Implementer agent, and the protocol already says most of what the classes would.

## Why this is out of scope

**On a blocking thread, the disposition is already the reason.** [#225](https://github.com/MagiLand/agent-squad/issues/225), planned for v1.0.0 when this record was written, adds two dispositions. A finding that a Developer decision or a Task amendment settles is answered with `decided`, and evidence supplied after the finding, without a commit, is answered with `evidence`. `rejected` on a blocking thread then means only that the finding is wrong, or was already satisfied when it was raised. Without a Developer decision on the finding, the next Reviewer accepts a blocking rejection only when the evidence shows exactly that (specification §12.3 rule 4). An accepted rejection of a blocking finding is therefore a false alarm that the next Reviewer has confirmed, and a reason word would restate it. If #225 is not built, this paragraph should be looked at again.

**On an optional thread, nobody can check a reason.** The CLI already records what happens next: `Not pursued:` or `Deferred to #<issue>` (§7.5). A reason would add whether the finding is wrong or right and not worth the change. Many optional rejections are written on a head that is already approved, which no later Reviewer reviews. On this repository's forge, up to 2026-12-10, 32 of the 40 optional rejections never received a verification. Some replies also give more than one reason: one disputes the finding and also cites the spent review budget, and others add the Developer's acceptance to their own argument. A word that agents cannot apply consistently, and that no check confirms, makes a count that cannot be trusted. [#147](https://github.com/MagiLand/agent-squad/issues/147) met the same difficulty with two of its decision kinds.

**An assessment on every disposition has no one to check it.** The Implementer would be judging a finding it has just fixed. Section 5 of the `squad-implementer` skill already tells it not to change code for a finding that is incorrect, inappropriate, already resolved, or no longer applicable, so `fixed` already claims that the finding was valid. Neither the CLI nor the next Reviewer can check a word that says otherwise.

**The event store cannot pair a reason with its verification.** A `thread reply` event records the pull request and the fixed words of the reply. It records no finding ID: `docs/events.md` states that no finding ID is stored. So the store could not tie a rejection's reason to the verification that accepts or refuses it, finding by finding.

## Where false alarms are counted instead

- The Reviewer evaluation set ([#201](https://github.com/MagiLand/agent-squad/issues/201), `docs/reviewer-evaluation.md`) replays the first review pass of recorded pull requests. The Developer decides each blocking finding that matches no real finding: a false alarm, a real defect the loop missed, or undecided. This is where a false alarm hidden behind a `fixed` disposition can be seen.
- `agent-squad events report` ([#198](https://github.com/MagiLand/agent-squad/issues/198)) counts the disposition and verification words for each pull request and in total, including `rejected`, `rejection-accepted` and, after #225, `decided` and `evidence`.

## Prior requests

- [#199](https://github.com/MagiLand/agent-squad/issues/199): "Record why a finding was rejected, so the Reviewer's false alarms can be counted"
