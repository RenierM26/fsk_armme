"""Run Wi-Fi diagnostics through Core's real options, coordinator and entities."""

import asyncio

import pytest

from custom_components.fsk_armme import session_recovery, wifi
from custom_components.fsk_armme.const import CONF_SESSION_UNCONFIRMED, DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from .conftest import Panel, assert_entry_state, require_state
from .test_automatic_recovery import GARAGE, RecoveryClock
from .test_monitoring import configure, sensor


@pytest.fixture
def radio(panel: Panel, monkeypatch: pytest.MonkeyPatch) -> RecoveryClock:
    """Serve synthetic fields on the local panel and advance only diagnostic time."""
    clock = RecoveryClock()
    monkeypatch.setattr(wifi, "monotonic", lambda: clock.now)
    panel.fail.update(
        {
            "Open": (
                200,
                {"Succeeded": True, "SS1": 74, "SS2": 61, "SigFoxEnabled": False},
            ),
            "ComSettingsStatus": (
                200,
                [{"Setting": 4, "IsAvailable": True, "Status": True}],
            ),
            "ConnectionStatus": (200, {"Succeeded": True}),
            "LinkStatus": (200, {"Succeeded": True}),
            "GetSettings": (200, {"SSID": "test-network"}),
            "Scan": (
                200,
                [
                    {"SSID": "not-ours", "Strength": 4},
                    {"SSID": "test-network", "Strength": 2},
                ],
            ),
        }
    )
    return clock


def reading(hass: HomeAssistant, key: str) -> str:
    """Resolve the per-panel suffix, without relying on a generated entity ID."""
    entity = er.async_get(hass).async_get_entity_id("sensor", DOMAIN, "TEST-42-" + key)
    return require_state(hass, entity).state


async def test_no_wifi_by_default_and_status_only(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, radio: RecoveryClock
) -> None:
    """No diagnostics on upgrade; only explicit signal mode may ask for a scan."""
    before = panel.calls.copy()
    assert not before["ComSettingsStatus"] and sensor(hass, "wifi_supported") is None
    panel.calls.clear()
    await configure(hass, entry, wifi_diagnostics="status", extra_partitions=["1"])
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert (
        panel.calls["ComSettingsStatus"]
        == panel.calls["ConnectionStatus"]
        == panel.calls["LinkStatus"]
        == 1
    )
    assert not panel.calls["GetSettings"] and not panel.calls["Scan"]
    assert not panel.calls["GetConnectionInfo"]
    for key in ["wifi_supported", "wifi_enabled", "wifi_router", "wifi_server"]:
        assert require_state(hass, sensor(hass, key)).state == "on"
    assert require_state(hass, sensor(hass, "sigfox_enabled")).state == "off"
    assert reading(hass, "active_path") == "wifi"
    assert (
        er.async_get(hass).async_get_entity_id("sensor", DOMAIN, "TEST-42-wifi_signal")
        is None
    )
    assert require_state(hass, GARAGE).state == "disarmed"
    await configure(hass, entry, wifi_diagnostics="off")
    await entry.runtime_data.async_refresh()
    assert panel.calls["ComSettingsStatus"] == 1 and not panel.calls["Scan"]


async def test_wifi_intervals_and_privacy(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, radio: RecoveryClock
) -> None:
    """One sample per panel, 5 min for links, 15 min for bars, independent of ComStatus."""
    panel.calls.clear()
    await configure(
        hass,
        entry,
        wifi_diagnostics="signal",
        communicator_interval=0,
        extra_partitions=["1"],
    )
    assert reading(hass, "wifi_signal") == "2"
    assert "test-network" not in repr(entry.runtime_data.data)
    assert "test-network" not in repr(hass.states.async_all())
    assert panel.calls["Scan"] == panel.calls["GetSettings"] == 1
    for step, checks, scans in [
        (299, 1, 1),
        (1, 2, 1),
        (300, 3, 1),
        (299, 3, 1),
        (1, 4, 2),
    ]:
        radio.now += step
        await entry.runtime_data.async_refresh()
        assert panel.calls["LinkStatus"] == checks
        assert panel.calls["Scan"] == panel.calls["GetSettings"] == scans
        assert reading(hass, "wifi_signal") == "2"
    assert panel.calls["Open"] == panel.calls["Close"] == panel.calls["ComStatus"] == 12
    assert not panel.calls["GetConnectionInfo"]


@pytest.mark.parametrize(
    "endpoint",
    ["ComSettingsStatus", "ConnectionStatus", "LinkStatus", "GetSettings", "Scan"],
)
async def test_wifi_missing_reading(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    endpoint: str,
) -> None:
    """A failed refresh invalidates only affected readings, never a valid alarm."""
    await configure(hass, entry, wifi_diagnostics="signal")
    assert reading(hass, "active_path") == "wifi"
    panel.fail[endpoint] = (503, {})
    radio.now += 900
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "disarmed"
    assert entry.runtime_data.last_update_success
    assert reading(hass, "active_path") == (
        "wifi" if endpoint in ("GetSettings", "Scan") else "unavailable"
    )
    assert reading(hass, "wifi_signal") == (
        "2" if endpoint == "LinkStatus" else "unavailable"
    )
    assert panel.calls["Open"] == panel.calls["Close"]
    before = panel.calls.copy()
    radio.now += 30
    await entry.runtime_data.async_refresh()
    assert panel.calls[endpoint] == before[endpoint]


