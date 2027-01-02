"""Exercise real HA services and count writes on the loopback server."""

import asyncio
from unittest.mock import patch

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntityFeature as Feature,
)
from homeassistant.core import HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.state import async_reproduce_state

from .conftest import PANEL, Panel, require_state

GARAGE = "alarm_control_panel.test_panel_garage"
HOUSE = "alarm_control_panel.test_panel_house"
BYPASS = "switch.test_panel_front_door_bypass"


async def command(
    hass: HomeAssistant, entity_id: str, service: str, **kwargs: object
) -> None:
    """Run a Home Assistant entity service and wait for its state updates."""
    await hass.services.async_call(
        entity_id.split(".", 1)[0],
        service,
        {"entity_id": entity_id, **kwargs},
        blocking=True,
    )
    await hass.async_block_till_done()


@pytest.mark.parametrize(
    ("service", "endpoint", "state"),
    [
        ("alarm_arm_away", "AwayArm", "armed_away"),
        ("alarm_arm_home", "StayArm", "armed_home"),
        ("alarm_arm_night", "SleepArm", "armed_night"),
    ],
)
async def test_verified_modes(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    service: str,
    endpoint: str,
    state: str,
) -> None:
    """Verify arm and disarm results, partition targeting and code selection."""
    await command(hass, GARAGE, service, code="0099")
    assert require_state(hass, GARAGE).state == state
    assert require_state(hass, HOUSE).state == "disarmed"
    assert panel.calls[endpoint] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert panel.calls["ZoneStatus"] == 1
    assert panel.calls["PartitionStatusAll"] == 3
    payload = next(p for name, p in panel.posts if name == endpoint)
    assert payload["Partition"] == 2 and payload["PanelCode"] == "0099"
    await command(hass, GARAGE, service)
    assert panel.calls[endpoint] == 1
    await command(hass, GARAGE, "alarm_disarm", code=PANEL["panel_code"])
    assert require_state(hass, GARAGE).state == "disarmed"
    assert panel.calls["Disarm"] == 1
    assert (
        next(p for name, p in panel.posts if name == "Disarm")["PanelCode"] == "001234"
    )


@pytest.mark.parametrize("code", [None, "", "   ", "not-digits"])
async def test_disarm_requires_code(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, code: str | None
) -> None:
    """Reject missing or invalid action codes before contacting the coordinator."""
    await command(hass, GARAGE, "alarm_arm_away")
    before = panel.calls.copy()
    data = {} if code is None else {"code": code}
    with patch.object(
        entry.runtime_data, "async_set_mode", wraps=entry.runtime_data.async_set_mode
    ) as set_mode:
        with pytest.raises(ServiceValidationError) as exc:
            await command(hass, GARAGE, "alarm_disarm", **data)
        assert exc.value.translation_key == "invalid_code"
        set_mode.assert_not_called()
    assert panel.calls == before
    assert require_state(hass, GARAGE).state == "armed_away"


