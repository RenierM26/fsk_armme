"""Offline diagnostics: timing, optional panel fields, recovery and privacy."""

import json

import pytest

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_component import async_update_entity

from .conftest import PANEL, USER, Panel, require_state
from .test_monitoring import configure, sensor
from .test_wifi import reading


def _entity(hass: HomeAssistant, key: str) -> str:
    entity = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, "TEST-42-" + key)
    assert entity is not None
    return entity


async def test_poll_health(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Local health tracks repeated failures even with no snapshot changes."""
    assert reading(hass, "transport") == "https"
    assert reading(hass, "connection_status") == "monitoring"
    assert reading(hass, "consecutive_failed_polls") == "0"
    coordinator = entry.runtime_data
    before = coordinator.poll_health.last_success
    assert before is not None and before.tzinfo is not None
    assert reading(hass, "last_communicator_update") == before.isoformat(
        timespec="seconds"
    )
    registry = er.async_get(hass)
    for key in ("last_successful_poll", "poll_duration"):
        row = registry.async_get(_entity(hass, key))
        assert row and row.disabled_by is er.RegistryEntryDisabler.INTEGRATION
    await coordinator.async_refresh()
    report = await async_get_config_entry_diagnostics(hass, entry)
    health = report["poll_health"]
    assert health["last_duration_ms"] >= 0
    assert health["communicator_available"] and health["communicator_cached"]
    latest = coordinator.poll_health.last_success
    assert latest is not None and latest > before
    assert reading(hass, "last_communicator_update") == before.isoformat(
        timespec="seconds"
    )
    panel.fail["PartitionStatusAll"] = (503, {})
    for failures in (1, 2):
        await coordinator.async_refresh()
        assert reading(hass, "connection_status") == "poll_failed"
        assert reading(hass, "consecutive_failed_polls") == str(failures)
        assert coordinator.poll_health.last_success == latest
        failed = await async_get_config_entry_diagnostics(hass, entry)
        assert failed["poll_health"]["consecutive_failures"] == failures
        assert not failed["poll_health"]["communicator_available"]
    panel.fail.clear()
    await coordinator.async_refresh()
    assert reading(hass, "connection_status") == "monitoring"
    assert reading(hass, "consecutive_failed_polls") == "0"
    recovered = coordinator.poll_health.last_success
    assert recovered is not None and recovered > latest
    updated = coordinator.poll_health.last_communicator
    assert updated is not None and updated > before
    assert reading(hass, "last_communicator_update") == updated.isoformat(
        timespec="seconds"
    )


async def test_health_refresh_is_local(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Refreshing local health entities or downloading diagnostics never sends a PIN."""
    panel.calls.clear()
    for key in (
        "transport",
        "connection_status",
        "last_communicator_update",
        "consecutive_failed_polls",
    ):
        await async_update_entity(hass, _entity(hass, key))
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert not panel.calls
    assert report["entry_state"] == "loaded" and report["transport"] == "https"
    assert report["versions"].keys() == {"integration", "core", "pyfskelec"}
    assert report["session_guard"] is None
    assert report["wifi"]["mode"] == "off"
    assert report["wifi"]["scan_throttle_remaining_seconds"] is None


@pytest.mark.parametrize(
    ("endpoint", "reply", "expected"),
    [
        ("Open", (200, {"Succeeded": False}), "open_rejected"),
        ("Close", (503, {}), "session"),
    ],
)
async def test_health_reports_guard_after_poll_failure(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    endpoint: str,
    reply: tuple[int, dict[str, object]],
    expected: str,
) -> None:
    """A transient error must not conceal a subsequent access block."""
    panel.fail["PartitionStatusAll"] = 503, {}
    await entry.runtime_data.async_refresh()
    assert reading(hass, "connection_status") == "poll_failed"
    panel.fail.clear()
    panel.fail[endpoint] = reply
    await entry.runtime_data.async_refresh()
    assert reading(hass, "connection_status") == expected
    panel.calls.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    details = await async_get_config_entry_diagnostics(hass, entry)
    assert (
        details["entry_state"] == "setup_error" and details["session_guard"] == expected
    )
    assert "poll_health" not in details
    assert not panel.calls
    assert entry.entry_id not in str(details)
    assert "review_at" not in str(details)


async def test_panel_health_discovery(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Report missing, false and fault separately for real optional fields."""
    fields = (
        "serial_ready",
        "wireless_enabled",
        "always_available_enabled",
        "communicator_ac_failure",
    )
    assert all(sensor(hass, key) is None for key in fields)
    await configure(hass, entry, communicator_interval=0)
    panel.fail["Open"] = (
        200,
        {
            "Succeeded": True,
            "SerialReady": False,
            "SerialState": "0",
            "AlwaysAvailableEnabled": True,
            "WirelessEnabled": False,
        },
    )
    panel.fail["ComStatus"] = 200, {"AcFail": True}
    panel.calls.clear()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert not panel.calls["ComSettingsStatus"]
    await async_update_entity(hass, _entity(hass, "serial_state"))
    for field in fields:
        registered = sensor(hass, field)
        assert registered
        await async_update_entity(hass, registered)
    await hass.async_block_till_done()
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert reading(hass, "serial_state") == "0"
    assert [require_state(hass, sensor(hass, key)).state for key in fields] == [
        "off",
        "off",
        "on",
        "on",
    ]
    assert require_state(hass, sensor(hass, "partition-2-ac-fail")).state == "off"
    panel.fail["ComStatus"] = 200, {"AcFail": False}
    panel.fail["Open"] = 200, {"Succeeded": True, "SerialReady": True}
    await entry.runtime_data.async_refresh()
    assert require_state(hass, sensor(hass, "communicator_ac_failure")).state == "off"
    assert require_state(hass, sensor(hass, "serial_ready")).state == "on"
    assert reading(hass, "serial_state") == "unavailable"
    panel.fail.clear()
    await entry.runtime_data.async_refresh()
    assert all(
        require_state(hass, sensor(hass, key)).state == "unavailable" for key in fields
    )
    details = await async_get_config_entry_diagnostics(hass, entry)
    assert all(value is None for value in details["reported"].values())


async def test_versions_local_only(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Do not include free-form firmware and protocol strings in support exports."""
    panel.devices[0].update(VersionPanel="panel-v7", VersionConfig="config-v8")
    panel.fail["GetDeviceCapability"] = (
        200,
        {**panel.capability, "SerialProtocol": "serial-mode"},
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert reading(hass, "panel_firmware") == "panel-v7"
    assert reading(hass, "configuration_version") == "config-v8"
    assert reading(hass, "serial_protocol") == "serial-mode"
    report = await async_get_config_entry_diagnostics(hass, entry)
    for value in (
        *USER.values(),
        PANEL["panel_code"],
        "TEST-42",
        "Test panel",
        "Garage",
        "Front door",
        "test-only",
        "test-refresh",
        entry.entry_id,
        "panel-v7",
        "config-v8",
        "serial-mode",
    ):
        assert value not in json.dumps(report)


async def test_shared_communicator_cache_health(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
) -> None:
    """The first extra read can refresh the device-wide cache before the primary."""
    panel.calls.clear()
    await configure(hass, entry, extra_partitions=["1"])
    assert entry.runtime_data.data.communicator_cached
    stamp = entry.runtime_data.poll_health.last_communicator
    assert stamp is not None
    assert reading(hass, "last_communicator_update") == stamp.isoformat(
        timespec="seconds"
    )
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.poll_health.last_communicator == stamp
    assert (
        panel.calls["ComStatus"] == 1
        and panel.calls["Open"] == panel.calls["Close"] == 4
    )


async def test_enable_poll_timing(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Enabling timing exposes the last successful poll, never the rejected one."""
    registry = er.async_get(hass)
    for key in ("last_successful_poll", "poll_duration"):
        registry.async_update_entity(_entity(hass, key), disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    health = entry.runtime_data.poll_health
    assert health.last_success is not None
    last = reading(hass, "last_successful_poll")
    assert last == health.last_success.isoformat(timespec="seconds")
    duration = reading(hass, "poll_duration")
    assert (
        health.last_duration_ms is not None
        and float(duration) == health.last_duration_ms
    )
    assert (
        require_state(hass, _entity(hass, "poll_duration")).attributes[
            "unit_of_measurement"
        ]
        == "ms"
    )
    panel.fail["Open"] = 200, {"Succeeded": False}
    await entry.runtime_data.async_refresh()
    assert reading(hass, "last_successful_poll") == last
    assert reading(hass, "poll_duration") == duration