async def test_signal_expires_between_status_polls(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, radio: RecoveryClock
) -> None:
    """A delayed status sample must not extend the previous scan's lifetime."""
    await configure(hass, entry, wifi_diagnostics="signal")
    radio.now += 650
    await entry.runtime_data.async_refresh()
    assert reading(hass, "wifi_signal") == "2"
    radio.now += 250
    await entry.runtime_data.async_refresh()
    assert reading(hass, "active_path") == "wifi"
    assert reading(hass, "wifi_signal") == "unavailable"
    assert panel.calls.copy()["Scan"] == 1
    radio.now += 50
    await entry.runtime_data.async_refresh()
    assert reading(hass, "wifi_signal") == "2"
    assert panel.calls["Scan"] == 2


async def test_disabled_wifi_invalidates_bars(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, radio: RecoveryClock
) -> None:
    """A disabled radio drops the last signal even before the scan interval."""
    await configure(hass, entry, wifi_diagnostics="signal")
    panel.fail["ComSettingsStatus"] = (
        200,
        [{"Setting": 4, "IsAvailable": True, "Status": False}],
    )
    radio.now += 300
    await entry.runtime_data.async_refresh()
    assert require_state(hass, sensor(hass, "wifi_enabled")).state == "off"
    assert reading(hass, "active_path") == reading(hass, "wifi_signal") == "unavailable"
    assert panel.calls["ConnectionStatus"] == panel.calls["Scan"] == 1


async def test_wifi_skips_recovery_and_controls(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recovery must finish its single primary observation before diagnostics resume."""
    monkeypatch.setattr(session_recovery, "monotonic", lambda: radio.now)
    monkeypatch.setattr(session_recovery, "async_call_later", radio.schedule)
    await configure(hass, entry, wifi_diagnostics="signal", session_timeout="30s")
    panel.calls.clear()
    radio.now += 900
    await entry.runtime_data.async_set_mode(2, "away", None)
    assert panel.calls["AwayArm"] == 1 and not panel.calls["ComSettingsStatus"]
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    del panel.fail["Close"]
    panel.calls.clear()
    await radio.advance(hass, 30)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    recovered = panel.calls.copy()
    assert not recovered["ComSettingsStatus"] and not recovered["Scan"]
    assert recovered["Open"] == recovered["Close"] == 1 and not recovered["AwayArm"]
    assert reading(hass, "active_path") == "unavailable"
    await entry.runtime_data.async_refresh()
    assert reading(hass, "active_path") == "wifi" and panel.calls["Scan"] == 1


async def test_no_wifi_publication_before_close(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, radio: RecoveryClock
) -> None:
    """A new scan stays private until the SDK has confirmed the session closed."""
    await configure(hass, entry, wifi_diagnostics="signal")
    panel.fail["Scan"] = (200, [{"SSID": "test-network", "Strength": 3}])
    panel.pause = "Close"
    radio.now += 900
    poll = asyncio.create_task(entry.runtime_data.async_refresh())
    try:
        await asyncio.wait_for(panel.started.wait(), 2)
        assert reading(hass, "wifi_signal") == "2"
    finally:
        panel.resume.set()
        await poll
    assert reading(hass, "wifi_signal") == "3"


@pytest.mark.parametrize("mode", ["network", "full"])
async def test_wifi_addresses_follow_status_not_scans(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    mode: str,
) -> None:
    """Do not add sessions, leak addresses to diagnostics or reuse stale readings."""
    panel.fail["GetConnectionInfo"] = (
        200,
        {
            "LocalIP": "192.0.2.10",
            "GatewayIP": "192.0.2.1",
            "Netmask": "255.255.255.0",
        },
    )
    panel.calls.clear()
    await configure(hass, entry, wifi_diagnostics=mode)
    assert (
        panel.calls["GetConnectionInfo"]
        == panel.calls["Open"]
        == panel.calls["Close"]
        == 1
    )
    assert panel.calls["Scan"] == (1 if mode == "full" else 0)
    assert reading(hass, "local_ip") == "192.0.2.10"
    assert reading(hass, "gateway_ip") == "192.0.2.1"
    assert reading(hass, "netmask") == "255.255.255.0"
    assert "192.0.2" not in repr(await async_get_config_entry_diagnostics(hass, entry))
    panel.fail["GetConnectionInfo"] = (503, {})
    radio.now += 299
    await entry.runtime_data.async_refresh()
    assert reading(hass, "local_ip") == "192.0.2.10"
    assert panel.calls["GetConnectionInfo"] == 1
    radio.now += 1
    await entry.runtime_data.async_refresh()
    assert panel.calls["GetConnectionInfo"] == 2
    assert reading(hass, "local_ip") == "unavailable"
    assert reading(hass, "active_path") == "wifi"
    if mode == "full":
        assert reading(hass, "wifi_signal") == "2"
    radio.now += 600
    await entry.runtime_data.async_refresh()
    assert panel.calls["Scan"] == (2 if mode == "full" else 0)
