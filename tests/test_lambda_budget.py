"""One invocation must not cost more monitoring than its own schedule slot.

EventBridge fires once a minute, and the DynamoDB lease means whatever one
invocation does, the ones behind it skip. Two ways that turns into lost
monitoring:

- **A wait with no ceiling.** Every wait in the routine path used to inherit a
  library default sized for a human at a terminal rather than for a cron job:
  aiohttp's 300-second request ceiling, botocore's 60s/60s with five attempts,
  and nothing capping the invocation as a whole. Observed at 175 seconds
  against a 1.35-second average -- three schedules of no monitoring.
- **A lease nobody releases.** The lock write is conditional, so a retry after
  a lost response fails a condition its own first attempt made false. Mistaking
  that for another invocation's lease strands this one's for the full 660s.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from lr4_diagnostics import lambda_handler
from lr4_diagnostics.autoreset import RecoveryPolicy
from lr4_diagnostics.lambda_handler import (
    _AWS_TIMEOUT,
    _HTTP_TIMEOUT,
    _ROUTINE_BUDGET_SECONDS,
    _run_once,
)

#: What EventBridge is configured for in `infra/main.tf`.
SCHEDULE_SECONDS = 60.0

HEALTHY: dict[str, Any] = {
    "robotStatus": "ROBOT_IDLE",
    "displayCode": "DC_MODE_IDLE",
    "robotCycleStatus": "CYCLE_IDLE",
    "litterLevel": 454.0,
    "isBonnetRemoved": False,
}
LATCHED: dict[str, Any] = {
    "robotStatus": "ROBOT_CAT_DETECT_DELAY",
    "displayCode": "DC_CAT_DETECT_30M",
    "robotCycleStatus": "CYCLE_IDLE",
    "litterLevel": 452.0,
    "isBonnetRemoved": False,
}


class FakeTable:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict[str, Any]] = {}
        #: Set by a test to stand in for what the conditional lock write does.
        #: Only the LOCK write is routed through it.
        self.lock_write: Callable[[FakeTable, dict[str, Any]], None] | None = None

    def get_item(self, *, Key: dict[str, str], **_: Any) -> dict[str, Any]:  # noqa: N803
        item = self.items.get((Key["robot_id"], Key["recorded_at"]))
        return {} if item is None else {"Item": item}

    def put_item(self, *, Item: dict[str, Any], **_: Any) -> None:  # noqa: N803
        if self.lock_write is not None and Item["recorded_at"] == "LOCK":
            self.lock_write(self, Item)
            return
        self.items[(Item["robot_id"], Item["recorded_at"])] = Item

    def delete_item(self, *, Key: dict[str, str], **_: Any) -> None:  # noqa: N803
        self.items.pop((Key["robot_id"], Key["recorded_at"]), None)

    @property
    def lease_held(self) -> bool:
        return ("CONTROL", "LOCK") in self.items


class _ConditionalCheckFailedException(Exception):
    pass


class FakeDynamoDB:
    """Enough of `boto3.resource("dynamodb")` for one invocation."""

    def __init__(self, table: FakeTable) -> None:
        self._table = table
        self.config: Any = None
        exceptions = type(
            "Exceptions",
            (),
            {"ConditionalCheckFailedException": _ConditionalCheckFailedException},
        )
        client = type("Client", (), {"exceptions": exceptions()})
        self.meta = type("Meta", (), {"client": client()})()

    def Table(self, _name: str) -> FakeTable:  # noqa: N802 - AWS API spelling
        return self._table


class FakeSecrets:
    def __init__(self) -> None:
        self.config: Any = None
        self.updated: list[str] = []
        self.reads = 0

    def get_secret_value(self, *, SecretId: str) -> dict[str, str]:  # noqa: N803
        del SecretId
        self.reads += 1
        return {"SecretString": json.dumps({"username": "u", "password": "p"})}

    def update_secret(self, *, SecretId: str, SecretString: str) -> None:  # noqa: N803
        del SecretId
        self.updated.append(SecretString)


class FakeRobot:
    serial = "LR4C-TEST-0001"

    def __init__(self, state: dict[str, Any]) -> None:
        # Copied, not aliased: a test that swaps the unit into another state
        # mid-run would otherwise rewrite the shared constant it was built from.
        self._state = dict(state)
        self.refreshes = 0
        self.resets = 0

    async def refresh(self) -> None:
        self.refreshes += 1

    async def reset(self) -> None:
        self.resets += 1

    def to_dict(self) -> dict[str, Any]:
        return dict(self._state)


class FakeAccount:
    def __init__(self, robot: FakeRobot) -> None:
        self.robots = [robot]
        self.session = object()
        self.disconnected = False

    async def disconnect(self) -> None:
        self.disconnected = True


class FakeClientSession:
    """Records the timeout it was built with, and whether it was closed."""

    instances: list[FakeClientSession] = []

    def __init__(self, *, timeout: Any = None) -> None:
        self.timeout = timeout
        self.closed = False
        FakeClientSession.instances.append(self)

    async def close(self) -> None:
        self.closed = True


def _harness(
    monkeypatch: pytest.MonkeyPatch,
    *,
    state: dict[str, Any],
    armed: bool = False,
    rezero_armed: bool = False,
    activity: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
    summary: Callable[[], Awaitable[list[dict[str, Any]]]] | None = None,
) -> tuple[FakeTable, FakeRobot, FakeSecrets]:
    """Wire `_run_once` to fakes, leaving every decision gate real."""
    table = FakeTable()
    dynamodb = FakeDynamoDB(table)
    secrets = FakeSecrets()
    robot = FakeRobot(state)
    account = FakeAccount(robot)

    def resource(_name: str, *, config: Any = None) -> FakeDynamoDB:
        dynamodb.config = config
        return dynamodb

    def client(_name: str, *, config: Any = None) -> FakeSecrets:
        secrets.config = config
        return secrets

    async def fetch_activity(_session: Any, _serial: str, **_: Any) -> list[dict[str, Any]]:
        return [] if activity is None else await activity()

    async def fetch_history(_session: Any, _serial: str, **_: Any) -> list[dict[str, Any]]:
        return []

    async def fetch_summary(_session: Any, _serial: str, **_: Any) -> list[dict[str, Any]]:
        return [] if summary is None else await summary()

    async def connect(*_args: Any, **_kwargs: Any) -> FakeAccount:
        return account

    monkeypatch.setenv("WATCHDOG_STATE_TABLE", "watchdog")
    monkeypatch.setenv("WHISKER_SECRET_ARN", "arn:aws:secretsmanager:test")
    monkeypatch.setenv("WATCHDOG_ARMED", "true" if armed else "false")
    monkeypatch.setenv("WATCHDOG_REZERO_ARMED", "true" if rezero_armed else "false")
    monkeypatch.setattr(lambda_handler.boto3, "resource", resource)
    monkeypatch.setattr(lambda_handler.boto3, "client", client)
    # Each test starts cold: a secret cached by an earlier test would hide reads.
    monkeypatch.setattr(lambda_handler, "_credential_cache", {})
    monkeypatch.setattr(lambda_handler, "LitterRobot4", FakeRobot)
    monkeypatch.setattr(lambda_handler, "fetch_activity", fetch_activity)
    monkeypatch.setattr(lambda_handler, "fetch_history_download", fetch_history)
    monkeypatch.setattr(lambda_handler, "fetch_summary", fetch_summary)
    monkeypatch.setattr(lambda_handler, "_connect", connect)
    monkeypatch.setattr(lambda_handler, "ClientSession", FakeClientSession)
    FakeClientSession.instances = []
    return table, robot, secrets


def _stuck_state(now: float) -> dict[str, Any]:
    """A latch old enough to be past every persistence and quiet-period gate."""
    return {
        "robot_id": lambda_handler.pseudonym(FakeRobot.serial),
        "recorded_at": "STATE",
        "watchdog": json.dumps(
            {
                "latched_since": now - 5_000,
                "bonnet_secure": True,
                "last_cat_activity": now - 5_000,
                "attempts": [],
                "consecutive_failures": 0,
            }
        ),
    }


def test_whisker_requests_cannot_outlive_a_schedule_slot() -> None:
    """aiohttp's default is 300s per request; the schedule fires every 60."""
    assert _HTTP_TIMEOUT.total is not None
    assert _HTTP_TIMEOUT.total < SCHEDULE_SECONDS


