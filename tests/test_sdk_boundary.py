"""SDK observations must not expand Home Assistant permissions."""

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from .conftest import PANEL, Panel, require_state
from .test_controls import GARAGE, HOUSE, command
from .test_panel_zones import _discover, _panel
from .test_single_partition import alarm
from .test_stay_only import _CLEAR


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
        await coordinator.async_set_mode(primary, "disarm", PANEL["panel_code"])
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


async def test_panel_view_lifetime(hass: HomeAssistant, panel: Panel) -> None:
    """Listeners share a view until observations or access actually change."""
    _panel(panel)
    coordinator = (await _discover(hass)).runtime_data
    before = coordinator.panel
    assert before.partition(7) is not None
    panel.calls.clear()
    coordinator.async_update_listeners()
    assert coordinator.panel is before
    assert not panel.calls
    panel.zones[0]["IsActive"] = True
    await coordinator.async_refresh()
    changed = coordinator.panel
    assert changed is not before and changed is coordinator.panel
    assert changed.primary.zones[0].is_active and not before.primary.zones[0].is_active
    assert panel.calls == {
        "Open": 1,
        "PartitionStatusAll": 1,
        "ZoneStatus": 1,
        "Close": 1,
    }

    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    panel.calls.clear()
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_mode(7, "stay", None)
    assert coordinator.panel is not changed
    assert coordinator.panel.partition(7) is None
    assert panel.calls == {
        "GetDeviceCapability": 1,
        "list": 1,
        "GetDeviceProperties": 1,
    }


async def test_verified_command_requests(hass: HomeAssistant, panel: Panel) -> None:
    """Each explicit write has one live preflight, a pre-read, and read-back."""
    _panel(panel)
    for row in panel.partitions:
        row.update(_CLEAR)
    panel.arm_feedback.update(_CLEAR)
    coordinator = (await _discover(hass)).runtime_data
    target = alarm(hass, 7)
    assert target is not None
    for action, endpoint, read in (
        ("alarm_arm_home", "StayArm", "PartitionStatusAll"),
        ("alarm_disarm", "Disarm", "PartitionStatusAll"),
        ("bypass", "ZoneBypass", "ZoneStatus"),
    ):
        previous = coordinator.panel
        panel.calls.clear()
        if action == "bypass":
            await coordinator.async_set_bypass(1, True)
            assert coordinator.panel.primary.zones[0].bypassed
        else:
            data = {"code": PANEL["panel_code"]} if action == "alarm_disarm" else {}
            await command(hass, target, action, **data)
            assert require_state(hass, target).state == (
                "armed_home" if endpoint == "StayArm" else "disarmed"
            )
        assert coordinator.panel is not previous
        assert coordinator.panel is coordinator.panel
        assert panel.calls == {
            "GetDeviceCapability": 1,
            "list": 1,
            "GetDeviceProperties": 1,
            "Open": 1,
            read: 2,
            endpoint: 1,
            "Close": 1,
        }
