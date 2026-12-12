# A fresh reader before each push

The Implementer does not start a fresh reader before it pushes for review. A fresh reader would be a sub-agent that starts in a new context and checks the change. There are two forms of this idea:

- **Before the first push:** the reader checks the change against the Task.
- **Before a push after fixes:** the reader checks the fixes against the findings they answer.

Neither form is used. After fixes, the Implementer runs the relevant tests, commits, pushes and updates `pr report` (section 5 of the `squad-implementer` skill). The next Reviewer is the check on whether a fix holds. Before it verifies a fix as `fixed`, it checks that the fix "covers every site its finding named" (section 4 of the `squad-reviewer` skill).

The aim of a reader was to save review rounds. When a fix does not hold, the Reviewer replies `NOT FIXED`, and each such reply costs a push, a wait for checks and a fresh Reviewer.

## Why this is out of scope

**A reader before a fix push finds too little of what the Reviewer then finds.** The largest trial, run on 2026-12-11, covered 23 pull requests in four repositories: this one and three other projects. Those pull requests had 113 fix pushes.

- On 60 of the 113 pushes, the next Reviewer replied that a blocking finding answered `fixed` was not fixed. Those 60 pushes held 77 such gaps.
- Each of the 60 pushes was rebuilt as a repository of three commits: the base, the change as reviewed, and the fixes.
- For each push, one fresh sub-agent read the fixes. It was given the findings the push answered and the Required change of each. It was told to report every Required change that was not met, and it could only read and run existing tests.

The scoring rules were written before any reader ran. The results for the 77 gaps:

| What the reader did | Gaps |
|---|---|
| Named the gap in full | 15 |
| Named part of it | 15 |
| Described it, but judged it harmless and did not report it | 8 |
| Missed it | 39 |

- In 23 of the 60 pushes, the reader judged every Required change met.
- The usual miss had the same shape. The reader confirmed that the place the finding named had changed. It did not try the input, timing or second path that the Reviewer then used.
- The 14 pushes from this repository's own pull requests, [#188](https://github.com/MagiLand/agent-squad/issues/188) to [#217](https://github.com/MagiLand/agent-squad/issues/217), gave the same picture: 3 gaps in full, 3 in part, 2 described and not reported, and 8 missed, out of 16.

**The time a reader saves is less than the time it adds.**

- At most 8 of the 113 fix pushes would have avoided a review round. In each of those 8, the reader named every gap in full and the pass had no other blocking cause. That is an upper bound: the Implementer would still have had to act correctly on what the reader reported.
- A reading took about 4 minutes on average. In this repository it took about 7 minutes on average and up to 16, because readers ran test modules. A review round took about 35 minutes from one review to the next (the median).
- A reader on all 113 fix pushes would have added about 7½ hours to the Implementer's work. The rounds it could have saved add up to at most about 4¾ hours.
- The readers also reported items on findings that the Reviewer did not reopen: 17 of their 71 items. The Implementer would have had to check each of those too.

**The smaller trials point the same way.**

- On 2026-12-03, two fix pushes of [#190](https://github.com/MagiLand/agent-squad/issues/190) and [#194](https://github.com/MagiLand/agent-squad/issues/194) were read. The readers reported three of the seven problems the next Reviewer raised on those fixes in full, and one in part. Each reading took about as long as the review round it would have preceded. The record is in the triage comment on [#196](https://github.com/MagiLand/agent-squad/issues/196).
- On 2026-12-11, the two fix pushes of [#213](https://github.com/MagiLand/agent-squad/issues/213) were read:
  - The readers named 3 of the 5 gaps in full.
  - No review round was shown saved.
  - The readings took 7 and 11 minutes. The rounds, from push to review, took about 19 and 24 minutes.

**The reading before the first push is closed with it, though no trial measured it well.** The trials of 2026-12-11 read only fix pushes. The 2026-12-03 trial of a reading before the first push, on two pull requests of this repository, neither supported nor refuted it. It showed no saved review round, and its readers took 9 to 27 minutes, while the first review of each of those pull requests was posted 18 minutes after the pull request was opened. [#195](https://github.com/MagiLand/agent-squad/issues/195), planned for v0.10.0 when this record was written, gives the Reviewer's first pass a failure-kinds reader beside the two readers of the `code-review` skill, so the Reviewer's first pass already has fresh readers of its own. The Developer closed both forms together.

## Limits of the evidence

These are the cases the trials did not cover. Look at them first if this question comes back.

- **The readers had less to work with than the Reviewer.** In the trials of 2026-12-11 they were given no Task and none of the Developer's decisions. On some of the frontend code of the other projects, they could not run the tests, because those copies had no installed dependencies.
- **One reading per push.** Each push was read once, by readers on one harness. Every grade was given by a sub-agent scorer, and only the 8 possibly saved pushes were checked by hand.
- **Untried designs.** A fix-push reader was given the Task only on the two pushes read on 2026-12-03. No trial tried a reader with installed dependencies, or one told to probe edge cases. Readers that did run tests caught no more than readers that did not.
- **The first push.** A reading before the first push was tried only on two pull requests of this repository, on 2026-12-03, and most of those readers were not blind.

A request for one of those designs is a new issue. It should start from these limits.

## Where fixes that do not hold are counted instead

`agent-squad events report` ([#198](https://github.com/MagiLand/agent-squad/issues/198)) counts the `not-fixed` verifications for each pull request and in total. [#228](https://github.com/MagiLand/agent-squad/issues/228), open when this record was written, records later-pass findings on lines unchanged since the first pass, so that the report can tell them from findings on lines that fixes changed.

## Prior requests

- [#196](https://github.com/MagiLand/agent-squad/issues/196): "squad-implementer: have a fresh reader check each push before review, because fixes keep drawing new findings and NOT FIXED replies"
