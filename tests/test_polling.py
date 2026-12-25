"""Run real coordinator updates through the SDK and HA entity state machine."""

import asyncio
from collections import Counter
import json
from time import monotonic
from unittest.mock import Mock

from pyfskelec import async_client
import pytest

from custom_components.fsk_armme.binary_sensor import ArmmeBinarySensor
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import DISARMED, Panel, require_state

GARAGE = "alarm_control_panel.test_panel_garage"
VOLTAGE = "sensor.test_panel_system_voltage"
ZONE = "binary_sensor.test_panel_front_door"


async def test_request_budget_and_notifications(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Notifications and traffic are separate; only COM skips a read."""
    coordinator = entry.runtime_data
    listener = Mock()
    remove = coordinator.async_add_listener(listener)
    now = monotonic()
    monkeypatch.setattr(async_client, "monotonic", lambda: now)
    panel.calls.clear()
    now += 30
    await coordinator.async_refresh()
    assert panel.calls == Counter(
        {"Open": 1, "Close": 1, "PartitionStatusAll": 1, "ZoneStatus": 1}
    )
    listener.assert_not_called()
    panel.zones[0]["IsActive"] = False
    now += 30
    await coordinator.async_refresh()
    assert panel.calls["ComStatus"] == 0
    assert require_state(hass, ZONE).state == "off"
    listener.assert_called_once()
    now += 241
    await coordinator.async_refresh()
    assert panel.calls == Counter(
        {
            "Open": 3,
            "Close": 3,
            "PartitionStatusAll": 3,
            "ZoneStatus": 3,
            "ComStatus": 1,
        }
    )
    listener.assert_called_once()
    remove()


async def test_optional_telemetry_failure_and_recovery(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restore optional telemetry without disrupting alarm monitoring."""
    now = monotonic() + 301
    monkeypatch.setattr(async_client, "monotonic", lambda: now)
    panel.fail["ComStatus"] = (503, {})
    panel.partitions[1]["AwayArmed"] = True
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "armed_away"
    assert require_state(hass, VOLTAGE).state == "unavailable"
    assert (
        require_state(hass, "sensor.test_panel_communication_module_version").state
        == "unavailable"
    )
    assert require_state(hass, "sensor.test_panel_sim_1_signal").state in {"70", "70.0"}
    del panel.fail["ComStatus"]
    panel.com["SystemVoltage"] = "14.3v"
    await entry.runtime_data.async_refresh()
    assert require_state(hass, VOLTAGE).state == "14.3"
    assert panel.calls["ComStatus"] == 3


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        ({"StayArmed1": True}, "armed_home"),
        ({"StayArmed2": True}, "armed_home"),
        ({"SleepArmed": True}, "armed_night"),
        ({"SilentAlarmed": True}, "triggered"),
        ({"BurglarAlarmed": True, "AwayArmed": True}, "triggered"),
        ({"ExitDelay": True}, "arming"),
        ({"ArmFail": True}, "unknown"),
        ({"AwayArmed": True, "StayArmed1": True}, "unknown"),
        ({"SleepArmed": None}, "unknown"),
    ],
)
async def test_alarm_states(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    flags: dict[str, bool],
    expected: str,
) -> None:
    """Derive the alarm state and active stay profiles from reported flags."""
    panel.partitions[1].update(flags)
    await entry.runtime_data.async_refresh()
    state = require_state(hass, GARAGE)
    assert state.state == expected
    if flags.get("StayArmed2"):
        assert state.attributes["active_stay_profiles"] == [2]


async def test_partial_then_restored(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Distinguish an absent partition from an incomplete arming report."""
    panel.partitions.pop()
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "unavailable"
    assert require_state(hass, ZONE).state == "unavailable"
    assert require_state(hass, "switch.test_panel_gate_bypass").state == "unavailable"
    assert (
        require_state(hass, "alarm_control_panel.test_panel_house").state == "disarmed"
    )
    panel.partitions.append(dict(DISARMED, Partition=2))
    del panel.partitions[1]["StayArmed2"]
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "unknown"
    assert require_state(hass, ZONE).state == "on"


async def test_non_boolean_zone_flag(
    entry: ArmmeConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not turn a malformed SDK flag into a truthy zone reading."""
    coordinator = entry.runtime_data
    sensor = ArmmeBinarySensor(coordinator, "zone-1", "zone", 1, "is_active")
    assert (sensor.is_on, sensor.available) == (True, True)
    monkeypatch.setattr(
        coordinator, "zone_status", Mock(return_value=Mock(is_active="false"))
    )
    assert sensor.is_on is None
    assert not sensor.available


async def test_late_diagnostics(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Discover optional flags when the panel first reports them."""
    registry = er.async_get(hass)

    def state(platform: str, suffix: str) -> str | None:
        entity_id = registry.async_get_entity_id(
            platform, "fsk_armme", f"TEST-42-{suffix}"
        )
        return require_state(hass, entity_id).state if entity_id else None

    assert state("binary_sensor", "zone-2-battery-low") is None
    panel.partitions[1].update(
        BattFail=True, ArmFail=False, ResetRequired=True, NotReadyStatus=True
    )
    panel.zones[1].update(BattLow=True, Tamper=False)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert state("binary_sensor", "partition-2-battery-failure") == "on"
    assert state("binary_sensor", "partition-2-arm-failed") == "off"
    assert state("binary_sensor", "partition-2-reset-required") == "on"
    assert state("binary_sensor", "partition-2-not-ready-status") == "on"
    assert state("binary_sensor", "zone-2-battery-low") == "on"
    assert state("binary_sensor", "zone-2-tamper") == "off"
    del panel.zones[1]["BattLow"]
    await entry.runtime_data.async_refresh()
    assert state("binary_sensor", "zone-2-battery-low") == "unavailable"


async def test_unknown_close_blocks_reopen(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Block another Open if the previous Close is unconfirmed."""
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "unavailable"
    del panel.fail["Close"]
    await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert not entry.runtime_data.last_update_success


@pytest.mark.parametrize("stage", ["Open", "Close"])
async def test_cancellation_does_not_leak_session(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, stage: str
) -> None:
    """Finish session cleanup when a poll is cancelled."""
    panel.pause = stage
    async with asyncio.timeout(8):
        poll = asyncio.create_task(entry.runtime_data.async_refresh())
        await panel.started.wait()
        poll.cancel()
        await asyncio.sleep(0)
        assert not poll.done()
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await poll
        await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert entry.runtime_data.last_update_success


async def test_safe_diagnostics(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Report diagnostic metadata without credentials or panel activity."""
    diagnostics = await async_get_config_entry_diagnostics(hass, entry)
    assert diagnostics["poll_seconds"] == 30
    assert diagnostics["capabilities"]["zones"] == 2
    text = json.dumps(diagnostics)
    for private in (
        "TEST-42",
        "test@example.invalid",
        "example-password",
        "001234",
        "Garage",
        "Front door",
        "test-only",
        "test-refresh",
        "AwayArmed",
        "Bypassed",
    ):
        assert private not in text
