PYTHON ?= $(if $(wildcard .venv/bin/python),.venv/bin/python,python3)

# A PYTHON path puts its directory first on PATH, so the fake tools'
# "#!/usr/bin/env python3" resolves to that interpreter, not a shim.
TEST_PATH = $(if $(findstring /,$(PYTHON)),PATH="$(abspath $(dir $(PYTHON))):$$PATH" )

# test stays the first target, so a plain make still runs the suite. It runs
# each test file in its own process, at most JOBS at a time (default: the CPU
# count); python -m unittest discover -s tests is the serial run.
.PHONY: test check smoke doctor lint venv
test:
	$(TEST_PATH)$(PYTHON) scripts/run-test-files$(if $(JOBS), --jobs $(JOBS))

# The check before a push: lint, every unit test file, and the integration
# test files that the branch changes. CI runs the whole suite.
check: lint
	$(TEST_PATH)$(PYTHON) scripts/run-test-files --quick$(if $(JOBS), --jobs $(JOBS))

smoke:
	$(TEST_PATH)$(PYTHON) scripts/run-smoke-tests

doctor:
	PYTHONPATH="$(CURDIR)/src" $(PYTHON) -m magi_squad doctor

# pycodestyle finds only *.py files in a directory, so the Python scripts
# without an extension are named explicitly. The commit check compares with
# origin/main and is skipped without it. The two fast rule tests run here
# too, so a broken CI layout or repository rule fails lint, not only the
# full suite.
lint:
	$(PYTHON) -m pycodestyle src tests scripts scripts/measure-cli-processes \
		scripts/run-smoke-tests scripts/run-test-files \
		scripts/check-commit-subjects scripts/evaluate-reviewer \
		tests/fixtures/gh
	$(PYTHON) scripts/check-commit-subjects
	$(PYTHON) -m unittest -q tests.unit.test_ci_groups \
		tests.unit.test_repository_rules

venv:
	@command -v uv >/dev/null 2>&1 || { echo "make venv needs uv, which is not on PATH" >&2; exit 1; }
	uv venv --clear --python 3.11 --seed .venv
	uv pip install --python .venv/bin/python 'setuptools>=77' \
		'pycodestyle==2.15.0'
