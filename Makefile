.PHONY: help check hooks

help: ## List the targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F':.*## ' '{printf "  make %-8s %s\n", $$1, $$2}'

check: ## Lock check, then the test suite (the merge gate)
	uv lock --check
	uv run --extra dev pytest -q

# core.hooksPath is a per-clone setting that every worktree of the clone shares.
hooks: ## Turn on the pre-push hook (make check) for this clone
	git config core.hooksPath .githooks
