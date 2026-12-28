"""Loopback regression cases for automatic HTTPS discovery in fsk_armme PR 22."""

import pytest

from custom_components.fsk_armme import coordinator
from custom_components.fsk_armme.const import (
    CONF_AUTOMATIC,
    CONF_SESSION_UNCONFIRMED,
    DOMAIN,
)
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import SOURCE_USER, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import PANEL, USER, Panel, assert_entry_state, require_state
from .test_automatic_recovery import RecoveryClock
from .test_controls import command
from .test_monitoring import configure, sensor
from .test_panel_zones import _discover, _panel
from .test_single_partition import alarm, targets
from .test_wifi import reading
from .test_zone_membership import _links

pytest_plugins = ("tests.test_session_expiry", "tests.test_wifi")


async def _recover(
    hass: HomeAssistant, panel: Panel, timer: RecoveryClock
) -> ArmmeConfigEntry:
    entry = await _discover(hass)
    await configure(hass, entry, session_timeout="30s")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    del panel.fail["Close"]
    panel.calls.clear()
    await timer.advance(hass, 30)
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    return entry


async def test_grant_after_bulk_recovery(
    hass: HomeAssistant, panel: Panel, timer: RecoveryClock
) -> None:
    """A command on the primary must not publish a sibling's pre-grant state."""
    _panel(panel)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    entry = await _recover(hass, panel, timer)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert alarm(hass, 7) is None

    panel.partitions[6]["AwayArmed"] = True
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}, {"Partition": 7}]
    primary = alarm(hass, 2)
    assert primary is not None
    await command(hass, primary, "alarm_arm_away")
    assert require_state(hass, primary).state == "armed_away"
    assert require_state(hass, alarm(hass, 7)).state == "unavailable"

    await entry.runtime_data.async_refresh()
    assert require_state(hass, alarm(hass, 7)).state == "armed_away"


async def test_recovery_without_zone_support(
    hass: HomeAssistant, panel: Panel, timer: RecoveryClock
) -> None:
    """Recovery must work on an alarm that has no ZoneStatus endpoint."""
    _panel(panel)
    panel.capability.update(Zones=0, ZoneStatus=False)
    panel.fail["ZoneStatus"] = (404, {})
    entry = await _recover(hass, panel, timer)
    assert not panel.calls["ZoneStatus"]
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert require_state(hass, alarm(hass, 2)).state == "disarmed"


async def test_returning_partition_keeps_exclusions(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A partition missing one access check must not reveal excluded zones."""
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    _panel(panel)
    panel.capability.update(Partitions=3, ZonePartitionStatus=True)
    panel.assignments = {n: _links(n) for n in range(1, 4)}
    panel.partitions = panel.partitions[:3]
    entry = await _discover(hass, "monitor")
    excluded = "partition-3-zone-1"
    included = sensor(hass, "partition-3-zone-3")
    assert sensor(hass, excluded) is None
    assert require_state(hass, included).state == "off"

    last = panel.partitions.pop()
    panel.paths.clear()
    now += 900
    await entry.runtime_data.async_refresh()
    assert set(targets(panel, "ZonePartitionStatus")) == {1, 2}
    assert require_state(hass, included).state == "unavailable"

    panel.partitions.append(last)
    panel.paths.clear()
    now += 30
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert sensor(hass, excluded) is None

    now += 30
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert 3 in targets(panel, "ZonePartitionStatus")
    assert sensor(hass, excluded) is None
    assert require_state(hass, included).state == "off"


@pytest.mark.parametrize(
    "missing",
    [
        pytest.param("IsRest", id="transport-unknown"),
        pytest.param("Partitions", id="capacity-unknown"),
        pytest.param("PartitionAllStatus", id="no-advertised-status-route"),
    ],
)
async def test_incompatible_automatic_setup(
    hass: HomeAssistant, panel: Panel, missing: str
) -> None:
    """Keep setup editable when known metadata rules out discovery."""
    panel.devices[0].pop(missing, None)
    panel.capability.pop(missing, None)
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data={**USER, CONF_AUTOMATIC: True}
    )
    result = await flow.async_configure(form["flow_id"], dict(PANEL))
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.FORM
    assert not hass.config_entries.async_entries(DOMAIN)
    assert not panel.calls["Open"]


async def test_incompatible_automatic_options(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Do not replace a working manual entry with an unsupported automatic setup."""
    del panel.devices[0]["IsRest"]
    flow = hass.config_entries.flow
    form = await flow.async_init(DOMAIN, context={"source": SOURCE_USER}, data=USER)
    result = await flow.async_configure(form["flow_id"], dict(PANEL))
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert_entry_state(entry, ConfigEntryState.LOADED)
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    result = await options.async_configure(form["flow_id"], {CONF_AUTOMATIC: True})
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.FORM
    assert not entry.options[CONF_AUTOMATIC]
    assert_entry_state(entry, ConfigEntryState.LOADED)


async def test_automatic_wifi_cache(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, radio: RecoveryClock
) -> None:
    """Keep the last successful status while the five-minute refresh is pending."""
    await configure(hass, entry, automatic_discovery=True, wifi_diagnostics="status")
    router = sensor(hass, "wifi_router")
    assert reading(hass, "active_path") == "wifi"
    assert require_state(hass, router).state == "on"
    radio.now += 30
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert panel.calls["LinkStatus"] == 1
    assert reading(hass, "active_path") == "wifi"
    assert require_state(hass, router).state == "on"
