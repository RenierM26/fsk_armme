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
from homeassistant.helpers.translation import async_translate_state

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
    assert panel.calls.copy()["Scan"] == 1
    del panel.fail["Close"]
    panel.calls.clear()
    await radio.advance(hass, 30)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    recovered = panel.calls.copy()
    assert not recovered["ComSettingsStatus"] and not recovered["Scan"]
    assert recovered["Open"] == recovered["Close"] == 1 and not recovered["AwayArm"]
    assert reading(hass, "active_path") == "unavailable"
    await entry.runtime_data.async_refresh()
    assert reading(hass, "active_path") == "wifi" and not panel.calls.copy()["Scan"]
    assert reading(hass, "wifi_signal") == "unavailable"
    # Refresh status at 600 s so it and the scan are both due at exactly 900 s.
    radio.now += 570
    await entry.runtime_data.async_refresh()
    radio.now += 299
    await entry.runtime_data.async_refresh()
    assert not panel.calls.copy()["Scan"]
    radio.now += 1
    await entry.runtime_data.async_refresh()
    assert panel.calls["Scan"] == 1 and reading(hass, "wifi_signal") == "2"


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


@pytest.mark.parametrize("mode", ["signal", "full"])
async def test_wifi_reload_preserves_scan_limit(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    mode: str,
) -> None:
    """A new coordinator must honor the previous scan, without restoring readings."""
    await configure(hass, entry, wifi_diagnostics=mode)
    assert panel.calls.copy()["Scan"] == 1
    previous = entry.runtime_data
    radio.now += 1
    await configure(hass, entry, read_only=True)
    assert entry.runtime_data is not previous
    assert panel.calls.copy()["Scan"] == 1
    assert reading(hass, "wifi_signal") == "unavailable"
    assert reading(hass, "active_path") == "wifi"
    radio.now += 599
    await entry.runtime_data.async_refresh()
    radio.now += 299
    await entry.runtime_data.async_refresh()
    assert panel.calls.copy()["Scan"] == 1
    radio.now += 1
    await entry.runtime_data.async_refresh()
    assert panel.calls["Scan"] == 2
    assert reading(hass, "wifi_signal") == "2"


