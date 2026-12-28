"""Count actual ArmME requests independently of entity discovery."""

import pytest

from custom_components.fsk_armme import coordinator
from homeassistant.core import HomeAssistant

from .conftest import Panel, require_state
from .test_monitoring import configure, sensor
from .test_panel_zones import _discover, _panel
from .test_single_partition import alarm, enroll, targets
from .test_zone_membership import _links


@pytest.mark.parametrize("bulk", [True, False])
async def test_one_zone_request(hass: HomeAssistant, panel: Panel, bulk: bool) -> None:
    """Keep eight alarm observations, but only request the primary zone list."""
    _panel(panel)
    panel.capability["PartitionAllStatus"] = bulk
    entry = await _discover(hass)
    assert targets(panel, "ZoneStatus") == [2]
    panel.paths.clear()
    panel.calls.clear()
    panel.partitions[6]["AwayArmed"] = True
    panel.zones[63]["IsActive"] = True
    await entry.runtime_data.async_refresh()
    assert require_state(hass, alarm(hass, 7)).state == "armed_away"
    assert require_state(hass, sensor(hass, "zone-64")).state == "on"
    assert set(entry.runtime_data.partition_statuses) == set(range(1, 9))
    assert not entry.runtime_data.extra_zones
    assert targets(panel, "ZoneStatus") == [2]
    assert not panel.calls["ZonePartitionStatus"]
    assert panel.calls["PartitionStatusAll"] == int(bulk)
    assert panel.calls["PartitionStatus"] == (0 if bulk else 8)
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert not panel.calls["ZoneBypass"]


async def test_saved_zone_feed_access(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Recompute explicit sources on access changes, without renumbering grants."""
    now = 100.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    _panel(panel)
    entry = await enroll(hass, 2)
    await configure(hass, entry, extra_partitions=["7"])
    old = sensor(hass, "partition-7-zone-1")
    panel.paths.clear()
    await configure(hass, entry, automatic_discovery=True)
    assert targets(panel, "ZoneStatus") == [2, 7]
    for allowed, expected, state in [
        ((2, 6), [2], "unavailable"),
        ((2, 6, 7), [2, 7], "off"),
    ]:
        panel.devices[0]["PartitionAccess"] = [{"Partition": n} for n in allowed]
        panel.paths.clear()
        panel.calls.clear()
        now += 901
        await entry.runtime_data.async_refresh()
        assert targets(panel, "ZoneStatus") == expected
        assert set(entry.runtime_data.partition_statuses) == set(allowed)
        assert require_state(hass, old).state == state
        assert panel.calls["Open"] == panel.calls["Close"] == 1
        assert not panel.calls["ZonePartitionStatus"]


async def test_membership_recheck(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Honor supported membership on every relevant source, even between checks."""
    now = 100.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    _panel(panel)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}, {"Partition": 7}]
    panel.assignments = {2: _links(1), 7: _links(64)}
    entry = await _discover(hass, "monitor")
    assert targets(panel, "ZoneStatus") == [2]
    for supported, interval, sources, checks in [
        (True, 901, [2, 7], [2, 7]),
        (True, 30, [2, 7], []),
        (False, 901, [2], []),
    ]:
        panel.capability["ZonePartitionStatus"] = supported
        panel.calls.clear()
        panel.paths.clear()
        now += interval
        await entry.runtime_data.async_refresh()
        await hass.async_block_till_done()
        assert entry.runtime_data.last_update_success
        assert targets(panel, "ZoneStatus") == sources
        assert targets(panel, "ZonePartitionStatus") == checks
        assert panel.calls["Open"] == panel.calls["Close"] == 1
        assert require_state(hass, alarm(hass, 7)).state == "disarmed"
        assert require_state(hass, sensor(hass, "partition-7-zone-64")).state == (
            "off" if supported else "unavailable"
        )
