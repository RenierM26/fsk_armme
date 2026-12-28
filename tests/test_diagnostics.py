"""Exercise ArmME's local monitoring summaries in a real Home Assistant registry."""

import asyncio
from datetime import datetime
import json
from unittest.mock import Mock

import pytest

from custom_components.fsk_armme import coordinator, session_recovery
from custom_components.fsk_armme.const import CONF_SESSION_UNCONFIRMED, DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)
from custom_components.fsk_armme.health import FailureReason, poll_reason
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import EntityStateAttribute
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.entity_component import async_update_entity

from .conftest import PANEL, USER, Panel, require_state
from .test_automatic_recovery import RecoveryClock
from .test_connectivity import fail_connections
from .test_health import _entity
from .test_monitoring import configure, sensor
from .test_single_partition import alarm, enroll, single_only


def _panel_device(hass: HomeAssistant, entry: ArmmeConfigEntry) -> dr.DeviceEntry:
    """Use the same device the integration registered."""
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "TEST-42"), entry.entry_id
    )
    assert device is not None
    return device


async def test_device_report(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Count disabled, absent, unknown and unavailable entities without state dumps."""
    panel.calls.clear()
    device = _panel_device(hass, entry)
    report = await async_get_device_diagnostics(hass, entry, device)
    assert report["monitoring_mode"] == "bulk"
    counts = report["entity_summary"]
    assert set(counts) == {"sensor", "alarm_control_panel", "switch", "binary_sensor"}
    assert counts["sensor"] == {
        "total": 10,
        "diagnostic": 10,
        "disabled": 2,
        "not_loaded": 0,
        "unknown": 0,
        "unavailable": 0,
        "reporting": 8,
    }
    assert counts["alarm_control_panel"]["reporting"] == 2
    hass.states.async_set(_entity(hass, "signal_sim1"), "unknown")
    hass.states.async_set(_entity(hass, "signal_sim2"), "unavailable")
    hass.states.async_remove(_entity(hass, "system_voltage"))
    hass.states.async_set(
        _entity(hass, "com_version"), "sensitive-value", {"private": "secret"}
    )
    report = await async_get_device_diagnostics(hass, entry, device)
    sensors = report["entity_summary"]["sensor"]
    assert sensors["disabled"] == 2
    assert sensors["unknown"] == sensors["unavailable"] == sensors["not_loaded"] == 1
    assert sensors["reporting"] == 5
    assert report["partition_monitoring"]["access_check_due_in_seconds"] is None
    text = json.dumps(report)
    for private in (
        *USER.values(),
        PANEL["panel_code"],
        "sensitive-value",
        "secret",
        device.id,
        entry.entry_id,
        "TEST-42",
        "Garage",
        "Front door",
        "test_panel",
        "test-refresh",
        "test-only",
        "disarmed",
        "Bypassed",
        "AwayArmed",
    ):
        assert private not in text
    other = Mock(spec=dr.DeviceEntry, config_entry_id="different-entry")
    assert await async_get_device_diagnostics(hass, entry, other) == {}
    assert not panel.calls


async def test_monitoring_incident(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep the start across retries and the first success across healthy polls."""
    connection = _entity(hass, "connection_status")
    state = require_state(hass, connection)
    assert state.attributes["monitoring_mode"] == "bulk"
    assert "last_failure_reason" not in state.attributes
    monitor = entry.runtime_data
    fail_connections(monkeypatch, "Open", 1)
    await monitor.async_refresh()
    state = require_state(hass, connection)
    assert state.attributes["last_failure_reason"] == "open_not_sent"
    at = state.attributes["failure_started_at"]
    assert datetime.fromisoformat(at).tzinfo is not None
    start = monitor.incident.started_at
    panel.fail["PartitionStatusAll"] = 503, {"Message": "sensitive-response"}
    await monitor.async_refresh()
    state = require_state(hass, connection)
    assert state.attributes["last_failure_reason"] == "cannot_connect"
    assert "recovered_at" not in state.attributes
    assert monitor.incident.started_at == start
    assert state.attributes["failure_started_at"] == at
    panel.calls.clear()
    await async_update_entity(hass, connection)
    report = await async_get_device_diagnostics(hass, entry, _panel_device(hass, entry))
    assert report["poll_health"]["last_failure_reason"] == "cannot_connect"
    assert report["entity_summary"]["alarm_control_panel"]["unavailable"] == 2
    assert not report["partition_monitoring"]["primary_reporting"]
    assert "sensitive-response" not in json.dumps(report)
    assert not panel.calls

    panel.fail.clear()
    await monitor.async_refresh()
    recovered = monitor.poll_health.last_success
    assert recovered is not None
    await monitor.async_refresh()
    state = require_state(hass, connection)
    assert state.state == "monitoring"
    assert state.attributes["recovered_at"] == recovered.isoformat(timespec="seconds")
    assert monitor.incident.recovered_at == recovered
    assert state.attributes["last_failure_reason"] == "cannot_connect"
    assert state.attributes["failure_started_at"] == at
    panel.fail["Open"] = 200, {"Succeeded": False}
    await monitor.async_refresh()
    assert monitor.incident.started_at != start
    state = require_state(hass, connection)
    assert state.attributes["last_failure_reason"] == "open_rejected"
    assert "recovered_at" not in state.attributes


async def test_assignment_summary(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Separate configured, eligible and reporting extras from primary access."""
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    single_only(panel)
    entry = await enroll(hass, 7)
    await configure(hass, entry, partition="7", extra_partitions=["1"], read_only=True)
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["partition_monitoring"] == {
        "primary_assigned": True,
        "primary_reporting": True,
        "extras_configured": 1,
        "extras_eligible": 1,
        "extras_reporting": 1,
        "access_check_due_in_seconds": 900,
    }
    assert (
        require_state(hass, _entity(hass, "connection_status")).attributes[
            "monitoring_mode"
        ]
        == "single"
    )
    panel.devices[0]["PartitionAccess"] = [{"Partition": 7}]
    now += 900
    await entry.runtime_data.async_refresh()
    report = await async_get_config_entry_diagnostics(hass, entry)
    access = report["partition_monitoring"]
    assert access["primary_reporting"]
    assert access["extras_configured"] == 1
    assert access["extras_eligible"] == access["extras_reporting"] == 0
    assert access["access_check_due_in_seconds"] == 300
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    now += 300
    panel.calls.clear()
    await entry.runtime_data.async_refresh()
    now += 30
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["partition_monitoring"] == {
        "primary_assigned": False,
        "primary_reporting": False,
        "extras_configured": 1,
        "extras_eligible": 1,
        "extras_reporting": 0,
        "access_check_due_in_seconds": 270,
    }
    assert report["poll_health"]["last_failure_reason"] == "invalid_partition"
    assert panel.calls["list"] == 1 and not panel.calls["Open"]


async def test_observe_session_wait(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A download reads a running wait without starting, resetting or shortening it."""
    clock = RecoveryClock()
    monkeypatch.setattr(session_recovery, "monotonic", lambda: clock.now)
    monkeypatch.setattr(session_recovery, "async_call_later", clock.schedule)
    await configure(hass, entry, session_timeout="30s")
    panel.fail["Close"] = 503, {}
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    marker = entry.data[CONF_SESSION_UNCONFIRMED]["id"]
    panel.calls.clear()
    for elapsed in (0, 1, 28):
        await clock.advance(hass, elapsed)
        report = await async_get_config_entry_diagnostics(hass, entry)
        assert report["session_wait_remaining_seconds"] == 30 - (clock.now - 1800000000)
        assert report["poll_health"]["last_failure_reason"] == "session"
        assert marker not in str(report)
        assert len(clock.timers) == 1 and not panel.calls
    await clock.advance(hass, 1)
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["session_wait_remaining_seconds"] is None
    assert "last_failure_reason" not in report["poll_health"]


async def test_setup_failure_without_coordinator(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Report a known setup failure without touching stale runtime data or retrying."""
    panel.devices[0]["SerialNo"] = "replacement-serial"
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    panel.calls.clear()
    report = await async_get_device_diagnostics(hass, entry, _panel_device(hass, entry))
    assert report["setup_failure_reason"] == "device_missing"
    assert "poll_health" not in report
    assert "replacement-serial" not in str(report)
    assert not panel.calls


def test_only_fixed_failure_categories() -> None:
    """Unknown keys, messages, placeholders and third-party errors never become labels."""
    for domain, key in ((DOMAIN, "sensitive-key"), ("third-party", "auth")):
        error = HomeAssistantError(
            "sensitive-response",
            translation_domain=domain,
            translation_key=key,
            translation_placeholders={"name": "private-name"},
        )
        assert poll_reason(error) is FailureReason.POLL_FAILED
    assert poll_reason(TimeoutError("private-url")) is FailureReason.CANNOT_CONNECT


async def test_download_does_not_start_recovery(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An entry with a restored guard must wait a full interval from setup."""
    clock = RecoveryClock()
    monkeypatch.setattr(session_recovery, "monotonic", lambda: clock.now)
    monkeypatch.setattr(session_recovery, "async_call_later", clock.schedule)
    await configure(hass, entry, session_timeout="30s")
    panel.fail["Close"] = 503, {}
    await entry.runtime_data.async_refresh()
    assert await hass.config_entries.async_unload(entry.entry_id)
    # A restart restores the incident in storage, not the in-memory timer.
    hass.data.pop(session_recovery._WAITING)
    panel.calls.clear()
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["session_guard"] == "session_retry"
    assert report["session_wait_remaining_seconds"] is None
    assert session_recovery._WAITING not in hass.data
    assert not panel.calls and not clock.timers
    await clock.advance(hass, 60)
    await hass.config_entries.async_setup(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["session_wait_remaining_seconds"] == 30
    assert report["setup_failure_reason"] == "session"
    assert not panel.calls


async def test_restored_entities_after_failed_reload(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Restored placeholders belong to unloaded entities, not an active outage."""
    device = _panel_device(hass, entry)
    connection = _entity(hass, "connection_status")
    panel.devices[0]["SerialNo"] = "replacement-serial"
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    placeholder = require_state(hass, connection)
    assert placeholder.state == "unavailable"
    assert placeholder.attributes[EntityStateAttribute.RESTORED]
    panel.calls.clear()
    report = await async_get_device_diagnostics(hass, entry, device)
    sensors = report["entity_summary"]["sensor"]
    assert sensors["disabled"] == 2
    assert (sensors["not_loaded"], sensors["unavailable"]) == (8, 0)
    assert not panel.calls


async def test_extra_missing_from_final_bulk_status(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """An earlier zone read cannot overrule the final partition report."""
    await configure(hass, entry, partition="1", extra_partitions=["2"])
    extra_alarm = alarm(hass, 2)
    extra_zone = sensor(hass, "partition-2-zone-1")
    assert require_state(hass, extra_alarm).state == "disarmed"
    assert require_state(hass, extra_zone).state == "on"
    panel.calls.clear()
    panel.pause = "Close"
    async with asyncio.timeout(8):
        poll = asyncio.create_task(entry.runtime_data.async_refresh())
        await panel.started.wait()
        # The extra read is complete, but the primary bulk read has not started.
        row = panel.partitions.pop()
        panel.resume.set()
        await poll
    assert panel.calls["PartitionStatusAll"] == panel.calls["ZoneStatus"] == 2
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert entry.runtime_data.last_update_success
    assert require_state(hass, extra_alarm).state == "unavailable"
    assert require_state(hass, extra_zone).state == "unavailable"
    report = await async_get_config_entry_diagnostics(hass, entry)
    summary = report["partition_monitoring"]
    assert summary["primary_reporting"]
    assert summary["extras_eligible"] == 1
    assert summary["extras_reporting"] == 0
    panel.partitions.append(row)
    await entry.runtime_data.async_refresh()
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["partition_monitoring"]["extras_reporting"] == 1
    assert require_state(hass, extra_zone).state == "on"


@pytest.mark.parametrize(
    ("stage", "reply", "status", "reason"),
    [
        pytest.param("Close", (503, {}), "session", "session", id="unconfirmed-close"),
        pytest.param(
            "Open",
            (200, {"Succeeded": False}),
            "open_rejected",
            "open_rejected",
            id="refused-open",
        ),
        pytest.param("Close", None, "poll_failed", "poll_failed", id="clean-close"),
    ],
)
@pytest.mark.parametrize(
    "recovered", [True, False], ids=["new-outage", "repeat-failure"]
)
async def test_cancelled_poll_incident(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    stage: str,
    reply: tuple[int, dict[str, object]] | None,
    status: str,
    reason: str,
    recovered: bool,
) -> None:
    """Report the settled guard before notifying listeners, even on repeated failure."""
    monitor = entry.runtime_data
    connection = _entity(hass, "connection_status")
    count = _entity(hass, "consecutive_failed_polls")
    panel.fail["PartitionStatusAll"] = 503, {}
    await monitor.async_refresh()
    started = monitor.incident.started_at
    assert started is not None
    assert (
        require_state(hass, connection).attributes["last_failure_reason"]
        == "cannot_connect"
    )
    panel.fail.clear()
    if recovered:
        await monitor.async_refresh()
        assert "recovered_at" in require_state(hass, connection).attributes
    panel.calls.clear()
    panel.pause = stage
    if reply is not None:
        panel.fail[stage] = reply
    async with asyncio.timeout(8):
        poll = asyncio.create_task(monitor.async_refresh())
        await panel.started.wait()
        poll.cancel()
        await asyncio.sleep(0)
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await poll

    state = require_state(hass, connection)
    assert state.state == status
    assert state.attributes["last_failure_reason"] == reason
    assert "recovered_at" not in state.attributes
    assert (monitor.incident.started_at != started) is recovered
    failures = 1 if recovered else 2
    assert require_state(hass, count).state == str(failures)
    report = await async_get_config_entry_diagnostics(hass, entry)
    health = report["poll_health"]
    assert health["last_failure_reason"] == reason
    assert "recovered_at" not in health
    assert health["consecutive_failures"] == failures
    assert panel.calls["Open"] == 1
    assert panel.calls["Close"] == int(stage == "Close")
