"""SDK observations must not expand Home Assistant permissions."""

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from .conftest import Panel, require_state
from .test_controls import GARAGE, HOUSE, command
from .test_panel_zones import _discover, _panel
from .test_single_partition import alarm


async def test_capabilities_are_not_permission(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Even a capable bulk panel cannot arm, disarm or bypass in Monitor only."""
    _panel(panel)
    entry = await _discover(hass, "monitor")
    coordinator = entry.runtime_data
    primary = coordinator.partition
    panel.calls.clear()
    view = coordinator.panel
    row = view.partition(primary)
    assert row and "stay" in row.supported_modes and view.can_bypass(primary, 1)
    state = require_state(hass, alarm(hass, primary))
    assert state.attributes["stay_profiles"]["1"]["active"] is False
    assert not state.attributes["supported_features"]
    assert not coordinator.can_control(primary) and not coordinator.can_bypass(1)
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_mode(primary, "stay", None)
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_mode(primary, "disarm", None)
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_bypass(1, True)
    assert not panel.calls


async def test_no_legacy_bulk_leak(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Keep a prior observation, not new ungranted rows from a bulk response."""
    panel.partitions[0]["AwayArmed"] = True
    await entry.runtime_data.async_refresh()
    assert require_state(hass, HOUSE).state == "armed_away"
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await command(hass, GARAGE, "alarm_arm_away")
    assert entry.runtime_data.panel.partition(1) is None
    previous = require_state(hass, HOUSE)
    assert (
        previous.state == "armed_away" and not previous.attributes["supported_features"]
    )
    panel.partitions[0].update(AwayArmed=False, StayArmed1=True)
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert entry.runtime_data.panel.partition(1) is None
    assert entry.runtime_data.alarm_observation(1) is None
    denied = require_state(hass, HOUSE)
    assert denied.state in {"unknown", "unavailable"}
    assert "active_stay_profiles" not in denied.attributes
    assert not denied.attributes["supported_features"]
