"""Exercise automatic discovery guardrails beyond the reported reproductions."""

import pytest

from custom_components.fsk_armme.const import CONF_AUTOMATIC, DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import PANEL, USER, Panel, assert_entry_state, require_state
from .test_automatic_recovery import RecoveryClock
from .test_monitoring import configure, sensor
from .test_panel_zones import _discover, _panel
from .test_partition_options import fields
from .test_pr22_regressions import _recover
from .test_single_partition import alarm, enroll
from .test_zone_membership import _links

pytest_plugins = ("tests.test_session_expiry",)


@pytest.mark.parametrize("missing", ["IsRest", "Partitions", "PartitionAllStatus"])
async def test_explicit_manual_fallback(
    hass: HomeAssistant, panel: Panel, missing: str
) -> None:
    """Allow a manual retry without changing the selected target or write limits."""
    panel.devices[0].pop(missing, None)
    panel.capability.pop(missing, None)
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={**USER, CONF_AUTOMATIC: True}
    )
    retry = await flow.async_configure(form["flow_id"], dict(PANEL))
    assert retry["errors"] == {"base": "automatic_unavailable"}
    assert fields(retry)[CONF_AUTOMATIC]["default"] is True
    assert fields(retry)["partition"]["default"] == "2"
    assert panel.calls.get("Open", 0) == 0
    result = await flow.async_configure(
        retry["flow_id"], {**PANEL, CONF_AUTOMATIC: False}
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert_entry_state(entry, ConfigEntryState.LOADED)
    current = entry.runtime_data
    assert not current.automatic and current.partition == 2 and current.read_only
    assert panel.calls["Open"] == panel.calls["Close"] == 1

    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    retry = await options.async_configure(form["flow_id"], {CONF_AUTOMATIC: True})
    assert retry["type"] == FlowResultType.FORM
    assert retry["errors"] == {"base": "automatic_unavailable"}
    assert entry.runtime_data is current and current.last_update_success
    assert not entry.options[CONF_AUTOMATIC]
    assert panel.calls["Open"] == 1


@pytest.mark.parametrize("bulk", [True, False])
async def test_recovery_does_not_read_siblings(
    hass: HomeAssistant, panel: Panel, timer: RecoveryClock, bulk: bool
) -> None:
    """A panel-wide grant still permits only a primary probe during recovery."""
    _panel(panel)
    panel.capability.update(PartitionAllStatus=bulk, ZonePartitionStatus=True)
    panel.assignments = {n: _links(n) for n in range(1, 9)}
    entry = await _recover(hass, panel, timer)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert panel.calls["PartitionStatusAll"] == int(bulk)
    assert panel.calls["PartitionStatus"] == int(not bulk)
    assert panel.calls["ZoneStatus"] == 1
    assert panel.calls.get("ZonePartitionStatus", 0) == 0
    assert set(entry.runtime_data.data.partition_statuses) == {2}
    assert not entry.runtime_data.data.zones
    assert require_state(hass, alarm(hass, 7)).state == "unavailable"
    await entry.runtime_data.async_refresh()
    assert panel.calls["ZonePartitionStatus"] == 8
    assert set(entry.runtime_data.partition_statuses) == set(range(1, 9))
    assert require_state(hass, alarm(hass, 7)).state == "disarmed"
    assert require_state(hass, sensor(hass, "zone-2")).state == "off"
    assert not sensor(hass, "zone-1")


async def test_single_partition_recovery_waits_for_links(
    hass: HomeAssistant, panel: Panel, timer: RecoveryClock
) -> None:
    """Even a single partition's capacity must not resurrect an excluded slot."""
    _panel(panel)
    panel.capability.update(Partitions=1, ZonePartitionStatus=True)
    panel.partitions = panel.partitions[:1]
    panel.assignments = {1: _links(1)}
    entry = await enroll(hass, 1)
    await configure(
        hass, entry, partition="1", automatic_discovery=True, session_timeout="30s"
    )
    assert sensor(hass, "zone-2") is None
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    panel.calls.clear()
    await timer.advance(hass, 30)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert panel.calls.get("ZonePartitionStatus", 0) == 0
    assert sensor(hass, "zone-2") is None
    await entry.runtime_data.async_refresh()
    assert panel.calls["ZonePartitionStatus"] == 1
    assert require_state(hass, sensor(hass, "zone-1")).state == "off"
    assert sensor(hass, "zone-2") is None


async def test_automatic_can_restrict_controls_offline(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Changing only the policy must not require another account lookup to save."""
    _panel(panel)
    entry = await _discover(hass)
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    panel.fail["GetDeviceCapability"] = (503, {})
    result = await options.async_configure(
        form["flow_id"], {"control_policy": "monitor"}
    )
    panel.fail.clear()
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert entry.options[CONF_AUTOMATIC]
    assert entry.options["control_policy"] == "monitor"
    assert entry.runtime_data.read_only
