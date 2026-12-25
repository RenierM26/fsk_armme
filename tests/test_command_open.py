"""An explicitly refused Open is not a rejected arm or bypass operation."""

import pytest

from custom_components.fsk_armme.const import (
    CONF_OPEN_REJECTED,
    CONF_SESSION_UNCONFIRMED,
    DOMAIN,
)
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .conftest import PANEL, USER, Panel, require_state

GARAGE = "alarm_control_panel.test_panel_garage"
BYPASS = "switch.test_panel_front_door_bypass"


@pytest.mark.parametrize("action", ["arm", "same_pin", "bypass"])
async def test_open_rejected_during_control(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, action: str
) -> None:
    """No poll, second command or replacement client may repeat a rejected code."""
    coordinator = entry.runtime_data
    panel.fail["Open"] = (200, {"Succeeded": False, "Message": "private-response"})
    if action == "bypass":
        operation = coordinator.async_set_bypass(1, True)
    else:
        code = PANEL["panel_code"] if action == "same_pin" else None
        operation = coordinator.async_set_mode(2, "away", code)
    with pytest.raises(HomeAssistantError) as exc:
        await operation
    assert "private-response" not in str(exc.value)
    assert PANEL["panel_code"] not in str(exc.value)
    panel.fail.clear()
    before = panel.calls.copy()
    assert before["Open"] == 2 and before["Close"] == 1
    assert before["AwayArm"] == before["ZoneBypass"] == 0
    await coordinator.async_refresh()
    assert panel.calls == before
    assert exc.value.translation_key == "open_rejected"
    assert not coordinator.last_update_success
    assert (
        require_state(hass, GARAGE).state
        == require_state(hass, BYPASS).state
        == "unavailable"
    )
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert entry.data[CONF_OPEN_REJECTED]
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_bypass(1, True)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert form["step_id"] == "reconfigure"
    assert panel.calls == before
    await flow.async_configure(
        form["flow_id"], {"password": USER["password"], "panel_code": "0042"}
    )
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert [data["PanelCode"] for name, data in panel.posts if name == "Open"] == [
        PANEL["panel_code"],
        PANEL["panel_code"],
        "0042",
    ]
    assert panel.calls["AwayArm"] == panel.calls["ZoneBypass"] == 0


async def test_rejected_one_off_pin_does_not_disable_saved_code(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Keep the saved code usable after a different override was rejected."""
    panel.fail["Open"] = (200, {"Succeeded": False})
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_mode(2, "away", "0077")
    assert CONF_OPEN_REJECTED not in entry.data
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    panel.fail.clear()
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "disarmed"
    assert [d["PanelCode"] for name, d in panel.posts if name == "Open"] == [
        PANEL["panel_code"],
        "0077",
        PANEL["panel_code"],
    ]
    assert panel.calls["AwayArm"] == 0


@pytest.mark.parametrize("endpoint", ["AwayArm", "ZoneBypass"])
async def test_operation_rejected_after_accepted_open(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, endpoint: str
) -> None:
    """Distinguish a rejected command from a rejected session code."""
    panel.fail[endpoint] = (200, {"Succeeded": False})
    if endpoint == "AwayArm":
        operation = entry.runtime_data.async_set_mode(2, "away", None)
    else:
        operation = entry.runtime_data.async_set_bypass(1, True)
    with pytest.raises(ServiceValidationError) as exc:
        await operation
    assert exc.value.translation_key == "rejected"
    assert CONF_OPEN_REJECTED not in entry.data
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert entry.runtime_data.last_update_success
    await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert panel.calls[endpoint] == 1
