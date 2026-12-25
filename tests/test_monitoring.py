"""Exercise opt-in monitoring, stay action and write guards with the installed SDK."""

import asyncio

import probatio
from pyfskelec import async_client
import pytest

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_get_all_descriptions

from .conftest import Panel
from .test_controls import BYPASS, GARAGE, command


@pytest.fixture
def reports(monkeypatch):
    """Extend the loopback panel with independent zone rows and profile 2 feedback."""
    by_partition = [{"IsActive": False, "ZoneId": 1, "Bypassed": True}]
    original = Panel.respond

    async def respond(self, request):
        if "/ZoneStatus/" in request.path and request.path.split("/")[7] == "1":
            old = self.zones
            self.zones = by_partition
            try:
                return await original(self, request)
            finally:
                self.zones = old
        response = await original(self, request)
        if "/StayArm/" in request.path or request.path.endswith("/StayArm"):
            data = await request.json()
            if data["StayId"] == 2:
                self.partitions[data["Partition"] - 1].update(
                    StayArmed1=False, StayArmed2=True
                )
        return response

    monkeypatch.setattr(Panel, "respond", respond)
    return by_partition


async def configure(hass, entry, **changes):
    opts = hass.config_entries.options
    form = await opts.async_init(entry.entry_id)
    result = await opts.async_configure(
        form["flow_id"], {"partition": "2", "update_interval": 30, **changes}
    )
    assert result["type"] == "create_entry", result.get("errors")
    await hass.async_block_till_done()


def sensor(hass, suffix):
    return er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, "TEST-42-" + suffix
    )


async def stay(hass, profile):
    await hass.services.async_call(
        DOMAIN,
        "arm_stay_profile",
        {"entity_id": GARAGE, "profile": profile},
        blocking=True,
    )
    await hass.async_block_till_done()


async def test_stay_editor_metadata(hass, entry):
    descriptions = await async_get_all_descriptions(hass)
    action = descriptions[DOMAIN]["arm_stay_profile"]
    assert action["fields"]["profile"]["required"]
    number = action["fields"]["profile"]["selector"]["number"]
    assert number["min"] == 1 and number["step"] == 1
    assert "alarm_control_panel" in str(action["target"]["entity"])
    assert DOMAIN in str(action["target"]["entity"])


async def test_stay_action(reports, hass, entry, panel):
    assert hass.services.has_service(DOMAIN, "arm_stay_profile")
    for invalid in (True, 1.9, 0, "1.9", -1):
        with pytest.raises(probatio.Invalid):
            await stay(hass, invalid)
    with pytest.raises(ServiceValidationError, match="stay profile"):
        await stay(hass, 3)
    assert panel.calls["Open"] == 1
    await stay(hass, 2)
    assert hass.states.get(GARAGE).state == "armed_home"
    assert hass.states.get(GARAGE).attributes["active_stay_profiles"] == [2]
    assert [
        (p["Partition"], p["StayId"]) for name, p in panel.posts if name == "StayArm"
    ] == [(2, 2)]
    await stay(hass, 2)
    with pytest.raises(ServiceValidationError):
        await stay(hass, 1)
    assert panel.calls["StayArm"] == 1 and panel.calls["Disarm"] == 0
    await command(hass, GARAGE, "alarm_disarm")
    await command(hass, GARAGE, "alarm_arm_home")
    assert [p["StayId"] for name, p in panel.posts if name == "StayArm"] == [2, 1]


async def test_read_only_blocks_commands(hass, entry, panel):
    await configure(hass, entry, read_only=True)
    coordinator = entry.runtime_data
    assert hass.states.get(GARAGE).attributes["supported_features"] == 0
    assert hass.states.get(BYPASS).state == "unavailable"
    assert hass.states.get(sensor(hass, "zone-2-bypassed")).state == "on"
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["bypass"]["blocked_reason"] == "read_only"
    before = panel.calls.copy()
    for mode in ("away", "stay", "sleep", "disarm"):
        with pytest.raises(ServiceValidationError) as exc:
            await coordinator.async_set_mode(2, mode, None)
        assert exc.value.translation_key == "read_only"
    with pytest.raises(HomeAssistantError):
        await command(hass, GARAGE, "alarm_disarm")
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_bypass(1, True)
    with pytest.raises(HomeAssistantError):
        await stay(hass, 2)
    assert panel.calls == before
    await configure(hass, entry, read_only=False)
    assert hass.states.get(BYPASS).state == "off"


async def test_queued_control_during_lockdown(hass, entry, panel):
    panel.pause = "ZoneStatus"
    async with asyncio.timeout(6):
        poll = asyncio.create_task(entry.runtime_data.async_refresh())
        await panel.started.wait()
        pending = asyncio.create_task(entry.runtime_data.async_set_bypass(1, True))
        await asyncio.sleep(0)
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "read_only": True}
        )
        panel.resume.set()
        await poll
        with pytest.raises(ServiceValidationError):
            await pending
    assert panel.calls["ZoneBypass"] == 0


