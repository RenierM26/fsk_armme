"""Automatic HTTPS discovery on real HA registries and a loopback provider."""

from contextlib import suppress
import json
import re

import pytest

from custom_components.fsk_armme import coordinator
from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.auth import auth_manager_from_config
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import Context, HomeAssistant
from homeassistant.exceptions import ServiceValidationError, Unauthorized
from homeassistant.helpers import entity_registry as er

from .conftest import PANEL, USER, Panel, require_state
from .test_monitoring import configure, sensor
from .test_partition_options import fields
from .test_single_partition import alarm
from .test_stay_only import _load
from .test_zone_membership import _links, _neo


def _setup(panel: Panel, *, bulk: bool = False) -> None:
    _neo(panel)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}, {"Partition": 7}]
    panel.capability.update(PartitionAllStatus=bulk, StayArms=3)
    if bulk:
        panel.fail.clear()
    for row in panel.partitions:
        row.update(
            ExitDelay=False,
            NotReadyStatus=False,
            ResetRequired=False,
            ArmFail=False,
            StayArmed3=False,
        )
    panel.fail["GetDeviceProperties"] = (
        200,
        {
            "DeviceId": 42,
            "DeviceConfig": json.dumps(
                {
                    "PartitionNames": {"1": "Private", "2": "Garage", "7": "Home"},
                    "ButtonNames": {"StayArm2": "Perimeter", "StayArm3": "Garden"},
                }
            ),
        },
    )
    panel.assignments = {2: _links(1, 64), 7: _links(2, 64)}


async def _auto(hass: HomeAssistant, policy: str = "monitor") -> ArmmeConfigEntry:
    form = await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={**USER, "automatic_discovery": True},
    )
    schema = fields(form)
    assert "stay_only" not in schema and "read_only" not in schema
    assert schema["control_policy"]["default"] == "monitor"
    assert [
        x["value"] for x in schema["partition"]["selector"]["select"]["options"]
    ] == ["2", "7"]
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {**PANEL, "control_policy": policy}
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.runtime_data.last_update_success
    return entry


@pytest.mark.parametrize("bulk", [True, False])
async def test_auto_inventory(hass: HomeAssistant, panel: Panel, bulk: bool) -> None:
    """Two grants among eight rows: three physical activity entities, one session."""
    _setup(panel, bulk=bulk)
    panel.partitions[6]["StayArmed2"] = True
    del panel.partitions[6]["StayArmed3"]
    entry = await _auto(hass)
    assert not alarm(hass, 1)
    assert set(entry.runtime_data.partition_statuses) == {2, 7}
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert panel.calls["PartitionStatusAll"] == int(bulk)
    assert panel.calls["PartitionStatus"] == (0 if bulk else 2)
    assert panel.calls["ZonePartitionStatus"] == panel.calls["ZoneStatus"] == 2
    assert sensor(hass, "zone-1") and sensor(hass, "partition-7-zone-2")
    assert not sensor(hass, "partition-7-zone-64")
    assert require_state(hass, sensor(hass, "zone-64")).attributes["partitions"] == [
        2,
        7,
    ]
    home = require_state(hass, alarm(hass, 7))
    assert home.state == "armed_home"
    assert home.attributes["active_stay_profiles"] == [2]
    assert home.attributes["stay_profiles"] == {
        "1": {"name": "Stay 1", "active": False},
        "2": {"name": "Perimeter", "active": True},
        "3": {"name": "Garden", "active": None},
    }
    assert require_state(hass, alarm(hass, 2)).attributes["active_stay_profiles"] == []
    assert not sensor(hass, "partition-7-stay-2")
    assert not sensor(hass, "partition-7-stay-3")
    assert home.attributes["supported_features"] == 0
    assert not er.async_get(hass).async_get_entity_id(
        "button", DOMAIN, "TEST-42-partition-7-stay-2-arm"
    )
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["discovered_partitions"] == 2 and "Perimeter" not in str(report)
    await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert panel.calls["ZonePartitionStatus"] == 2


