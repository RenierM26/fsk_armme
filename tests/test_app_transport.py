"""Match the app's route, including a safe transition from PR-only overrides."""

import json
from time import monotonic
from typing import Any

from paho.mqtt import client as paho
from pyfskelec import async_client, mqtt as sdk_mqtt
import pytest

from custom_components.fsk_armme.const import CONF_MQTT_BLOCK, DOMAIN
from custom_components.fsk_armme.coordinator import (
    ArmmeConfigEntry,
    ArmmeDataUpdateCoordinator,
)
from custom_components.fsk_armme.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)
from custom_components.fsk_armme.mqtt import MqttEntry
from custom_components.fsk_armme.mqtt_trace import EVENT_MQTT
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .conftest import PANEL, USER, Panel, assert_entry_state, require_state
from .test_config_flow import user_flow
from .test_mqtt import (
    _INFO,
    _SERIAL,
    _STATUS,
    Broker,
    enroll,
    entity,
    eventually,
    reading,
)
from .test_partition_options import fields

_DATE = "2001-01-01T00:00:00Z"


@pytest.fixture
def radio(monkeypatch: pytest.MonkeyPatch, panel: Panel) -> Broker:
    """An enabled HTTPS panel, with a numeric serial and misleading panel date."""
    panel.devices[0].update(SerialNo=_SERIAL, VersionPanel=_DATE, VersionCom="backup")
    broker = Broker()
    monkeypatch.setattr(paho, "Client", broker.client)
    return broker


