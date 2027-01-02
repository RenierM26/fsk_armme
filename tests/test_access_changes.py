"""Check access and identity changes with the ArmME loopback server."""

from contextlib import suppress

import pytest

from custom_components.fsk_armme import coordinator
from custom_components.fsk_armme.const import CONF_PENDING_ASSIGNMENT, DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError

from .conftest import PANEL, Panel, assert_entry_state, require_state
from .test_config_flow import user_flow
from .test_controls import BYPASS, GARAGE, HOUSE, command
from .test_monitoring import configure, sensor
from .test_recovery_guard import CREDENTIALS, reconfigure
from .test_target_integrity import properties


async def test_authorized_command_after_sibling_revoked(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Losing garage access should still allow a verified disarm for the house."""
    panel.partitions[0]["AwayArmed"] = True
    await entry.runtime_data.async_refresh()
    assert require_state(hass, HOUSE).state == "armed_away"
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    panel.calls.clear()
    with pytest.raises(HomeAssistantError):
        await command(hass, GARAGE, "alarm_arm_away")
    assert not panel.calls.get("Open", 0)
    assert require_state(hass, HOUSE).attributes["supported_features"]
    with suppress(HomeAssistantError):
        await command(hass, HOUSE, "alarm_disarm", code=PANEL["panel_code"])
    before = panel.calls.get("Disarm", 0)
    await entry.runtime_data.async_refresh()
    await command(hass, HOUSE, "alarm_disarm", code=PANEL["panel_code"])
    assert panel.calls["Disarm"] == 1
    assert before == 1


async def test_live_access_change_removes_extra(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Drop revoked extra reads when a permitted primary action discovers the change."""
    await configure(hass, entry, extra_partitions=["1"])
    other = sensor(hass, "partition-1-zone-1")
    assert require_state(hass, other).state == "on"
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await command(hass, GARAGE, "alarm_arm_away")
    assert not entry.runtime_data.device.has_partition_access(1)
    panel.paths.clear()
    panel.zones[0]["IsActive"] = False
    await entry.runtime_data.async_refresh()
    reads = [int(p.split("/")[7]) for p in panel.paths if "/ZoneStatus/" in p]
    assert (reads, require_state(hass, other).state) == ([2], "unavailable")


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        pytest.param(503, "cannot_connect", id="outage"),
        pytest.param(401, "invalid_auth", id="auth"),
    ],
)
async def test_reconfigure_properties_failure(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    status: int,
    expected: str,
) -> None:
    """Distinguish metadata service failures from a missing device."""
    original = entry.data
    form = await reconfigure(hass, entry)
    panel.fail["GetDeviceProperties"] = (status, {})
    panel.calls.clear()
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], CREDENTIALS
    )
    assert not panel.calls["Open"]
    assert entry.data is original
    assert result["errors"] == {"base": expected}


async def test_serial_first_seen_by_action(hass: HomeAssistant, panel: Panel) -> None:
    """Do not forget a serial observed before the next scheduled discovery."""
    del panel.devices[0]["SerialNo"]
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL, control_policy="full")
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.unique_id == "42"
    panel.devices[0]["SerialNo"] = "TEST-42"
    panel.calls.clear()
    with suppress(HomeAssistantError):
        await command(hass, GARAGE, "alarm_arm_away")
    assert panel.calls["list"] >= 1
    assert panel.calls["GetDeviceProperties"] >= 1
    panel.calls.clear()
    panel.devices[0]["SerialNo"] = "OTHER"
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert panel.calls["list"] >= 1
    assert not panel.calls["Open"], (entry.data["device_serial"], panel.calls["Open"])


