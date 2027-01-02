"""An optional second ArmME connection must be events only, never state or control."""

import asyncio
from datetime import timedelta
import json
from typing import Any
from unittest.mock import Mock

from paho.mqtt import client as paho
from pyfskelec import mqtt as sdk_mqtt
import pytest

from custom_components.fsk_armme import mqtt
from custom_components.fsk_armme.const import CONF_MQTT_LISTENER, DOMAIN
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from custom_components.fsk_armme.mqtt import listener_blocked
from custom_components.fsk_armme.mqtt_trace import last_attempt
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntryState,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from .conftest import PANEL, USER, Panel
from .test_app_transport import _https
from .test_controls import command
from .test_monitoring import configure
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

pytest_plugins = ("tests.test_app_transport",)

_PANIC = b'{"PST":[{"IND":2,"STA":512},{"IND":1,"STA":256},{"IND":7,"STA":2048}]}'


def _entities(hass: HomeAssistant, entry_id: str) -> set[str]:
    return {
        row.entity_id
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry_id)
    }


async def test_communicator_listener(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """Opt in through Configure; optional topics never opt in to a PIN or new entities."""
    entry = await _https(hass)
    before = _entities(hass, entry.entry_id)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    choice = fields(form)[CONF_MQTT_LISTENER]
    assert choice["default"] == "off"
    assert choice["selector"]["select"]["options"] == ["off", "communicator", "panel"]
    assert not radio.clients and not events
    radio.messages.put(("Status", _STATUS))
    result = await hass.config_entries.options.async_configure(
        form["flow_id"],
        {CONF_MQTT_LISTENER: "communicator", "mqtt_listener_topics": ["request"]},
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await eventually(lambda: any(e["event"] == "update" for e in events))
    (client,) = radio.clients
    assert [t.split("/")[-1] for t, _ in client.subscribe.call_args.args[0]] == [
        "Status",
        "Info",
        "Request",
    ]
    client.publish.assert_called_once_with(
        "Dev/ArmMe/v1/In/98765/Info", b'{"REQ":true}', qos=2, retain=False
    )
    radio.messages.put(("Panel", _PANIC))
    radio.messages.put(("Info", _INFO))
    radio.messages.put(("Request", b'{"private":"sample-secret"}'))
    await eventually(lambda: events[-1]["event"] == "diagnostic")
    assert events[-1]["last_diagnostic"] == {"topic": "Request"}
    assert events[-1]["advertised_transport"] == "https"
    assert events[-1]["panel_monitoring"] is False
    assert not any(e["event"] == "alarm" for e in events)
    assert reading(hass, "com_version") == "1.2.3"
    assert reading(hass, "transport") == "https"
    assert before == _entities(hass, entry.entry_id)
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["transport"] == "https" and report["mqtt_listener"] == "communicator"
    assert report["versions"]["paho_mqtt"]
    for value in (
        _SERIAL,
        USER["password"],
        PANEL["panel_code"],
        "sample-secret",
        "test-carrier",
        "Dev/ArmMe",
        "89000000000000000042",
    ):
        assert value not in json.dumps([events, report])
    await configure(hass, entry, mqtt_listener="off")
    assert client.disconnect.called and not radio.overlap
    assert entry.runtime_data.mqtt_listener is None
    assert "mqtt_listener_topics" not in entry.options


async def test_panel_events_only(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """A panic, duplicate, partial update and clear do not write the HTTPS state."""
    entry = await _https(hass)
    before = _entities(hass, entry.entry_id)
    radio.messages.put(("Panel", _PST))
    await configure(
        hass, entry, mqtt_listener="panel", control_policy="full", read_only=False
    )
    await eventually(lambda: any(e["event"] == "update" for e in events))
    assert events[-1]["partition_count"] == 1 and not events[-1]["zone_count"]
    assert not any(e["event"] == "alarm" for e in events)
    (client,) = radio.clients
    assert json.loads(client.publish.call_args_list[0].args[1]) == {
        "CON": {"ACT": True, "PIN": PANEL["panel_code"]}
    }
    assert client.publish.call_count == 3
    primary = entity(hass, "partition-2", "alarm_control_panel")
    assert primary is not None
    snapshot = entry.runtime_data.data
    polls = panel.calls.copy()
    for payload in (_PANIC, _PANIC, b'{"PST":[{"IND":7,"STA":0}]}'):
        radio.messages.put(("Panel", payload))
    radio.messages.put(("Status", _STATUS))
    await eventually(lambda: any(e.get("wifi_server") for e in events))
    expected = {
        "config_entry_id": entry.entry_id,
        "event": "alarm",
        "partition": 2,
        "initial": False,
        "active": True,
        "causes": ["panic"],
    }
    assert [e for e in events if e["event"] == "alarm"] == [expected]
    assert entry.runtime_data.data is snapshot and entry.runtime_data.device.is_rest
    assert _entities(hass, entry.entry_id) == before
    assert reading(hass, "partition-2", "alarm_control_panel") == "disarmed"
    assert panel.calls == polls
    assert "panic" not in json.dumps(
        await async_get_config_entry_diagnostics(hass, entry)
    )
    await command(hass, primary, "alarm_arm_away")
    assert reading(hass, "partition-2", "alarm_control_panel") == "armed_away"
    assert client.publish.call_count == 3
    radio.messages.put(("Panel", _PST))
    await eventually(lambda: events[-1].get("active") is False)
    assert events[-1] == {**expected, "active": False, "causes": []}
    assert reading(hass, "partition-2", "alarm_control_panel") == "armed_away"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert client.disconnect.called and not listener_blocked(hass, entry.entry_id)


async def test_panel_lost(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """First active observation is marked, loss neither clears it nor replays a PIN."""
    entry = await _https(hass)
    radio.messages.put(("Panel", _PANIC))
    await configure(hass, entry, mqtt_listener="panel")
    await eventually(lambda: any(e["event"] == "alarm" for e in events))
    assert events[-1]["initial"] is True
    poller = entry.runtime_data
    data = entry.data
    radio.messages.put(None)
    await eventually(lambda: events[-1]["event"] == "disconnected")
    assert listener_blocked(hass, entry.entry_id)
    assert [e["active"] for e in events if e["event"] == "alarm"] == [True]
    assert entry.data is data and entry.runtime_data is poller
    await poller.async_refresh()
    assert poller.last_update_success
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.mqtt_listener is None and len(radio.clients) == 1
    assert reading(hass, "partition-2", "alarm_control_panel") == "disarmed"
    await configure(hass, entry, mqtt_listener="off")
    assert not listener_blocked(hass, entry.entry_id)
    radio.next_messages.put(("Panel", _PST))
    await configure(hass, entry, mqtt_listener="panel")
    await eventually(
        lambda: len(radio.clients) == 2 and events[-1]["event"] == "update"
    )
    assert not radio.overlap
    assert panel.calls["Open"] == panel.calls["Close"]
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("mode", ["panel", "communicator"])
async def test_silent_broker(
    hass: HomeAssistant,
    radio: Broker,
    events: list[dict[str, Any]],
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A subscribed listener waits beyond the old cutoff for the first real event."""
    entry = await _https(hass)
    monkeypatch.setattr(sdk_mqtt, "monotonic", lambda: 0.0)
    await asyncio.wait_for(
        configure(hass, entry, mqtt_listener=mode, mqtt_listener_topics=["request"]), 4
    )
    await eventually(lambda: bool(radio.clients and radio.clients[0].publish.called))
    assert entry.state == ConfigEntryState.LOADED
    await eventually(lambda: events[-1]["event"] in ("subscribed", "failed"))
    assert events[-1]["event"] == "subscribed"
    assert events[-1]["startup"]["suback_accepted"]
    assert events[-1]["snapshot_count"] == 0
    initial = entry.runtime_data.data
    monkeypatch.setattr(sdk_mqtt, "monotonic", lambda: 60.0)
    radio.messages.put(("Request", b"{}"))
    await eventually(lambda: events[-1]["event"] == "diagnostic")
    assert events[-1]["snapshot_count"] == 0
    radio.messages.put(("Panel", _PANIC) if mode == "panel" else ("Status", _STATUS))
    await eventually(lambda: any(e["event"] == "update" for e in events))
    if mode == "panel":
        await eventually(lambda: events[-1]["event"] == "alarm")
        assert events[-1]["active"] and events[-1]["initial"]
    else:
        assert events[-1]["wifi_connected"] is True
    assert entry.runtime_data.data is initial
    assert not listener_blocked(hass, entry.entry_id)
    assert not radio.clients[0].disconnect.called
    assert entry.runtime_data.last_update_success
    assert reading(hass, "transport") == "https"
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert radio.clients[0].disconnect.called


@pytest.mark.parametrize("mode", ["panel", "communicator"])
async def test_broker_without_suback(
    hass: HomeAssistant,
    radio: Broker,
    events: list[dict[str, Any]],
    mode: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A missing SUBACK still times out without queuing Info or a panel code."""
    entry = await _https(hass)
    now = 0.0
    monkeypatch.setattr(sdk_mqtt, "monotonic", lambda: now)

    def silent(*args: Any, **kwargs: Any) -> Mock:
        client = radio.client(*args, **kwargs)

        def handshake(timeout: float) -> int:
            nonlocal now
            client.on_connect(client, None, None, Mock(is_failure=False), None)
            now = 20.0
            return paho.MQTT_ERR_SUCCESS

        client.loop.side_effect = handshake
        return client

    monkeypatch.setattr(paho, "Client", silent)
    await configure(hass, entry, mqtt_listener=mode)
    await eventually(lambda: bool(events and events[-1]["event"] == "failed"))
    assert not any(e["event"] == "subscribed" for e in events)
    assert events[-1]["reason"] == "initial_timeout"
    assert events[-1]["startup"]["connack_accepted"]
    assert not events[-1]["startup"]["suback_accepted"]
    assert listener_blocked(hass, entry.entry_id) is (mode == "panel")
    assert radio.clients[0].disconnect.called and not radio.clients[0].publish.called
    assert entry.runtime_data.last_update_success
    assert reading(hass, "transport") == "https"
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_revoked_before_first_event(
    hass: HomeAssistant,
    radio: Broker,
    panel: Panel,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The access timer must run even when the broker never sends a snapshot."""
    monkeypatch.setattr(mqtt, "_ACCESS_INTERVAL", timedelta(seconds=0.15))
    entry = await _https(hass)
    await configure(hass, entry, mqtt_listener="panel")
    await eventually(lambda: bool(events and events[-1]["event"] == "subscribed"))
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    await eventually(lambda: radio.clients[0].disconnect.called)
    assert events[-1]["event"] == "failed" and events[-1]["snapshot_count"] == 0
    assert listener_blocked(hass, entry.entry_id)
    assert entry.runtime_data.last_update_success
    assert len(radio.clients) == 1 and radio.clients[0].publish.call_count == 3
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("change", ["options", "credentials", "disable"])
async def test_waiting_listener_stops(
    hass: HomeAssistant, radio: Broker, events: list[dict[str, Any]], change: str
) -> None:
    """A silent broker must not keep a worker or repeat the PIN after consent changes."""
    entry = await _https(hass)
    await configure(hass, entry, mqtt_listener="panel")
    await eventually(lambda: bool(radio.clients and radio.clients[0].publish.called))
    client = radio.clients[0]
    if change == "disable":
        await asyncio.wait_for(configure(hass, entry, mqtt_listener="off"), 4)
    elif change == "options":
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, CONF_MQTT_LISTENER: "off"}
        )
    else:
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, "password": "changed"}
        )
    await eventually(lambda: client.disconnect.called)
    await hass.async_block_till_done()
    assert entry.state == ConfigEntryState.LOADED
    assert events[-1]["event"] == "stopped"
    assert not listener_blocked(hass, entry.entry_id)
    assert not any(e["event"] in ("update", "alarm") for e in events)
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("source", [SOURCE_REAUTH, SOURCE_RECONFIGURE])
async def test_replace_credentials(
    hass: HomeAssistant, radio: Broker, events: list[dict[str, Any]], source: str
) -> None:
    """Re-entering HTTPS credentials is not consent to also send them to WSS."""
    entry = await _https(hass)
    radio.messages.put(("Panel", _PST))
    await configure(hass, entry, mqtt_listener="panel", mqtt_listener_topics=["wifi"])
    await eventually(lambda: any(e["event"] == "update" for e in events))
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": source, "entry_id": entry.entry_id}
    )
    result = await flow.async_configure(
        form["flow_id"],
        {"password": USER["password"], "panel_code": PANEL["panel_code"]},
    )
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] in ("reauth_successful", "reconfigure_successful")
    await hass.async_block_till_done()
    assert entry.state == ConfigEntryState.LOADED
    assert entry.options[CONF_MQTT_LISTENER] == "off"
    assert "mqtt_listener_topics" not in entry.options
    assert len(radio.clients) == 1 and radio.clients[0].disconnect.called


async def test_ambiguous_broker_address(
    hass: HomeAssistant, radio: Broker, panel: Panel, events: list[dict[str, Any]]
) -> None:
    """A cross-transport serial collision prevents sending any broker credentials."""
    entry = await _https(hass)
    panel.devices.append(
        dict(panel.devices[0], DeviceId=43, IsRest=False, SerialNo="98765")
    )
    await configure(hass, entry, mqtt_listener="panel")
    await eventually(lambda: bool(events and events[-1]["event"] == "failed"))
    assert events[-1]["reason"] == "device_or_access_changed"
    assert not radio.clients and not listener_blocked(hass, entry.entry_id)
    assert entry.runtime_data.last_update_success


async def test_unknown_route(
    hass: HomeAssistant, radio: Broker, panel: Panel, events: list[dict[str, Any]]
) -> None:
    """An unclassified device cannot enroll even with a decimal serial."""
    del panel.devices[0]["IsRest"]
    entry = await _https(hass)
    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert CONF_MQTT_LISTENER not in fields(form)
    assert not radio.clients and not events


async def test_listener_grants(
    hass: HomeAssistant, radio: Broker, panel: Panel, events: list[dict[str, Any]]
) -> None:
    """Do not publish out-of-scope alarm flags or monitor after access changes."""
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    entry = await _https(hass)
    radio.messages.put(("Panel", _PANIC))
    await configure(hass, entry, mqtt_listener="panel")
    await eventually(lambda: any(e["event"] == "alarm" for e in events))
    assert [e["partition"] for e in events if e["event"] == "alarm"] == [2]
    listener = entry.runtime_data.mqtt_listener
    assert listener is not None
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    await listener._check_access(dt_util.utcnow())
    await eventually(lambda: radio.clients[0].disconnect.called)
    assert events[-1]["event"] == "failed"
    assert listener_blocked(hass, entry.entry_id)
    assert entry.runtime_data.last_update_success
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_https_command_observes_grant_change(
    hass: HomeAssistant, panel: Panel, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """React to the HTTPS grant change without waiting for the next broker access check."""
    entry = await _https(hass)
    radio.messages.put(("Panel", _PANIC))
    await configure(
        hass,
        entry,
        automatic_discovery=True,
        mqtt_listener="panel",
        control_policy="full",
        read_only=False,
    )
    await eventually(lambda: len([e for e in events if e["event"] == "alarm"]) >= 2)
    assert {e["partition"] for e in events if e["event"] == "alarm"} == {1, 2}
    poller = entry.runtime_data
    primary = entity(hass, "partition-2", "alarm_control_panel")
    assert primary is not None
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await command(hass, primary, "alarm_arm_away")
    await eventually(lambda: radio.clients[0].disconnect.called)
    assert entry.runtime_data is poller and poller.last_update_success
    assert reading(hass, "partition-2", "alarm_control_panel") == "armed_away"
    assert events[-1]["event"] == "failed"
    assert listener_blocked(hass, entry.entry_id)
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_listener_consent_stale_form(hass: HomeAssistant, radio: Broker) -> None:
    """An old options form cannot send newly changed credentials to a broker."""
    entry = await _https(hass)
    opts = hass.config_entries.options
    form = await opts.async_init(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "panel_code": "987654"}
    )
    result = await opts.async_configure(form["flow_id"], {CONF_MQTT_LISTENER: "panel"})
    assert (
        result["type"] == FlowResultType.ABORT and result["reason"] == "options_changed"
    )
    assert CONF_MQTT_LISTENER not in entry.options
    assert not radio.clients


_ACK = b'{"CON":{"STA":true,"ERR":0,"PIN":"private-pin"}}'


@pytest.mark.parametrize("ack", [True, False])
async def test_panel_connection_report(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    ack: bool,
) -> None:
    """A successful CON is not a reading or a prerequisite for authorized alarms."""
    entry = await _https(hass)
    await configure(hass, entry, mqtt_listener="panel")
    await eventually(lambda: bool(events and events[-1]["event"] == "subscribed"))
    subscribed = events[-1]
    before = entry.runtime_data.data
    calls = panel.calls.copy()
    assert (
        subscribed["live"]["connack_accepted"] and subscribed["live"]["suback_accepted"]
    )
    assert subscribed["live"]["panel_request_queued"]
    assert subscribed["live"]["panel_connection_report"] == "unconfirmed"
    assert subscribed["live"]["messages_received"] == 0
    if ack:
        radio.messages.put(("Panel", _ACK))
        await eventually(lambda: events[-1]["event"] == "panel_acknowledged")
    attempt = (await async_get_config_entry_diagnostics(hass, entry))["last_mqtt"]
    assert attempt["event"] == ("panel_acknowledged" if ack else "subscribed")
    assert attempt["live"]["panel_connection_report"] == (
        "positive" if ack else "unconfirmed"
    )
    assert (
        attempt["live"]["messages_received"]
        == attempt["live"]["panel_acknowledgements"]
        == int(ack)
    )
    assert attempt["live"]["messages_ignored"] == 0
    assert attempt["startup"]["messages_received"] == 0
    assert attempt["snapshot_count"] == 0 and attempt["last_snapshot_at"] is None
    assert "partition_count" not in attempt
    assert not any(e["event"] in ("update", "alarm") for e in events)
    radio.messages.put(("Panel", _PANIC))
    await eventually(lambda: events[-1]["event"] == "alarm")
    assert events[-1]["partition"] == 2 and events[-1]["initial"]
    assert events[-2]["live"]["messages_received"] == 1 + int(ack)
    assert events[-2]["live"]["panel_acknowledgements"] == int(ack)
    assert events[-2]["partition_count"] == 1
    # Subsequent duplicates and ignored frames update the download, not the bus.
    count = len(events)
    radio.messages.put(("Panel", _PANIC))
    radio.messages.put(("Panel", b"private-body"))
    await eventually(
        lambda: (
            (last_attempt(hass, entry.entry_id) or {}).get("live", {})
            != events[-2]["live"]
        )
    )

    def complete() -> bool:
        live = (last_attempt(hass, entry.entry_id) or {}).get("live")
        return isinstance(live, dict) and live.get("messages_ignored") == 2

    await eventually(complete)
    final = (await async_get_config_entry_diagnostics(hass, entry))["last_mqtt"]
    assert final["event"] == "update" and final["live"]["messages_received"] == 3 + int(
        ack
    )
    assert final["snapshot_count"] == 1 and final["live"]["messages_decoded"] == 1
    assert final["startup"] == events[-2]["startup"]
    assert subscribed["live"]["messages_received"] == 0
    assert len(events) == count
    assert entry.runtime_data.data is before and calls == panel.calls
    assert reading(hass, "partition-2", "alarm_control_panel") == "disarmed"
    assert radio.clients[0].publish.call_count == 3
    for private in ("private-pin", "private-body", "Dev/ArmMe", _SERIAL):
        assert private not in json.dumps([events, final])
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_panel_ack_with_alarm_and_later_refusal(
    hass: HomeAssistant, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """Mixed reports have one received message and no duplicate alert or PIN retry."""
    entry = await _https(hass)
    await configure(
        hass, entry, mqtt_listener="panel", mqtt_listener_filter="multi_level"
    )
    radio.messages.put(
        ("Panel", b'{"CON":{"STA":true,"ERR":0},"PST":[{"IND":2,"STA":512}]}')
    )
    await eventually(lambda: bool(events and events[-1]["event"] == "alarm"))
    assert [e["event"] for e in events[-3:]] == [
        "panel_acknowledged",
        "update",
        "alarm",
    ]
    assert events[-2]["live"]["messages_received"] == 1
    assert events[-2]["live"]["messages_ack_only"] == 0
    assert events[-2]["live"]["messages_ignored"] == 0
    radio.messages.put(
        ("Panel", b'{"CON":{"STA":false,"ERR":5,"why":"not-for-output"}}')
    )
    await eventually(lambda: events[-1]["event"] == "failed")
    final = (await async_get_config_entry_diagnostics(hass, entry))["last_mqtt"]
    assert final["reason"] == "panel_refused_or_closed"
    assert final["live"]["panel_connection_report"] == "refused_or_closed"
    assert final["live"]["messages_received"] == 2
    assert final["live"]["panel_acknowledgements"] == 1
    assert "not-for-output" not in repr((events, final))
    assert (
        listener_blocked(hass, entry.entry_id)
        and entry.runtime_data.last_update_success
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert len(radio.clients) == 1 and radio.clients[0].publish.call_count == 3
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize(
    ("scope", "expected"),
    [
        ("exact", ["Status", "Info", "Settings"]),
        ("single_level", ["+"]),
        ("multi_level", ["#"]),
    ],
)
async def test_listener_scope_and_settings_read(
    hass: HomeAssistant,
    radio: Broker,
    events: list[dict[str, Any]],
    panel: Panel,
    scope: str,
    expected: list[str],
) -> None:
    """Request once; a wildcard cannot enable Panel or unselected diagnostics."""
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    entry = await _https(hass)
    opts = hass.config_entries.options
    form = await opts.async_init(entry.entry_id)
    assert fields(form)["mqtt_listener_filter"]["default"] == "exact"
    assert fields(form)["mqtt_listener_request_settings"]["default"] is False
    result = await opts.async_configure(
        form["flow_id"],
        {
            "mqtt_listener": "communicator",
            "mqtt_listener_filter": scope,
            "mqtt_listener_request_settings": True,
        },
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    await eventually(lambda: bool(events and events[-1]["event"] == "subscribed"))
    (client,) = radio.clients
    client.subscribe.assert_called_once_with(
        [(f"Dev/ArmMe/v1/Out/98765/{name}", 0) for name in expected]
    )
    assert [call.args for call in client.publish.call_args_list] == [
        (f"Dev/ArmMe/v1/In/98765/{name}", b'{"REQ":true}')
        for name in ("Info", "Settings")
    ]
    assert events[-1]["live"]["settings_request_queued"]
    assert not events[-1]["live"]["panel_request_queued"]
    assert events[-1]["live"]["panel_connection_report"] == "not_requested"
    for item in (
        ("Panel", _ACK),
        ("Panel", _PANIC),
        ("Unknown/Panel", _PANIC),
        ("Request", b"{}"),
        ("Wifi", b'{"SET":{"PWD":"private-pwd"}}'),
    ):
        radio.messages.put(item)
    radio.messages.put(
        ("Settings", b'{"ATT":8,"INP":[1],"ZNS":[7],"secret":"private-value"}')
    )
    await eventually(lambda: events[-1]["event"] == "diagnostic")
    assert events[-1]["last_diagnostic"] == {
        "topic": "Settings",
        "settings": {"auto_test_timer": 8},
    }
    assert events[-1]["live"]["messages_ignored"] == 5
    assert events[-1]["live"]["messages_diagnostic"] == 1
    assert events[-1]["live"]["panel_acknowledgements"] == 0
    assert not any(
        e["event"] in ("panel_acknowledged", "alarm", "update") for e in events
    )
    assert "private-" not in repr(events)
    assert client.publish.call_count == 2
    await configure(hass, entry, mqtt_listener="off")
    assert not any(k.startswith("mqtt_listener_") for k in entry.options)
    await configure(
        hass, entry, mqtt_listener="communicator", mqtt_listener_topics=["settings"]
    )
    await eventually(
        lambda: len(radio.clients) == 2 and events[-1]["event"] == "subscribed"
    )
    second = radio.clients[-1]
    second.publish.assert_called_once_with(
        "Dev/ArmMe/v1/In/98765/Info", b'{"REQ":true}', qos=2, retain=False
    )
    assert not events[-1]["live"]["settings_request_queued"]
    assert events[-1]["live"]["messages_received"] == 0 and not radio.overlap
    assert await hass.config_entries.async_unload(entry.entry_id)


@pytest.mark.parametrize("denied", ["connection", "subscription"])
async def test_listener_refusal_milestones(
    hass: HomeAssistant,
    radio: Broker,
    events: list[dict[str, Any]],
    denied: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rejecting a wildcard before publication never attempts a narrower retry."""
    entry = await _https(hass)

    def reject(*args: Any, **kwargs: Any) -> Mock:
        client = radio.client(*args, **kwargs)

        def handshake(timeout: float) -> int:
            client.on_connect(
                client, None, None, Mock(is_failure=denied == "connection"), None
            )
            if denied == "subscription":
                client.on_subscribe(client, None, 1, [Mock(is_failure=True)], None)
            return 0

        client.loop.side_effect = handshake
        return client

    monkeypatch.setattr(paho, "Client", reject)
    await configure(
        hass,
        entry,
        mqtt_listener="panel",
        mqtt_listener_filter="multi_level",
        mqtt_listener_request_settings=True,
    )
    await eventually(lambda: bool(events and events[-1]["event"] == "failed"))
    last = (await async_get_config_entry_diagnostics(hass, entry))["last_mqtt"]
    assert last["reason"] == f"{denied}_refused"
    assert last["live"]["connack_accepted"] is (denied == "subscription")
    assert (
        not last["live"]["suback_accepted"]
        and not last["live"]["settings_request_queued"]
    )
    assert last["live"]["panel_connection_report"] == "not_sent"
    assert len(radio.clients) == 1 and not radio.clients[0].publish.called
    assert radio.clients[0].subscribe.call_count == int(denied == "subscription")
    assert entry.runtime_data.last_update_success
    assert await hass.config_entries.async_unload(entry.entry_id)
