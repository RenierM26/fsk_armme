"""Exercise Force MQTT, the registry and sanitized events through real HA flows."""

import asyncio
import json
from time import monotonic
from typing import Any
from unittest.mock import Mock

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
from custom_components.fsk_armme.mqtt import MqttCoordinator, MqttEntry
from custom_components.fsk_armme.mqtt_trace import EVENT_MQTT, last_attempt
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .conftest import PANEL, USER, Panel, require_state
from .test_config_flow import user_flow
from .test_controls import GARAGE, command
from .test_mqtt import (
    _INFO,
    _PST,
    _SERIAL,
    _STATUS,
    Broker,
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


async def _setup(
    hass: HomeAssistant, *, force: bool = True, code: bool = False
) -> MqttEntry | ArmmeConfigEntry:
    form = await user_flow(hass)
    assert form["step_id"] == "device"
    assert fields(form)["force_mqtt"]["default"] is False
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        {
            "device_id": "42",
            "partition": "2",
            "force_mqtt": force,
            **({"panel_code": PANEL["panel_code"]} if code else {}),
        },
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    entry: MqttEntry | ArmmeConfigEntry = result["result"]
    return entry


def _device(hass: HomeAssistant, entry: MqttEntry | ArmmeConfigEntry) -> dr.DeviceEntry:
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, _SERIAL), entry.entry_id
    )
    assert device is not None
    return device


async def _switch(hass: HomeAssistant, entry_id: str, **values: bool) -> None:
    options = hass.config_entries.options
    form = await options.async_init(entry_id)
    if form["step_id"] == "init":
        assert fields(form)["force_mqtt"]["default"] is False
        form = await options.async_configure(form["flow_id"], {"force_mqtt": True})
        assert fields(form)["mqtt_panel"]["default"] is False
    assert form["step_id"] == "force_mqtt"
    result = await options.async_configure(form["flow_id"], values)
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()


async def test_device_firmware(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    monkeypatch: pytest.MonkeyPatch,
    events: list[dict[str, Any]],
) -> None:
    """Live ComStatus wins, survives a missing read and changes without a reload."""
    entry = await _setup(hass, force=False, code=True)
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
    entry = await _setup(hass, force=False, code=True)
    assert _device(hass, entry).sw_version == expected
    assert not radio.clients


