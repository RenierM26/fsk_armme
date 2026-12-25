"""Additional Open rejection tests for fsk_armme PR #4 at 16fa099."""

import asyncio
from collections.abc import Awaitable, Callable

import pytest

from custom_components.fsk_armme.const import CONF_OPEN_REJECTED, DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import HomeAssistant

from .conftest import PANEL, USER, Panel


@pytest.mark.parametrize(
    "start",
    [
        pytest.param(lambda hass, entry: entry.runtime_data.async_refresh(), id="poll"),
        pytest.param(
            lambda hass, entry: hass.services.async_call(
                "alarm_control_panel",
                "alarm_arm_away",
                {"entity_id": "alarm_control_panel.test_panel_garage"},
                blocking=True,
            ),
            id="arm",
        ),
        pytest.param(
            lambda hass, entry: hass.services.async_call(
                "switch",
                "turn_on",
                {"entity_id": "switch.test_panel_front_door_bypass"},
                blocking=True,
            ),
            id="bypass",
        ),
    ],
)
async def test_cancelled_open_rejection(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    start: Callable[[HomeAssistant, ArmmeConfigEntry], Awaitable[object]],
) -> None:
    """An explicit refusal arriving during cancellation still invalidates the saved PIN."""
    coordinator = entry.runtime_data
    panel.pause = "Open"
    panel.fail["Open"] = (200, {"Succeeded": False})
    async with asyncio.timeout(8):
        task = asyncio.ensure_future(start(hass, entry))
        await panel.started.wait()
        task.cancel()
        await asyncio.sleep(0)
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert panel.calls["Open"] == 2
    assert panel.calls["AwayArm"] == panel.calls["ZoneBypass"] == 0
    panel.fail.clear()
    await coordinator.async_refresh()
    assert panel.calls["Open"] == 2
    assert CONF_OPEN_REJECTED in entry.data


async def test_stale_poll_rejection_after_pin_change(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Rejecting a poll with the previous PIN must not block its replacement."""
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    panel.pause = "Open"
    panel.fail["Open"] = (200, {"Succeeded": False})
    async with asyncio.timeout(8):
        poll = asyncio.create_task(entry.runtime_data.async_refresh())
        await panel.started.wait()
        result = await flow.async_configure(
            form["flow_id"], {"password": USER["password"], "panel_code": "0089"}
        )
        assert result["reason"] == "reconfigure_successful"
        assert entry.data["panel_code"] == "0089"
        panel.resume.set()
        await poll
        panel.fail.clear()
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert CONF_OPEN_REJECTED not in entry.data
    assert [p["PanelCode"] for name, p in panel.posts if name == "Open"] == [
        PANEL["panel_code"],
        PANEL["panel_code"],
        "0089",
    ]
