"""Exercise opt-in monitoring, stay action and write guards with the installed SDK."""

import asyncio
from time import monotonic

from aiohttp import web
import probatio
from pyfskelec import async_client
import pytest

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.service import async_get_all_descriptions

from .conftest import PANEL, Panel, require_state
from .test_controls import BYPASS, GARAGE, command


@pytest.fixture
def reports(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, int]]:
    """Extend the loopback panel with independent zone rows and profile 2 feedback."""
    by_partition = [{"IsActive": False, "ZoneId": 1, "Bypassed": True}]
    original = Panel.respond

    async def respond(self: Panel, request: web.Request) -> web.Response:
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


async def configure(
    hass: HomeAssistant, entry: ArmmeConfigEntry, **changes: object
) -> None:
    """Save options through Core and wait for the integration to reload."""
    opts = hass.config_entries.options
    form = await opts.async_init(entry.entry_id)
    result = await opts.async_configure(
        form["flow_id"], {"partition": "2", "update_interval": 30, **changes}
    )
    assert result["type"] == "create_entry", result.get("errors")
    await hass.async_block_till_done()


def sensor(hass: HomeAssistant, suffix: str) -> str | None:
    """Look up a binary sensor by its stable unique ID suffix."""
    return er.async_get(hass).async_get_entity_id(
        "binary_sensor", DOMAIN, "TEST-42-" + suffix
    )


async def stay(hass: HomeAssistant, profile: float | str) -> None:
    """Submit a profile to the real action schema, including invalid test inputs."""
    await hass.services.async_call(
        DOMAIN,
        "arm_stay_profile",
        {"entity_id": GARAGE, "profile": profile},
        blocking=True,
    )
    await hass.async_block_till_done()


async def test_stay_editor_metadata(
    hass: HomeAssistant, entry: ArmmeConfigEntry
) -> None:
    """Restrict the action editor to ArmME alarm entities."""
    descriptions = await async_get_all_descriptions(hass)
    action = descriptions[DOMAIN]["arm_stay_profile"]
    assert action["fields"]["profile"]["required"]
    number = action["fields"]["profile"]["selector"]["number"]
    assert number["min"] == 1 and number["step"] == 1
    assert "alarm_control_panel" in str(action["target"]["entity"])
    assert DOMAIN in str(action["target"]["entity"])


async def test_stay_action(
    reports: list[dict[str, int]],
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
) -> None:
    """Validate profile IDs and verify the selected profile without disarming."""
    assert hass.services.has_service(DOMAIN, "arm_stay_profile")
    for invalid in (True, 1.9, 0, "1.9", -1):
        with pytest.raises(probatio.Invalid):
            await stay(hass, invalid)
    with pytest.raises(ServiceValidationError, match="stay profile"):
        await stay(hass, 3)
    assert panel.calls["Open"] == 1
    await stay(hass, 2)
    assert require_state(hass, GARAGE).state == "armed_home"
    assert require_state(hass, GARAGE).attributes["active_stay_profiles"] == [2]
    assert [
        (p["Partition"], p["StayId"]) for name, p in panel.posts if name == "StayArm"
    ] == [(2, 2)]
    await stay(hass, 2)
    with pytest.raises(ServiceValidationError):
        await stay(hass, 1)
    assert panel.calls["StayArm"] == 1 and panel.calls["Disarm"] == 0
    await command(hass, GARAGE, "alarm_disarm", code=PANEL["panel_code"])
    await command(hass, GARAGE, "alarm_arm_home")
    assert [p["StayId"] for name, p in panel.posts if name == "StayArm"] == [2, 1]