async def test_null_serial_upgrade(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Keep the legacy registry identity for a provider that reports a null serial."""
    panel.devices[0]["SerialNo"] = None
    hass.config_entries.async_update_entry(
        entry, unique_id="None", data={**entry.data, "device_serial": "None"}
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.unique_id == "None"
    assert entry.state is ConfigEntryState.LOADED


async def test_unassigned_partition_during_metadata_outage(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Missing labels should not override an explicit partition assignment."""
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    panel.fail["GetDeviceProperties"] = 503, {}
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    assert result["type"] == FlowResultType.FORM
    assert result["errors"]
    assert not panel.calls["Open"]


async def test_properties_serial_bound_before_bypass(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Do not send a PIN when a bypass is the first to learn the panel serial."""
    del panel.devices[0]["SerialNo"]
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL, control_policy="full", allow_zone_bypass=True)
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    properties(panel, "FIRST")
    panel.calls.clear()
    with pytest.raises(HomeAssistantError):
        await command(hass, BYPASS, "turn_on")
    assert entry.unique_id == "42"
    assert entry.data["device_serial"] == "FIRST"
    assert not panel.calls["Open"] and not panel.calls["ZoneBypass"]
    properties(panel, "DIFFERENT")
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert not panel.calls["Open"]


@pytest.mark.parametrize(
    ("unique_id", "saved", "reported"),
    [
        ("42", "None", None),
        ("None", "None", "REPLACEMENT"),
        ("None", "TEST-42", None),
    ],
)
async def test_null_upgrade_requires_exact_legacy_pair(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    unique_id: str,
    saved: str,
    reported: str | None,
) -> None:
    """Do not erase a real serial or accept a different one during migration."""
    panel.devices[0]["SerialNo"] = reported
    hass.config_entries.async_update_entry(
        entry, unique_id=unique_id, data={**entry.data, "device_serial": saved}
    )
    panel.calls.clear()
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert entry.data["device_serial"] == saved
    assert entry.unique_id == unique_id
    assert not panel.calls["Open"]


async def test_disarm_after_sibling_observed_revocation(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A cached denial must not block a freshly verified disarm."""
    panel.partitions[0]["AwayArmed"] = True
    await entry.runtime_data.async_refresh()
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await command(hass, GARAGE, "alarm_arm_away")
    assert require_state(hass, HOUSE).state == "armed_away"
    assert not require_state(hass, HOUSE).attributes["supported_features"]

    panel.calls.clear()
    with pytest.raises(HomeAssistantError):
        await command(hass, HOUSE, "alarm_disarm", code=PANEL["panel_code"])
    assert not panel.calls["Open"] and not panel.calls["Disarm"]

    panel.calls.clear()
    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    await command(hass, HOUSE, "alarm_disarm", code=PANEL["panel_code"])
    assert panel.calls.get("list") == panel.calls.get("GetDeviceProperties") == 1
    assert panel.calls.get("Open") == panel.calls.get("Close") == 1
    assert panel.calls.get("Disarm") == 1
    assert require_state(hass, HOUSE).state == "disarmed"
    assert require_state(hass, HOUSE).attributes["supported_features"]


async def test_poll_after_sibling_observed_revocation(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Recover controls and read fresh extra rows without a second command."""
    await configure(hass, entry, extra_partitions=["1"])
    other = sensor(hass, "partition-1-zone-1")
    assert require_state(hass, other).state == "on"
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await command(hass, GARAGE, "alarm_arm_away")
    assert not require_state(hass, HOUSE).attributes["supported_features"]
    assert require_state(hass, other).state == "unavailable"

    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    panel.zones[0]["IsActive"] = False
    panel.paths.clear()
    await entry.runtime_data.async_refresh()
    reads = [int(p.split("/")[7]) for p in panel.paths if "/ZoneStatus/" in p]
    assert reads == [1, 2]
    assert require_state(hass, HOUSE).attributes["supported_features"]
    assert require_state(hass, other).state == "off"
    panel.calls.clear()
    await entry.runtime_data.async_refresh()
    assert not panel.calls["list"]


async def test_restoration_after_initial_recheck(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep looking for restored access without a new login or per-poll discovery."""
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    await configure(hass, entry, extra_partitions=["1"])
    other = sensor(hass, "partition-1-zone-1")
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await command(hass, GARAGE, "alarm_arm_away")
    panel.calls.clear()
    panel.paths.clear()
    await entry.runtime_data.async_refresh()
    assert panel.calls.get("list") == 1
    assert not panel.calls.get("Token")
    assert require_state(hass, other).state == "unavailable"

    now += 299
    await entry.runtime_data.async_refresh()
    assert panel.calls.get("list") == 1
    assert [int(p.split("/")[7]) for p in panel.paths if "/ZoneStatus/" in p] == [2, 2]

    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}, {"Partition": 2}]
    now += 1
    await entry.runtime_data.async_refresh()
    assert panel.calls.get("list") == 2
    assert not panel.calls.get("Token")
    assert require_state(hass, HOUSE).attributes["supported_features"]
    assert require_state(hass, other).state == "on"

    now += 300
    await entry.runtime_data.async_refresh()
    assert panel.calls.get("list") == 2


@pytest.mark.parametrize("change", ["credentials", "serial", "outage"])
async def test_access_recheck_requires_same_target(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, change: str
) -> None:
    """Do not resume sessions with a changed or unverified target."""
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await command(hass, GARAGE, "alarm_arm_away")
    panel.calls.clear()
    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    if change == "credentials":
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "panel_code": "998877"}
        )
    elif change == "serial":
        panel.devices[0]["SerialNo"] = "REPLACEMENT"
    else:
        panel.fail["GetDeviceProperties"] = 503, {}
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert not panel.calls["Open"] and not panel.calls["ZoneStatus"]
    assert require_state(hass, HOUSE).state == "unavailable"


