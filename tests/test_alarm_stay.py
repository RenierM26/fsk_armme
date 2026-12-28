"""Home mode and Stay metadata belong to the partition alarm."""

import pytest

from homeassistant.components.alarm_control_panel import AlarmControlPanelEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import Panel, require_state
from .test_controls import command
from .test_panel_zones import _discover, _panel
from .test_single_partition import alarm
from .test_stay_only import _CLEAR


@pytest.mark.parametrize("bulk", [True, False])
async def test_native_stay(hass: HomeAssistant, panel: Panel, bulk: bool) -> None:
    """Home sends Stay 1 to the addressed alarm without buttons or sensor copies."""
    _panel(panel)
    panel.capability["PartitionAllStatus"] = bulk
    for row in panel.partitions:
        row.update(_CLEAR)
    panel.arm_feedback.update(_CLEAR)
    entry = await _discover(hass)
    target = alarm(hass, 7)
    assert target
    assert require_state(hass, target).attributes["active_stay_profiles"] == []
    assert require_state(hass, target).attributes["supported_features"] & (
        AlarmControlPanelEntityFeature.ARM_HOME
    )
    panel.calls.clear()
    await command(hass, target, "alarm_arm_home")
    assert [
        (data["Partition"], data["StayId"])
        for op, data in panel.posts
        if op == "StayArm"
    ] == [(7, 1)]
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert not panel.calls["Disarm"]
    home = require_state(hass, target)
    assert home.state == "armed_home"
    assert home.attributes["active_stay_profiles"] == [1]
    assert home.attributes["stay_profiles"]["1"]["active"] is True
    sibling = require_state(hass, alarm(hass, 2))
    assert sibling.state == "disarmed"
    assert sibling.attributes["stay_profiles"]["1"]["active"] is False
    await entry.runtime_data.async_refresh()
    assert require_state(hass, target).state == "armed_home"
    rows = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert sum(row.domain == "alarm_control_panel" for row in rows) == 8
    assert not any(row.domain == "button" or "-stay-" in row.unique_id for row in rows)


async def test_missing_stay_flag(hass: HomeAssistant, panel: Panel) -> None:
    """Distinguish incomplete status from an explicitly inactive Home mode."""
    _panel(panel)
    entry = await _discover(hass, "monitor")
    target = alarm(hass, 7)
    del panel.partitions[6]["StayArmed1"]
    await entry.runtime_data.async_refresh()
    missing = require_state(hass, target)
    assert missing.state == "unknown"
    assert missing.attributes["stay_profiles"]["1"]["active"] is None
    assert missing.attributes["active_stay_profiles"] is None
    panel.partitions[6]["StayArmed1"] = False
    await entry.runtime_data.async_refresh()
    clear = require_state(hass, target)
    assert clear.state == "disarmed"
    assert clear.attributes["active_stay_profiles"] == []
    assert clear.attributes["stay_profiles"]["1"]["active"] is False
    assert not panel.calls["StayArm"]


async def test_unsupported_stay(hass: HomeAssistant, panel: Panel) -> None:
    """The number of slots alone cannot create a mode or profile metadata."""
    _panel(panel)
    panel.capability["StayArm"] = False
    await _discover(hass)
    state = require_state(hass, alarm(hass, 7))
    assert (
        not state.attributes["supported_features"]
        & AlarmControlPanelEntityFeature.ARM_HOME
    )
    assert "stay_profiles" not in state.attributes
    assert "active_stay_profiles" not in state.attributes
