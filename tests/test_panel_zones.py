"""Automatic discovery on panels without zone membership support."""

import re

import pytest

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.components.alarm_control_panel import AlarmControlPanelEntityFeature
from homeassistant.config_entries import SOURCE_USER
from homeassistant.const import EntityStateAttribute
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import PANEL, USER, Panel, require_state
from .test_monitoring import configure, sensor
from .test_single_partition import alarm, enroll, targets
from .test_zone_membership import _neo


def _panel(panel: Panel) -> None:
    _neo(panel)
    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    panel.capability.update(
        PartitionAllStatus=True, ZonePartitionStatus=False, SleepArm=False
    )
    panel.fail.clear()
    panel.assignments.clear()
    panel.com["Inputs"] = [False] * 7


async def _discover(hass: HomeAssistant, policy: str = "full") -> ArmmeConfigEntry:
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={**USER, "automatic_discovery": True},
    )
    result = await flow.async_configure(
        form["flow_id"],
        {**PANEL, "control_policy": policy, "allow_zone_bypass": policy == "full"},
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.runtime_data.last_update_success
    return entry


@pytest.mark.parametrize("policy", ["full", "monitor", "arm_only"])
async def test_no_assignment_route(
    hass: HomeAssistant, panel: Panel, policy: str
) -> None:
    """Do not publish eight sets of readings when no assignments are supported."""
    _panel(panel)
    entry = await _discover(hass, policy)
    rows = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert not any("-stay-" in row.unique_id or row.domain == "button" for row in rows)
    for n in range(1, 9):
        state = require_state(hass, alarm(hass, n))
        assert not sensor(hass, f"partition-{n}-stay-1")
        assert state.attributes["stay_profiles"] == {
            "1": {"name": "Stay 1", "active": False}
        }
        assert bool(
            state.attributes["supported_features"]
            & AlarmControlPanelEntityFeature.ARM_HOME
        ) == (policy != "monitor")
    assert (
        panel.calls["Open"]
        == panel.calls["Close"]
        == panel.calls["PartitionStatusAll"]
        == 1
    )
    assert not panel.calls["ZonePartitionStatus"]
    assert not panel.calls["ZoneBypass"]
    report = await async_get_config_entry_diagnostics(hass, entry)
    counts = (
        sum(bool(re.search(r"-zone-\d+$", row.unique_id)) for row in rows),
        sum(row.unique_id.endswith("-bypassed") for row in rows),
        sum(row.domain == "switch" for row in rows),
    )
    assert counts == ((64, 0, 64) if policy == "full" else (64, 64, 0))
    assert report["zone_assignments"]["checked"] == 0
    assert report["zone_assignments"]["unknown"] == 64
    assert report["partition_monitoring"]["extras_reporting"] == 7
    assert not entry.runtime_data.extra_zones
    assert "partitions" not in require_state(hass, sensor(hass, "zone-1")).attributes

    first = sensor(hass, "zone-1")
    panel.zones[0].update(IsActive=True, Tamper=True)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert require_state(hass, first).state == "on"
    assert require_state(hass, sensor(hass, "zone-1-tamper")).state == "on"
    assert not any(
        re.search(r"-partition-\d+-zone-", row.unique_id)
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    )
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert not panel.calls["ZoneBypass"]


async def test_no_assignment_primary(hass: HomeAssistant, panel: Panel) -> None:
    """Keep original grant numbers and the selected switch target, not partition 1."""
    _panel(panel)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}, {"Partition": 7}]
    entry = await _discover(hass)
    assert set(entry.runtime_data.partition_statuses) == {2, 7}
    assert not alarm(hass, 1)
    assert not sensor(hass, "partition-7-zone-1")
    assert set(targets(panel, "ZoneStatus")) <= {2, 7}
    await entry.runtime_data.async_set_bypass(1, True)
    assert [
        (body["Partition"], body["ZoneId"])
        for endpoint, body in panel.posts
        if endpoint == "ZoneBypass"
    ] == [(2, 1)]
    switch = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, "TEST-42-zone-1-bypass"
    )
    assert require_state(hass, switch).state == "on"


async def test_manual_zone_source(hass: HomeAssistant, panel: Panel) -> None:
    """Opting into discovery keeps explicitly selected feeds, not all other copies."""
    _panel(panel)
    entry = await enroll(hass, 2)
    await configure(hass, entry, extra_partitions=["7"])
    old = sensor(hass, "partition-7-zone-1")
    assert old
    await configure(hass, entry, automatic_discovery=True)
    assert entry.runtime_data.automatic
    assert set(entry.runtime_data.extra_zones) == {7}
    assert not sensor(hass, "partition-1-zone-1")
    assert sensor(hass, "partition-7-zone-1") == old
    panel.zones[0]["IsActive"] = True
    await entry.runtime_data.async_refresh()
    assert require_state(hass, old).state == "on"


async def test_previous_copies_on_reload(hass: HomeAssistant, panel: Panel) -> None:
    """Do not rediscover old automatic copies or delete their registry entries."""
    _panel(panel)
    # Recreate the scoped registry layout with an advertised but unavailable
    # assignment endpoint. Unsupported and inconclusive are different cases.
    panel.capability["ZonePartitionStatus"] = True
    panel.capability["Zones"] = 2
    panel.zones = panel.zones[:2]
    entry = await _discover(hass, "monitor")
    primary = sensor(hass, "zone-1")
    old = sensor(hass, "partition-7-zone-1")
    bypass = sensor(hass, "partition-7-zone-1-bypassed")
    assert primary and old and bypass
    registry = er.async_get(hass)
    registry.async_update_entity(
        old, name="Original", hidden_by=er.RegistryEntryHider.USER
    )
    panel.capability["ZonePartitionStatus"] = False
    panel.calls.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    panel.zones[0]["IsActive"] = True
    await entry.runtime_data.async_refresh()
    assert sensor(hass, "zone-1") == primary
    assert require_state(hass, primary).state == "on"
    assert require_state(hass, alarm(hass, 7)).state == "disarmed"
    for entity_id in (old, bypass):
        assert require_state(hass, entity_id).attributes[EntityStateAttribute.RESTORED]
    row = registry.async_get(old)
    assert (
        row and row.name == "Original" and row.hidden_by is er.RegistryEntryHider.USER
    )
    assert not panel.calls["ZonePartitionStatus"]


async def test_unidentified_zones_on_individual_status(
    hass: HomeAssistant, panel: Panel
) -> None:
    """A short report is not permission to fill missing slots from another alarm."""
    _panel(panel)
    panel.capability["PartitionAllStatus"] = False
    del panel.capability["ZonePartitionStatus"]
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}, {"Partition": 7}]
    for zone in panel.zones:
        del zone["ZoneId"]
    entry = await _discover(hass, "monitor")
    last = sensor(hass, "zone-64")
    assert require_state(hass, last).state == "off"
    assert not sensor(hass, "partition-7-zone-64")
    assert panel.calls["PartitionStatus"] == 2
    assert not panel.calls["PartitionStatusAll"]
    panel.zones.pop()
    await entry.runtime_data.async_refresh()
    assert require_state(hass, last).state == "unavailable"
    assert require_state(hass, alarm(hass, 7)).state == "disarmed"
    assert not sensor(hass, "partition-7-zone-1")
    assert not panel.calls["ZonePartitionStatus"]
    assert panel.calls["Open"] == panel.calls["Close"] == 2
