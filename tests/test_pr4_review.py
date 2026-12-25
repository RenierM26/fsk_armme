"""Offline regression cases for RenierM26/fsk_armme#4, using its tests/conftest.py."""

import asyncio

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .conftest import Panel, require_state

GARAGE = "alarm_control_panel.test_panel_garage"


async def _arm_away(hass: HomeAssistant) -> None:
    await hass.services.async_call(
        "alarm_control_panel", "alarm_arm_away", {"entity_id": GARAGE}, blocking=True
    )


async def test_poll_queued_during_arm(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """An external disarm after verification must reach the entity."""
    coordinator = entry.runtime_data
    panel.pause = "Close"
    async with asyncio.timeout(8):
        command = asyncio.create_task(_arm_away(hass))
        await panel.started.wait()
        poll = asyncio.create_task(coordinator.async_refresh())
        await asyncio.sleep(0)
        # The app disarms after the command's read-back, before the next poll.
        panel.partitions[1]["AwayArmed"] = False
        panel.resume.set()
        await command
        await poll
        await hass.async_block_till_done()
    assert panel.calls["AwayArm"] == 1
    assert coordinator.last_update_success
    assert coordinator.data.partitions[1].away_armed is False
    assert require_state(hass, GARAGE).state == "disarmed"


async def test_poll_queued_during_unconfirmed_write(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """The first successful read must restore availability even if nothing changed."""
    coordinator = entry.runtime_data
    panel.pause = "AwayArm"
    panel.fail["AwayArm"] = (503, {})
    async with asyncio.timeout(8):
        command = asyncio.create_task(_arm_away(hass))
        await panel.started.wait()
        poll = asyncio.create_task(coordinator.async_refresh())
        await asyncio.sleep(0)
        panel.resume.set()
        with pytest.raises(HomeAssistantError) as error:
            await command
        await poll
        await hass.async_block_till_done()
    assert error.value.translation_key == "unconfirmed"
    assert panel.calls["AwayArm"] == 1
    assert coordinator.last_update_success
    assert require_state(hass, GARAGE).state == "disarmed"


async def test_options_reload_during_unconfirmed_close(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """An automatic reload must honor an in-flight session's failed close."""
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    panel.pause = "Close"
    panel.fail["Close"] = (503, {})
    unloading = asyncio.Event()

    def on_state_change() -> None:
        if entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS:
            unloading.set()

    entry.async_on_state_change(on_state_change)
    async with asyncio.timeout(8):
        command = asyncio.create_task(
            entry.runtime_data.async_set_mode(2, "away", None)
        )
        await panel.started.wait()
        await options.async_configure(
            result["flow_id"], {"partition": 1, "update_interval": 30}
        )
        await unloading.wait()
        panel.resume.set()
        with pytest.raises(HomeAssistantError) as error:
            await command
        await hass.async_block_till_done()
    assert error.value.translation_key == "session"
    assert panel.calls["AwayArm"] == 1
    # One initial poll and one command. No replacement session yet.
    assert panel.calls["Open"] == 2


async def test_sparse_zone_response(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Zone 2 is the only reported row and cannot supply zone 1's values."""
    panel.zones = [panel.zones[1]]
    await entry.runtime_data.async_refresh()
    assert (
        require_state(hass, "binary_sensor.test_panel_front_door").state
        == "unavailable"
    )
    assert (
        require_state(hass, "switch.test_panel_front_door_bypass").state
        == "unavailable"
    )


async def test_ac_failure_omitted(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """An omitted AC flag cannot confirm recovery from a power failure."""
    entity_id = er.async_get(hass).async_get_entity_id(
        "binary_sensor", "fsk_armme", "TEST-42-partition-2-ac-fail"
    )
    assert entity_id is not None
    panel.partitions[1]["AcFail"] = True
    await entry.runtime_data.async_refresh()
    assert require_state(hass, entity_id).state == "on"
    del panel.partitions[1]["AcFail"]
    await entry.runtime_data.async_refresh()
    assert require_state(hass, entity_id).state == "unavailable"
    panel.partitions[1]["AcFail"] = False
    await entry.runtime_data.async_refresh()
    assert require_state(hass, entity_id).state == "off"
