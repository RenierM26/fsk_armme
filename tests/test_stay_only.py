"""Constrain the allowed alarm action in Core and verify only its actual target."""

import asyncio

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry, Mode
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntityFeature as Feature,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from .conftest import PANEL, Panel, require_state
from .test_config_flow import user_flow
from .test_controls import BYPASS, GARAGE, HOUSE, command
from .test_monitoring import configure, stay
from .test_single_partition import single_only, targets

_CLEAR = {
    "ExitDelay": False,
    "NotReadyStatus": False,
    "ResetRequired": False,
    "ArmFail": False,
}


async def _load(
    hass: HomeAssistant, panel: Panel, *, read_only: bool = False
) -> ArmmeConfigEntry:
    single_only(panel)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}, {"Partition": 2}]
    for row in panel.partitions:
        row.update(_CLEAR)
    panel.arm_feedback.update(_CLEAR)
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL, partition="1", read_only=read_only, stay_only=True)
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.options["stay_only"] is True
    await configure(hass, entry, partition="1", extra_partitions=["2"])
    assert entry.runtime_data.stay_only
    panel.calls.clear()
    panel.paths.clear()
    panel.posts.clear()
    return entry


@pytest.mark.parametrize(
    ("target", "sibling", "number"), [(HOUSE, GARAGE, 1), (GARAGE, HOUSE, 2)]
)
async def test_home_verified(
    hass: HomeAssistant, panel: Panel, target: str, sibling: str, number: int
) -> None:
    """Publish only the observed single-status target and retain its sibling."""
    entry = await _load(hass, panel)
    assert (
        require_state(hass, target).attributes["supported_features"] == Feature.ARM_HOME
    )
    assert require_state(hass, BYPASS).state == "unavailable"
    await command(hass, target, "alarm_arm_home")
    assert require_state(hass, target).state == "armed_home"
    assert require_state(hass, sibling).state == "disarmed"
    assert entry.runtime_data.data.partitions == ()
    assert targets(panel) == [number, number]
    assert not panel.calls["PartitionStatusAll"]
    assert not panel.calls["ZonePartitionStatus"]
    assert [
        (name, data["Partition"], data["StayId"])
        for name, data in panel.posts
        if name == "StayArm"
    ] == [("StayArm", number, 1)]
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    await command(hass, target, "alarm_arm_home")
    assert panel.calls["StayArm"] == 1
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["stay_only"] and not report["read_only"]
    assert report["bypass"]["blocked_reason"] == "stay_only"


@pytest.mark.parametrize("target", [HOUSE, GARAGE])
async def test_rejected_observation(
    hass: HomeAssistant, panel: Panel, target: str
) -> None:
    """A live alarm at preflight is published on the addressed row, not written over."""
    await _load(hass, panel)
    number = 1 if target == HOUSE else 2
    panel.partitions[number - 1]["PanicAlarmed"] = True
    with pytest.raises(ServiceValidationError):
        await command(hass, target, "alarm_arm_home")
    assert require_state(hass, target).state == "triggered"
    assert require_state(hass, GARAGE if target == HOUSE else HOUSE).state == "disarmed"
    assert panel.calls["StayArm"] == 0
    assert targets(panel) == [number]
    assert panel.calls["Open"] == panel.calls["Close"] == 1


@pytest.mark.parametrize("read_only", [True, False])
async def test_stay_restrictions(
    hass: HomeAssistant, panel: Panel, read_only: bool
) -> None:
    """Enforce both switches even for unadvertised services and explicit profiles."""
    entry = await _load(hass, panel, read_only=read_only)
    runtime = entry.runtime_data
    assert runtime.read_only == read_only
    key = "read_only" if read_only else "stay_only"
    for entity in (HOUSE, GARAGE):
        with pytest.raises(ServiceValidationError) as err:
            await command(hass, entity, "alarm_disarm", code=PANEL["panel_code"])
        assert err.value.translation_key == key
    modes: tuple[Mode, ...] = ("away", "sleep", "disarm")
    for mode in modes:
        with pytest.raises(ServiceValidationError):
            await runtime.async_set_mode(
                1, mode, PANEL["panel_code"] if mode == "disarm" else None
            )
    with pytest.raises(ServiceValidationError):
        await runtime.async_set_bypass(1, True)
    if read_only:
        with pytest.raises(ServiceValidationError):
            await runtime.async_set_mode(2, "stay", None)
        assert not require_state(hass, GARAGE).attributes["supported_features"]
    else:
        with pytest.raises(ServiceValidationError) as blocked:
            await stay(hass, 2)
        assert blocked.value.translation_key == "stay_only"
    assert not panel.calls
    if not read_only:
        await stay(hass, 1)
        assert targets(panel) == [2, 2]
        assert panel.calls["StayArm"] == 1