async def test_read_only_blocks_commands(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Keep state visible while preventing control requests."""
    await configure(hass, entry, read_only=True)
    coordinator = entry.runtime_data
    assert require_state(hass, GARAGE).attributes["supported_features"] == 0
    assert require_state(hass, BYPASS).state == "unavailable"
    assert require_state(hass, sensor(hass, "zone-2-bypassed")).state == "on"
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["bypass"]["blocked_reason"] == "read_only"
    before = panel.calls.copy()
    for mode in ("away", "stay", "sleep", "disarm"):
        with pytest.raises(ServiceValidationError) as exc:
            await coordinator.async_set_mode(
                2, mode, PANEL["panel_code"] if mode == "disarm" else None
            )
        assert exc.value.translation_key == "read_only"
    with pytest.raises(HomeAssistantError):
        await command(hass, GARAGE, "alarm_disarm", code=PANEL["panel_code"])
    with pytest.raises(ServiceValidationError):
        await coordinator.async_set_bypass(1, True)
    with pytest.raises(HomeAssistantError):
        await stay(hass, 2)
    assert panel.calls == before
    await configure(hass, entry, read_only=False, allow_zone_bypass=True)
    assert require_state(hass, BYPASS).state == "off"


@pytest.mark.parametrize(
    ("options", "reason"),
    [
        ({"read_only": True}, "read_only"),
        ({"stay_only": True}, "stay_only"),
        ({"control_policy": "arm_only"}, "arm_only"),
        ({"read_only": True, "stay_only": True}, "read_only"),
    ],
    ids=["read-only", "stay-only", "arm-only", "read-only-over-stay-only"],
)
async def test_disarm_policy_precedes_code(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    options: dict[str, object],
    reason: str,
) -> None:
    """An entry that forbids disarming must not ask for a different code."""
    panel.partitions[1]["AwayArmed"] = True
    await configure(hass, entry, **options)
    before = panel.calls.copy()
    for data in (
        {},
        {"code": ""},
        {"code": "not-digits"},
        {"code": PANEL["panel_code"]},
    ):
        with pytest.raises(ServiceValidationError) as exc:
            await command(hass, GARAGE, "alarm_disarm", **data)
        assert exc.value.translation_key == reason
    with pytest.raises(ServiceValidationError) as exc:
        await entry.runtime_data.async_set_mode(2, "disarm", None)
    assert exc.value.translation_key == reason
    assert panel.calls == before
    assert require_state(hass, GARAGE).state == "armed_away"


async def test_queued_control_during_lockdown(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Do not send a queued bypass after read-only mode takes effect."""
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


async def test_extra_scopes(
    reports: list[dict[str, int]],
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
) -> None:
    """Keep additional zone reports separate from primary zone controls."""
    old = sensor(hass, "zone-1")
    await configure(hass, entry, extra_partitions=["1", "1", "2"])
    assert entry.options["extra_partitions"] == [1]
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert panel.calls["ComStatus"] == 2
    other = sensor(hass, "partition-1-zone-1")
    assert other and other != old
    assert require_state(hass, other).state == "off"
    assert require_state(hass, old).state == "on"
    assert (
        require_state(hass, sensor(hass, "partition-1-zone-1-bypassed")).state == "on"
    )
    assert len(hass.states.async_all("switch")) == 2
    reports[0]["IsActive"] = True
    await entry.runtime_data.async_refresh()
    assert require_state(hass, other).state == "on"
    reports[0].pop("IsActive")
    await entry.runtime_data.async_refresh()
    assert require_state(hass, other).state == "unavailable"
    assert require_state(hass, old).state == "on"
    reports[0]["IsActive"] = False
    await entry.runtime_data.async_refresh()
    assert require_state(hass, other).state == "off"
    await command(hass, BYPASS, "turn_on")
    assert [p["Partition"] for name, p in panel.posts if name == "ZoneBypass"] == [2]
    await configure(hass, entry, extra_partitions=[])
    assert sensor(hass, "zone-1") == old
    assert (
        hass.states.get(other) is None
        or require_state(hass, other).state == "unavailable"
    )
    assert not entry.runtime_data.extra_partitions


async def test_optional_read_failure_is_local(
    reports: list[dict[str, int]],
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
) -> None:
    """Isolate an invalid additional zone report from primary monitoring."""
    await configure(hass, entry, extra_partitions=["1"])
    other = sensor(hass, "partition-1-zone-1")
    primary = sensor(hass, "zone-1")
    assert require_state(hass, other).state == "off"
    panel.calls.clear()
    # A contradictory ID invalidates the extra response but Close still succeeds.
    reports[0]["ZoneId"] = 2
    await entry.runtime_data.async_refresh()
    assert require_state(hass, other).state == "unavailable"
    assert require_state(hass, primary).state == "on"
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    reports[0]["ZoneId"] = 1
    await entry.runtime_data.async_refresh()
    assert require_state(hass, other).state == "off"


async def test_extra_access_rechecked(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Skip extra zone reads after access to a partition is revoked."""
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
async def test_extra_block_stops_batch(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    endpoint: str,
    failure: tuple[int, dict[str, object]],
    guard: str,
) -> None:
    """Stop the remaining reads when an extra session becomes blocked."""
    await configure(hass, entry, extra_partitions=["1"])
    panel.calls.clear()
    panel.fail[endpoint] = failure
    await entry.runtime_data.async_refresh()
    assert entry.data[guard]
    await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == 1
    assert require_state(hass, GARAGE).state == "unavailable"


async def test_com_cache_setting(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Respect the communicator cache interval and the uncached setting."""
    await configure(hass, entry, communicator_interval=60)
    now = monotonic()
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


async def test_optional_sensors(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Expose opt-in diagnostics and mark missing readings unavailable."""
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
    panel.com.update({"Inputs": [True, False], "Outputs": [False, True]})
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
        assert entity_id is not None
        item = registry.async_get(entity_id)
        assert item is not None
        assert item.disabled_by is er.RegistryEntryDisabler.INTEGRATION
        registry.async_update_entity(entity_id, disabled_by=None)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    for suffix, state in expected.items():
        assert require_state(hass, sensor(hass, suffix)).state == state
    panel.com["Inputs"].pop()
    panel.zones[0].pop("SupervisionFault")
    panel.partitions[1].pop("BurglarAlarmed")
    await entry.runtime_data.async_refresh()
    for suffix in (
        "zone-1-supervision-fault",
        "partition-2-burglar-alarmed",
        "com-inputs-2",
    ):
        assert require_state(hass, sensor(hass, suffix)).state == "unavailable"
    assert require_state(hass, GARAGE).state == "triggered"
    panel.fail["ComStatus"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert require_state(hass, sensor(hass, "com-outputs-2")).state == "unavailable"
    assert require_state(hass, sensor(hass, "zone-1-armed")).state == "on"


@pytest.mark.parametrize("device_class", ["door", "window", "motion"])
async def test_zone_class_override_survives_reload(
    hass: HomeAssistant, entry: ArmmeConfigEntry, device_class: str
) -> None:
    """Use Home Assistant's native Show as setting, not a second source of truth."""
    entity_id = sensor(hass, "zone-1")
    assert entity_id is not None
    er.async_get(hass).async_update_entity(entity_id, device_class=device_class)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert require_state(hass, entity_id).attributes["device_class"] == device_class
    assert "device_class" not in require_state(hass, sensor(hass, "zone-2")).attributes
