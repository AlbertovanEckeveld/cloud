"""`make reset-mfa`: the server's operator removes someone's second factor."""

import time
import uuid

import pyotp
import pytest
from psycopg import AsyncConnection

from cloud.core.config import Secret
from cloud.modules.identity.accounts import service as accounts_service
from cloud.modules.identity.commands import reset_mfa
from cloud.modules.identity.mfa import service as mfa_service
from cloud.modules.identity.mfa import totp
from config_support import random_mfa_key
from identity_support import seed_user


async def user_with_totp(url: str) -> str:
    key = random_mfa_key()
    name = f"r{uuid.uuid4().hex[:12]}"
    async with await AsyncConnection.connect(url) as conn:
        user = await seed_user(conn, name)
        enrollment = await mfa_service.begin_totp(conn, key, user.id)
        previous = pyotp.TOTP(enrollment.secret).at(time.time() - totp.STEP_SECONDS)
        await mfa_service.confirm_totp(conn, key, user.id, previous)
        await conn.commit()
    return name


async def has_totp(url: str, name: str) -> bool:
    async with await AsyncConnection.connect(url) as conn:
        user = await accounts_service.find_user(conn, name)
        assert user is not None
        return await mfa_service.has_totp(conn, user.id)


@pytest.mark.asyncio
async def test_command_resets_after_confirmation(
    migrated_database: Secret,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    url = migrated_database.reveal()
    name = await user_with_totp(url)
    answers = iter([name, "yes"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    assert await reset_mfa.run({"DATABASE_URL": url}) == 0

    assert f"reset two-step verification of {name}" in capsys.readouterr().out
    assert await has_totp(url, name) is False


@pytest.mark.asyncio
@pytest.mark.parametrize("answer", ["", "no", "y", "YES "])
async def test_command_does_nothing_without_a_clear_yes(
    migrated_database: Secret,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    answer: str,
) -> None:
    url = migrated_database.reveal()
    name = await user_with_totp(url)
    answers = iter([name, answer])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    assert await reset_mfa.run({"DATABASE_URL": url}) == 1

    assert "reset-mfa: cancelled" in capsys.readouterr().err
    assert await has_totp(url, name) is True


@pytest.mark.asyncio
async def test_command_reports_an_unknown_user(
    migrated_database: Secret,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    answers = iter(["nobody-at-all", "yes"])
    monkeypatch.setattr("builtins.input", lambda prompt: next(answers))

    assert await reset_mfa.run({"DATABASE_URL": migrated_database.reveal()}) == 1

    assert "reset-mfa: user does not exist" in capsys.readouterr().err


@pytest.mark.asyncio
async def test_command_reports_invalid_config(
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert await reset_mfa.run({}) == 1

    assert "DATABASE_URL" in capsys.readouterr().err