async def test_extra_revoked_then_restored(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Discard old rows immediately and wait for new data even if access returns."""
    await configure(hass, entry, extra_partitions=["1"])
    other = sensor(hass, "partition-1-zone-1")
    assert require_state(hass, other).state == "on"
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await command(hass, GARAGE, "alarm_arm_away")
    assert entry.runtime_data.extra_zones == {}
    assert require_state(hass, other).state == "unavailable"
    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    await command(hass, GARAGE, "alarm_disarm", code=PANEL["panel_code"])
    assert entry.runtime_data.extra_partitions == (1,)
    assert require_state(hass, other).state == "unavailable"
    panel.zones[0]["IsActive"] = False
    await entry.runtime_data.async_refresh()
    assert require_state(hass, other).state == "off"


async def test_assignment_lost_while_waiting_for_metadata(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Do not let the initial list override a more recent denial on submit."""
    panel.fail["GetDeviceProperties"] = 503, {}
    form = await user_flow(hass)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    assert result["errors"] == {"base": "cannot_verify_partition"}
    assert not hass.config_entries.async_entries(DOMAIN)
    assert not panel.calls["Open"]


async def test_recheck_pending_assignment_before_first_open(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Recheck a deferred enrollment across retries, without sending the PIN."""
    panel.fail["GetDeviceProperties"] = 503, {}
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL, control_policy="full")
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert entry.data[CONF_PENDING_ASSIGNMENT]
    panel.fail.clear()
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls.get("Open", 0) == panel.calls.get("ZoneStatus", 0) == 0
    assert entry.data[CONF_PENDING_ASSIGNMENT]
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert CONF_PENDING_ASSIGNMENT not in entry.data
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    await command(hass, GARAGE, "alarm_arm_away")
    assert panel.calls["AwayArm"] == 1


@pytest.mark.parametrize(
    ("status", "expected"), [(401, "invalid_auth"), (503, "cannot_connect")]
)
async def test_reauth_properties_failure(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    status: int,
    expected: str,
) -> None:
    """Reauthentication should retain the same error distinction as Reconfigure."""
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    data = entry.data
    panel.fail["GetDeviceProperties"] = status, {}
    panel.calls.clear()
    result = await flow.async_configure(form["flow_id"], CREDENTIALS)
    assert result["errors"] == {"base": expected}
    assert entry.data is data
    assert not panel.calls["Open"]
