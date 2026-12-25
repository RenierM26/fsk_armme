"""Additional offline reconnect cases for fsk_armme PR 9 at 307b2ca."""

import json

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntityFeature as Feature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .conftest import Panel, require_state
from .test_connectivity import fail_connections
from .test_controls import BYPASS, GARAGE, HOUSE, command
from .test_monitoring import sensor, stay
from .test_partition_options import fields

ALL_MODES = Feature.ARM_AWAY | Feature.ARM_HOME | Feature.ARM_NIGHT


async def reconnect(
    hass: HomeAssistant, entry: ArmmeConfigEntry, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Force an unsent Open followed by successful rediscovery on the next read."""
    coordinator = entry.runtime_data
    fail_connections(monkeypatch, "Open", 1)
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert require_state(hass, GARAGE).state == "unavailable"
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert coordinator.last_update_success


async def test_access_revoked_on_reconnect(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """After the reconnect only partition 1 should advertise controls."""
    assert require_state(hass, GARAGE).attributes["supported_features"] == ALL_MODES
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    await reconnect(hass, entry, monkeypatch)
    assert not entry.runtime_data.can_control(2)
    assert require_state(hass, BYPASS).state == "unavailable"
    assert require_state(hass, HOUSE).attributes["supported_features"] == ALL_MODES
    with pytest.raises(HomeAssistantError):
        await command(hass, GARAGE, "alarm_arm_away")
    assert panel.calls["AwayArm"] == 0
    assert require_state(hass, GARAGE).attributes["supported_features"] == 0


async def test_stay_added_on_reconnect(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newly advertised stay profile should work through the HA action."""
    panel.capability.update(StayArm=False, StayArms=0)
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert (
        not require_state(hass, GARAGE).attributes["supported_features"]
        & Feature.ARM_HOME
    )
    panel.capability.update(StayArm=True, StayArms=2)
    await reconnect(hass, entry, monkeypatch)
    assert entry.runtime_data.capability.stay_arms == 2
    assert entry.runtime_data.can_control(2)
    await stay(hass, 1)
    assert panel.calls["StayArm"] == 1


async def test_reconnect_keeps_names_consistent(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The UI should identify a target consistently in Configure and on its controls."""
    panel.fail["GetDeviceProperties"] = (
        200,
        {
            "DeviceId": 42,
            "DeviceConfig": json.dumps(
                {
                    "PartitionNames": {"1": "Garage", "2": "House"},
                    "ZoneNames": {"1": "Back door"},
                }
            ),
        },
    )
    await reconnect(hass, entry, monkeypatch)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    choices = fields(form)["partition"]["selector"]["select"]["options"]
    assert choices[1] == {"value": "2", "label": "2 — House"}
    assert "House" in require_state(hass, GARAGE).attributes["friendly_name"]
    assert "Back door" in require_state(hass, BYPASS).attributes["friendly_name"]


async def test_bypass_access_restored_on_reconnect(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A reporting-only fallback should not duplicate a working bypass after rediscovery."""
    panel.capability["ZoneBypass"] = False
    assert await hass.config_entries.async_reload(entry.entry_id)
    name = sensor(hass, "zone-1-bypassed")
    assert name is not None
    assert require_state(hass, name).state == "off"
    assert require_state(hass, BYPASS).state == "unavailable"
    panel.capability["ZoneBypass"] = True
    await reconnect(hass, entry, monkeypatch)
    assert require_state(hass, BYPASS).state == "off"
    assert (
        hass.states.get(name) is None
        or require_state(hass, name).state == "unavailable"
    )


async def test_relabel_once_after_successful_read(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed first read must not trigger a reload or lose pending label changes."""
    original = entry.runtime_data
    fail_connections(monkeypatch, "Open", 1)
    await original.async_refresh()
    panel.fail["GetDeviceProperties"] = (
        200,
        {
            "DeviceId": 42,
            "DeviceConfig": json.dumps({"PartitionNames": {"2": "Studio"}}),
        },
    )
    panel.fail["ZoneStatus"] = 503, {}
    await original.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data is original
    assert not original.last_update_success
    del panel.fail["ZoneStatus"]
    panel.calls.clear()
    await original.async_refresh()
    await hass.async_block_till_done()
    current = entry.runtime_data
    assert current is not original
    assert "Studio" in require_state(hass, GARAGE).attributes["friendly_name"]
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    await current.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data is current
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert panel.calls["list"] == 2