async def test_switch_and_restore(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """Default to PIN-free monitoring, drain the old transport and retain entity IDs."""
    entry = await _setup(hass, force=False, code=True)
    previous = _device(hass, entry)
    original = dict(entry.options)
    alarm = entity(hass, "partition-2", "alarm_control_panel")
    posts = panel.posts.copy()
    radio.messages.put(("Status", _STATUS))
    await _switch(hass, entry.entry_id)
    assert isinstance(entry.runtime_data, MqttCoordinator)
    assert entry.runtime_data.device.is_rest is True
    assert reading(hass, "transport") == "mqtt"
    assert require_state(hass, alarm).state == "unavailable"
    assert panel.posts == posts
    (client,) = radio.clients
    assert len(client.subscribe.call_args.args[0]) == 2
    assert client.publish.call_count == 1
    assert client.publish.call_args.args[1] == b'{"REQ":true}'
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
    assert report["force_mqtt"] and not report["panel_monitoring"]
    assert report["last_forced_mqtt"]["snapshot_count"] == 2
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
    await _switch(hass, entry.entry_id, force_mqtt=False)
    assert client.disconnect.called
    assert events[-1]["event"] == "stopped"
    assert _device(hass, entry).id == previous.id
    assert reading(hass, "transport") == "https"
    assert require_state(hass, alarm).state == "disarmed"
    assert all(entry.options[key] == value for key, value in original.items())
    assert "force_mqtt" not in entry.options
    assert panel.calls["Open"] == panel.calls["Close"] == 2


async def test_timeout(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    monkeypatch: pytest.MonkeyPatch,
    events: list[dict[str, Any]],
) -> None:
    """Let the real SDK time out after requesting Info; setup errors have no runtime."""
    entry = await _setup(hass, force=False, code=True)

    def clock() -> float:
        return 20.0 if radio.clients and radio.clients[0].publish.called else 0.0

    monkeypatch.setattr(sdk_mqtt, "monotonic", clock)
    await _switch(hass, entry.entry_id)
    assert entry.state == ConfigEntryState.SETUP_ERROR
    assert len(radio.clients) == 1 and radio.clients[0].disconnect.called
    assert [e["event"] for e in events] == ["discovering", "connecting", "failed"]
    report = await async_get_config_entry_diagnostics(hass, entry)
    attempt = report["last_forced_mqtt"]
    assert report["transport"] == "mqtt" and report["force_mqtt"]
    assert not report["panel_monitoring"] and not report["session_blocked"]
    assert attempt["reason"] == events[-1]["reason"] == "initial_timeout"
    assert attempt["snapshot_count"] == 0 and attempt["last_snapshot_at"] is None
    assert panel.calls["Open"] == 1
    await _switch(hass, entry.entry_id, force_mqtt=False)
    assert reading(hass, "transport") == "https"
    assert (await async_get_config_entry_diagnostics(hass, entry))[
        "last_forced_mqtt"
    ] == attempt
    await hass.config_entries.async_remove(entry.entry_id)
    assert not last_attempt(hass, entry.entry_id)


async def test_explicit_panel_consent(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """Only the separately selected panel mode uses the saved PIN; scope events too."""
    entry = await _setup(hass, force=False, code=True)
    radio.messages.put(("Panel", _PST))
    await _switch(hass, entry.entry_id, mqtt_panel=True)
    assert reading(hass, "partition-2", "alarm_control_panel") == "disarmed"
    assert entity(hass, "partition-7", "alarm_control_panel") is None
    assert (
        require_state(
            hass, entity(hass, "partition-2", "alarm_control_panel")
        ).attributes["supported_features"]
        == 0
    )
    assert radio.clients[0].publish.call_count == 3
    assert events[-1]["panel_monitoring"]
    assert events[-1]["changed_fields"] == ["partitions"]
    assert events[-1]["partition_count"] == 1 and not events[-1]["zone_count"]
    assert "armed" not in json.dumps(events)
    radio.messages.put(("Panel", b'{"PST":[{"IND":7,"STA":0}]}'))
    radio.messages.put(("Panel", b'{"CON":{"STA":false,"ERR":5}}'))
    await eventually(lambda: CONF_MQTT_BLOCK in entry.data)
    assert events[-1]["snapshot_count"] == 1
    assert events[-1]["reason"] == "panel_refused_or_closed"
    await hass.config_entries.async_reload(entry.entry_id)
    assert (await async_get_config_entry_diagnostics(hass, entry))["last_forced_mqtt"][
        "reason"
    ] == "panel_refused_or_closed"
    await _switch(hass, entry.entry_id, force_mqtt=False)
    assert entry.state == ConfigEntryState.SETUP_ERROR
    assert len(radio.clients) == 1 and panel.calls["Open"] == 1
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await flow.async_configure(
        form["flow_id"], {"password": "new-example", "panel_code": "0987"}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert reading(hass, "transport") == "https"
    assert panel.calls["Open"] == 2 and CONF_MQTT_BLOCK not in entry.data


@pytest.mark.parametrize("code", [False, True])
async def test_force_enrollment(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    code: bool,
) -> None:
    """A new forced enrollment never uses HTTPS panel operations or alarm commands."""
    panel.devices[0]["PartitionAccess"] = []
    radio.messages.put(("Panel", _PST) if code else ("Info", _INFO))
    entry = await _setup(hass, code=code)
    assert isinstance(entry.runtime_data, MqttCoordinator)
    assert entry.runtime_data.panel_monitoring is code
    assert events[-1]["zone_count"] == int(code)
    assert events[-1]["partition_count"] == 2 * int(code)
    assert ("panel_code" in entry.data) is code
    assert not panel.posts
    radio.messages.put(None)
    await eventually(lambda: events[-1]["event"] == "disconnected")
    assert (CONF_MQTT_BLOCK in entry.data) is code
    assert not panel.posts


@pytest.mark.parametrize(
    "change", ["duplicate", "disabled", "serial", "access", "unknown", "mqtt"]
)
async def test_force_revalidates_device(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    change: str,
) -> None:
    """The override is not permission to follow a different panel or ambiguous topic."""
    entry = await _setup(hass, force=False, code=True)
    row = panel.devices[0]
    if change == "duplicate":
        panel.devices.append(dict(row, DeviceId=43, SerialNo="98765", IsRest=False))
    elif change == "disabled":
        row["Enabled"] = False
    elif change == "serial":
        row["SerialNo"] = "1234567"
    elif change == "access":
        row["PartitionAccess"] = [{"Partition": 1}]
    elif change == "unknown":
        del row["IsRest"]
    else:
        row["IsRest"] = False
    await _switch(hass, entry.entry_id, mqtt_panel=True)
    assert entry.state == ConfigEntryState.SETUP_ERROR
    assert events[-1]["reason"] == "device_or_access_changed"
    assert not radio.clients and panel.calls["Open"] == 1


async def test_force_reconfigure(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """Reconfigure after a rejection can explicitly drop the PIN for the next attempt."""
    radio.messages.put(("Panel", b'{"CON":{"STA":false}}'))
    entry = await _setup(hass, code=True)
    assert entry.data[CONF_MQTT_BLOCK]
    assert events[-1]["reason"] == "panel_refused_or_closed"
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    radio.next_messages.put(("Info", _INFO))
    result = await flow.async_configure(form["flow_id"], {"password": "new-example"})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert reading(hass, "com_version") == "v1"
    assert "panel_code" not in entry.data and not entry.options["mqtt_panel"]
    assert not radio.overlap and radio.clients[1].publish.call_count == 1
    assert events[-1]["snapshot_count"] == 1
    assert not panel.posts
    await _switch(hass, entry.entry_id, force_mqtt=False)
    assert not panel.posts and len(radio.clients) == 2
    assert entry.state == ConfigEntryState.SETUP_ERROR
    assert (
        hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]["context"][
            "source"
        ]
        == "reauth"
    )


async def test_force_rechecks_assignments(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """A periodic access denial stops monitoring and does not publish further data."""
    radio.messages.put(("Panel", _PST))
    entry = await _setup(hass, code=True)
    monitor = entry.runtime_data
    assert isinstance(monitor, MqttCoordinator)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await monitor._check_access(dt_util.utcnow())
    await eventually(lambda: radio.clients[0].disconnect.called)
    assert events[-1]["event"] == "failed" and events[-1]["reason"] == "access_changed"
    assert entry.data[CONF_MQTT_BLOCK] and not panel.posts
    assert reading(hass, "partition-2", "alarm_control_panel") == "unavailable"


@pytest.mark.parametrize("cause", ["guard", "new_pin", "option"])
async def test_stale_consent(
    hass: HomeAssistant, panel: Panel, radio: Broker, cause: str
) -> None:
    """Consent may not outlive its credentials, a new incident or an options edit."""
    entry = await _setup(hass, force=False, code=True)
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    confirm = await options.async_configure(form["flow_id"], {"force_mqtt": True})
    assert confirm["step_id"] == "force_mqtt"
    if cause == "option":
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "read_only": True}
        )
    else:
        change = (
            {"panel_code": "12345"}
            if cause == "new_pin"
            else {"session_unconfirmed": True}
        )
        hass.config_entries.async_update_entry(entry, data={**entry.data, **change})
    result = await options.async_configure(form["flow_id"], {"mqtt_panel": True})
    assert result["reason"] == "options_changed"
    assert not radio.clients and panel.calls["Open"] == 1


@pytest.mark.parametrize("cause", ["open_rejected", "session_unconfirmed"])
async def test_force_does_not_skip_guard(
    hass: HomeAssistant, radio: Broker, panel: Panel, cause: str
) -> None:
    """Reject the switch before requesting account or broker credentials."""
    entry = await _setup(hass, force=False, code=True)
    hass.config_entries.async_update_entry(entry, data={**entry.data, cause: True})
    before = panel.calls.copy()
    form = await hass.config_entries.options.async_init(entry.entry_id)
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"force_mqtt": True}
    )
    assert result["reason"] == "session_blocked"
    assert not radio.clients and before == panel.calls


