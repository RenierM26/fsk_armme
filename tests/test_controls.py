"""Exercise real HA services and count writes on the loopback server."""

import asyncio

import pytest

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntityFeature as Feature,
)
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

GARAGE = "alarm_control_panel.test_panel_garage"
HOUSE = "alarm_control_panel.test_panel_house"
BYPASS = "switch.test_panel_front_door_bypass"


async def command(hass, entity_id, service, **kwargs):
    await hass.services.async_call(
        entity_id.split(".")[0],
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
async def test_verified_modes(hass, entry, panel, service, endpoint, state):
    await command(hass, GARAGE, service, code="0099")
    assert hass.states.get(GARAGE).state == state
    assert hass.states.get(HOUSE).state == "disarmed"
    assert panel.calls[endpoint] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert panel.calls["ZoneStatus"] == 1
    assert panel.calls["PartitionStatusAll"] == 3
    payload = next(p for name, p in panel.posts if name == endpoint)
    assert payload["Partition"] == 2 and payload["PanelCode"] == "0099"
    await command(hass, GARAGE, service)
    assert panel.calls[endpoint] == 1
    await command(hass, GARAGE, "alarm_disarm")
    assert hass.states.get(GARAGE).state == "disarmed"
    assert panel.calls["Disarm"] == 1
    assert (
        next(p for name, p in panel.posts if name == "Disarm")["PanelCode"] == "001234"
    )


async def test_verified_zone(hass, entry, panel):
    for service, state in [("turn_on", "on"), ("turn_off", "off")]:
        await command(hass, BYPASS, service)
        assert hass.states.get(BYPASS).state == state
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
    hass, entry, panel, target, service, endpoint
):
    panel.fail[endpoint] = (503, {"Message": "private-response"})
    with pytest.raises(HomeAssistantError) as exc:
        await command(hass, target, service)
    assert exc.value.translation_key == "unconfirmed"
    assert "private-response" not in str(exc.value)
    assert panel.calls[endpoint] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert hass.states.get(target).state == "unavailable"
    await entry.runtime_data.async_refresh()
    assert hass.states.get(target).state in {"disarmed", "off"}
    assert panel.calls[endpoint] == 1


async def test_rejection_and_invalid_pin(hass, entry, panel):
    with pytest.raises(ServiceValidationError) as exc:
        await command(hass, GARAGE, "alarm_arm_home", code="not-digits")
    assert exc.value.translation_key == "invalid_code"
    assert panel.calls["Open"] == 1
    panel.fail["StayArm"] = (200, {"Succeeded": False, "Message": "private-response"})
    with pytest.raises(ServiceValidationError) as exc:
        await command(hass, GARAGE, "alarm_arm_home")
    assert exc.value.translation_key == "rejected"
    assert panel.calls["StayArm"] == 1
    assert hass.states.get(GARAGE).state == "disarmed"


async def test_support_and_access(hass, entry, panel):
    panel.capability.update(SleepArm=False, ZoneBypass=False)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert (
        hass.states.get(HOUSE).attributes["supported_features"]
        == Feature.ARM_HOME | Feature.ARM_AWAY
    )
    assert hass.states.get(GARAGE).attributes["supported_features"] == 0
    assert (
        hass.states.get(BYPASS) is None
        or hass.states.get(BYPASS).state == "unavailable"
    )
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_mode(2, "disarm", None)
    assert panel.calls["Disarm"] == 0
    assert panel.calls["Open"] == 2


async def test_transaction_drains_before_reload(hass, entry, panel):
    panel.pause = "Close"
    coordinator = entry.runtime_data
    async with asyncio.timeout(8):
        task = asyncio.create_task(coordinator.async_set_mode(2, "away", None))
        await panel.started.wait()
        assert hass.states.get(GARAGE).state == "disarmed"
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
    assert hass.states.get(GARAGE).state == "armed_away"
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_mode(2, "disarm", None)
    assert panel.calls["Disarm"] == 0


async def test_auth_error_on_write(hass, entry, panel):
    panel.fail["AwayArm"] = (401, {})
    with pytest.raises(HomeAssistantError) as exc:
        await command(hass, GARAGE, "alarm_arm_away")
    await hass.async_block_till_done()
    assert exc.value.translation_key == "auth"
    assert panel.calls["AwayArm"] == 1
    assert not entry.runtime_data.last_update_success
    flows = hass.config_entries.flow.async_progress_by_handler("fsk_armme")
    assert len(flows) == 1 and flows[0]["context"]["source"] == "reauth"


async def test_cancelled_write_needs_fresh_observation(hass, entry, panel):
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
    assert hass.states.get(GARAGE).state == "unavailable"
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    await entry.runtime_data.async_refresh()
    assert hass.states.get(GARAGE).state == "armed_away"
    assert panel.calls["AwayArm"] == 1


async def test_partial_command_does_not_defer_full_poll(hass, entry, panel):
    coordinator = entry.runtime_data
    before = coordinator._unsub_refresh
    assert before is not None
    await command(hass, GARAGE, "alarm_arm_night")
    assert coordinator._unsub_refresh is before
    assert hass.states.get(GARAGE).state == "armed_night"
