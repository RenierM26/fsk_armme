"""A replacement client must not forget an uncertain session."""

import asyncio

import pytest

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError

from .conftest import Panel, assert_entry_state


@pytest.mark.parametrize("stage", ["Open", "Close"])
async def test_poll_failure_survives_reload_until_confirmed(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, stage: str
) -> None:
    """Retain the session block across reloads until explicit confirmation."""
    panel.fail[stage] = (503, {})
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    opens = panel.calls["Open"]
    panel.fail.clear()
    await entry.runtime_data.async_refresh()
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls["Open"] == opens
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert form["step_id"] == "confirm_session"
    result = await flow.async_configure(form["flow_id"], {"session_ended": False})
    assert result["type"] is FlowResultType.FORM
    assert panel.calls["Open"] == opens
    result = await flow.async_configure(form["flow_id"], {"session_ended": True})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert panel.calls["Open"] == opens + 1
    assert entry.data["panel_code"] == "001234"


async def test_command_close_blocks_setup_after_bypass(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Prevent setup after an unconfirmed Close on a bypass transaction."""
    panel.fail["Close"] = (503, {})
    with pytest.raises(HomeAssistantError) as exc:
        await entry.runtime_data.async_set_bypass(1, True)
    assert exc.value.translation_key == "session"
    panel.fail.clear()
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls["Open"] == 2
    assert panel.calls["ZoneBypass"] == 1


@pytest.mark.parametrize("command", [True, False], ids=["write", "poll"])
@pytest.mark.parametrize("stage", ["Open", "Close"])
async def test_cancelled_transaction_cannot_clear_failed_cleanup(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    command: bool,
    stage: str,
) -> None:
    """Do not let CancelledError conceal a pending panel session at reload."""
    panel.pause = stage
    panel.fail[stage] = (503, {})
    coordinator = entry.runtime_data
    async with asyncio.timeout(8):
        task = asyncio.create_task(
            coordinator.async_set_mode(2, "away", None)
            if command
            else coordinator.async_refresh()
        )
        await panel.started.wait()
        task.cancel()
        await asyncio.sleep(0)
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not coordinator.last_update_success
        panel.fail.clear()
        assert not await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert panel.calls["Open"] == 2
    assert panel.calls["AwayArm"] == int(command and stage == "Close")