async def test_early_disconnect(
    hass: HomeAssistant, radio: Broker, panel: Panel, events: list[dict[str, Any]]
) -> None:
    """Do not classify a socket loss as a silent timeout, a successful update or a retry."""
    radio.messages.put(None)
    entry = await _setup(hass)
    assert events[-1]["reason"] == "early_disconnect"
    assert entry.state == ConfigEntryState.SETUP_ERROR
    assert len(radio.clients) == 1 and not panel.posts
    assert (await async_get_config_entry_diagnostics(hass, entry))["last_forced_mqtt"][
        "snapshot_count"
    ] == 0


async def test_force_loss_while_restoring_https(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """Wait for terminal cleanup before deciding whether HTTPS may use the code."""
    radio.messages.put(("Panel", _PST))
    entry = await _setup(hass, code=True)
    runtime = entry.runtime_data
    assert isinstance(runtime, MqttCoordinator)
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    disconnecting = asyncio.Event()

    def disconnect() -> None:
        hass.loop.call_soon_threadsafe(disconnecting.set)
        if not runtime._stop.wait(5):
            raise TimeoutError

    radio.clients[0].disconnect.side_effect = disconnect
    radio.messages.put(None)
    await asyncio.wait_for(disconnecting.wait(), timeout=3)
    result = await options.async_configure(form["flow_id"], {"force_mqtt": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.data[CONF_MQTT_BLOCK] and entry.state == ConfigEntryState.SETUP_ERROR
    assert events[-1]["event"] == "disconnected"
    await hass.config_entries.async_reload(entry.entry_id)
    assert not panel.posts and len(radio.clients) == 1


async def test_https_fallback_follows_rediscovery(
    hass: HomeAssistant, panel: Panel, radio: Broker
) -> None:
    """A new VersionCom alone must update the shared device, without a reload."""
    panel.com = {}
    entry = await _setup(hass, force=False, code=True)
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


async def test_no_broker_after_change_during_login(
    hass: HomeAssistant, radio: Broker, panel: Panel, events: list[dict[str, Any]]
) -> None:
    """A mid-discovery options change must stop before broker login or PIN use."""
    entry = await _setup(hass, force=False, code=True)
    panel.pause = "list"
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    form = await options.async_configure(form["flow_id"], {"force_mqtt": True})
    result = await options.async_configure(form["flow_id"], {"mqtt_panel": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await asyncio.wait_for(panel.started.wait(), timeout=3)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "mqtt_panel": False}
    )
    panel.resume.set()
    await hass.async_block_till_done()
    assert not radio.clients and panel.calls["Open"] == 1
    assert events[-1]["event"] == "failed"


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
    entry = await _setup(hass, code=code)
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


async def _hybrid(hass: HomeAssistant, **kwargs: Any) -> ArmmeConfigEntry:
    """Enroll an HTTPS panel with an auxiliary event feed through Core."""
    form = await user_flow(hass)
    assert fields(form)["mqtt_events"]["default"] is False
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"],
        {**PANEL, "partition": "2", "mqtt_events": True, **kwargs},
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert isinstance(entry.runtime_data, ArmmeDataUpdateCoordinator)
    return entry


async def test_hybrid_events(
    hass: HomeAssistant,
    radio: Broker,
    panel: Panel,
    events: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A late broker response must not block HA, overwrite HTTPS, or open a session."""
    async with asyncio.timeout(4):
        entry = await _hybrid(hass)
    runtime = entry.runtime_data
    await eventually(lambda: bool(radio.clients and radio.clients[0].publish.called))
    assert reading(hass, "transport") == "https"
    assert require_state(hass, GARAGE).state == "disarmed"
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert [e["event"] for e in events] == ["discovering", "connecting"]
    (client,) = radio.clients
    assert all(e["events_only"] and not e["panel_monitoring"] for e in events)
    assert {row[0].split("/")[-1] for row in client.subscribe.call_args.args[0]} == {
        "Status",
        "Info",
    }
    assert client.publish.call_args.args[1] == b'{"REQ":true}'
    panel.partitions[1]["AwayArmed"] = True
    await runtime.async_refresh()
    assert require_state(hass, GARAGE).state == "armed_away"
    radio.messages.put(("Panel", _PST))
    radio.messages.put(("Status", _STATUS))
    radio.messages.put(("Info", _INFO))
    await eventually(lambda: events[-1]["snapshot_count"] == 2)
    assert events[-1]["changed_fields"] == ["firmware_version", "gsm_firmware_version"]
    assert events[-1]["wifi_server"] is True
    assert events[-1]["partition_count"] == events[-1]["zone_count"] == 0
    assert require_state(hass, GARAGE).state == "armed_away"
    assert _device(hass, entry).sw_version == reading(hass, "com_version") == "1.2.3"
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    radio.messages.put(None)
    await eventually(lambda: events[-1]["event"] == "disconnected")
    assert events[-1]["reason"] == "mqtt_disconnected"
    assert entry.runtime_data is runtime and CONF_MQTT_BLOCK not in entry.data
    await command(hass, GARAGE, "alarm_disarm")
    assert require_state(hass, GARAGE).state == "disarmed"
    assert client.publish.call_count == panel.calls["Disarm"] == 1
    assert not runtime.incident.attributes()
    before = panel.calls.copy()
    report = await async_get_device_diagnostics(hass, entry, _device(hass, entry))
    assert report["transport"] == "https" and report["mqtt_events_only"]
    assert report["connection_status"] == "monitoring"
    assert report["versions"]["paho_mqtt"]
    assert report["last_forced_mqtt"]["reason"] == "mqtt_disconnected"
    assert report["poll_health"]["consecutive_failures"] == 0
    assert panel.calls == before and len(radio.clients) == 1
    for private in (
        *USER.values(),
        PANEL["panel_code"],
        _SERIAL,
        "Dev/ArmMe",
        "test-carrier",
        "89000000000000000042",
        "armed_away",
    ):
        assert private not in json.dumps([report, events])
        assert private not in caplog.text


@pytest.mark.parametrize(
    "cause",
    [
        "initial_timeout",
        "early_disconnect",
        "connection_refused",
        "subscription_refused",
        "mqtt_stopped",
    ],
)
async def test_hybrid_failure(
    hass: HomeAssistant,
    radio: Broker,
    panel: Panel,
    events: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
) -> None:
    """A failed first MQTT read must not take the loaded HTTPS panel down."""
    if cause == "initial_timeout":

        def clock() -> float:
            return 20.0 if radio.clients and radio.clients[0].publish.called else 0.0

        monkeypatch.setattr(sdk_mqtt, "monotonic", clock)
    elif cause == "early_disconnect":
        radio.messages.put(None)
    else:

        def client(*args: Any, **kwargs: Any) -> Mock:
            c = radio.client(*args, **kwargs)

            def reject(timeout: float) -> int:
                if cause == "mqtt_stopped":
                    raise ValueError("sensitive broker response")
                c.on_connect(
                    c, None, None, Mock(is_failure=cause == "connection_refused"), None
                )
                if cause == "subscription_refused":
                    c.on_subscribe(c, None, 1, [Mock(is_failure=True)] * 2, None)
                return 0

            c.loop.side_effect = reject
            return c

        monkeypatch.setattr(paho, "Client", client)

    entry = await _hybrid(hass, read_only=True)
    await eventually(lambda: bool(events and events[-1]["event"] == "failed"))
    assert events[-1]["reason"] == cause
    assert cause in caplog.text and "sensitive broker response" not in caplog.text
    assert len(radio.clients) == 1 and radio.clients[0].disconnect.called
    assert entry.state == ConfigEntryState.LOADED and entry.reason is None
    assert CONF_MQTT_BLOCK not in entry.data
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["transport"] == "https" and report["read_only"]
    assert report["last_forced_mqtt"]["reason"] == cause
    assert report["last_forced_mqtt"]["snapshot_count"] == 0
    assert "setup_failure_reason" not in report
    assert require_state(hass, GARAGE).attributes["supported_features"] == 0
    panel.partitions[1]["AwayArmed"] = True
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "armed_away"
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert len(radio.clients) == 1
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def test_hybrid_options(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """Opt in and out through Configure, even while awaiting a first reading."""
    entry = await _setup(hass, force=False, code=True)
    identity = _device(hass, entry).id
    opts = hass.config_entries.options
    form = await opts.async_init(entry.entry_id)
    assert not fields(form)["mqtt_events"]["default"]
    logins = panel.calls["Token"]
    result = await opts.async_configure(
        form["flow_id"], {"mqtt_events": True, "update_interval": "77"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    await eventually(lambda: bool(radio.clients and radio.clients[0].publish.called))
    assert panel.calls["Token"] == logins + 1
    assert entry.state is ConfigEntryState.LOADED
    assert reading(hass, "transport") == "https"
    assert (await async_get_config_entry_diagnostics(hass, entry))["poll_seconds"] == 77
    form = await opts.async_init(entry.entry_id)
    assert fields(form)["mqtt_events"]["default"]
    result = await opts.async_configure(form["flow_id"], {"mqtt_events": False})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert len(radio.clients) == 1 and radio.clients[0].disconnect.called
    assert events[-1]["event"] == "stopped"
    assert _device(hass, entry).id == identity
    assert require_state(hass, GARAGE).state == "disarmed"
    assert entry.options["update_interval"] == 77 and not entry.options.get(
        "mqtt_events"
    )
    assert panel.calls["Open"] == panel.calls["Close"] == 3


async def test_hybrid_access(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """An ambiguous serial must stop only the event feed, not trigger a PIN replay."""
    radio.messages.put(("Status", _STATUS))
    entry = await _hybrid(hass)
    await eventually(lambda: bool(events and events[-1]["event"] == "update"))
    feed = entry.runtime_data.mqtt_events
    assert feed is not None
    panel.devices.append(dict(panel.devices[0], DeviceId=43, SerialNo="98765"))
    await feed._check_access(dt_util.utcnow())
    await eventually(lambda: radio.clients[0].disconnect.called)
    assert events[-1]["reason"] == "device_missing"
    assert entry.state is ConfigEntryState.LOADED and CONF_MQTT_BLOCK not in entry.data
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert require_state(hass, GARAGE).state == "disarmed"


async def test_hybrid_after_blocked_setup(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """The old PIN is not a fallback from a failed MQTT-only panel session."""
    radio.messages.put(("Panel", b'{"CON":{"STA":false}}'))
    entry = await _setup(hass, code=True)
    assert entry.state is ConfigEntryState.SETUP_ERROR and entry.data[CONF_MQTT_BLOCK]
    await _switch(hass, entry.entry_id, force_mqtt=False, mqtt_events=True)
    assert entry.state is ConfigEntryState.SETUP_ERROR and entry.data[CONF_MQTT_BLOCK]
    assert "No panel code was sent" in (entry.reason or "")
    assert not panel.posts and len(radio.clients) == 1
    assert events[-1]["reason"] == "panel_refused_or_closed"
    assert "mqtt_panel" not in entry.options
    radio.next_messages.put(("Info", _INFO))
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await flow.async_configure(
        form["flow_id"], {"password": "new-example", "panel_code": "0987"}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    await eventually(lambda: events[-1]["event"] == "update")
    assert reading(hass, "transport") == "https"
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert [body["PanelCode"] for name, body in panel.posts if name == "Open"] == [
        "0987"
    ]
    assert not radio.overlap and len(radio.clients) == 2
    assert radio.clients[-1].publish.call_count == 1
    assert events[-1]["events_only"] and not events[-1]["panel_monitoring"]


async def test_hybrid_requires_https_code(
    hass: HomeAssistant, panel: Panel, radio: Broker
) -> None:
    """Selecting both modes or omitting the HTTPS PIN cannot open either transport."""
    form = await user_flow(hass)
    flow = hass.config_entries.flow
    values = {"device_id": "42", "partition": "2", "mqtt_events": True}
    result = await flow.async_configure(form["flow_id"], values)
    assert result["errors"] == {"panel_code": "invalid_code"}
    result = await flow.async_configure(
        form["flow_id"],
        {**values, "force_mqtt": True, "panel_code": PANEL["panel_code"]},
    )
    assert result["errors"] == {"base": "mqtt_conflict"}
    assert not panel.posts and not radio.clients


@pytest.mark.parametrize("changed", ["credentials", "options", "both_modes"])
async def test_hybrid_consent(
    hass: HomeAssistant, panel: Panel, radio: Broker, changed: str
) -> None:
    """Do not allow a saved form to silently send different credentials to WSS."""
    entry = await _setup(hass, force=False, code=True)
    opts = hass.config_entries.options
    form = await opts.async_init(entry.entry_id)
    if changed == "options":
        flow = hass.config_entries.flow
        update = await flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "mqtt_events": True}
        )
        result = await flow.async_configure(
            update["flow_id"], {"password": "example-new", "panel_code": "9999"}
        )
        assert result["reason"] == "session_changed"
        assert entry.data["password"] == USER["password"]
    else:
        if changed == "credentials":
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "password": "example-new"}
            )
        result = await opts.async_configure(
            form["flow_id"],
            {"mqtt_events": True, "force_mqtt": changed == "both_modes"},
        )
        assert result["reason"] == (
            "mqtt_conflict" if changed == "both_modes" else "options_changed"
        )
    assert not radio.clients and panel.calls["Open"] == 1


async def test_hybrid_unload_during_discovery(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unloaded listener must not bind its credentials to a later entry."""
    discover = async_client.AsyncArmMEClient.list_devices
    waiting = asyncio.Event()
    released = asyncio.Event()

    async def pause(client: async_client.AsyncArmMEClient) -> list[Any]:
        if panel.calls["Close"]:
            waiting.set()
            await released.wait()
        return await discover(client)

    monkeypatch.setattr(async_client.AsyncArmMEClient, "list_devices", pause)
    entry = await _hybrid(hass)
    await asyncio.wait_for(waiting.wait(), timeout=3)
    assert events[-1]["event"] == "discovering"
    try:
        await asyncio.wait_for(
            hass.config_entries.async_unload(entry.entry_id), timeout=3
        )
    finally:
        released.set()
    await hass.async_block_till_done()
    assert [e["event"] for e in events] == ["discovering", "stopped"]
    assert not radio.clients and panel.calls["Open"] == 1