def test_aws_calls_cannot_outlive_a_schedule_slot() -> None:
    """These are synchronous, so `asyncio.timeout` cannot bound them."""
    # `Config` sets its options dynamically, so it has nothing to type against.
    config: Any = _AWS_TIMEOUT
    worst_case = config.retries["max_attempts"] * (config.connect_timeout + config.read_timeout)
    assert worst_case < SCHEDULE_SECONDS


def test_the_routine_budget_leaves_room_for_the_next_schedule() -> None:
    assert _ROUTINE_BUDGET_SECONDS < SCHEDULE_SECONDS


def test_a_healthy_check_releases_its_lease_and_closes_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table, robot, _ = _harness(monkeypatch, state=HEALTHY)

    result = asyncio.run(_run_once())

    assert result == {"attempts": 0, "recoveries": 0}
    assert robot.refreshes == 1
    assert not table.lease_held, "the lease must not survive a completed invocation"
    session = FakeClientSession.instances[0]
    assert session.timeout is _HTTP_TIMEOUT, "pylitterbot must not fall back to its own default"
    assert session.closed, "`Session.close` skips a supplied session; closing it is ours to do"


def test_the_boto3_clients_are_built_with_a_bounded_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    table, _, secrets = _harness(monkeypatch, state=HEALTHY)

    asyncio.run(_run_once())

    assert secrets.config is _AWS_TIMEOUT
    assert not table.lease_held


