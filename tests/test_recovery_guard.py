"""Recovery must not assume that a session expired or that a PIN is valid."""

import asyncio

import pytest

from custom_components.fsk_armme.const import (
    CONF_OPEN_REJECTED,
    CONF_SESSION_UNCONFIRMED,
    DOMAIN,
)
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from .conftest import PANEL, USER, Panel, assert_entry_state, require_state

GARAGE = "alarm_control_panel.test_panel_garage"
CREDENTIALS = {"password": USER["password"], "panel_code": "0089"}


async def reconfigure(hass: HomeAssistant, entry: ArmmeConfigEntry) -> ConfigFlowResult:
    """Start a reconfiguration flow for the existing entry."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )


def open_codes(panel: Panel) -> list[str]:
    """Read the codes sent to the simulator in session order."""
    return [data["PanelCode"] for name, data in panel.posts if name == "Open"]


async def test_confirmed_retry_rejected_needs_corrected_pin(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Actually reach a rejection: the five-minute timer must never send Open."""
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    del panel.fail["Close"]
    panel.fail["Open"] = (200, {"Succeeded": False})
    flow = hass.config_entries.flow
    form = await reconfigure(hass, entry)
    assert form["step_id"] == "confirm_session"
    await flow.async_configure(
        form["flow_id"], {"session_ended": True, "panel_code": "0077"}
    )
    await hass.async_block_till_done()
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert entry.data[CONF_OPEN_REJECTED]
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert open_codes(panel)[-1] == "0077"
    panel.fail.clear()
    before = panel.calls.copy()
    assert not await hass.config_entries.async_reload(entry.entry_id)
    form = await reconfigure(hass, entry)
    assert form["step_id"] == "reconfigure"
    assert "0077" not in repr(form["data_schema"])
    result = await flow.async_configure(
        form["flow_id"], dict(CREDENTIALS, panel_code="x")
    )
    assert result["errors"] == {"panel_code": "invalid_code"}
    assert entry.data[CONF_OPEN_REJECTED]
    assert panel.calls == before
    await flow.async_configure(form["flow_id"], CREDENTIALS)
    await hass.async_block_till_done()
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert CONF_OPEN_REJECTED not in entry.data
    assert open_codes(panel) == [
        PANEL["panel_code"],
        PANEL["panel_code"],
        "0077",
        "0089",
    ]


async def test_runtime_open_rejection_stops_polls_and_commands(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Keep a rejected stored code out of subsequent reads and writes."""
    coordinator = entry.runtime_data
    panel.fail["Open"] = (200, {"Succeeded": False})
    await coordinator.async_refresh()
    assert not coordinator.client.panel_session_pending(coordinator.device.device_id)
    assert require_state(hass, GARAGE).state == "unavailable"
    assert entry.data[CONF_OPEN_REJECTED]
    panel.fail.clear()
    await coordinator.async_refresh()
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_bypass(1, True)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls["Open"] == 2
    assert panel.calls["ZoneBypass"] == 0


@pytest.mark.parametrize("guard", [True, {"retry_at": 1, "delay": 300}])
async def test_stored_session_may_have_rejected_old_code(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, guard: str
) -> None:
    """A legacy guard can outlive a failed automatic probe and a restart."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_SESSION_UNCONFIRMED: guard}
    )
    before = panel.calls.copy()
    assert not await hass.config_entries.async_reload(entry.entry_id)
    form = await reconfigure(hass, entry)
    assert form["step_id"] == "reconfigure"
    flow = hass.config_entries.flow
    result = await flow.async_configure(form["flow_id"], CREDENTIALS)
    assert result["errors"] == {"session_ended": "confirmation_required"}
    assert panel.calls == before
    confirmed = dict(CREDENTIALS, session_ended=True)
    panel.devices[0]["SerialNo"] = "OTHER"
    result = await flow.async_configure(form["flow_id"], confirmed)
    assert result["errors"] == {"base": "device_missing"}
    assert entry.data[CONF_SESSION_UNCONFIRMED] == guard
    assert entry.data["panel_code"] == PANEL["panel_code"]
    assert panel.calls["Open"] == 1
    panel.devices[0]["SerialNo"] = "TEST-42"
    await flow.async_configure(form["flow_id"], confirmed)
    await hass.async_block_till_done()
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert open_codes(panel) == [PANEL["panel_code"], CREDENTIALS["panel_code"]]


async def test_reauth_does_not_confirm_session(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Keep reauthentication separate from confirming session closure."""
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    guard = entry.data[CONF_SESSION_UNCONFIRMED]
    panel.fail.clear()
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    await flow.async_configure(form["flow_id"], CREDENTIALS)
    await hass.async_block_till_done()
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert entry.data[CONF_SESSION_UNCONFIRMED] == guard
    assert panel.calls["Open"] == 2


async def test_stale_credentials_cannot_confirm_during_discovery(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A newer incident during awaited discovery must survive submission."""
    form = await reconfigure(hass, entry)
    panel.pause = "list"
    async with asyncio.timeout(8):
        submit = asyncio.create_task(
            hass.config_entries.flow.async_configure(form["flow_id"], CREDENTIALS)
        )
        await panel.started.wait()
        panel.fail["Close"] = (503, {})
        await entry.runtime_data.async_refresh()
        panel.resume.set()
        result = await submit
    assert result["reason"] == "session_changed"
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    assert entry.data["panel_code"] == PANEL["panel_code"]
    assert panel.calls["Open"] == 2


async def test_poll_cancelled_behind_command_does_not_claim_its_session(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Publish unavailability even if cancellation happens before acquiring the lock."""
    coordinator = entry.runtime_data
    panel.pause = "Close"
    async with asyncio.timeout(8):
        command = asyncio.create_task(coordinator.async_set_mode(2, "away", None))
        await panel.started.wait()
        poll = asyncio.create_task(coordinator.async_refresh())
        await asyncio.sleep(0)
        poll.cancel()
        with pytest.raises(asyncio.CancelledError):
            await poll
        assert require_state(hass, GARAGE).state == "unavailable"
        panel.resume.set()
        await command
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert panel.calls["AwayArm"] == 1
    await coordinator.async_refresh()
    assert require_state(hass, GARAGE).state == "armed_away"


async def test_cleanly_cancelled_poll_publishes_until_next_good_read(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Do not leave a cancelled poll looking like a current disarmed reading."""
    coordinator = entry.runtime_data
    panel.pause = "Close"
    async with asyncio.timeout(8):
        poll = asyncio.create_task(coordinator.async_refresh())
        await panel.started.wait()
        poll.cancel()
        await asyncio.sleep(0)
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await poll
    assert not coordinator.client.panel_session_pending(coordinator.device.device_id)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert require_state(hass, GARAGE).state == "unavailable"
    panel.fail["PartitionStatusAll"] = (503, {})
    for _ in range(2):
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert require_state(hass, GARAGE).state == "unavailable"
    panel.fail.clear()
    panel.partitions[1]["AwayArmed"] = True
    await coordinator.async_refresh()
    assert require_state(hass, GARAGE).state == "armed_away"
