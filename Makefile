.PHONY: install test lint typecheck security audit check

install:  ## venv exactly as in uv.lock, plus the git hooks
	uv sync --locked
	uv run pre-commit install

test:
	uv run pytest

lint:
	uv run ruff check
	uv run ruff format --check

typecheck:
	uv run mypy

security:
	uv run bandit -q -r src

audit:  ## known vulnerabilities in the locked dependencies
	uv run pip-audit

check: lint typecheck test security audit