@pytest.fixture
def events(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Capture what an automation or the Events developer tool actually receives."""
    results: list[dict[str, Any]] = []

    @callback
    def receive(event: Event) -> None:
        results.append(dict(event.data))

    hass.bus.async_listen(EVENT_MQTT, receive)
    return results


async def _https(hass: HomeAssistant) -> ArmmeConfigEntry:
    """A decimal serial alone must not offer a transport override."""
    form = await user_flow(hass)
    assert form["step_id"] == "device"
    assert not {"force_mqtt", "mqtt_events", "mqtt_panel", "mqtt_reports"}.intersection(
        fields(form)
    )
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], {**PANEL, "partition": "2"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    return entry


async def _native(
    hass: HomeAssistant, panel: Panel, *, code: bool = False
) -> MqttEntry:
    panel.devices[0]["IsRest"] = False
    return await enroll(
        hass,
        mqtt_reports=["updates"],
        **({"panel_code": PANEL["panel_code"]} if code else {}),
    )


def _device(hass: HomeAssistant, entry: MqttEntry | ArmmeConfigEntry) -> dr.DeviceEntry:
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, _SERIAL), entry.entry_id
    )
    assert device is not None
    return device


async def test_device_firmware(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    monkeypatch: pytest.MonkeyPatch,
    events: list[dict[str, Any]],
) -> None:
    """Live ComStatus wins, survives a missing read and changes without a reload."""
    entry = await _https(hass)
    coordinator = entry.runtime_data
    assert isinstance(coordinator, ArmmeDataUpdateCoordinator)
    device = _device(hass, entry)
    assert device.sw_version == reading(hass, "com_version") == "1.2.3"
    assert reading(hass, "panel_firmware") == _DATE
    # Simulate upgrading an entry whose registry still has the old date.
    dr.async_get(hass).async_update_device(device.id, sw_version=_DATE)
    await hass.config_entries.async_reload(entry.entry_id)
    assert _device(hass, entry).sw_version == "1.2.3"
    now = monotonic() + 301
    monkeypatch.setattr(async_client, "monotonic", lambda: now)
    panel.fail["ComStatus"] = (503, {})
    active = entry.runtime_data
    await active.async_refresh()
    assert reading(hass, "com_version") == "unavailable"
    assert _device(hass, entry).sw_version == "1.2.3"
    panel.fail.clear()
    panel.com["VersionNumber"] = "v-test-2"
    await active.async_refresh()
    await hass.async_block_till_done()
    assert _device(hass, entry).sw_version == "v-test-2"
    assert entry.runtime_data is active
    assert not radio.clients and not events


@pytest.mark.parametrize(
    ("account", "capability", "expected"),
    [("v2", "older", "v2"), (None, "v3", "v3"), ("  ", None, None)],
)
async def test_device_fallback(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    account: str | None,
    capability: str | None,
    expected: str | None,
) -> None:
    """Neither a panel date nor an empty string is a communicator version."""
    panel.com = {}
    panel.devices[0]["VersionCom"] = account
    panel.fail["GetDeviceCapability"] = (
        200,
        {**panel.capability, "VersionCom": capability},
    )
    entry = await _https(hass)
    assert _device(hass, entry).sw_version == expected
    assert not radio.clients


async def test_https_fallback_follows_rediscovery(
    hass: HomeAssistant, panel: Panel, radio: Broker
) -> None:
    """A new VersionCom alone must update the shared device, without a reload."""
    panel.com = {}
    entry = await _https(hass)
    coordinator = entry.runtime_data
    assert isinstance(coordinator, ArmmeDataUpdateCoordinator)
    assert _device(hass, entry).sw_version == "backup"
    panel.devices[0]["VersionCom"] = "current-backup"
    coordinator.async_invalidate_metadata()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert _device(hass, entry).sw_version == "current-backup"
    assert coordinator is entry.runtime_data and panel.calls["Open"] == 2
    assert not radio.clients


@pytest.mark.parametrize(
    ("code", "cause", "message"),
    [
        (True, "initial_timeout", "No usable partition or zone data"),
        (False, "initial_timeout", "No usable communicator data"),
        (True, "early_disconnect", "disconnected before the first"),
        (True, "panel_refused_or_closed", "refused or closed the MQTT panel session"),
        (True, "invalid_response", "invalid MQTT response"),
    ],
)
async def test_mqtt_setup_reason(
    hass: HomeAssistant,
    radio: Broker,
    panel: Panel,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    code: bool,
    cause: str,
    message: str,
) -> None:
    """Core must explain a failed first read without access to a download."""
    if cause == "initial_timeout":

        def clock() -> float:
            return 20.0 if radio.clients and radio.clients[0].publish.called else 0.0

        monkeypatch.setattr(sdk_mqtt, "monotonic", clock)
    elif cause == "panel_refused_or_closed":
        radio.messages.put(("Panel", b'{"CON":{"STA":false,"ERR":5}}'))
    elif cause == "invalid_response":
        radio.messages.put(("Panel", b'{"CON":42}'))
    else:
        radio.messages.put(None)
    entry = await _native(hass, panel, code=code)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert events[-1]["reason"] == cause
    assert entry.error_reason_translation_domain == DOMAIN
    assert message in (entry.reason or "")
    assert message in caplog.text
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["setup_failure_reason"] == cause
    assert (CONF_MQTT_BLOCK in entry.data) is code
    if code:
        before = events.copy()
        await hass.config_entries.async_reload(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_ERROR
        assert "No panel code was sent" in (entry.reason or "")
        assert len(radio.clients) == 1 and events == before
    for private in (*USER.values(), PANEL["panel_code"], _SERIAL, "Dev/ArmMe"):
        assert private not in caplog.text


async def test_native_firmware(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """Firmware refresh must work on the genuine app path, without extra requests."""
    radio.messages.put(("Status", _STATUS))
    entry = await _native(hass, panel)
    (client,) = radio.clients
    assert _device(hass, entry).sw_version == "backup"
    panel.devices[0]["VersionCom"] = "new-backup"
    await entry.runtime_data._check_access(dt_util.utcnow())
    assert _device(hass, entry).sw_version == "new-backup"
    radio.messages.put(("Info", _INFO))
    await eventually(lambda: _device(hass, entry).sw_version == "v1")
    assert reading(hass, "gsm_firmware_version") == "v2"
    assert [e["event"] for e in events] == [
        "discovering",
        "connecting",
        "update",
        "update",
    ]
    assert all(e["config_entry_id"] == entry.entry_id for e in events)
    assert events[-1]["changed_fields"] == ["firmware_version", "gsm_firmware_version"]
    assert events[-1]["wifi_server"] is True
    before = panel.calls.copy()
    report = await async_get_device_diagnostics(hass, entry, _device(hass, entry))
    assert report["transport"] == "mqtt" and not report["panel_monitoring"]
    assert report["last_mqtt"]["snapshot_count"] == 2
    assert entry.entry_id not in json.dumps(report)
    for private in (
        *USER.values(),
        PANEL["panel_code"],
        _SERIAL,
        "98765",
        "Dev/ArmMe",
        "test-carrier",
        _DATE,
        "89000000000000000042",
        "Test panel",
        "v1",
        "v2",
    ):
        assert private not in json.dumps([report, events])
    assert panel.calls == before and client.publish.call_count == 1
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert client.disconnect.called
    assert events[-1]["event"] == "stopped"
    assert not panel.calls["Open"]


@pytest.mark.parametrize("advertised", [True, None, 0, "false"])
@pytest.mark.parametrize("legacy_listener", [True, False])
async def test_https_never_contacts_broker(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    advertised: object,
    legacy_listener: bool,
) -> None:
    """No MQTT on HTTPS or unknown routes, including an old sidecar opt-in."""
    panel.devices[0]["IsRest"] = advertised
    entry = await _https(hass)
    if legacy_listener:
        hass.config_entries.async_update_entry(
            entry,
            options={
                **entry.options,
                "mqtt_events": True,
                "mqtt_reports": ["updates", "settings"],
            },
        )
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
    assert reading(hass, "transport") == "https"
    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert not {"force_mqtt", "mqtt_events", "mqtt_reports", "mqtt_panel"}.intersection(
        fields(form)
    )
    await entry.runtime_data.async_refresh()
    assert (
        require_state(hass, entity(hass, "partition-2", "alarm_control_panel")).state
        == "disarmed"
    )
    assert panel.calls["Open"] == panel.calls["Close"] >= 2
    details = await async_get_config_entry_diagnostics(hass, entry)
    assert details["account_transport"] == (
        "https" if advertised is True else "unknown"
    )
    assert "last_mqtt" not in details
    assert not events and not radio.clients


@pytest.mark.parametrize(
    "change", ["duplicate", "disabled", "serial", "unknown", "https"]
)
async def test_revalidate_before_broker(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    change: str,
) -> None:
    """The opt-in does not outlive a changed device, ambiguous address or transport."""
    row = panel.devices[0]
    row["IsRest"] = False
    form = await user_flow(hass)
    assert form["step_id"] == "mqtt_device"
    if change == "duplicate":
        panel.devices.append(dict(row, DeviceId=43, SerialNo="98765", IsRest=True))
    elif change == "disabled":
        row["Enabled"] = False
    elif change == "serial":
        row["SerialNo"] = "1234567"
    elif change == "unknown":
        del row["IsRest"]
    else:
        row["IsRest"] = True
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        {"mqtt_reports": ["updates"], "panel_code": PANEL["panel_code"]},
    )
    await hass.async_block_till_done()
    assert result["result"].state is ConfigEntryState.SETUP_ERROR
    assert events[-1]["reason"] == "device_or_access_changed"
    assert not radio.clients and not panel.calls["Open"]


@pytest.mark.parametrize("blocked", [True, False])
@pytest.mark.parametrize("saved_pin", [True, False])
async def test_preview_restore(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    blocked: bool,
    saved_pin: bool,
) -> None:
    """Don't use either transport until the owner explicitly restores monitoring."""
    entry = await _https(hass)
    alarm = entity(hass, "partition-2", "alarm_control_panel")
    previous = _device(hass, entry)
    assert await hass.config_entries.async_unload(entry.entry_id)
    data = dict(entry.data)
    if not saved_pin:
        data.pop("panel_code")
    if blocked:
        data[CONF_MQTT_BLOCK] = True
    hass.config_entries.async_update_entry(
        entry,
        data=data,
        options={
            **entry.options,
            "force_mqtt": True,
            "mqtt_panel": saved_pin,
            "include_sim_suffix": True,
            "control_policy": "full",
        },
    )
    panel.calls.clear()
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert entry.error_reason_translation_key == "mqtt_preview"
    assert not panel.calls and not radio.clients
    opts = await hass.config_entries.options.async_init(entry.entry_id)
    assert opts["reason"] == "mqtt_preview"
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert "session_ended" in fields(form) and PANEL["panel_code"] not in repr(
        form["data_schema"]
    )
    confirm = {"password": USER["password"], "panel_code": PANEL["panel_code"]}
    retry = await flow.async_configure(form["flow_id"], confirm)
    assert retry["errors"] == {"session_ended": "confirmation_required"}
    assert not panel.calls and not radio.clients
    result = await flow.async_configure(
        form["flow_id"], {**confirm, "session_ended": True}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert not {
        "force_mqtt",
        "mqtt_panel",
        "include_sim_suffix",
        "mqtt_events",
    }.intersection(entry.options)
    assert CONF_MQTT_BLOCK not in entry.data and entry.runtime_data.read_only
    assert entry.options["control_policy"] == "monitor"
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert not radio.clients and not events
    assert _device(hass, entry).id == previous.id
    assert require_state(hass, alarm).state == "disarmed"


@pytest.mark.parametrize("change", ["credentials", "consent", "transport", "identity"])
async def test_stale_restore(
    hass: HomeAssistant, panel: Panel, radio: Broker, change: str
) -> None:
    """Do not send a PIN if the preview changes during confirmation."""
    entry = await _https(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "force_mqtt": True}
    )
    panel.calls.clear()
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    if change == "credentials":
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_MQTT_BLOCK: True}
        )
    elif change == "consent":
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "mqtt_panel": True}
        )
    elif change == "identity":
        panel.devices[0]["SerialNo"] = "54321"
    else:
        panel.devices[0]["IsRest"] = False
    result = await flow.async_configure(
        form["flow_id"],
        {
            "password": USER["password"],
            "panel_code": PANEL["panel_code"],
            "session_ended": True,
        },
    )
    if change in ("credentials", "consent"):
        assert result["reason"] == "session_changed"
    else:
        assert result["errors"] == {"base": "device_missing"}
    assert entry.options["force_mqtt"]
    assert not panel.calls["Open"] and not radio.clients
