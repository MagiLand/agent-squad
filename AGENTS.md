# Repository Guidelines

The implementation baseline is `docs/agent-squad-spec.md`. Files under the ignored `.local/` are not project inputs.

`make lint` (fast) and `make test` check the mechanical rules: subprocess calls, public annotations, runtime dependencies, test layout and naming, ignored local state, the CI group of every test module, PEP 8, and commit subjects (`feat:`, `fix:`, `docs:`, `test:`, `refactor:`, `chore:`). A failing check names the rule.

Judgment that the checks cannot make:

- Follow the specification's focused increments, one per pull request. Link the governing issue or specification section, list the exact verification commands and their results, and name any deliberate deviation from the specification.
- Prefer combining small modules over creating shallow wrappers. Prefer `pathlib`, typed models and the standard library.
- Give every protocol derivation, validator, configuration write, recovery path and Git identity check deterministic coverage (specification Section 16). Integration tests use temporary repositories and fake Herdr processes; tests never call real models. An evaluation run of `scripts/evaluate-reviewer` calls a real model: it is never part of the automated suite, and an agent starts one only on the Developer's instruction.
- Never report a command as passing until it has run successfully.
- Preserve exact Git object identities. A detached worktree is not a security sandbox.
- Do not commit credentials or generated review output.

## Agent skills

### Issue tracker

Issues are tracked in GitHub Issues for `MagiLand/agent-squad`. See `docs/agents/issue-tracker.md`.

### Triage labels

Use the canonical triage labels defined in `docs/agents/triage-labels.md`.
