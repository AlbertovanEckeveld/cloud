# ADR-0001: Stack en tooling

- **Status:** Geaccepteerd
- **Datum:** 2026-12-20

## Context

Het project begint opnieuw vanaf een lege repository. `CLAUDE.md` legt de
stack al grotendeels vast; dit ADR legt vast wat daar in bouwstap 1 bij is
besloten en waarom.

## Besluit

- **Python 3.14.** Op de ontwikkelmachine staat 3.14. Alle geplande
  dependencies (onder andere psycopg en argon2-cffi) hebben wheels voor 3.14.
- **uv als pakketbeheerder, met `uv.lock`.** De lockfile pint elke versie
  met hashes, en `make install` gebruikt `uv sync --locked`: er wordt nooit
  stilletjes een andere versie geïnstalleerd. Dat beperkt het
  supply-chain-risico.
- **Geen build-backend** (`package = false`): de app draait vanuit `src/`,
  er wordt geen wheel gebouwd.
- **Make als enig ingangspunt:** `make check` draait ruff, mypy `--strict`,
  pytest (minimaal 85% coverage), bandit en pip-audit.
- **gitleaks via pre-commit** blokkeert secrets vóór ze in de git-historie komen.
- **Configuratie met alleen de standaardbibliotheek** (`core/config.py`), geen
  pydantic-settings. uv laadt `.env` lokaal (`--env-file`); python-dotenv is
  niet nodig.
- **Testen van de ASGI-app zonder HTTP-client:** de tests roepen de app direct
  aan, zodat `httpx` niet nodig is.

## Gevolgen

- Iedereen die ontwikkelt, heeft uv nodig.
- gitleaks draait alleen lokaal; wie `--no-verify` gebruikt, slaat het over.
  Een controle in CI is voor later.
- Coverage wordt op het totaal gecontroleerd, nog niet per module.
