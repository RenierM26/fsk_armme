"""Check deferred panel identity across unsuccessful setup attempts."""

import asyncio

import pytest

from custom_components.fsk_armme.const import (
    CONF_DEVICE_SERIAL,
    CONF_PANEL_CODE,
    CONF_PARTITION,
    CONF_PENDING_ASSIGNMENT,
)
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .conftest import PANEL, Panel, assert_entry_state
from .test_config_flow import user_flow
from .test_target_integrity import properties


async def pending_entry(hass: HomeAssistant, panel: Panel) -> ArmmeConfigEntry:
    """Enroll by numeric ID while properties are offline."""
    del panel.devices[0]["SerialNo"]
    panel.fail["GetDeviceProperties"] = 503, {}
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert entry.unique_id == "42"
    assert not entry.data[CONF_DEVICE_SERIAL]
    assert entry.data[CONF_PENDING_ASSIGNMENT]
    assert not panel.calls["Open"]
    panel.calls.clear()
    return entry


@pytest.mark.parametrize("failure", ["assignment", "capacity", "capability"])
@pytest.mark.parametrize("serial", ["FIRST", "SECOND"])
async def test_identity_survives_failed_setup(
    hass: HomeAssistant, panel: Panel, failure: str, serial: str
) -> None:
    """Only the first verified panel may receive the PIN after setup recovers."""
    entry = await pending_entry(hass, panel)
    panel.devices[0]["SerialNo"] = "FIRST"
    properties(panel, "FIRST")
    if failure == "assignment":
        panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    elif failure == "capacity":
        panel.capability["Partitions"] = 1
    else:
        panel.fail["GetDeviceCapability"] = 503, {}

    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls["list"] == panel.calls["GetDeviceProperties"] == 1
    assert not panel.calls["Open"] and not panel.calls["ZoneStatus"]
    assert entry.data[CONF_PENDING_ASSIGNMENT]
    assert entry.unique_id == "42"
    assert entry.options[CONF_PARTITION] == 2

    panel.calls.clear()
    panel.fail.clear()
    panel.capability["Partitions"] = 2
    panel.devices[0].update(SerialNo=serial, PartitionAccess=[{"Partition": 2}])
    properties(panel, serial)
    loaded = await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.unique_id == "42"
    assert entry.options[CONF_PARTITION] == 2
    expected = int(serial == "FIRST")
    assert (
        entry.data[CONF_DEVICE_SERIAL],
        panel.calls.get("Open", 0),
        panel.calls.get("ZoneStatus", 0),
    ) == ("FIRST", expected, expected)
    assert loaded is (serial == "FIRST")
    assert (CONF_PENDING_ASSIGNMENT in entry.data) is not loaded


@pytest.mark.parametrize(
    ("endpoint", "saved"),
    [("GetDeviceProperties", ""), ("GetDeviceCapability", "FIRST")],
)
async def test_entry_changes_during_discovery(
    hass: HomeAssistant, panel: Panel, endpoint: str, saved: str
) -> None:
    """Only bind to the original entry; don't open it with a replacement PIN."""
    entry = await pending_entry(hass, panel)
    panel.devices[0]["SerialNo"] = "FIRST"
    properties(panel, "FIRST")
    panel.pause = endpoint
    reload_task = hass.async_create_task(
        hass.config_entries.async_reload(entry.entry_id)
    )
    try:
        await asyncio.wait_for(panel.started.wait(), 5)
        serial_at_change = entry.data[CONF_DEVICE_SERIAL]
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_PANEL_CODE: "998877"}
        )
    finally:
        panel.resume.set()
    assert not await reload_task
    assert serial_at_change == entry.data[CONF_DEVICE_SERIAL] == saved
    assert entry.data[CONF_PANEL_CODE] == "998877"
    assert entry.data[CONF_PENDING_ASSIGNMENT]
    assert not panel.calls["Open"]


@pytest.mark.parametrize(("reported", "saved"), [("CONFLICT", ""), ("FIRST", "FIRST")])
async def test_conflicting_identity_or_capability(
    hass: HomeAssistant, panel: Panel, reported: str, saved: str
) -> None:
    """Require consistent serials for binding and matching capabilities for Open."""
    entry = await pending_entry(hass, panel)
    panel.devices[0]["SerialNo"] = "FIRST"
    properties(panel, reported)
    panel.capability["DeviceTypeId"] = 8
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert entry.data[CONF_DEVICE_SERIAL] == saved
    assert entry.data[CONF_PENDING_ASSIGNMENT]
    assert entry.unique_id == "42"
    assert not panel.calls["Open"] and not panel.calls["ZoneStatus"]
