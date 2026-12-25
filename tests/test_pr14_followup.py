"""Check first-session retries and changes to identity during target validation."""

import asyncio

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .conftest import PANEL, Panel, assert_entry_state
from .test_config_flow import user_flow
from .test_connectivity import fail_connections
from .test_target_integrity import properties


@pytest.mark.parametrize(
    ("assigned", "expected_reads"),
    [
        pytest.param(1, [], id="access-removed"),
        pytest.param(2, [2], id="still-assigned"),
    ],
)
async def test_initial_open_retry(
    hass: HomeAssistant,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    assigned: int,
    expected_reads: list[int],
) -> None:
    """Check the current assignment when Core retries the first Open automatically."""
    form = await user_flow(hass)
    attempts = fail_connections(monkeypatch, "Open", 1)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert attempts == ["Open"]
    assert panel.calls.get("Open", 0) == 0

    panel.devices[0]["PartitionAccess"] = [{"Partition": assigned}]
    panel.calls.clear()
    panel.paths.clear()
    settled = asyncio.Event()

    def check_setup() -> None:
        if entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_ERROR):
            settled.set()

    remove = entry.async_on_state_change(check_setup)
    try:
        await asyncio.wait_for(settled.wait(), timeout=15)
    finally:
        remove()
    await hass.async_block_till_done()
    assert panel.calls["list"] == 1
    targets = [int(p.split("/")[7]) for p in panel.paths if "/ZoneStatus/" in p]
    assert (panel.calls["Open"], targets) == (len(expected_reads), expected_reads), (
        entry.state
    )


@pytest.mark.parametrize(
    ("assigned", "name", "error"),
    [
        pytest.param(2, "House", "cannot_verify_partition", id="target-denied"),
        pytest.param(-1, "Studio", "partition_names_changed", id="target-renamed"),
    ],
)
async def test_verified_serial_from_unsaved_options(
    hass: HomeAssistant,
    panel: Panel,
    assigned: int,
    name: str,
    error: str,
) -> None:
    """Retain a verified identity even when an options change is refused."""
    del panel.devices[0]["SerialNo"]
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.unique_id == "42"
    assert not entry.data["device_serial"]

    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    panel.devices[0].update(SerialNo="FIRST", PartitionAccess=[{"Partition": assigned}])
    names = {
        "PartitionNames": {"1": name, "2": "Garage"},
        "ZoneNames": {"1": "Front door", "2": "Gate"},
    }
    properties(panel, "FIRST", **names)
    panel.calls.clear()
    retry = await options.async_configure(form["flow_id"], {"partition": "1"})
    assert retry["errors"] == {"base": error}
    options.async_abort(retry["flow_id"])
    assert entry.options["partition"] == 2
    assert panel.calls["list"] == panel.calls["GetDeviceProperties"] == 1
    assert panel.calls.get("Open", 0) == 0

    panel.devices[0]["SerialNo"] = "SECOND"
    properties(panel, "SECOND", **names)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert (entry.data["device_serial"], panel.calls["Open"]) == ("FIRST", 0)
