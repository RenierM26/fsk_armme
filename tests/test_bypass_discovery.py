"""Bypass entity registration must not depend on permission to write."""

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .conftest import Panel, require_state


def _switches(hass: HomeAssistant, entry: ArmmeConfigEntry) -> dict[str, str]:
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
async def test_incomplete_capability_discovery(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    missing: str,
    reason: str,
) -> None:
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
    assert require_state(hass, zone3).state == "unavailable"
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
    assert require_state(hass, zone3).state == "off"


async def test_all_64_zones_discovered_and_addressed(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Use a full sized zone list with late rows and no extra configured names."""
    panel.capability.update(Zones=64, Partitions=8, ZoneBypass=1, ZoneStatus=1)
    panel.zones = []
    assert await hass.config_entries.async_reload(entry.entry_id)
    panel.zones = [
        {"ZoneId": n, "IsActive": False, "Bypassed": n == 1} for n in range(1, 65)
    ]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    ids = _switches(hass, entry)
    assert len(ids) == 64
    assert require_state(hass, ids["TEST-42-zone-1-bypass"]).state == "on"
    target = ids["TEST-42-zone-64-bypass"]
    assert require_state(hass, target).state == "off"
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": target}, blocking=True
    )
    assert require_state(hass, target).state == "on"
    assert [
        (payload["Partition"], payload["ZoneId"])
        for name, payload in panel.posts
        if name == "ZoneBypass"
    ] == [(2, 64)]
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["bypass"]["blocked_reason"] is None
    assert diag["bypass"]["reported_zones"] == 64
    assert diag["bypass"]["controllable_zones"] == 64


async def test_short_zone_count_does_not_drop_extra_rows(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Report zones beyond the control limit without offering bypass writes."""
    panel.capability["Zones"] = 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    ids = _switches(hass, entry)
    assert require_state(hass, ids["TEST-42-zone-1-bypass"]).state == "off"
    assert require_state(hass, ids["TEST-42-zone-2-bypass"]).state == "unavailable"
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["bypass"]["controllable_zones"] == 1
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_bypass(2, False)
    assert panel.calls["ZoneBypass"] == 0


async def test_panel_wide_bypass(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A panel-wide account must get working controls on the selected partition."""
    panel.devices[0]["PartitionAccess"] = [{"Partition": -1, "Role": 1}]
    panel.capability.update(
        Partitions=8,
        Zones=64,
        ZoneBypass=True,
        ZoneStatus=True,
        ZonePartitionStatus=False,
        HasPanel=True,
        RestApi=True,
        StayArms=1,
        SleepArm=False,
    )
    panel.zones = [
        {"ZoneId": n, "IsActive": False, "Bypassed": n == 1} for n in range(1, 65)
    ]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    ids = _switches(hass, entry)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["last_update_success"]
    assert diag["bypass"]["reported_zones"] == len(ids) == 64
    assert diag["bypass"]["blocked_reason"] is None
    assert diag["bypass"]["controllable_zones"] == 64
    for number in range(1, 65):
        switch = ids[f"TEST-42-zone-{number}-bypass"]
        assert require_state(hass, switch).state == ("on" if number == 1 else "off")

    assert panel.calls["ZoneBypass"] == 0
    target = ids["TEST-42-zone-64-bypass"]
    for service, state in [("turn_on", "on"), ("turn_off", "off")]:
        await hass.services.async_call(
            "switch", service, {"entity_id": target}, blocking=True
        )
        assert require_state(hass, target).state == state
    assert [
        (payload["Partition"], payload["ZoneId"], payload["State"])
        for name, payload in panel.posts
        if name == "ZoneBypass"
    ] == [(2, 64, True), (2, 64, False)]

    # After a change to numbered access, the same entities must fail closed.
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1, "Role": 1}]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert _switches(hass, entry) == ids
    assert all(require_state(hass, eid).state == "unavailable" for eid in ids.values())
    opens = panel.calls["Open"]
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_bypass(64, True)
    assert panel.calls["Open"] == opens
    assert panel.calls["ZoneBypass"] == 2


@pytest.mark.parametrize(
    ("device_changes", "cap_changes", "reason"),
    [
        ({"IsRest": None}, {}, "https_device_not_confirmed"),
        ({}, {"RestApi": False}, "rest_api_disabled"),
        ({}, {"HasPanel": False}, "panel_not_present"),
        ({"PartitionAccess": [{"Partition": 1}]}, {}, "partition_not_in_access_list"),
    ],
)
async def test_bypass_partition_blocker(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    device_changes: dict[str, object],
    cap_changes: dict[str, int],
    reason: str,
) -> None:
    """Report the specific prerequisite, never an account's raw access list."""
    panel.devices[0].update(PartitionAccess=[{"Partition": -1, "Role": 1}])
    panel.devices[0].update(device_changes)
    panel.capability.update(cap_changes)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["last_update_success"]
    assert diag["bypass"]["blocked_reason"] == reason
    assert diag["bypass"]["controllable_zones"] == 0
    assert "PartitionAccess" not in str(diag)
    assert require_state(hass, "switch.test_panel_gate_bypass").state == "unavailable"
    opens = panel.calls["Open"]
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_bypass(1, True)
    assert panel.calls["Open"] == opens
    assert not panel.calls["ZoneBypass"]
