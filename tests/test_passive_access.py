"""Exercise assignment checks during uninterrupted, read-only monitoring."""

import pytest

from custom_components.fsk_armme import coordinator
from custom_components.fsk_armme.const import CONF_DEVICE_SERIAL
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.core import HomeAssistant

from .conftest import PANEL, Panel, require_state
from .test_config_flow import user_flow
from .test_monitoring import configure, sensor


@pytest.mark.parametrize("extra", [False, True], ids=["primary-only", "extra"])
async def test_passive_revocation(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    extra: bool,
) -> None:
    """Notice lost access before reading extra zones at the 15-minute boundary."""
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    await configure(
        hass, entry, read_only=True, extra_partitions=["1"] if extra else []
    )
    current = entry.runtime_data
    assert current.read_only
    other = sensor(hass, "partition-1-zone-1")
    if extra:
        assert require_state(hass, other).state == "on"

    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    panel.calls.clear()
    for _ in range(29):
        now += 30
        await current.async_refresh()
        assert current.last_update_success
    assert not panel.calls.get("list")
    assert panel.calls["ZoneStatus"] == 29 * (1 + int(extra))

    panel.paths.clear()
    panel.zones[0]["IsActive"] = False
    now += 30
    await current.async_refresh()
    reads = [int(p.split("/")[7]) for p in panel.paths if "/ZoneStatus/" in p]
    assert (reads, panel.calls.get("list", 0)) == ([2], int(extra))
    assert not panel.calls["Token"]
    assert current.extra_zones == {}
    assert require_state(hass, sensor(hass, "zone-1")).state == "off"
    if extra:
        assert require_state(hass, other).state == "unavailable"


async def test_passive_identity_before_capability_outage(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retry with the same login and newly bound serial before any zone reads."""
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    del panel.devices[0]["SerialNo"]
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    await configure(hass, entry, read_only=True, extra_partitions=["1"])
    current = entry.runtime_data
    assert not entry.data[CONF_DEVICE_SERIAL]

    panel.calls.clear()
    panel.devices[0]["SerialNo"] = "FIRST"
    panel.fail["GetDeviceCapability"] = 503, {}
    now += 900
    await current.async_refresh()
    succeeded_during_outage = current.last_update_success
    assert not succeeded_during_outage
    assert entry.unique_id == "42"
    assert entry.data[CONF_DEVICE_SERIAL] == "FIRST"
    assert not panel.calls.get("Open") and not panel.calls.get("ZoneStatus")

    panel.fail.clear()
    await current.async_refresh()
    assert current.last_update_success
    assert current.device.serial_no == "FIRST"
    assert panel.calls["list"] == 2
    assert panel.calls["Open"] == panel.calls["Close"] == panel.calls["ZoneStatus"] == 2
    assert not panel.calls["Token"]


async def test_new_denial_shortens_passive_interval(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A newly reported, unassigned partition should get the faster recheck."""
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    panel.capability["Partitions"] = 3
    await configure(hass, entry, extra_partitions=["1"])
    current = entry.runtime_data
    assert current.extra_partitions == (1,)
    panel.calls.clear()
    panel.partitions.append(dict(panel.partitions[0], Partition=3))
    now += 30
    await current.async_refresh()
    assert current.partition_status(3) is not None
    assert not current.can_control(3)
    now += 299
    await current.async_refresh()
    assert not panel.calls.get("list")

    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    now += 1
    await current.async_refresh()
    assert panel.calls.get("list") == 1
    assert current.can_control(3)
    assert not panel.calls["Token"]
