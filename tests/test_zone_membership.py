"""Exercise membership independently of zone activity with the released SDK."""

import asyncio
import json

import pytest

from custom_components.fsk_armme import coordinator, session_recovery
from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .conftest import Panel, require_state
from .test_automatic_recovery import RecoveryClock
from .test_config_flow import user_flow
from .test_monitoring import configure, sensor
from .test_partition_options import fields
from .test_single_partition import enroll, single_only, targets


def _links(*members: int) -> list[dict[str, int]]:
    return [{"Zone": n, "IsInPartition": n in members} for n in range(64, 0, -1)]


def _neo(panel: Panel) -> None:
    single_only(panel)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}, {"Partition": 2}]
    panel.zones = [
        {"ZoneId": n, "IsActive": False, "Bypassed": False} for n in range(1, 65)
    ]
    panel.assignments = {1: _links(1, 64), 2: _links(2, 64)}


async def test_differentiate_models(hass: HomeAssistant, panel: Panel) -> None:
    """Disambiguate same-name panels from list metadata, without fan-out or serials."""
    panel.devices[0].update(PanelTypeName="DSC Neo")
    panel.devices.append(
        dict(
            panel.devices[0],
            DeviceId=43,
            SerialNo="TEST-43",
            PanelTypeName=None,
            DeviceTypeName="Other panel",
        )
    )
    form = await user_flow(hass)
    choices = str(fields(form)["device_id"])
    for value in ("DSC Neo", "Other panel", "ID 42", "ID 43"):
        assert value in choices
    assert "TEST-" not in choices
    assert panel.calls["list"] == 1
    assert not panel.calls["Open"] and not panel.calls["GetDeviceCapability"]


