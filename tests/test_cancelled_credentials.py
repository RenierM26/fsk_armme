"""Open outcomes must affect the right credentials even across cancellation and reload."""

import asyncio

import pytest

from custom_components.fsk_armme.const import (
    CONF_OPEN_REJECTED,
    CONF_SESSION_UNCONFIRMED,
    DOMAIN,
)
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.exceptions import HomeAssistantError

from .conftest import PANEL, USER

GARAGE = "alarm_control_panel.test_panel_garage"


@pytest.mark.parametrize("pin", ["0033", PANEL["panel_code"]], ids=["one_off", "same"])
async def test_cancelled_pin_override(hass, entry, panel, pin):
    """Only an explicit copy of the configured PIN should block future polling."""
    coordinator = entry.runtime_data
    panel.pause = "Open"
    panel.fail["Open"] = (200, {"Succeeded": False})
    async with asyncio.timeout(8):
        task = asyncio.create_task(coordinator.async_set_mode(2, "away", pin))
        await panel.started.wait()
        task.cancel()
        await asyncio.sleep(0)
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert hass.states.get(GARAGE).state == "unavailable"
    panel.fail.clear()
    await coordinator.async_refresh()
    if pin == PANEL["panel_code"]:
        assert entry.data[CONF_OPEN_REJECTED]
        assert hass.states.get(GARAGE).state == "unavailable"
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_bypass(1, True)
        assert not await hass.config_entries.async_reload(entry.entry_id)
        assert panel.calls["Open"] == 2
    else:
        assert CONF_OPEN_REJECTED not in entry.data
        assert hass.states.get(GARAGE).state == "disarmed"
        assert panel.calls["Open"] == 3
    assert panel.calls["AwayArm"] == panel.calls["ZoneBypass"] == 0


@pytest.mark.parametrize("stage", ["refused", "Open", "Close"])
@pytest.mark.parametrize("command", [False, True], ids=["poll", "command"])
async def test_reconfigure_during_cancelled_transaction(
    hass, entry, panel, stage, command
):
    """A replacement PIN supersedes a refusal, never an uncertain device session."""
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    if stage == "refused":
        panel.pause = "Open"
        panel.fail["Open"] = (200, {"Succeeded": False})
    else:
        panel.pause = stage
        panel.fail[stage] = (503, {})
    coordinator = entry.runtime_data
    async with asyncio.timeout(8):
        task = asyncio.create_task(
            coordinator.async_set_bypass(1, True)
            if command
            else coordinator.async_refresh()
        )
        await panel.started.wait()
        saved = await flow.async_configure(
            form["flow_id"], {"password": USER["password"], "panel_code": "0089"}
        )
        assert saved["reason"] == "reconfigure_successful"
        assert entry.data["panel_code"] == "0089"
        task.cancel()
        await asyncio.sleep(0)
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        panel.fail.clear()
        await hass.async_block_till_done()
    assert CONF_OPEN_REJECTED not in entry.data
    assert panel.calls["ZoneBypass"] == int(command and stage == "Close")
    if stage == "refused":
        assert entry.state is ConfigEntryState.LOADED
        assert CONF_SESSION_UNCONFIRMED not in entry.data
        assert [data["PanelCode"] for name, data in panel.posts if name == "Open"] == [
            PANEL["panel_code"],
            PANEL["panel_code"],
            "0089",
        ]
    else:
        assert entry.state is ConfigEntryState.SETUP_ERROR
        assert entry.data[CONF_SESSION_UNCONFIRMED]
        assert not await hass.config_entries.async_reload(entry.entry_id)
        assert panel.calls["Open"] == 2