@pytest.mark.parametrize("status_ok", [True, False])
async def test_wifi_status_boundary_preserves_bars(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    status_ok: bool,
) -> None:
    """Expiry during a poll without diagnostics is not a failed Wi-Fi refresh."""
    await configure(hass, entry, wifi_diagnostics="signal")
    radio.now += 299
    panel.pause = "Close"
    poll = asyncio.create_task(entry.runtime_data.async_refresh())
    try:
        await asyncio.wait_for(panel.started.wait(), timeout=2)
        radio.now += 2
    finally:
        panel.resume.set()
        await poll
    assert reading(hass, "active_path") == "unavailable"
    assert reading(hass, "wifi_signal") == "2"
    if not status_ok:
        panel.fail["ConnectionStatus"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert panel.calls["Scan"] == 1 and panel.calls["ConnectionStatus"] == 2
    assert reading(hass, "active_path") == ("wifi" if status_ok else "unavailable")
    assert reading(hass, "wifi_signal") == ("2" if status_ok else "unavailable")


@pytest.mark.parametrize("endpoint", ["ComSettingsStatus", "ConnectionStatus"])
async def test_wifi_failed_status_discards_signal(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    endpoint: str,
) -> None:
    """An actual failed status refresh cannot resurrect a previous signal reading."""
    await configure(hass, entry, wifi_diagnostics="signal")
    good = panel.fail[endpoint]
    panel.fail[endpoint] = (503, {})
    radio.now += 300
    await entry.runtime_data.async_refresh()
    assert reading(hass, "wifi_signal") == "unavailable"
    panel.fail[endpoint] = good
    radio.now += 300
    await entry.runtime_data.async_refresh()
    assert reading(hass, "active_path") == "wifi"
    assert reading(hass, "wifi_signal") == "unavailable"
    assert panel.calls["Scan"] == 1


@pytest.mark.parametrize("endpoint", ["ConnectionStatus", "GetSettings", "Scan"])
async def test_wifi_only_dispatched_scans_count(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    endpoint: str,
) -> None:
    """Throttle even failed scans, but not attempts skipped by the SDK."""
    good = panel.fail[endpoint]
    panel.fail[endpoint] = (503, {})
    await configure(hass, entry, wifi_diagnostics="signal")
    assert panel.calls.copy()["Scan"] == (1 if endpoint == "Scan" else 0)
    assert reading(hass, "wifi_signal") == "unavailable"
    panel.fail[endpoint] = good
    radio.now += 300
    await entry.runtime_data.async_refresh()
    assert panel.calls.copy()["Scan"] == 1
    assert reading(hass, "wifi_signal") == (
        "unavailable" if endpoint == "Scan" else "2"
    )


async def test_cancelled_scan_does_not_renew_signal(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, radio: RecoveryClock
) -> None:
    """Cancelling Close consumes the scan budget, not a new signal lifetime."""
    await configure(hass, entry, wifi_diagnostics="signal")
    assert reading(hass, "wifi_signal") == "2"
    panel.fail["Scan"] = (200, [{"SSID": "test-network", "Strength": 4}])
    radio.now += 900
    panel.pause = "Close"
    async with asyncio.timeout(8):
        poll = asyncio.create_task(entry.runtime_data.async_refresh())
        await panel.started.wait()
        poll.cancel()
        await asyncio.sleep(0)
        panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await poll
    assert panel.calls["Scan"] == 2
    assert reading(hass, "wifi_signal") == "unavailable"

    for elapsed in (30, 600):
        radio.now += elapsed
        await entry.runtime_data.async_refresh()
        assert entry.runtime_data.last_update_success
        assert panel.calls["Scan"] == 2
        assert reading(hass, "wifi_signal") == "unavailable"

    radio.now += 300
    await entry.runtime_data.async_refresh()
    assert panel.calls["Scan"] == 3
    assert reading(hass, "wifi_signal") == "4"


async def test_signal_expires_between_polls(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hourly polling must not keep old bars visible or require a new session."""
    monkeypatch.setattr(wifi, "async_call_later", radio.schedule)
    await configure(hass, entry, wifi_diagnostics="signal", update_interval=3600)
    before = panel.calls.copy()
    await radio.advance(hass, 899)
    assert reading(hass, "wifi_signal") == "2"
    await radio.advance(hass, 1)
    assert reading(hass, "wifi_signal") == "unavailable"
    assert require_state(hass, GARAGE).state == "disarmed"
    assert entry.runtime_data.last_update_success
    current = entry.runtime_data.data.wifi
    assert current is not None and current.signal_bars is None
    assert panel.calls == before


@pytest.mark.parametrize("event", ["reload", "router-loss"])
async def test_signal_timer_cleanup(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
) -> None:
    """Reload or an invalid reading cancels the previous local expiry."""
    monkeypatch.setattr(wifi, "async_call_later", radio.schedule)
    await configure(hass, entry, wifi_diagnostics="signal")
    assert list(radio.timers.values()) == [radio.now + 900]
    await radio.advance(hass, 300)
    if event == "reload":
        assert await hass.config_entries.async_reload(entry.entry_id)
    else:
        panel.fail["ConnectionStatus"] = (200, {"Succeeded": False})
        await entry.runtime_data.async_refresh()
    assert not radio.timers
    assert reading(hass, "wifi_signal") == "unavailable"
    assert panel.calls["Scan"] == 1


async def test_signal_timer_during_replacement_close(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Old bars expire during Close, and its delay does not extend new bars."""
    monkeypatch.setattr(wifi, "async_call_later", radio.schedule)
    await configure(hass, entry, wifi_diagnostics="full")
    panel.fail["Scan"] = (200, [{"SSID": "test-network", "Strength": 4}])
    radio.now += 900
    panel.pause = "Close"
    poll = asyncio.create_task(entry.runtime_data.async_refresh())
    try:
        await asyncio.wait_for(panel.started.wait(), timeout=2)
        assert panel.calls["Scan"] == 2
        await radio.advance(hass, 15)
        assert reading(hass, "wifi_signal") == "unavailable"
    finally:
        panel.resume.set()
        await poll
    before = panel.calls.copy()
    await radio.advance(hass, 884)
    assert reading(hass, "wifi_signal") == "4"
    await radio.advance(hass, 1)
    assert reading(hass, "wifi_signal") == "unavailable"
    assert not radio.timers
    assert panel.calls == before


@pytest.mark.parametrize(
    ("endpoint", "response", "expected"),
    [
        (
            "ComSettingsStatus",
            (200, [{"Setting": 4, "IsAvailable": 1, "Status": 0}]),
            "disabled",
        ),
        (
            "ComSettingsStatus",
            (200, [{"Setting": 4, "IsAvailable": 0, "Status": 0}]),
            "unsupported",
        ),
        ("ConnectionStatus", (200, {"Succeeded": False}), "router_unconfirmed"),
        ("LinkStatus", (200, {"Succeeded": False}), "server_unconfirmed"),
        ("LinkStatus", (200, {"Succeeded": 1}), "invalid_response"),
        ("ComSettingsStatus", (503, {"Message": "private-text"}), "request_failed"),
    ],
)
async def test_wifi_status_diagnosis(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    endpoint: str,
    response: tuple[int, object],
    expected: str,
) -> None:
    """A missing link gets an explanation but never a guessed failover or a scan."""
    panel.fail[endpoint] = response
    panel.calls.clear()
    await configure(hass, entry, wifi_diagnostics="status")
    assert reading(hass, "wifi_status_result") == expected
    assert reading(hass, "active_path") == "unavailable"
    assert reading(hass, "connection_status") == "monitoring"
    assert require_state(hass, GARAGE).state == "disarmed"
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["wifi"]["status"] == expected and "private-text" not in repr(report)
    assert report["wifi"]["network"] == report["wifi"]["signal"] == "not_requested"
    assert not panel.calls["GetConnectionInfo"] and not panel.calls["Scan"]
    assert panel.calls["Open"] == panel.calls["Close"] == 1


async def test_wifi_independent_results(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, radio: RecoveryClock
) -> None:
    """Keep status, address and scan results independent and do not export data."""
    panel.fail["ComSettingsStatus"] = (
        200,
        [{"Setting": "4", "IsAvailable": 1, "Status": 1}],
    )
    panel.fail["GetConnectionInfo"] = 200, {"LocalIP": "192.0.2.19"}
    panel.fail["Scan"] = 200, [{"SSID": "not-ours", "Strength": 4}]
    panel.calls.clear()
    await configure(hass, entry, wifi_diagnostics="full")
    assert reading(hass, "wifi_status_result") == "ok"
    assert reading(hass, "wifi_network_result") == "partial"
    assert reading(hass, "local_ip") == "192.0.2.19"
    assert reading(hass, "wifi_signal_result") == "network_not_found"
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["wifi"]["last_check"]
    assert report["wifi"]["scan_throttle_remaining_seconds"] == 900
    assert not report["wifi"]["signal_available"]
    for private in (
        "192.0.2",
        "test-network",
        "not-ours",
        "SSID",
        "TEST-42",
        entry.entry_id,
    ):
        assert private not in repr(report)
    panel.fail["GetConnectionInfo"] = 503, {}
    radio.now += 300
    await entry.runtime_data.async_refresh()
    assert reading(hass, "wifi_network_result") == "request_failed"
    assert reading(hass, "wifi_signal_result") == "network_not_found"
    assert panel.calls.copy()["Scan"] == 1
    await configure(hass, entry, wifi_diagnostics="full", read_only=True)
    assert reading(hass, "wifi_signal_result") == "deferred"
    assert panel.calls.copy()["Scan"] == 1
    radio.now += 600
    panel.fail["Scan"] = 200, [{"SSID": "test-network", "Strength": 3}]
    await entry.runtime_data.async_refresh()
    assert panel.calls["Scan"] == 2
    assert reading(hass, "wifi_signal_result") == "ok"
    assert reading(hass, "wifi_signal") == "3"
    assert panel.calls["Open"] == panel.calls["Close"] == 4


async def test_failed_close_withholds_diagnostic_results(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, radio: RecoveryClock
) -> None:
    """Never present results of an unconfirmed session as a completed check."""
    await configure(hass, entry, wifi_diagnostics="signal", session_timeout="30s")
    before = entry.runtime_data.wifi.checked_at
    assert before is not None
    radio.now += 900
    panel.fail["Scan"] = 503, {}
    panel.fail["Close"] = 503, {}
    await entry.runtime_data.async_refresh()
    assert reading(hass, "connection_status") == "session_retry"
    assert reading(hass, "wifi_signal") == "unavailable"
    assert entry.runtime_data.wifi.checked_at == before
    details = await async_get_config_entry_diagnostics(hass, entry)
    assert details["session_guard"] == "session_retry"
    assert details["session_timeout_seconds"] == 30
    assert details["wifi"]["signal"] == "ok"
    assert not details["wifi"]["signal_available"]
    assert details["wifi"]["scan_throttle_remaining_seconds"] == 900
    assert not details["last_update_success"]


@pytest.mark.parametrize("upgrade", [False, True])
async def test_https_link_is_not_an_active_route(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    radio: RecoveryClock,
    upgrade: bool,
) -> None:
    """A working router and server link do not prove Wi-Fi carries traffic."""
    registry = er.async_get(hass)
    uid = "TEST-42-active_path"
    if upgrade:
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            uid,
            suggested_object_id="test_panel_active_communication_path",
            config_entry=entry,
            translation_key="active_path",
        )
    panel.calls.clear()
    await configure(hass, entry, wifi_diagnostics="status")
    state = require_state(hass, registry.async_get_entity_id("sensor", DOMAIN, uid))
    if upgrade:
        assert state.entity_id == "sensor.test_panel_active_communication_path"
    item = registry.async_get(state.entity_id)
    assert item is not None and item.translation_key == "confirmed_link"
    assert state.name.endswith("Confirmed communication link")
    assert state.state == "wifi"  # Existing templates still see the confirmed link.
    assert (
        async_translate_state(
            hass, state.state, "sensor", DOMAIN, item.translation_key, item.device_class
        )
        == "Wi-Fi connected (active route unknown)"
    )
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["wifi"]["router_connected"] is True
    assert report["wifi"]["server_connected"] is True
    assert report["wifi"]["active_path"] is None
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert not panel.calls["Scan"] and not panel.calls["GetConnectionInfo"]

    panel.fail["LinkStatus"] = (200, {"Succeeded": False})
    radio.now += 300
    await entry.runtime_data.async_refresh()
    assert reading(hass, "active_path") == "unavailable"
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["wifi"]["router_connected"] is True
    assert report["wifi"]["server_connected"] is None
    assert report["wifi"]["active_path"] is None