async def test_duplicate_zone_lists(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Do not compact 64 identical rows or suppress a genuinely shared zone."""
    _neo(panel)
    now = 100.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    entry = await enroll(hass, 1)
    panel.paths.clear()
    panel.calls.clear()
    await configure(hass, entry, partition="1", extra_partitions=["2"], read_only=True)
    runtime = entry.runtime_data
    assert targets(panel, "ZonePartitionStatus") == [2, 1]
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert not panel.calls["PartitionStatusAll"]
    assert [n for n in range(1, 65) if sensor(hass, f"zone-{n}")] == [1, 64]
    assert [n for n in range(1, 65) if sensor(hass, f"partition-2-zone-{n}")] == [2, 64]
    extra = sensor(hass, "partition-2-zone-2")
    first = sensor(hass, "zone-1")
    panel.zones[63]["IsActive"] = True
    now += 899
    await runtime.async_refresh()
    assert require_state(hass, sensor(hass, "zone-64")).state == "on"
    assert require_state(hass, sensor(hass, "partition-2-zone-64")).state == "on"
    assert require_state(hass, first).state == "off"
    assert panel.calls["ZonePartitionStatus"] == 2
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["zone_assignments"] == {
        "checked": 2,
        "unavailable": 0,
        "included": 4,
        "excluded": 124,
        "unknown": 0,
    }
    assert "IsInPartition" not in json.dumps(report)
    panel.assignments[2] = _links(1, 64)
    now += 1
    await runtime.async_refresh()
    await hass.async_block_till_done()
    assert targets(panel, "ZonePartitionStatus") == [2, 1, 2, 1]
    assert require_state(hass, extra).state == "unavailable"
    assert require_state(hass, sensor(hass, "partition-2-zone-1")).state == "off"
    assert sensor(hass, "zone-1") == first
    panel.assignments[2] = _links(2, 64)
    now += 900
    await runtime.async_refresh()
    assert sensor(hass, "partition-2-zone-2") == extra
    assert require_state(hass, extra).state == "off"


@pytest.mark.parametrize(
    "response", [[], [{"Zone": 1}], [{"Zone": 1, "IsInPartition": "false"}], None]
)
async def test_unavailable_membership(
    hass: HomeAssistant, panel: Panel, response: object
) -> None:
    """A malformed or unavailable link result cannot remove every zone."""
    _neo(panel)
    if response is None:
        panel.fail["ZonePartitionStatus"] = (404, {})
    else:
        panel.assignments[1] = response
    entry = await enroll(hass, 1)
    await entry.runtime_data.async_refresh()
    assert panel.calls["ZonePartitionStatus"] == 1
    assert entry.runtime_data.last_update_success
    assert require_state(hass, sensor(hass, "zone-2")).state == "off"
    assert require_state(hass, sensor(hass, "zone-64")).state == "off"
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["zone_assignments"]["unavailable"] == 1
    assert diag["zone_assignments"]["unknown"] == 64


async def test_sparse_and_empty(hass: HomeAssistant, panel: Panel) -> None:
    """A sparse omission is unknown but the explicit marker does mean no zones."""
    _neo(panel)
    panel.assignments = {1: [{"Zone": 2, "IsInPartition": False}], 2: [{"Zone": -1}]}
    entry = await enroll(hass, 1)
    await configure(hass, entry, partition="1", extra_partitions=["2"])
    assert sensor(hass, "zone-2") is None
    assert require_state(hass, sensor(hass, "zone-64")).state == "off"
    assert not any(sensor(hass, f"partition-2-zone-{n}") for n in range(1, 65))
    assert len(entry.runtime_data.extra_zones[2]) == 64
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["zone_assignments"]["unknown"] == 63
    assert diag["zone_assignments"]["excluded"] == 65


async def test_bulk_zone_bypass_unchanged(
    hass: HomeAssistant, panel: Panel, entry: ArmmeConfigEntry
) -> None:
    """An explicit exclusion cannot be targeted, or redirect a permitted write."""
    panel.capability["ZonePartitionStatus"] = True
    panel.assignments[2] = [
        {"Zone": 1, "IsInPartition": False},
        {"Zone": 2, "IsInPartition": True},
    ]
    assert await hass.config_entries.async_reload(entry.entry_id)
    coord = entry.runtime_data
    assert coord.access_recheck_seconds is not None
    assert not coord.can_bypass(1)
    assert coord.can_bypass(2)
    assert coord.zone_status(1) is None
    switch = er.async_get(hass).async_get_entity_id(
        "switch", DOMAIN, "TEST-42-zone-1-bypass"
    )
    assert require_state(hass, switch).state == "unavailable"
    with pytest.raises(ServiceValidationError):
        await coord.async_set_bypass(1, True)
    await coord.async_set_bypass(2, False)
    assert [
        (body["Partition"], body["ZoneId"])
        for endpoint, body in panel.posts
        if endpoint == "ZoneBypass"
    ] == [(2, 2)]
    assert panel.calls["ZonePartitionStatus"] == 1
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["bypass"]["controllable_zones"] == 1


async def test_membership_refresh_is_atomic(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Never expose previously excluded rows while refreshing the assignments."""
    _neo(panel)
    now = 100.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    entry = await enroll(hass, 1)
    runtime = entry.runtime_data
    panel.pause = "ZonePartitionStatus"
    panel.assignments[1] = _links(2, 64)
    now += 900
    async with asyncio.timeout(6):
        poll = asyncio.create_task(runtime.async_refresh())
        try:
            await panel.started.wait()
            current = (runtime.zone_membership(1), runtime.zone_membership(2))
            runtime.async_update_listeners()
        finally:
            panel.resume.set()
            await poll
    assert current == (True, False)
    assert runtime.zone_membership(1) is False
    assert runtime.zone_membership(2) is True
    await hass.async_block_till_done()
    assert not sensor(hass, "zone-3")
    assert require_state(hass, sensor(hass, "zone-2")).state == "off"


async def test_no_unfiltered_discovery_on_recovery(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recovery probes only the primary and leaves assignment reads to the next poll."""
    _neo(panel)
    clock = RecoveryClock()
    monkeypatch.setattr(session_recovery, "monotonic", lambda: clock.now)
    monkeypatch.setattr(session_recovery, "async_call_later", clock.schedule)
    entry = await enroll(hass, 1)
    await configure(hass, entry, partition="1", session_timeout="30s")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    panel.calls.clear()
    await clock.advance(hass, 30)
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert panel.calls["ZonePartitionStatus"] == 0
    assert sensor(hass, "zone-2") is None
    assert entry.runtime_data.last_update_success
    assert entry.runtime_data.partition_status(1) is not None
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert panel.calls["ZonePartitionStatus"] == 1
    assert sensor(hass, "zone-2") is None
    assert require_state(hass, sensor(hass, "zone-1")).state == "off"