async def test_coordinator_requires_disarm_code(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Only arm requests may use the monitoring code as a fallback."""
    await command(hass, GARAGE, "alarm_arm_away")
    before = panel.calls.copy()
    with pytest.raises(ServiceValidationError) as exc:
        await entry.runtime_data.async_set_mode(2, "disarm", None)
    assert exc.value.translation_key == "invalid_code"
    assert panel.calls == before
    assert require_state(hass, GARAGE).state == "armed_away"


@pytest.mark.parametrize(
    ("data", "expected"),
    [({}, "0042"), ({"code": ""}, "0042"), ({"code": "0099"}, "0099")],
    ids=["entity-default", "empty-with-default", "explicit-override"],
)
async def test_disarm_entity_default(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    data: dict[str, str],
    expected: str,
) -> None:
    """Use the code Home Assistant supplies, preserving leading zeros."""
    await command(hass, GARAGE, "alarm_arm_away")
    er.async_get(hass).async_update_entity_options(
        GARAGE, "alarm_control_panel", {"default_code": "0042"}
    )
    await hass.async_block_till_done()
    await command(hass, GARAGE, "alarm_disarm", **data)
    assert require_state(hass, GARAGE).state == "disarmed"
    assert [p["PanelCode"] for name, p in panel.posts if name == "Disarm"] == [expected]


async def test_scene_disarm_requires_target_default(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Scenes restore alarm state without passing an action code."""
    await command(hass, GARAGE, "alarm_arm_away")
    registry = er.async_get(hass)
    registry.async_update_entity_options(
        HOUSE, "alarm_control_panel", {"default_code": "0055"}
    )
    await hass.async_block_till_done()
    target = State(GARAGE, "disarmed")
    before = panel.calls.copy()
    with pytest.raises(ServiceValidationError) as exc:
        await async_reproduce_state(hass, target)
    assert exc.value.translation_key == "invalid_code"
    assert panel.calls == before
    assert require_state(hass, GARAGE).state == "armed_away"

    registry.async_update_entity_options(
        GARAGE, "alarm_control_panel", {"default_code": "0042"}
    )
    await hass.async_block_till_done()
    await async_reproduce_state(hass, target)
    await hass.async_block_till_done()
    assert require_state(hass, GARAGE).state == "disarmed"
    assert [p["PanelCode"] for name, p in panel.posts if name == "Disarm"] == ["0042"]


async def test_verified_zone(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Check bypass and restore requests use separate verified sessions."""
    for service, state in [("turn_on", "on"), ("turn_off", "off")]:
        await command(hass, BYPASS, service)
        assert require_state(hass, BYPASS).state == state
    writes = [p for name, p in panel.posts if name == "ZoneBypass"]
    assert [p["State"] for p in writes] == [True, False]
    assert all(p["ZoneId"] == 1 and p["Partition"] == 2 for p in writes)
    assert writes[0]["SessionId"] != writes[1]["SessionId"]
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert panel.calls["PartitionStatusAll"] == 1


@pytest.mark.parametrize(
    ("target", "service", "endpoint"),
    [(GARAGE, "alarm_arm_away", "AwayArm"), (BYPASS, "turn_on", "ZoneBypass")],
)
async def test_ambiguous_write_never_replayed(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    target: str,
    service: str,
    endpoint: str,
) -> None:
    """Refresh uncertain state without repeating the write."""
    panel.fail[endpoint] = (503, {"Message": "private-response"})
    with pytest.raises(HomeAssistantError) as exc:
        await command(hass, target, service)
    assert exc.value.translation_key == "unconfirmed"
    assert "private-response" not in str(exc.value)
    assert panel.calls[endpoint] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert require_state(hass, target).state == "unavailable"
    await entry.runtime_data.async_refresh()
    assert require_state(hass, target).state in {"disarmed", "off"}
    assert panel.calls[endpoint] == 1


async def test_rejection_and_invalid_pin(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Keep invalid codes local and distinguish a panel refusal."""
    with pytest.raises(ServiceValidationError) as exc:
        await command(hass, GARAGE, "alarm_arm_home", code="not-digits")
    assert exc.value.translation_key == "invalid_code"
    assert panel.calls["Open"] == 1
    panel.fail["StayArm"] = (200, {"Succeeded": False, "Message": "private-response"})
    with pytest.raises(ServiceValidationError) as exc:
        await command(hass, GARAGE, "alarm_arm_home")
    assert exc.value.translation_key == "rejected"
    assert panel.calls["StayArm"] == 1
    assert require_state(hass, GARAGE).state == "disarmed"


async def test_support_and_access(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Require both advertised support and access to the partition."""
    panel.capability.update(SleepArm=False, ZoneBypass=False)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert (
        require_state(hass, HOUSE).attributes["supported_features"]
        == Feature.ARM_HOME | Feature.ARM_AWAY
    )
    assert require_state(hass, GARAGE).attributes["supported_features"] == 0
    assert (
        hass.states.get(BYPASS) is None
        or require_state(hass, BYPASS).state == "unavailable"
    )
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_mode(2, "disarm", PANEL["panel_code"])
    assert panel.calls["Disarm"] == 0
    assert panel.calls["Open"] == 2


async def test_transaction_drains_before_reload(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Wait for a pending panel transaction before reloading."""
    panel.pause = "Close"
    coordinator = entry.runtime_data
    async with asyncio.timeout(8):
        task = asyncio.create_task(coordinator.async_set_mode(2, "away", None))
        await panel.started.wait()
        assert require_state(hass, GARAGE).state == "disarmed"
        reload_entry = asyncio.create_task(
            hass.config_entries.async_reload(entry.entry_id)
        )
        await asyncio.sleep(0)
        assert not reload_entry.done()
        panel.resume.set()
        await task
        assert await reload_entry
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert panel.calls["AwayArm"] == 1
    assert require_state(hass, GARAGE).state == "armed_away"
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_mode(2, "disarm", PANEL["panel_code"])
    assert panel.calls["Disarm"] == 0


async def test_auth_error_on_write(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Request reauthentication after a command encounters an auth failure."""
    panel.fail["AwayArm"] = (401, {})
    with pytest.raises(HomeAssistantError) as exc:
        await command(hass, GARAGE, "alarm_arm_away")
    await hass.async_block_till_done()
    assert exc.value.translation_key == "auth"
    assert panel.calls["AwayArm"] == 1
    assert not entry.runtime_data.last_update_success
    flows = hass.config_entries.flow.async_progress_by_handler("fsk_armme")
    assert len(flows) == 1 and flows[0]["context"]["source"] == "reauth"


async def test_cancelled_write_needs_fresh_observation(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Require a fresh read after cancellation without replaying the write."""
    panel.pause = "AwayArm"
    async with asyncio.timeout(8):
        task = asyncio.create_task(entry.runtime_data.async_set_mode(2, "away", None))
        await panel.started.wait()
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert require_state(hass, GARAGE).state == "unavailable"
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "armed_away"
    assert panel.calls["AwayArm"] == 1


async def test_partial_command_does_not_defer_full_poll(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Do not reschedule the full refresh after a partial command result."""
    coordinator = entry.runtime_data
    before = coordinator._unsub_refresh
    assert before is not None
    await command(hass, GARAGE, "alarm_arm_night")
    assert coordinator._unsub_refresh is before
    assert require_state(hass, GARAGE).state == "armed_night"
