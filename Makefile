.DEFAULT_GOAL := help
.PHONY: help setup check lint format format-check typecheck test backfill update build status sources run web web-check serve

help: ## List targets
	@grep -E '^[a-z-]+:.*## ' $(MAKEFILE_LIST) | awk -F ':.*## ' '{printf "  %-14s %s\n", $$1, $$2}'

setup: ## Install Python and web dependencies
	uv sync
	cd web && npm ci

check: lint format-check typecheck test web-check ## Everything a PR must pass

lint: ## Ruff lint
	uv run ruff check .

format: ## Ruff format (writes)
	uv run ruff format .

format-check: ## Ruff format (check only)
	uv run ruff format --check .

typecheck: ## Pyright
	uv run pyright

test: ## Unit tests
	uv run pytest -q

backfill: ## Download ~10 years of daily quotes from EODData (resumable, about an hour)
	uv run brrr data backfill

update: ## Fetch recent days and rebuild adjusted prices
	uv run brrr data update

build: ## Rebuild adjusted prices, calendar and universe from downloaded quotes
	uv run brrr data build

status: ## Show what market data is on disk
	uv run brrr data status

sources: ## Fetch every signal source that is due
	uv run brrr source run

run: ## Run the scheduler (sources, price refreshes, settlement, agent cycles)
	uv run brrr run

web: ## Build the web UI into web/dist
	cd web && npm run build

web-check: ## Typecheck, test and build the web UI
	cd web && npm run typecheck && npm test && npm run build

serve: web ## Build the UI, then run it with the API and scheduler on http://localhost:8377
	uv run brrr serve