@pytest.mark.parametrize("bulk", [True, False])
async def test_auto_arm_profile(hass: HomeAssistant, panel: Panel, bulk: bool) -> None:
    """Target the alarm directly with admin context; publish exact read-back."""
    _setup(panel, bulk=bulk)
    panel.arm_feedback.update(
        StayArmed1=False,
        StayArmed2=True,
        StayArmed3=False,
        ExitDelay=False,
        NotReadyStatus=False,
        ResetRequired=False,
        ArmFail=False,
    )
    entry = await _auto(hass, "arm_only")
    hass.auth = await auth_manager_from_config(hass, [], [])
    owner = await hass.auth.async_create_user("Owner")
    user = await hass.auth.async_create_user("Member", group_ids=[GROUP_ID_USER])
    target = alarm(hass, 7)
    assert target
    assert require_state(hass, target).attributes["stay_profiles"]["2"] == {
        "name": "Perimeter",
        "active": False,
    }
    assert not any(
        "-stay-" in row.unique_id or row.domain == "button"
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    )
    assert entry.runtime_data.bypass_blocked_reason == "arm_only"
    panel.calls.clear()
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_mode(2, "disarm", PANEL["panel_code"])
    with suppress(Unauthorized):
        await hass.services.async_call(
            DOMAIN,
            "arm_stay_profile",
            {"entity_id": target, "profile": 2},
            blocking=True,
            context=Context(user_id=user.id),
        )
    assert not panel.calls["Open"]
    await hass.services.async_call(
        DOMAIN,
        "arm_stay_profile",
        {"entity_id": target, "profile": 2},
        blocking=True,
        context=Context(user_id=owner.id),
    )
    await hass.async_block_till_done()
    assert [
        (data["Partition"], data["StayId"])
        for op, data in panel.posts
        if op == "StayArm"
    ] == [(7, 2)]
    assert require_state(hass, alarm(hass, 7)).state == "armed_home"
    assert require_state(hass, alarm(hass, 2)).state == "disarmed"
    assert require_state(hass, target).attributes["active_stay_profiles"] == [2]
    assert (
        require_state(hass, target).attributes["stay_profiles"]["2"]["active"] is True
    )


