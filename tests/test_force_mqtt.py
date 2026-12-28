"""Exercise Force MQTT, the registry and sanitized events through real HA flows."""

import asyncio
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
from custom_components.fsk_armme.mqtt import MqttCoordinator, MqttEntry
from custom_components.fsk_armme.mqtt_trace import EVENT_MQTT, last_attempt
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from homeassistant.util import dt as dt_util

from .conftest import PANEL, USER, Panel, require_state
from .test_config_flow import user_flow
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
