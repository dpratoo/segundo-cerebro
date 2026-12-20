# claude-obsidian deterministic developer entry points.

PYTHON ?= python3
export PYTHONDONTWRITEBYTECODE := 1

# Tests must never inherit the user's real vault selection. Autoingesta
# installs CLAUDE_OBSIDIAN_VAULT globally (in ~/.claude/settings.json), and it
# takes precedence over the current directory, so a test that relies on its
# temporary vault being discovered from cwd would otherwise write to the real
# vault. setup-* targets intentionally keep the caller's environment.
TEST_ENV_VARS := CLAUDE_OBSIDIAN_VAULT CLAUDE_OBSIDIAN_AUTOINGESTA \
	CLAUDE_OBSIDIAN_AUTOINGESTA_EJECUTOR CLAUDE_OBSIDIAN_AUTOINGESTA_AGENTE_PRUEBA \
	CLAUDE_OBSIDIAN_SESSION_CONTEXT CLAUDE_OBSIDIAN_SESSION_CONTEXT_VAULT \
	WIKI_LOCK_VAULT
HERMETIC_ENV := env $(foreach var,$(TEST_ENV_VARS),-u $(var))

.PHONY: help test test-python test-shell test-contracts test-package validate \
	test-file setup-dragonscale setup-retrieve setup-mode

help:
	@echo "claude-obsidian developer targets:"
	@echo "  make test             Run every hermetic Python and shell test, then contracts"
	@echo "  make test-python      Run each tests/test_*.py file in isolation"
	@echo "  make test-shell       Run each tests/test_*.sh file in isolation"
	@echo "  make test-file TEST=tests/test_x.py  Run one test file hermetically"
	@echo "  make test-contracts   Execute canonical product/capability verification"
	@echo "  make test-package     Validate portable skill, hook, and manifest metadata"
	@echo "  make validate         Run package and contract validators without the test suite"
	@echo "  make setup-*          Run an opt-in legacy extension setup helper"

test: test-python test-shell test-contracts test-package
	@echo "All hermetic tests and executable contracts passed."

test-python:
	@set -eu; for test_file in tests/test_*.py; do \
		echo "=== $$test_file ==="; \
		$(HERMETIC_ENV) $(PYTHON) "$$test_file"; \
	done

test-shell:
	@set -eu; for test_file in tests/test_*.sh; do \
		echo "=== $$test_file ==="; \
		$(HERMETIC_ENV) bash "$$test_file"; \
	done

test-file:
	@test -n "$(TEST)" || { echo "Usage: make test-file TEST=tests/test_x.py" >&2; exit 2; }
	@case "$(TEST)" in \
		*.sh) $(HERMETIC_ENV) bash "$(TEST)" ;; \
		*) $(HERMETIC_ENV) $(PYTHON) "$(TEST)" ;; \
	esac

test-contracts:
	@$(HERMETIC_ENV) $(PYTHON) scripts/claude-obsidian.py contracts --check-only
	@$(HERMETIC_ENV) $(PYTHON) scripts/claude-obsidian.py contracts --verify

test-package:
	@$(HERMETIC_ENV) $(PYTHON) scripts/claude-obsidian.py package validate

validate: test-contracts test-package

setup-dragonscale:
	@bash scripts/setup-dragonscale.sh

setup-retrieve:
	@bash scripts/setup-retrieve.sh

setup-mode:
	@bash scripts/setup-mode.sh
