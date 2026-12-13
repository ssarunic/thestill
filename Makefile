.PHONY: help install install-dev test test-fast test-coverage docs-check lint format typecheck typecheck-baseline check clean clean-all run-mcp corpus-backfill rebuild-entity-pages

# Default target
.DEFAULT_GOAL := help

# Colors for output
CYAN := \033[0;36m
GREEN := \033[0;32m
YELLOW := \033[0;33m
RESET := \033[0m

help: ## Show this help message
	@echo "$(CYAN)Thestill - Development Makefile$(RESET)"
	@echo ""
	@echo "$(GREEN)Available targets:$(RESET)"
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | sort | awk 'BEGIN {FS = ":.*?## "}; {printf "  $(CYAN)%-20s$(RESET) %s\n", $$1, $$2}'

install: ## Install package in development mode
	./venv/bin/pip install -e .

install-dev: ## Install package with development dependencies
	./venv/bin/pip install -e ".[dev,postgres]"
	./venv/bin/pre-commit install || true

test: ## Run all tests with coverage report
	./venv/bin/pytest --cov=thestill --cov-report=term-missing --cov-report=html:reports/coverage --ignore=tests/e2e

test-fast: ## Run tests without coverage (faster)
	./venv/bin/pytest -v --ignore=tests/e2e

test-unit: ## Run unit tests only
	./venv/bin/pytest tests/unit --cov=thestill --cov-report=term-missing

test-integration: ## Run integration tests only
	./venv/bin/pytest tests/integration --cov=thestill --cov-report=term-missing

test-e2e: ## Run E2E tests (requires running server)
	node tests/e2e/web/test_web_auth.cjs

docs-check: ## Cross-check user docs against the code (doc-drift suite)
	./venv/bin/pytest tests/docs -q --no-cov

test-coverage: ## Run tests and open HTML coverage report
	./venv/bin/pytest --cov=thestill --cov-report=html:reports/coverage --ignore=tests/e2e
	@echo "$(GREEN)Opening coverage report...$(RESET)"
	open reports/coverage/index.html || xdg-open reports/coverage/index.html

lint: ## Run linters (ruff + pylint); `make typecheck` runs the type gate
	@echo "$(CYAN)Running ruff...$(RESET)"
	./venv/bin/ruff check thestill/ --ignore ANN401
	@echo "$(CYAN)Running pylint...$(RESET)"
	./venv/bin/pylint thestill/

format: ## Format code with black and isort
	@echo "$(CYAN)Running black...$(RESET)"
	./venv/bin/black thestill/ tests/
	@echo "$(CYAN)Running isort...$(RESET)"
	./venv/bin/isort thestill/ tests/

typecheck: ## Strict mypy + ruff Any-ban, gated against typing-baseline.json (as CI runs it)
	./venv/bin/python scripts/type_ratchet.py

typecheck-baseline: ## Shrink typing-baseline.json after fixing type errors (refuses to add new ones)
	./venv/bin/python scripts/type_ratchet.py --update

check: ## Run all checks (format, lint, test) - use before committing
	@echo "$(YELLOW)Running all checks...$(RESET)"
	@echo ""
	@echo "$(CYAN)Step 1/4: Formatting code...$(RESET)"
	@make format
	@echo ""
	@echo "$(CYAN)Step 2/4: Running linters...$(RESET)"
	@make lint
	@echo ""
	@echo "$(CYAN)Step 3/4: Running type checks...$(RESET)"
	@make typecheck
	@echo ""
	@echo "$(CYAN)Step 4/4: Running tests...$(RESET)"
	@make test
	@echo ""
	@echo "$(GREEN)✓ All checks passed!$(RESET)"

pre-commit: ## Run pre-commit hooks on all files
	./venv/bin/pre-commit run --all-files || true

clean: ## Clean generated files (cache, coverage, etc.)
	@echo "$(YELLOW)Cleaning generated files...$(RESET)"
	rm -rf .pytest_cache
	rm -rf .mypy_cache
	rm -rf htmlcov
	rm -rf reports
	rm -rf .coverage
	rm -rf dist
	rm -rf build
	rm -rf *.egg-info
	find . -type d -name __pycache__ -exec rm -rf {} +
	find . -type f -name "*.pyc" -delete
	@echo "$(GREEN)✓ Cleaned!$(RESET)"

clean-all: clean ## Clean everything including data directory
	@echo "$(YELLOW)WARNING: This will delete all downloaded/processed data!$(RESET)"
	@read -p "Are you sure? [y/N] " -n 1 -r; \
	echo; \
	if [[ $$REPLY =~ ^[Yy]$$ ]]; then \
		rm -rf data/original_audio/*; \
		rm -rf data/downsampled_audio/*; \
		rm -rf data/raw_transcripts/*; \
		rm -rf data/clean_transcripts/*; \
		rm -rf data/summaries/*; \
		echo "$(GREEN)✓ All data cleaned!$(RESET)"; \
	else \
		echo "$(YELLOW)Cancelled.$(RESET)"; \
	fi

run-mcp: ## Run the MCP server
	./venv/bin/thestill-mcp

# ---------------------------------------------------------------------------
# Spec #28 §2.10 — corpus chunk index (sqlite-vec)
# ---------------------------------------------------------------------------
# Replaces the qmd shell-out from Phase 2 with an in-process SQLite +
# sqlite-vec backend. Embeddings are written into the ``chunks`` table
# of the existing podcasts.db; no external services or daemons.

corpus-backfill: ## Embed and index every cleaned-transcript episode into chunks.
	./venv/bin/thestill chunks backfill

rebuild-entity-pages: ## Regenerate Obsidian entity Markdown pages from the entity DB.
	./venv/bin/thestill rebuild-entity-pages

# Development shortcuts
dev-refresh: ## Quick: Refresh all podcast feeds
	./venv/bin/thestill refresh

dev-download: ## Quick: Download new episodes
	./venv/bin/thestill download

dev-status: ## Quick: Show system status
	./venv/bin/thestill status

dev-list: ## Quick: List all podcasts
	./venv/bin/thestill list