async def test_auto_revocation(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Withdraw grants and zone associations even when the same bulk rows recur."""
    now = 10.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    _setup(panel, bulk=True)
    entry = await _auto(hass)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    now += 901
    await entry.runtime_data.async_refresh()
    missing = require_state(hass, alarm(hass, 7))
    assert missing.state == "unavailable"
    assert "stay_profiles" not in missing.attributes
    assert "active_stay_profiles" not in missing.attributes
    assert (
        require_state(hass, sensor(hass, "partition-7-zone-2")).state == "unavailable"
    )
    assert require_state(hass, sensor(hass, "zone-64")).attributes["partitions"] == [2]
    assert panel.calls["Open"] == 2
    panel.devices[0]["PartitionAccess"] = [{"Partition": 7}]
    now += 901
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    assert panel.calls["Open"] == 2


async def test_migrate_stay_only(hass: HomeAssistant, panel: Panel) -> None:
    """Enabling discovery alone cannot widen an existing command ceiling."""
    entry = await _load(hass, panel)
    uid = alarm(hass, 2)
    await configure(hass, entry, partition="1", automatic_discovery=True)
    assert entry.runtime_data.automatic and entry.runtime_data.stay_only
    assert uid == alarm(hass, 2)
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_mode(2, "away", None)
    assert not panel.calls["AwayArm"]
    options = await hass.config_entries.options.async_init(entry.entry_id)
    assert {"stay_only", "extra_partitions", "read_only"}.isdisjoint(fields(options))
    assert fields(options)["control_policy"]["default"] == "legacy"


@pytest.mark.parametrize(
    ("mode", "action", "state"),
    [
        ("away", "AwayArm", "armed_away"),
        ("sleep", "SleepArm", "armed_night"),
    ],
)
async def test_individual_policy(
    hass: HomeAssistant, panel: Panel, mode: coordinator.Mode, action: str, state: str
) -> None:
    """Full cannot turn individual-status panels into disarm/bypass targets."""
    _setup(panel)
    panel.arm_feedback.update(
        StayArmed3=False,
        ExitDelay=False,
        NotReadyStatus=False,
        ResetRequired=False,
        ArmFail=False,
    )
    entry = await _auto(hass, "full")
    panel.calls.clear()
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_mode(7, "disarm", PANEL["panel_code"])
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_bypass(1, True)
    assert not panel.calls.get("Open")
    await entry.runtime_data.async_set_mode(7, mode, None)
    assert panel.calls[action] == panel.calls["Open"] == panel.calls["Close"] == 1
    assert require_state(hass, alarm(hass, 7)).state == state
    assert require_state(hass, alarm(hass, 2)).state == "disarmed"


async def test_registry_on_discovery(hass: HomeAssistant, panel: Panel) -> None:
    """An existing scoped entity keeps its ID, name, visibility and operation."""
    _setup(panel)
    flow = hass.config_entries.flow
    form = await flow.async_init(DOMAIN, context={"source": SOURCE_USER}, data=USER)
    assert "stay_only" not in fields(form)
    result = await flow.async_configure(
        form["flow_id"], {**PANEL, "control_policy": "monitor"}
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    await configure(hass, entry, extra_partitions=["7"])
    old = sensor(hass, "partition-7-zone-64")
    assert old
    registry = er.async_get(hass)
    registry.async_update_entity(
        old, name="Custom name", hidden_by=er.RegistryEntryHider.USER
    )
    await configure(hass, entry, automatic_discovery=True)
    assert entry.runtime_data.automatic and entry.runtime_data.read_only
    assert sensor(hass, "partition-7-zone-64") == old
    row = registry.async_get(old)
    assert (
        row
        and row.hidden_by is er.RegistryEntryHider.USER
        and row.name == "Custom name"
    )
    panel.zones[-1]["IsActive"] = True
    await entry.runtime_data.async_refresh()
    assert require_state(hass, old).state == "on"


async def test_scoped_evidence(hass: HomeAssistant, panel: Panel) -> None:
    """Equal readings do not identify zones; missing links can't widen a partial grant."""
    _setup(panel)
    del panel.zones[-1]["ZoneId"]
    panel.assignments[2] = []
    entry = await _auto(hass)
    assert not sensor(hass, "zone-1")
    assert not sensor(hass, "zone-64")
    assert sensor(hass, "partition-7-zone-64")
    panel.assignments[2] = _links(1, 64)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert sensor(hass, "zone-64") and sensor(hass, "partition-7-zone-64")
    assert "partitions" not in require_state(hass, sensor(hass, "zone-64")).attributes


async def test_missing_zone_slot(hass: HomeAssistant, panel: Panel) -> None:
    """An assigned but unseen slot may be hidden before its first observation."""
    _setup(panel)
    panel.assignments[7] = _links(2, 63, 64)
    panel.zones = panel.zones[:2]
    entry = await _auto(hass)
    missing = sensor(hass, "partition-7-zone-63")
    assert missing and require_state(hass, missing).state == "unavailable"
    assert not sensor(hass, "partition-7-zone-62")
    panel.zones.extend(
        {"ZoneId": n, "IsActive": False, "Bypassed": False} for n in range(3, 65)
    )
    await entry.runtime_data.async_refresh()
    assert require_state(hass, missing).state == "off"


async def test_automatic_close_guard(hass: HomeAssistant, panel: Panel) -> None:
    """One unconfirmed close must not become eight follow-up sessions."""
    _setup(panel)
    entry = await _auto(hass)
    panel.calls.clear()
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert not entry.runtime_data.last_update_success
    await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    missing = require_state(hass, alarm(hass, 7))
    assert missing.state == "unavailable"
    assert "stay_profiles" not in missing.attributes
    assert "active_stay_profiles" not in missing.attributes
    assert not sensor(hass, "partition-7-stay-2")


async def test_end_to_end_discovery(hass: HomeAssistant, panel: Panel) -> None:
    """Eight assigned partitions and 64 zones, each assigned to one partition."""
    _setup(panel)
    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    panel.assignments = {n: _links(*range(8 * n - 7, 8 * n + 1)) for n in range(1, 9)}
    form = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert fields(form)["automatic_discovery"]["description"]["suggested_value"] is True
    form = await hass.config_entries.flow.async_configure(
        form["flow_id"], {**USER, "automatic_discovery": True}
    )
    assert len(fields(form)["partition"]["selector"]["select"]["options"]) == 8
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.runtime_data.read_only
    assert all(alarm(hass, n) for n in range(1, 9))
    rows = er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    assert (
        sum(
            bool(re.fullmatch(r"TEST-42-(?:partition-\d+-)?zone-\d+", row.unique_id))
            for row in rows
        )
        == 64
    )
    assert not any("-stay-" in row.unique_id or row.domain == "button" for row in rows)
    for number in range(1, 9):
        state = require_state(hass, alarm(hass, number))
        assert list(state.attributes["stay_profiles"]) == ["1", "2", "3"]
        assert state.attributes["active_stay_profiles"] == []
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert (
        panel.calls["PartitionStatus"]
        == panel.calls["ZoneStatus"]
        == panel.calls["ZonePartitionStatus"]
        == 8
    )
    await entry.runtime_data.async_refresh()
    assert panel.calls["ZonePartitionStatus"] == 8
    assert panel.calls["Open"] == panel.calls["Close"] == 2


async def test_shorter_zone_report(hass: HomeAssistant, panel: Panel) -> None:
    """Do not turn a temporarily absent shared reading into a second entity."""
    _setup(panel)
    entry = await _auto(hass)
    last = panel.zones.pop()
    await entry.runtime_data.async_refresh()
    assert require_state(hass, sensor(hass, "zone-64")).state == "unavailable"
    assert not sensor(hass, "partition-7-zone-64")
    panel.zones.append(last)
    await entry.runtime_data.async_refresh()
    assert require_state(hass, sensor(hass, "zone-64")).state == "off"
    assert not sensor(hass, "partition-7-zone-64")


async def test_interleaved_access(hass: HomeAssistant, panel: Panel) -> None:
    """Regaining access at a command preflight never revives old sibling data."""
    _setup(panel, bulk=True)
    entry = await _auto(hass, "full")
    panel.arm_feedback["StayArmed3"] = False
    row = alarm(hass, 7)
    assert require_state(hass, row).state == "disarmed"
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await entry.runtime_data.async_set_mode(2, "away", None)
    assert require_state(hass, row).state == "unavailable"
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}, {"Partition": 7}]
    panel.partitions[6]["AwayArmed"] = True
    await entry.runtime_data.async_set_mode(2, "disarm", PANEL["panel_code"])
    assert require_state(hass, row).state == "unavailable"
    await entry.runtime_data.async_refresh()
    assert require_state(hass, row).state == "armed_away"
    assert panel.calls["Open"] == panel.calls["Close"] == 4