async def test_extra_scopes(reports, hass, entry, panel):
    old = sensor(hass, "zone-1")
    await configure(hass, entry, extra_partitions=["1", "1", "2"])
    assert entry.options["extra_partitions"] == [1]
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert panel.calls["ComStatus"] == 2
    other = sensor(hass, "partition-1-zone-1")
    assert other and other != old
    assert hass.states.get(other).state == "off"
    assert hass.states.get(old).state == "on"
    assert hass.states.get(sensor(hass, "partition-1-zone-1-bypassed")).state == "on"
    assert len(hass.states.async_all("switch")) == 2
    reports[0]["IsActive"] = True
    await entry.runtime_data.async_refresh()
    assert hass.states.get(other).state == "on"
    reports[0].pop("IsActive")
    await entry.runtime_data.async_refresh()
    assert hass.states.get(other).state == "unavailable"
    assert hass.states.get(old).state == "on"
    reports[0]["IsActive"] = False
    await entry.runtime_data.async_refresh()
    assert hass.states.get(other).state == "off"
    await command(hass, BYPASS, "turn_on")
    assert [p["Partition"] for name, p in panel.posts if name == "ZoneBypass"] == [2]
    await configure(hass, entry, extra_partitions=[])
    assert sensor(hass, "zone-1") == old
    assert (
        hass.states.get(other) is None or hass.states.get(other).state == "unavailable"
    )
    assert not entry.runtime_data.extra_partitions


async def test_optional_read_failure_is_local(reports, hass, entry, panel):
    await configure(hass, entry, extra_partitions=["1"])
    other = sensor(hass, "partition-1-zone-1")
    primary = sensor(hass, "zone-1")
    assert hass.states.get(other).state == "off"
    panel.calls.clear()
    # A contradictory ID invalidates the extra response but Close still succeeds.
    reports[0]["ZoneId"] = 2
    await entry.runtime_data.async_refresh()
    assert hass.states.get(other).state == "unavailable"
    assert hass.states.get(primary).state == "on"
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    reports[0]["ZoneId"] = 1
    await entry.runtime_data.async_refresh()
    assert hass.states.get(other).state == "off"


async def test_extra_access_rechecked(hass, entry, panel):
    await configure(hass, entry, extra_partitions=["1"])
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    panel.calls.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.extra_partitions == ()
    assert panel.calls["ZoneStatus"] == 1


@pytest.mark.parametrize(
    ("endpoint", "failure", "guard"),
    [
        ("Open", (200, {"Succeeded": False}), "open_rejected"),
        ("Close", (503, {}), "session_unconfirmed"),
    ],
)
async def test_extra_block_stops_batch(hass, entry, panel, endpoint, failure, guard):
    await configure(hass, entry, extra_partitions=["1"])
    panel.calls.clear()
    panel.fail[endpoint] = failure
    await entry.runtime_data.async_refresh()
    assert entry.data[guard]
    await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == 1
    assert hass.states.get(GARAGE).state == "unavailable"


async def test_com_cache_setting(hass, entry, panel, monkeypatch):
    await configure(hass, entry, communicator_interval=60)
    now = async_client.monotonic()
    monkeypatch.setattr(async_client, "monotonic", lambda: now)
    count = panel.calls["ComStatus"]
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["communicator_seconds"] == 60
    await entry.runtime_data.async_refresh()
    assert panel.calls["ComStatus"] == count
    now += 61
    await entry.runtime_data.async_refresh()
    assert panel.calls["ComStatus"] == count + 1
    await configure(hass, entry, communicator_interval=0)
    await entry.runtime_data.async_refresh()
    assert panel.calls["ComStatus"] == count + 3


async def test_optional_sensors(hass, entry, panel):
    panel.partitions[1].update(
        BurglarAlarmed=True,
        SilentAlarmed=True,
        MedicalAlarmed=False,
        PanicAlarmed=False,
        OtherAlarmed=False,
    )
    panel.zones[0].update(
        Armed=True,
        Alarmed=False,
        SupervisionFault=True,
        Supervision=False,
        AutoBypassed=False,
        ManualBypassed=False,
    )
    panel.com.update(Inputs=[True, False], Outputs=[False, True])
    await configure(hass, entry, communicator_interval=0)
    registry = er.async_get(hass)
    expected = {
        "zone-1-armed": "on",
        "zone-1-alarmed": "off",
        "zone-1-supervision-fault": "on",
        "zone-1-auto-bypassed": "off",
        "zone-1-manual-bypassed": "off",
        "partition-2-burglar-alarmed": "on",
        "partition-2-silent-alarmed": "on",
        "partition-2-medical-alarmed": "off",
        "partition-2-panic-alarmed": "off",
        "partition-2-other-alarmed": "off",
        "com-inputs-1": "on",
        "com-inputs-2": "off",
        "com-outputs-1": "off",
        "com-outputs-2": "on",
    }
    for suffix in expected:
        entity_id = sensor(hass, suffix)
        assert (
            registry.async_get(entity_id).disabled_by
            is er.RegistryEntryDisabler.INTEGRATION
        )
        registry.async_update_entity(entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    for suffix, state in expected.items():
        assert hass.states.get(sensor(hass, suffix)).state == state
    panel.com["Inputs"].pop()
    panel.zones[0].pop("SupervisionFault")
    panel.partitions[1].pop("BurglarAlarmed")
    await entry.runtime_data.async_refresh()
    for suffix in (
        "zone-1-supervision-fault",
        "partition-2-burglar-alarmed",
        "com-inputs-2",
    ):
        assert hass.states.get(sensor(hass, suffix)).state == "unavailable"
    assert hass.states.get(GARAGE).state == "triggered"
    panel.fail["ComStatus"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert hass.states.get(sensor(hass, "com-outputs-2")).state == "unavailable"
    assert hass.states.get(sensor(hass, "zone-1-armed")).state == "on"


@pytest.mark.parametrize("device_class", ["door", "window", "motion"])
async def test_zone_class_override_survives_reload(hass, entry, device_class):
    """Use Home Assistant's native Show as setting, not a second source of truth."""
    entity_id = sensor(hass, "zone-1")
    er.async_get(hass).async_update_entity(entity_id, device_class=device_class)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).attributes["device_class"] == device_class
    assert "device_class" not in hass.states.get(sensor(hass, "zone-2")).attributes
