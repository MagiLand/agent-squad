# Repository Guidelines

The implementation baseline is `docs/magi-squad-spec.md`. Files under the ignored `.local/` are not project inputs.

`make lint` (fast) and `make test` check the mechanical rules: subprocess calls, public annotations, runtime dependencies, test layout and naming, ignored local state, PEP 8, and commit subjects (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`). A failing check names the rule.

Judgment that the checks cannot make:

- Follow the specification's focused increments, one per pull request. Link the governing issue or specification section, list the exact verification commands and their results, and name any deliberate deviation from the specification.
- Prefer combining small modules over creating shallow wrappers. Prefer `pathlib`, typed models and the standard library.
- Give every protocol derivation, validator, configuration write, recovery path and Git identity check deterministic coverage (specification Section 16). Integration tests use temporary repositories and fake Herdr processes; tests never call real models. An evaluation run of `scripts/evaluate-reviewer` calls a real model: it is never part of the automated suite, and an agent starts one only on the Developer's instruction.
- Never report a command as passing until it has run successfully.
- Each test run has one place in the work on a pull request. Nothing runs on `main` after a merge, so there is no run at the merge commit to wait for.
  - **Before every push**, the Implementer runs `make check`, and it passes. It runs `make lint`, every unit test file, and the integration test files that the branch changes.
  - **After every push**, CI runs the full suite on Linux. When `review_start` is `checks_not_failed`, the review starts without waiting for CI, except where section 3 of the `squad-implementer` skill still waits. Nobody runs `make test` before a review, unless a criterion of the Task asks for a run that CI does not make.
  - **After the approval**, once CI has passed at the approved head, the Implementer runs `make test` there once, on macOS. It then sends “approved at `<full-sha>`, macOS run under way” in place of “ready to merge”, with the same lists. It sends “ready to merge” when that run has passed or is skipped, and does not merge before that, also when the Developer has already given the merge instruction. While CI is pending, it reports as section 8 of its skill says. When the change caused a failure, the fix is a new commit, which is reviewed. Any other failure is reported to the Developer.
  - **The run after the approval is skipped** in two cases. In the first, `git diff --no-renames --name-only` lists only Markdown files outside `src/`, `tests/`, `scripts/` and `.github/`, either for the whole pull request or from its last head with a passing `make test` to the approved head. In the second, the approved head only merges `origin/main`, without a conflict, into a head where the run passed or was skipped.
  - **The report** names each command under `Validation performed` with the head at which it ran and its result. The run after the approval, or the reason why it is skipped, is added with `pr report` before the merge.
  - **The criterion "`make test` passes"** is met at a head when every `test` job of CI passed there. In an early start, a `test` job that is pending or exempted is no finding on this criterion. In any other review, the rules of the `squad-reviewer` skill on pending and failed checks apply. The run after the approval is a condition of the merge, not of the approval.
  - **The Reviewer** and the agents it starts do not run `make test`. The Reviewer reads the CI checks at the head and runs the test modules that it judges the change can affect, with its own probes. That is also how it verifies a claim or a reply about `make test`.
- Preserve exact Git object identities. A detached worktree is not a security sandbox.
- Do not commit credentials or generated review output.

## Agent skills

### Issue tracker

Issues are tracked in GitHub Issues for `MagiLand/magi-squad`. See `docs/agents/issue-tracker.md`.

### Triage labels

Use the canonical triage labels defined in `docs/agents/triage-labels.md`.
