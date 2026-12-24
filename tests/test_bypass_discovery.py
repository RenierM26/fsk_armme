"""Bypass entity registration must not depend on permission to write."""

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics


def _switches(hass, entry):
    registry = er.async_get(hass)
    return {
        item.unique_id: item.entity_id
        for item in er.async_entries_for_config_entry(registry, entry.entry_id)
        if item.domain == "switch" and item.disabled_by is None
    }


@pytest.mark.parametrize(
    ("missing", "reason"),
    [
        ("ZoneBypass", "zone_bypass_not_advertised"),
        ("ZoneStatus", "zone_status_not_advertised"),
        ("Zones", "zone_count_missing"),
        ("Partitions", "partition_not_controllable"),
    ],
)
async def test_incomplete_capability_discovery(hass, entry, panel, missing, reason):
    """Even a zone first seen with incomplete metadata must get a stable entity."""
    panel.capability.pop(missing)
    panel.capability["ZonePartitionStatus"] = True
    panel.zones.append({"ZoneId": 3, "IsActive": False, "Bypassed": False})
    if missing != "Zones":
        panel.capability["Zones"] = 3
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    ids = _switches(hass, entry)
    assert len(ids) == 3
    zone3 = ids["TEST-42-zone-3-bypass"]
    assert hass.states.get(zone3).state == "unavailable"
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["bypass"]["blocked_reason"] == reason
    opens = panel.calls["Open"]
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_bypass(3, True)
    assert panel.calls["Open"] == opens
    assert panel.calls["ZoneBypass"] == 0
    panel.capability.update(Partitions=2, Zones=3, ZoneStatus=True, ZoneBypass=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _switches(hass, entry) == ids
    assert hass.states.get(zone3).state == "off"


async def test_all_64_zones_discovered_and_addressed(hass, entry, panel):
    """Use a full sized zone list with late rows and no extra configured names."""
    panel.capability.update(Zones=64, Partitions=8, ZoneBypass=1, ZoneStatus=1)
    panel.zones = []
    assert await hass.config_entries.async_reload(entry.entry_id)
    panel.zones = [{"ZoneId": n, "IsActive": False, "Bypassed": n == 1} for n in range(1, 65)]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    ids = _switches(hass, entry)
    assert len(ids) == 64
    assert hass.states.get(ids["TEST-42-zone-1-bypass"]).state == "on"
    target = ids["TEST-42-zone-64-bypass"]
    assert hass.states.get(target).state == "off"
    await hass.services.async_call("switch", "turn_on", {"entity_id": target}, blocking=True)
    assert hass.states.get(target).state == "on"
    assert [
        (payload["Partition"], payload["ZoneId"])
        for name, payload in panel.posts
        if name == "ZoneBypass"
    ] == [(2, 64)]
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["bypass"]["blocked_reason"] is None
    assert diag["bypass"]["reported_zones"] == 64
    assert diag["bypass"]["controllable_zones"] == 64


async def test_short_zone_count_does_not_drop_extra_rows(hass, entry, panel):
    panel.capability["Zones"] = 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    ids = _switches(hass, entry)
    assert hass.states.get(ids["TEST-42-zone-1-bypass"]).state == "off"
    assert hass.states.get(ids["TEST-42-zone-2-bypass"]).state == "unavailable"
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["bypass"]["controllable_zones"] == 1
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_bypass(2, False)
    assert panel.calls["ZoneBypass"] == 0