async def test_automatic_options(hass: HomeAssistant, panel: Panel) -> None:
    """An explicit policy change, not enabling discovery, grants control."""
    _setup(panel)
    entry = await _auto(hass)
    original = entry.runtime_data
    assert original.read_only
    await configure(hass, entry, control_policy="arm_only")
    armed = entry.runtime_data
    assert armed is not original
    assert not armed.read_only and armed.arm_only
    assert armed.can_control(7)
    assert not armed.can_bypass(1)
    await configure(hass, entry, control_policy="monitor")
    assert entry.runtime_data.read_only
    panel.calls.clear()
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_mode(7, "stay", None)
    assert not panel.calls["Open"]


async def test_full_grant_unavailable_assignments(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Unknown links can preserve scoped activity, but not authorize a bypass."""
    _setup(panel, bulk=True)
    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    panel.capability["Partitions"] = 2
    panel.partitions = panel.partitions[:2]
    panel.assignments.clear()
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={**USER, "automatic_discovery": True},
    )
    assert [
        o["value"] for o in fields(form)["partition"]["selector"]["select"]["options"]
    ] == ["1", "2"]
    result = await flow.async_configure(
        form["flow_id"], {**PANEL, "control_policy": "full", "allow_zone_bypass": True}
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert require_state(hass, sensor(hass, "zone-1")).state == "off"
    assert require_state(hass, sensor(hass, "partition-1-zone-1")).state == "off"
    assert not entry.runtime_data.can_bypass(1)
    panel.calls.clear()
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_bypass(1, True)
    assert not panel.calls["Open"]
