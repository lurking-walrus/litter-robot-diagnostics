"""The Whisker secret is read from Secrets Manager once an hour, not once a minute.

Each `GetSecretValue` is a KMS request, and reading the secret on every
schedule used most of the account's monthly KMS free tier in nine days.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from test_lambda_budget import HEALTHY, FakeAccount, _harness

from lr4_diagnostics import lambda_handler
from lr4_diagnostics.lambda_handler import _CREDENTIAL_TTL_SECONDS, _run_once


def _clock(monkeypatch: pytest.MonkeyPatch, start: float) -> list[float]:
    now = [start]
    monkeypatch.setattr(lambda_handler, "time", lambda: now[0])
    return now


def test_a_warm_container_reuses_the_secret_between_schedules(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _table, _robot, secrets = _harness(monkeypatch, state=HEALTHY)
    now = _clock(monkeypatch, 1_000_000.0)

    for _ in range(5):
        asyncio.run(_run_once())
        now[0] += 60

    assert secrets.reads == 1


def test_the_secret_is_read_again_once_the_cached_copy_is_an_hour_old(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _table, _robot, secrets = _harness(monkeypatch, state=HEALTHY)
    now = _clock(monkeypatch, 1_000_000.0)

    asyncio.run(_run_once())
    now[0] += _CREDENTIAL_TTL_SECONDS
    asyncio.run(_run_once())

    assert secrets.reads == 2


def test_a_failed_connect_drops_the_cached_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """A changed password must reach the next schedule, not wait out the hour."""
    _table, _robot, secrets = _harness(monkeypatch, state=HEALTHY)
    _clock(monkeypatch, 1_000_000.0)

    async def refuse(*_args: Any, **_kwargs: Any) -> Any:
        raise RuntimeError("login refused")

    monkeypatch.setattr(lambda_handler, "_connect", refuse)
    with pytest.raises(RuntimeError):
        asyncio.run(_run_once())
    with pytest.raises(RuntimeError):
        asyncio.run(_run_once())

    assert secrets.reads == 2
    assert "arn:aws:secretsmanager:test" not in lambda_handler._credential_cache


def test_a_refreshed_token_is_saved_and_kept_for_the_next_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _table, robot, secrets = _harness(monkeypatch, state=HEALTHY)
    _clock(monkeypatch, 1_000_000.0)
    seen: list[Any] = []

    async def connect(credentials: dict[str, Any], save_token: Any, *_: Any) -> Any:
        seen.append(credentials.get("token"))
        save_token({"refresh_token": f"t{len(seen)}"})
        return FakeAccount(robot)

    monkeypatch.setattr(lambda_handler, "_connect", connect)
    asyncio.run(_run_once())
    asyncio.run(_run_once())

    assert secrets.reads == 1
    assert len(secrets.updated) == 2, "a new token is still written back to the secret"
    assert json.loads(secrets.updated[0])["token"] == {"refresh_token": "t1"}
    assert seen == [None, {"refresh_token": "t1"}], "the second run starts from the saved token"