async def test_restricted_bulk(
    hass: HomeAssistant, panel: Panel, entry: ArmmeConfigEntry
) -> None:
    """A bulk route must not escape a user's Stay restriction."""
    await configure(hass, entry, stay_only=True)
    assert (
        require_state(hass, GARAGE).attributes["supported_features"] == Feature.ARM_HOME
    )
    assert require_state(hass, BYPASS).state == "unavailable"
    panel.calls.clear()
    with pytest.raises(ServiceValidationError):
        await command(hass, GARAGE, "alarm_disarm", code=PANEL["panel_code"])
    with pytest.raises(ServiceValidationError):
        await stay(hass, 2)
    assert not panel.calls
    await command(hass, GARAGE, "alarm_arm_home")
    assert panel.calls["StayArm"] == 1
    assert panel.calls["PartitionStatusAll"] == 2 and not panel.calls["PartitionStatus"]
    assert require_state(hass, GARAGE).state == "armed_home"


@pytest.mark.parametrize("flag", [None, False])
async def test_profile_count_not_permission(
    hass: HomeAssistant, panel: Panel, flag: bool | None
) -> None:
    """One reported profile by itself must never authorize a write."""
    if flag is None:
        panel.capability.pop("StayArm")
    else:
        panel.capability["StayArm"] = flag
    entry = await _load(hass, panel)
    assert require_state(hass, HOUSE).attributes["supported_features"] == 0
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_mode(1, "stay", None)
    assert not panel.calls


@pytest.mark.parametrize("change", ["assignment", "capability", "route", "primary"])
async def test_changed_scope(hass: HomeAssistant, panel: Panel, change: str) -> None:
    """Recheck account, target, Stay permission and read route before opening."""
    await _load(hass, panel)
    if change == "assignment":
        panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    elif change == "primary":
        panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    elif change == "capability":
        panel.capability["StayArm"] = False
    else:
        panel.capability["PartitionAllStatus"] = True
    with pytest.raises(ServiceValidationError):
        await command(hass, GARAGE, "alarm_arm_home")
    assert panel.calls["list"] == 1
    assert not panel.calls["Open"] and not panel.calls["StayArm"]


async def test_failure_after_ack(hass: HomeAssistant, panel: Panel) -> None:
    """An acknowledgement followed by a conflicting observation is not success."""
    entry = await _load(hass, panel)
    panel.arm_feedback["ArmFail"] = True
    with pytest.raises(HomeAssistantError) as err:
        await command(hass, GARAGE, "alarm_arm_home")
    assert err.value.translation_key == "unconfirmed"
    assert panel.calls["StayArm"] == 1 and panel.calls["Close"] == 1
    assert not entry.runtime_data.last_update_success
    assert require_state(hass, GARAGE).state == "unavailable"
    await entry.runtime_data.async_refresh()
    assert panel.calls["StayArm"] == 1


async def test_single_stay_missing_readiness(hass: HomeAssistant, panel: Panel) -> None:
    """No optimistic state or command when a required ready flag disappears."""
    await _load(hass, panel)
    del panel.partitions[1]["NotReadyStatus"]
    with pytest.raises(ServiceValidationError):
        await command(hass, GARAGE, "alarm_arm_home")
    assert targets(panel) == [2]
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert not panel.calls["StayArm"]


async def test_single_stay_uncertain_close(hass: HomeAssistant, panel: Panel) -> None:
    """An uncertain session stops subsequent code submission and status publication."""
    entry = await _load(hass, panel)
    panel.fail["Close"] = (503, {})
    with pytest.raises(HomeAssistantError):
        await command(hass, HOUSE, "alarm_arm_home")
    assert require_state(hass, HOUSE).state == "unavailable"
    await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == panel.calls["Close"] == panel.calls["StayArm"] == 1


async def test_queued_stay_after_lockdown(hass: HomeAssistant, panel: Panel) -> None:
    """A queued Arm home must respect the current control policy before Open."""
    entry = await _load(hass, panel)
    runtime = entry.runtime_data
    panel.pause = "PartitionStatus"
    async with asyncio.timeout(6):
        poll = asyncio.create_task(runtime.async_refresh())
        try:
            await panel.started.wait()
            pending = asyncio.create_task(runtime.async_set_mode(1, "stay", None))
            await asyncio.sleep(0)
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, "read_only": True}
            )
        finally:
            panel.resume.set()
            await poll
        with pytest.raises(HomeAssistantError):
            await pending
    assert panel.calls["StayArm"] == 0


async def test_unadvertised_status_route(
    hass: HomeAssistant, panel: Panel, entry: ArmmeConfigEntry
) -> None:
    """A fallback bulk report alone does not authorize Stay verification."""
    panel.capability.update(PartitionAllStatus=False, PartitionStatus=False)
    await configure(hass, entry, stay_only=True)
    assert not require_state(hass, GARAGE).attributes["supported_features"]
    panel.calls.clear()
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_mode(2, "stay", None)
    assert not panel.calls
