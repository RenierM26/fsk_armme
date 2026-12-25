"""Exercise recovery of a saved extra partition after its metadata changes."""

import pytest

from custom_components.fsk_armme import coordinator
from custom_components.fsk_armme.const import CONF_EXTRA_PARTITIONS
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.core import HomeAssistant

from .conftest import CAPABILITY, Panel, require_state
from .test_monitoring import configure, sensor


@pytest.mark.parametrize(
    ("capacity", "assigned"),
    [
        pytest.param({"Partitions": 2}, 1, id="access-lost"),
        pytest.param({"Partitions": 1}, -1, id="capacity-shrank"),
        pytest.param({}, -1, id="capacity-missing"),
    ],
)
async def test_monitoring_returns_after_metadata_recovers(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    capacity: dict[str, int],
    assigned: int,
) -> None:
    """Recheck saved extra monitoring even after its last active target disappears."""
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    await configure(hass, entry, partition="1", extra_partitions=["2"], read_only=True)
    other = sensor(hass, "partition-2-zone-1")
    assert require_state(hass, other).state == "on"

    panel.devices[0]["PartitionAccess"] = [{"Partition": assigned}]
    panel.capability.pop("Partitions")
    panel.capability.update(capacity)
    panel.calls.clear()
    panel.paths.clear()
    now += 900
    await entry.runtime_data.async_refresh()
    assert panel.calls["list"] == 1
    assert [int(p.split("/")[7]) for p in panel.paths if "/ZoneStatus/" in p] == [1]
    assert entry.options[CONF_EXTRA_PARTITIONS] == [2]
    assert require_state(hass, other).state == "unavailable"

    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    panel.capability = dict(CAPABILITY)
    panel.zones[0]["IsActive"] = False
    panel.calls.clear()
    panel.paths.clear()
    now += 900
    await entry.runtime_data.async_refresh()
    assert panel.calls["Token"] == 0
    reads = [int(p.split("/")[7]) for p in panel.paths if "/ZoneStatus/" in p]
    assert (panel.calls["list"], reads, require_state(hass, other).state) == (
        1,
        [2, 1],
        "off",
    )