def test_a_stalled_read_is_abandoned_instead_of_running_into_the_next_schedule(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported failure: one wait with no ceiling costs three schedules."""

    async def never_returns() -> list[dict[str, Any]]:
        await asyncio.sleep(3600)
        raise AssertionError("unreachable")

    table, _, _ = _harness(monkeypatch, state=HEALTHY, activity=never_returns)
    monkeypatch.setattr(lambda_handler, "_ROUTINE_BUDGET_SECONDS", 0.05)

    with pytest.raises(TimeoutError):
        asyncio.run(_run_once())

    assert not table.lease_held, "an abandoned invocation must still hand the lease back"
    assert FakeClientSession.instances[0].closed


def test_the_budget_does_not_cut_a_recovery_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recovery is meant to be slow.

    `verify_timeout` alone is five minutes, and both the DynamoDB lease and the
    Lambda timeout are sized for it. A budget that killed a dispatched recovery
    would strand the globe mid-cycle -- worse than the overlap it exists to
    prevent.
    """
    now = lambda_handler.time()
    table, _, _ = _harness(monkeypatch, state=LATCHED, armed=True)
    table.put_item(Item=_stuck_state(now))
    monkeypatch.setattr(lambda_handler, "_ROUTINE_BUDGET_SECONDS", 0.05)
    recovered: list[bool] = []

    async def slow_recovery(*_args: Any, **_kwargs: Any) -> bool:
        await asyncio.sleep(0.3)  # six times the budget
        recovered.append(True)
        return True

    monkeypatch.setattr(lambda_handler, "_recover", slow_recovery)

    result = asyncio.run(_run_once())

    assert recovered == [True], "the dispatched recovery must be allowed to finish"
    assert result == {"attempts": 1, "recoveries": 1}
    assert not table.lease_held


def test_the_stuck_state_this_relies_on_really_does_warrant_acting() -> None:
    """Guard the fixture: a gate change that makes it un-actionable is silent."""
    now = lambda_handler.time()
    watchdog = lambda_handler.Watchdog(RecoveryPolicy(armed=True), now=lambda: now)
    watchdog.restore(json.loads(_stuck_state(now)["watchdog"]))

    assessment = watchdog.assess(lambda_handler.Observation.from_state(now, LATCHED))

    assert assessment.stuck and assessment.should_act


def test_a_retried_lease_write_is_recognised_as_this_invocations_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lock write is conditional, and botocore retries it.

    Attempt one lands and its response is lost; attempt two then fails a
    condition its own predecessor made false. Reading that as another
    invocation's lease strands one this invocation owns for the full 660
    seconds -- and because the skip returns before the `finally` that releases
    it, nothing but the TTL ever clears it.
    """
    table, robot, _ = _harness(monkeypatch, state=HEALTHY)

    def landed_but_reported_failure(current: FakeTable, item: dict[str, Any]) -> None:
        current.items[(item["robot_id"], item["recorded_at"])] = item
        raise _ConditionalCheckFailedException()

    table.lock_write = landed_but_reported_failure

    result = asyncio.run(_run_once())

    assert result == {"attempts": 0, "recoveries": 0}
    assert robot.refreshes == 1, "the check must run rather than skip its own slot"
    assert not table.lease_held, "and must still hand the lease back at the end"


def test_a_lease_held_by_another_invocation_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The gate this rests on: a foreign `lock_id` still means stand down."""
    table, robot, _ = _harness(monkeypatch, state=HEALTHY)
    incumbent = {
        "robot_id": "CONTROL",
        "recorded_at": "LOCK",
        "lock_id": "some-other-invocation",
        "expires_at": int(lambda_handler.time()) + 660,
    }
    table.items[("CONTROL", "LOCK")] = incumbent

    def refuse(_current: FakeTable, _item: dict[str, Any]) -> None:
        raise _ConditionalCheckFailedException()

    table.lock_write = refuse

    result = asyncio.run(_run_once())

    assert result == {"attempts": 0, "recoveries": 0}
    assert robot.refreshes == 0, "two invocations must not read the unit at once"
    assert table.items[("CONTROL", "LOCK")] is incumbent, "nor release each other's lease"


@pytest.mark.parametrize(
    "payload",
    [
        LATCHED,
        {
            "robotStatus": "ROBOT_CLEAN",
            "displayCode": "DC_CAT_DETECT",
            "robotCycleStatus": "CYCLE_DUMP",
            "robotCycleState": "CYCLE_STATE_CAT_DETECT",
            "isBonnetRemoved": False,
            "litterLevel": 453.0,
        },
        {
            "robotStatus": "ROBOT_CLEAN",
            "displayCode": "DC_MODE_CYCLE",
            "robotCycleStatus": "CYCLE_IDLE",
            "isBonnetRemoved": False,
        },
    ],
)
def test_deployed_grace_is_fifteen_minutes(
    monkeypatch: pytest.MonkeyPatch, payload: dict[str, Any]
) -> None:
    monkeypatch.delenv("WATCHDOG_RECOVERY_GRACE_SECONDS", raising=False)
    policy = lambda_handler._recovery_policy(armed=True, rezero_armed=False)
    assert policy.latch_grace == policy.stall_grace == policy.max_cycle_seconds == 900
    wt = lambda_handler.Watchdog(policy)
    wt.assess(lambda_handler.Observation.from_state(0, payload))
    assert not wt.assess(lambda_handler.Observation.from_state(899, payload)).stuck
    assessment = wt.assess(lambda_handler.Observation.from_state(900, payload))
    assert assessment.stuck and assessment.should_act


def test_deployed_interruption_honours_cat_activity_and_hardware_fault(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lr4_diagnostics.autoreset import Observation, Watchdog

    monkeypatch.delenv("WATCHDOG_RECOVERY_GRACE_SECONDS", raising=False)
    policy = lambda_handler._recovery_policy(armed=True, rezero_armed=False)
    interrupted = {
        "robotStatus": "ROBOT_CLEAN",
        "displayCode": "DC_CAT_DETECT",
        "robotCycleStatus": "CYCLE_DUMP",
        "robotCycleState": "CYCLE_STATE_CAT_DETECT",
        "isBonnetRemoved": False,
    }
    wt = Watchdog(policy)
    wt.assess(Observation.from_state(0, interrupted))
    wt.note_cat_activity(at=890)
    verdict = wt.assess(Observation.from_state(900, interrupted))
    assert verdict.stuck and not verdict.should_act
    assert "cat activity" in (verdict.blocked_by or "")
    verdict = wt.assess(Observation.from_state(1500, interrupted | {"pinchStatus": "BLOCKED"}))
    assert verdict.stuck and not verdict.should_act
    assert "hardware fault" in (verdict.blocked_by or "")


def test_deployed_recovery_grace_can_be_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("WATCHDOG_RECOVERY_GRACE_SECONDS", "1200")
    policy = lambda_handler._recovery_policy(armed=True, rezero_armed=False)
    assert policy.latch_grace == policy.stall_grace == policy.max_cycle_seconds == 1200
    assert policy.quiet_period == RecoveryPolicy.quiet_period
    assert policy.cooldown == RecoveryPolicy.cooldown


@pytest.mark.parametrize("value", ["0", "nan", "inf", "-inf", "foo"])
def test_invalid_deployed_grace_fails_closed(monkeypatch: pytest.MonkeyPatch, value: str) -> None:
    monkeypatch.setenv("WATCHDOG_RECOVERY_GRACE_SECONDS", value)
    with pytest.raises((ValueError, RuntimeError), match="WATCHDOG_RECOVERY_GRACE_SECONDS"):
        lambda_handler._recovery_policy(armed=True, rezero_armed=False)


@pytest.mark.parametrize("payload", [HEALTHY, LATCHED])
def test_persisted_escalation_is_reported_even_when_not_dispatching(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, payload: dict[str, Any]
) -> None:
    from time import time

    table, robot, _ = _harness(monkeypatch, state=payload, armed=True)
    state = _stuck_state(time())
    saved = json.loads(state["watchdog"])
    saved["consecutive_failures"] = 3
    state["watchdog"] = json.dumps(saved)
    table.put_item(Item=state)
    result = asyncio.run(_run_once())
    assert result["attempts"] == 0
    assert robot.resets == 0
    assert "WATCHDOG_ESCALATED failures=3" in caplog.text


def test_a_deferred_failure_that_escalates_still_reports_the_alarm(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from time import time

    table, robot, _ = _harness(monkeypatch, state=LATCHED, armed=True)
    now = time()
    state = _stuck_state(now)
    saved = json.loads(state["watchdog"])
    saved.update(consecutive_failures=2, awaiting_verdict=True, last_attempt=now - 1200)
    state["watchdog"] = json.dumps(saved)
    table.put_item(Item=state)
    result = asyncio.run(_run_once())
    assert result["attempts"] == 0
    assert robot.resets == 0
    assert "WATCHDOG_ESCALATED failures=3" in caplog.text


def test_owner_rearm_clears_only_current_lockout_and_is_not_replayed(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from time import time

    clear = HEALTHY | {
        "globeMotorFaultStatus": "FAULT_CLEAR",
        "pinchStatus": "CLEAR",
        "USBFaultStatus": "CLEAR",
    }
    table, robot, _ = _harness(monkeypatch, state=clear, armed=True, rezero_armed=True)
    now = time()
    deadline = now + 600
    monkeypatch.setenv("WATCHDOG_REARM_UNTIL", str(deadline))
    state = _stuck_state(now)
    old = json.loads(state["watchdog"])
    old.update(consecutive_failures=3, last_attempt=now - 120, attempts=[now - 120])
    state["watchdog"] = json.dumps(old)
    table.put_item(Item=state)

    assert asyncio.run(_run_once()) == {"attempts": 0, "recoveries": 0}
    assert robot.resets == 0
    saved = json.loads(table.items[(state["robot_id"], "STATE")]["watchdog"])
    assert saved["consecutive_failures"] == 0
    assert saved["attempts"] == old["attempts"]
    assert saved["last_attempt"] == old["last_attempt"]
    assert saved["last_rearm_until"] == deadline
    assert "WATCHDOG_REARMED" in caplog.text

    # Even a new lockout during the request's original validity cannot be
    # silently cleared a second time by that request.
    saved["consecutive_failures"] = 3
    state = table.items[(state["robot_id"], "STATE")]
    state["watchdog"] = json.dumps(saved)
    asyncio.run(_run_once())
    assert (
        json.loads(table.items[(state["robot_id"], "STATE")]["watchdog"])["consecutive_failures"]
        == 3
    )


@pytest.mark.parametrize(
    "override",
    [
        {"robotStatus": "ROBOT_CAT_DETECT"},
        {"displayCode": "DC_CAT_DETECT_30M"},
        {"isBonnetRemoved": True},
        {"litterLevel": 150.0},
        {"litterLevel": None},
        {"globeMotorFaultStatus": "FAULT_TIMEOUT"},
        {"pinchStatus": None},
        {"robotCycleStatus": None},
    ],
)
def test_owner_rearm_refuses_unsafe_or_incomplete_state(
    monkeypatch: pytest.MonkeyPatch, override: dict[str, Any]
) -> None:
    from time import time

    clear = HEALTHY | {
        "globeMotorFaultStatus": "FAULT_CLEAR",
        "pinchStatus": "CLEAR",
        "USBFaultStatus": "CLEAR",
    }
    table, robot, _ = _harness(monkeypatch, state=clear | override, armed=True)
    now = time()
    monkeypatch.setenv("WATCHDOG_REARM_UNTIL", str(now + 600))
    state = _stuck_state(now)
    saved = json.loads(state["watchdog"])
    saved["consecutive_failures"] = 3
    state["watchdog"] = json.dumps(saved)
    table.put_item(Item=state)
    asyncio.run(_run_once())
    assert robot.resets == 0
    assert (
        json.loads(table.items[(state["robot_id"], "STATE")]["watchdog"])["consecutive_failures"]
        == 3
    )


@pytest.mark.parametrize("offset", [-1, 0, 7200, float("nan"), float("inf")])
def test_owner_rearm_invalid_or_expired_request_is_inert(offset: float) -> None:
    from lr4_diagnostics.autoreset import Observation, Watchdog

    now = 10_000.0
    wd = Watchdog(RecoveryPolicy(armed=True))
    for _ in range(3):
        wd.note_recovery_failed()
    assert not wd.rearm_after_supervised_cycle(Observation.from_state(now, HEALTHY), now + offset)
    assert wd.escalated


def test_owner_rearm_does_not_ignore_recent_cat_activity() -> None:
    from lr4_diagnostics.autoreset import Observation, Watchdog

    now = 10_000.0
    wd = Watchdog(RecoveryPolicy(armed=True))
    for _ in range(3):
        wd.note_recovery_failed()
    wd.note_cat_activity(now - 30)
    assert not wd.rearm_after_supervised_cycle(Observation.from_state(now, HEALTHY), now + 600)
    assert wd.escalated


def test_consumes_already_unlocked_request_without_clearing_partial_failures() -> None:
    from lr4_diagnostics.autoreset import Observation, Watchdog

    now = 10_000.0
    wd = Watchdog(RecoveryPolicy(armed=True))
    wd.note_recovery_failed()
    assert wd.rearm_after_supervised_cycle(Observation.from_state(now, HEALTHY), now + 600)
    assert wd.consecutive_failures == 1
    for _ in range(2):
        wd.note_recovery_failed()
    assert not wd.rearm_after_supervised_cycle(Observation.from_state(now + 1, HEALTHY), now + 600)
    assert wd.escalated
