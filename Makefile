.PHONY: install dev migrate create-admin create-client reset-mfa signing-key test lint typecheck security audit check

install:  ## venv exactly as in uv.lock, plus the git hooks
	uv sync --locked
	uv run pre-commit install

dev:  ## local only (100.105.22.41); needs .env, copy it from .env.example
	uv run --env-file .env uvicorn --factory cloud.app:build_app \

netbird:
	uv run --env-file .env uvicorn --factory cloud.app:build_app --app-dir src   --host 100.105.22.41 --port 8443 --reload --no-server-header --no-access-log   --ssl-keyfile ~/.local/share/cloud/tls/key.pem --ssl-certfile ~/.local/share/cloud/tls/cert.pem

migrate:  ## applies migrations/*.sql to DATABASE_URL from .env
	PYTHONPATH=src uv run --env-file .env python -m cloud.core.migrations

create-admin:  ## first platform admin on a fresh install; prompts for input
	PYTHONPATH=src uv run --env-file .env python -m cloud.modules.identity.commands.bootstrap

create-client:  ## register a public OIDC client (PKCE); prompts for input
	PYTHONPATH=src uv run --env-file .env python -m cloud.modules.identity.commands.create_client

reset-mfa:  ## remove a user's two-step verification (lost phone); prompts for input
	PYTHONPATH=src uv run --env-file .env python -m cloud.modules.identity.commands.reset_mfa

signing-key:  ## new key for signing ID tokens in CLOUD_SIGNING_KEYS_DIR (restart after)
	PYTHONPATH=src uv run --env-file .env python -m cloud.modules.identity.oidc.signing_keys

test:  ## needs TEST_DATABASE_URL in .env (a database ending in _test)
	uv run --env-file .env pytest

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

vendor-codemirror:  ## the notes editor, exactly as tools/codemirror/package-lock.json pins it; review the diff
	uv run python tools/vendor_codemirror.py
