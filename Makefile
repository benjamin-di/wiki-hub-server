JUNIT_XML ?= .artifacts/junit.xml

.PHONY: bootstrap check check-lint check-tests check-diff check-browser rollback-check
bootstrap:
	uv sync --locked
check: bootstrap
	$(MAKE) check-lint
	$(MAKE) check-tests
	$(MAKE) check-diff
check-lint:
	uv run --locked python scripts/surface.py check
	uv run --locked ruff check src tests examples scripts/ci-check.py scripts/surface.py
# Eight-vCPU CI guests run eight parallel xdist workers.
TEST_XDIST = $(if $(and $(filter true,$(FLEET_JENKINS)),$(filter ci-build-%,$(NODE_NAME))),-n 8 --maxprocesses=8,-n auto --maxprocesses=4)
BROWSER_TESTS = \
	tests/test_web_browser.py \
	tests/test_web_label_controls.py \
	tests/test_aliases_browser.py::test_preferred_name_editor_sends_version_and_requires_review_after_conflict \
	tests/test_creation_attempts.py::test_creation_retirement_dialog_cancel_focus_and_pending_cleanup \
	$(wildcard tests/test_browser_diagnostics.py)
check-tests:
	uv run --locked pytest $(TEST_XDIST) --dist worksteal --durations=30 --junitxml="$(JUNIT_XML)"
check-diff:
	git diff --check
check-browser: bootstrap
	WIKI_TEST_BROWSER=chromium uv run --locked pytest $(TEST_XDIST) --dist worksteal --durations=30 --junitxml="$(JUNIT_XML)" $(BROWSER_TESTS)
rollback-check: bootstrap
	uv run --locked python scripts/rollback-check.py
