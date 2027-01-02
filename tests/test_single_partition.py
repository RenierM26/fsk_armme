"""Exercise a DSC Neo-style, single-partition HTTPS status route on loopback."""

import pytest

from custom_components.fsk_armme import coordinator, session_recovery, wifi
from custom_components.fsk_armme.const import CONF_SESSION_UNCONFIRMED, DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er

from .conftest import DISARMED, PANEL, Panel, assert_entry_state, require_state
from .test_automatic_recovery import RecoveryClock
from .test_config_flow import user_flow
from .test_monitoring import configure, sensor


def single_only(panel: Panel) -> None:
    """Advertise the issue #19 status profile, not the unsupported bulk endpoint."""
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}, {"Partition": 7}]
    panel.capability.update(
        PartitionAllStatus=False,
        PartitionStatus=True,
        PanelStatus=False,
        ZoneStatus=True,
        ZonePartitionStatus=True,
        ComStatus=True,
        Partitions=8,
        Zones=64,
        StayArms=1,
        StatusDelay=4,
        SerialReady=True,
        SerialState=2,
    )
    panel.partitions = [dict(DISARMED, Partition=n) for n in range(1, 9)]
    panel.fail["PartitionStatusAll"] = (404, {})


def alarm(hass: HomeAssistant, number: int) -> str | None:
    """Resolve an alarm by the original one-based unique ID."""
    return er.async_get(hass).async_get_entity_id(
        "alarm_control_panel", DOMAIN, f"TEST-42-partition-{number}"
    )


async def enroll(
    hass: HomeAssistant, number: int, *, read_only: bool = True
) -> ArmmeConfigEntry:
    """Enroll through the native setup flow."""
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        dict(
            PANEL,
            partition=str(number),
            read_only=read_only,
            control_policy="legacy",
            allow_zone_bypass=not read_only,
        ),
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    return entry


def targets(panel: Panel, endpoint: str = "PartitionStatus") -> list[int]:
    """Return target numbers without displaying the code-bearing paths."""
    return [int(path.split("/")[7]) for path in panel.paths if f"/{endpoint}/" in path]


@pytest.mark.parametrize("number", [1, 7])
async def test_single_only_setup(
    hass: HomeAssistant, panel: Panel, number: int
) -> None:
    """One status and zone read must load just the configured partition."""
    single_only(panel)
    row = panel.partitions[number - 1]
    if number == 7:
        row.pop("Partition")
    row.update(AwayArmed=True, AcFail=True)
    entry = await enroll(hass, number)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert panel.calls["PartitionStatusAll"] == 0
    assert panel.calls["Open"] == panel.calls["Close"] == panel.calls["ComStatus"] == 1
    assert targets(panel) == targets(panel, "ZoneStatus") == [number]
    assert [n for n in range(1, 9) if alarm(hass, n)] == [number]
    state = require_state(hass, alarm(hass, number))
    assert state.state == "armed_away"
    assert not state.attributes["supported_features"]
    assert (
        require_state(hass, sensor(hass, f"partition-{number}-ac-fail")).state == "on"
    )
    assert require_state(hass, sensor(hass, "zone-1")).state == "on"
    row.update(AwayArmed=False, Alarmed=True, AcFail=False)
    await entry.runtime_data.async_refresh()
    assert require_state(hass, alarm(hass, number)).state == "triggered"
    assert (
        require_state(hass, sensor(hass, f"partition-{number}-ac-fail")).state == "off"
    )


async def test_single_only_extras(hass: HomeAssistant, panel: Panel) -> None:
    """Publish changes confined to an extra and never substitute another row."""
    single_only(panel)
    entry = await enroll(hass, 1)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    panel.paths.clear()
    await configure(hass, entry, partition="1", extra_partitions=["7"], read_only=True)
    assert targets(panel) == targets(panel, "ZoneStatus") == [7, 1]
    assert alarm(hass, 2) is None
    first, extra = alarm(hass, 1), alarm(hass, 7)
    zone = sensor(hass, "partition-7-zone-1")
    assert (
        require_state(hass, first).state
        == require_state(hass, extra).state
        == "disarmed"
    )
    assert require_state(hass, zone).state == "on"

    panel.partitions[6]["AwayArmed"] = True
    await entry.runtime_data.async_refresh()
    assert require_state(hass, first).state == "disarmed"
    assert require_state(hass, extra).state == "armed_away"

    panel.partitions[6]["Partition"] = 1
    panel.paths.clear()
    await entry.runtime_data.async_refresh()
    assert targets(panel, "ZoneStatus") == [1]
    assert require_state(hass, first).state == "disarmed"
    assert (
        require_state(hass, extra).state
        == require_state(hass, zone).state
        == "unavailable"
    )
    panel.partitions[6]["Partition"] = 7
    await entry.runtime_data.async_refresh()
    assert require_state(hass, extra).state == "armed_away"
    assert require_state(hass, zone).state == "on"
    assert not panel.calls["PartitionStatusAll"]


@pytest.mark.parametrize(
    "reply", [dict(DISARMED, Partition=1), {"Succeeded": False}, [DISARMED]]
)
async def test_reject_wrong_primary(
    hass: HomeAssistant, panel: Panel, reply: object
) -> None:
    """Close after an invalid status, without fallback, zones or invented entities."""
    single_only(panel)
    panel.fail["PartitionStatus"] = 200, reply
    entry = await enroll(hass, 7)
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert targets(panel) == [7]
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert not panel.calls["PartitionStatusAll"] and not panel.calls["ZoneStatus"]
    assert not hass.states.async_all("alarm_control_panel")


async def test_single_only_never_grants_controls(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Status support alone must not enable commands even if write flags are set."""
    single_only(panel)
    entry = await enroll(hass, 7, read_only=False)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert not require_state(hass, alarm(hass, 7)).attributes["supported_features"]
    current = entry.runtime_data
    assert not current.can_control(7) and not current.can_bypass(1)
    panel.calls.clear()
    with pytest.raises(HomeAssistantError):
        await current.async_set_mode(7, "disarm", PANEL["panel_code"])
    with pytest.raises(HomeAssistantError):
        await current.async_set_bypass(1, True)
    assert not panel.calls


async def test_single_only_recovery(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After an uncertain Close, only the selected primary is probed on expiry."""
    clock = RecoveryClock()
    monkeypatch.setattr(session_recovery, "monotonic", lambda: clock.now)
    monkeypatch.setattr(session_recovery, "async_call_later", clock.schedule)
    single_only(panel)
    entry = await enroll(hass, 7)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    await configure(
        hass, entry, partition="7", extra_partitions=["1"], session_timeout="30s"
    )
    panel.fail["Close"] = 503, {}
    await entry.runtime_data.async_refresh()
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    assert require_state(hass, alarm(hass, 7)).state == "unavailable"
    del panel.fail["Close"]
    panel.calls.clear()
    panel.paths.clear()
    await clock.advance(hass, 29)
    assert not panel.calls
    await clock.advance(hass, 1)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert targets(panel) == targets(panel, "ZoneStatus") == [7]
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert not panel.calls["PartitionStatusAll"]
    assert require_state(hass, alarm(hass, 7)).state == "disarmed"


async def test_prefer_bulk_when_both_supported(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Preserve the bulk endpoint and existing partition identities when available."""
    panel.capability["PartitionStatus"] = True
    entry = await enroll(hass, 1)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert (
        panel.calls["PartitionStatusAll"]
        == panel.calls["Open"]
        == panel.calls["Close"]
        == 1
    )
    assert not targets(panel)
    assert (
        require_state(hass, alarm(hass, 1)).state
        == require_state(hass, alarm(hass, 2)).state
        == "disarmed"
    )


async def test_extra_assignment_refresh(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Remove the extra's state as well as its zones until access is restored."""
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    single_only(panel)
    entry = await enroll(hass, 1)
    await configure(hass, entry, partition="1", extra_partitions=["7"], read_only=True)
    secondary = alarm(hass, 7)
    extra_zone = sensor(hass, "partition-7-zone-1")
    assert require_state(hass, secondary).state == "disarmed"

    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    panel.paths.clear()
    now += 900
    await entry.runtime_data.async_refresh()
    assert targets(panel) == targets(panel, "ZoneStatus") == [1]
    assert (
        require_state(hass, secondary).state
        == require_state(hass, extra_zone).state
        == "unavailable"
    )
    assert require_state(hass, alarm(hass, 1)).state == "disarmed"
    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    panel.paths.clear()
    now += 300
    await entry.runtime_data.async_refresh()
    assert targets(panel) == targets(panel, "ZoneStatus") == [7, 1]
    assert require_state(hass, secondary).state == "disarmed"
    assert require_state(hass, extra_zone).state == "on"


async def test_single_with_wifi(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keep Wi-Fi checks in the primary session, both on reload and at expiry."""
    now = 1000.0
    monkeypatch.setattr(wifi, "monotonic", lambda: now)
    single_only(panel)
    entry = await enroll(hass, 7)
    panel.fail["ComSettingsStatus"] = (
        200,
        [{"Setting": 4, "IsAvailable": True, "Status": True}],
    )
    panel.fail["ConnectionStatus"] = panel.fail["LinkStatus"] = 200, {"Succeeded": True}
    panel.calls.clear()
    panel.paths.clear()
    await configure(hass, entry, partition="7", wifi_diagnostics="status")
    assert targets(panel) == targets(panel, "ZoneStatus") == [7]
    assert panel.calls["Open"] == panel.calls["Close"] == panel.calls["LinkStatus"] == 1
    assert require_state(hass, sensor(hass, "wifi_server")).state == "on"

    panel.calls.clear()
    panel.paths.clear()
    now += 299
    await entry.runtime_data.async_refresh()
    assert targets(panel) == [7]
    assert not panel.calls.get("LinkStatus")
    assert require_state(hass, sensor(hass, "wifi_server")).state == "on"

    panel.calls.clear()
    panel.paths.clear()
    now += 1
    await entry.runtime_data.async_refresh()
    assert targets(panel) == targets(panel, "ZoneStatus") == [7]
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert panel.calls["LinkStatus"] == 1
    assert not panel.calls["Scan"] and not panel.calls["PartitionStatusAll"]


@pytest.mark.parametrize("single", [False, True])
async def test_anonymous_status_diagnostics(
    hass: HomeAssistant, panel: Panel, single: bool
) -> None:
    """Report the actual route, not the PIN-bearing path or individual assignments."""
    if single:
        single_only(panel)
    entry = await enroll(hass, 1)
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["poll_health"]["last_partition_read"] == (
        "single" if single else "bulk"
    )
    assert report["capabilities"]["partition_status"] is single
    assert report["capabilities"]["partition_all_status"] is not single
    for value in (PANEL["panel_code"], "TEST-42", "/api/", "PartitionAccess", "House"):
        assert value not in str(report)


async def test_single_zone_failure(hass: HomeAssistant, panel: Panel) -> None:
    """Do not publish a partition when the zone read is unconfirmed."""
    single_only(panel)
    panel.fail["ZoneStatus"] = 503, {}
    entry = await enroll(hass, 7)
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert targets(panel) == targets(panel, "ZoneStatus") == [7]
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert not panel.calls["PartitionStatusAll"]
    assert not hass.states.async_all("alarm_control_panel")


@pytest.mark.parametrize("with_extra", [False, True], ids=["primary", "with-extra"])
async def test_single_primary_revoked_and_restored(
    hass: HomeAssistant, panel: Panel, monkeypatch: pytest.MonkeyPatch, with_extra: bool
) -> None:
    """A denied primary stops the whole batch until a fresh assignment check."""
    now = 1000.0
    monkeypatch.setattr(coordinator, "monotonic", lambda: now)
    single_only(panel)
    entry = await enroll(hass, 7)
    if with_extra:
        await configure(
            hass, entry, partition="7", extra_partitions=["1"], read_only=True
        )
    current = entry.runtime_data
    primary = alarm(hass, 7)
    assert require_state(hass, primary).state == "disarmed"
    expected = [1, 7] if with_extra else [7]

    panel.paths.clear()
    panel.calls.clear()
    now += 899
    await current.async_refresh()
    assert panel.calls.get("list", 0) == 0
    assert targets(panel) == targets(panel, "ZoneStatus") == expected

    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    panel.partitions[6]["AwayArmed"] = True
    panel.calls.clear()
    panel.paths.clear()
    for elapsed in (1, 30, 30):
        now += elapsed
        await current.async_refresh()
    assert (panel.calls["list"], panel.calls["Token"], panel.calls["Open"]) == (1, 0, 0)
    assert targets(panel) == targets(panel, "ZoneStatus") == []
    assert require_state(hass, primary).state == "unavailable"
    assert require_state(hass, sensor(hass, "zone-1")).state == "unavailable"
    if with_extra:
        assert require_state(hass, alarm(hass, 1)).state == "unavailable"
        assert (
            require_state(hass, sensor(hass, "partition-1-zone-1")).state
            == "unavailable"
        )

    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    panel.calls.clear()
    now += 239
    await current.async_refresh()
    assert not panel.calls
    now += 1
    await current.async_refresh()
    assert panel.calls["list"] == 1
    assert not panel.calls["Token"]
    assert targets(panel) == targets(panel, "ZoneStatus") == expected
    assert panel.calls["Open"] == panel.calls["Close"] == len(expected)
    assert require_state(hass, primary).state == "armed_away"
    if with_extra:
        assert require_state(hass, alarm(hass, 1)).state == "disarmed"


async def test_single_primary_denied_at_reload(
    hass: HomeAssistant, panel: Panel
) -> None:
    """An existing entry with a denied primary must retry without reading extras."""
    single_only(panel)
    entry = await enroll(hass, 7)
    await configure(hass, entry, partition="7", extra_partitions=["1"], read_only=True)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    panel.calls.clear()
    panel.paths.clear()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert panel.calls["list"] == 1
    assert not panel.calls["Open"]
    assert targets(panel) == targets(panel, "ZoneStatus") == []


async def test_single_primary_denied_during_rediscovery(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Rediscovery after an extra read may revoke the primary but not the extras."""
    single_only(panel)
    panel.devices[0]["PartitionAccess"] = [{"Partition": -1}]
    entry = await enroll(hass, 7)
    await configure(
        hass, entry, partition="7", extra_partitions=["1", "2"], read_only=True
    )
    assert entry.runtime_data.extra_partitions == (1, 2)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}, {"Partition": 2}]
    panel.fail["ZoneStatus"] = 503, {}
    panel.calls.clear()
    panel.paths.clear()
    await entry.runtime_data.async_refresh()
    assert panel.calls["list"] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert targets(panel) == targets(panel, "ZoneStatus") == [1]
    assert require_state(hass, alarm(hass, 7)).state == "unavailable"
    panel.fail.clear()
    panel.calls.clear()
    await entry.runtime_data.async_refresh()
    assert not panel.calls
