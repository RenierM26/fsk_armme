"""MQTT lifecycle boundaries between broker reports, HTTPS and Home Assistant."""

import asyncio
import json
import time
from typing import Any
from unittest.mock import Mock

from paho.mqtt import client as paho
import pytest

from custom_components.fsk_armme import mqtt, mqtt_trace
from custom_components.fsk_armme.const import (
    CONF_DEVICE_SERIAL,
    CONF_MQTT_BLOCK,
    DOMAIN,
)
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from custom_components.fsk_armme.mqtt import listener_blocked
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .conftest import PANEL, USER, Panel
from .test_account_auth import expire_access
from .test_app_transport import _https
from .test_monitoring import configure
from .test_mqtt import _INFO, _PST, _STATUS, Broker, enroll, eventually, reading

pytest_plugins = ("tests.test_mqtt", "tests.test_app_transport")

_DENIED = b'{"PST":[{"IND":7,"STA":512}],"ZST":[{"IND":1,"STA":1}]}'
_ACK = b'{"CON":{"STA":true,"ERR":0}}'


def pin_count(radio: Broker) -> int:
    """Count actual panel sign-ins, not status or Info requests."""
    return sum(
        "CON" in json.loads(call.args[1])
        for client in radio.clients
        for call in client.publish.call_args_list
    )


@pytest.mark.parametrize("reply", ["silent", "radio", "ack", "partition"])
async def test_rename_reload(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    reply: str,
) -> None:
    """An automatic HTTPS label reload must not repeat an unanswered initial PIN."""
    entry = await _https(hass)
    await configure(hass, entry, mqtt_listener="panel")
    await eventually(lambda: any(e["event"] == "subscribed" for e in events))
    if reply == "radio":
        radio.messages.put(("Status", _STATUS))
        await eventually(lambda: any(e.get("wifi_server") for e in events))
    elif reply == "ack":
        radio.messages.put(("Panel", _ACK))
        await eventually(
            lambda: any(e["event"] == "panel_acknowledged" for e in events)
        )
    elif reply == "partition":
        radio.messages.put(("Panel", _PST))
        await eventually(lambda: any(e.get("partition_count") for e in events))
    assert pin_count(radio) == 1
    poller = entry.runtime_data
    panel.devices[0]["Name"] = "New panel name"
    poller.async_invalidate_metadata()
    await poller.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data is not poller and entry.runtime_data.last_update_success
    assert radio.clients[0].disconnect.called
    if reply in ("ack", "partition"):
        await eventually(lambda: pin_count(radio) == 2)
        assert not listener_blocked(hass, entry.entry_id)
        return
    assert listener_blocked(hass, entry.entry_id)
    assert entry.runtime_data.mqtt_listener is None
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert pin_count(radio) == len(radio.clients) == 1
    assert not radio.overlap and panel.calls["Open"] == panel.calls["Close"]
    await configure(hass, entry, mqtt_listener="off")
    assert not listener_blocked(hass, entry.entry_id)


@pytest.mark.parametrize("updates", [True, False])
async def test_native_waits_for_assigned_partition(
    hass: HomeAssistant,
    panel: Panel,
    broker: Broker,
    events: list[dict[str, Any]],
    updates: bool,
) -> None:
    """A denied row and unmappable zone are not a state, even with radio traffic."""
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    broker.messages.put(("Panel", _DENIED))
    broker.messages.put(("Status", _STATUS))
    broker.messages.put(("Settings", b'{"ATT":5}'))
    pending = asyncio.create_task(
        enroll(
            hass,
            panel_code=PANEL["panel_code"],
            mqtt_reports=["settings", "updates"] if updates else ["settings"],
        )
    )
    try:
        await eventually(lambda: any(e["event"] == "diagnostic" for e in events))
        before = list(events)
        (entry,) = hass.config_entries.async_entries(DOMAIN)
        state = entry.state
    finally:
        broker.messages.put(("Panel", _PST))
        loaded = await asyncio.wait_for(pending, 4)
    assert not any(e["event"] in ("ready", "update") for e in before)
    assert state == ConfigEntryState.SETUP_IN_PROGRESS
    assert before[-1]["snapshot_count"] == 0
    assert loaded.state == ConfigEntryState.LOADED
    assert list(loaded.runtime_data.data.partitions) == [2]
    assert events[-1]["event"] == ("update" if updates else "ready")
    assert (
        events[-1]["snapshot_count"] == 1
        and events[-1]["startup"]["messages_decoded"] == 1
    )
    assert reading(hass, "partition-2", "alarm_control_panel") == "disarmed"


async def test_listener_waits_for_authorized_data(
    hass: HomeAssistant, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """The optional listener stays subscribed; a later allowed alarm is initial."""
    entry = await _https(hass)
    radio.messages.put(("Panel", _DENIED))
    radio.messages.put(("Settings", b'{"ATT":5}'))
    await configure(
        hass, entry, mqtt_listener="panel", mqtt_listener_topics=["settings"]
    )
    await eventually(lambda: any(e["event"] == "diagnostic" for e in events))
    assert not any(e["event"] in ("update", "alarm", "ready") for e in events)
    assert events[-1]["snapshot_count"] == 0
    radio.messages.put(("Panel", b'{"PST":[{"IND":2,"STA":512}]}'))
    await eventually(lambda: events[-1]["event"] == "alarm")
    assert events[-1]["partition"] == 2 and events[-1]["initial"]
    assert [e["snapshot_count"] for e in events if e["event"] == "update"] == [1]


@pytest.mark.parametrize("scope", ["primary", "extra", "automatic"])
async def test_listener_alarm_scope(
    hass: HomeAssistant, radio: Broker, events: list[dict[str, Any]], scope: str
) -> None:
    """Manual scope follows selected partitions, not all bulk HTTPS entities."""
    entry = await _https(hass)
    await configure(
        hass,
        entry,
        mqtt_listener="panel",
        automatic_discovery=scope == "automatic",
        extra_partitions=["1"] if scope == "extra" else [],
    )
    radio.messages.put(
        (
            "Panel",
            b'{"PST":[{"IND":1,"STA":512},{"IND":2,"STA":512},{"IND":7,"STA":512}]}',
        )
    )
    radio.messages.put(("Status", _STATUS))
    await eventually(lambda: any(e.get("wifi_server") for e in events))
    assert reading(hass, "partition-1", "alarm_control_panel") == "disarmed"
    alarms = {e["partition"] for e in events if e["event"] == "alarm"}
    assert alarms == ({2} if scope == "primary" else {1, 2})


@pytest.mark.parametrize("native", [False, True])
async def test_form_survives_refresh(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    native: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Rotate via the running SDK while a real Configure or Reconfigure form is open."""
    if native:
        panel.devices[0].update(IsRest=False, PartitionAccess=[])
        radio.messages.put(("Info", _INFO))
        broker_entry = await enroll(hass)
        form = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": broker_entry.entry_id},
        )
    else:
        https = await _https(hass)
        form = await hass.config_entries.options.async_init(https.entry_id)
    expire_access(monkeypatch)
    panel.fail["Token"] = (
        200,
        {
            "access_token": "fresh",
            "refresh_token": "rotated",
            "refresh_token_expires_in": 86400,
        },
    )
    if native:
        await broker_entry.runtime_data._check_access(dt_util.utcnow())
        assert broker_entry.data["refresh_token"] == "rotated"
        panel.fail.clear()
        radio.next_messages.put(("Info", _INFO))
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"],
            {"password": USER["password"], "mqtt_reports": ["settings"]},
        )
        assert result["reason"] == "reconfigure_successful"
        await hass.async_block_till_done()
        assert broker_entry.options["mqtt_reports"] == ["settings"]
    else:
        await https.runtime_data.async_refresh()
        assert https.data["refresh_token"] == "rotated"
        panel.fail.clear()
        result = await hass.config_entries.options.async_configure(
            form["flow_id"], {"mqtt_listener": "communicator"}
        )
        assert result["type"] == "create_entry"
        await hass.async_block_till_done()
        await eventually(
            lambda: bool(radio.clients and radio.clients[0].publish.called)
        )
        assert pin_count(radio) == 0


async def test_quiet_firmware_update(
    hass: HomeAssistant,
    broker: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep a Settings-only download current without emitting or rewriting bus events."""
    broker.messages.put(("Status", _STATUS))
    entry = await enroll(hass, mqtt_reports=["settings"])
    assert events[-1]["event"] == "ready"
    broker.messages.put(("Settings", b'{"ATT":1}'))
    await eventually(lambda: events[-1]["event"] == "diagnostic")
    before = json.dumps(events)
    now = "2026-12-29T09:10:00+00:00"
    monkeypatch.setattr(mqtt_trace, "_now", lambda: now)
    broker.messages.put(("Info", _INFO))
    await eventually(lambda: reading(hass, "com_version") == "v1")
    latest = (await async_get_config_entry_diagnostics(hass, entry))["last_mqtt"]
    assert latest["snapshot_count"] == 2
    assert latest["last_snapshot_at"] == latest["updated_at"] == now
    assert latest["event"] == "diagnostic" and latest["diagnostic_counts"] == {
        "Settings": 1
    }
    assert json.dumps(events) == before


@pytest.mark.parametrize("reports", [[], ["settings"]])
async def test_denied_only_deadline(
    hass: HomeAssistant,
    panel: Panel,
    broker: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    reports: list[str],
) -> None:
    """A first raw snapshot must not defeat the native startup timeout or PIN guard."""
    monkeypatch.setattr(mqtt, "_INITIAL_TIMEOUT", 0.4)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    broker.messages.put(("Panel", _DENIED))
    broker.messages.put(("Info", _INFO))
    broker.messages.put(("Panel", b'{"PST":[{"IND":7,"STA":0}]}'))
    async with asyncio.timeout(4):
        entry = await enroll(hass, panel_code=PANEL["panel_code"], mqtt_reports=reports)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data[CONF_MQTT_BLOCK] and broker.clients[0].disconnect.called
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["setup_failure_reason"] == "initial_timeout"
    assert not any(e["event"] in ("ready", "update", "alarm") for e in events)
    if reports:
        assert events[-1]["reason"] == "initial_timeout"
        assert events[-1]["snapshot_count"] == 0
        assert events[-1]["startup"]["messages_decoded"] == 1
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert len(broker.clients) == pin_count(broker) == 1


@pytest.mark.parametrize("native", [True, False])
async def test_rotation_during_form_lookup(
    hass: HomeAssistant, panel: Panel, radio: Broker, native: bool
) -> None:
    """A rotation can also arrive after submission while the form fetches metadata."""
    if native:
        panel.devices[0].update(IsRest=False, PartitionAccess=[])
        radio.messages.put(("Status", _STATUS))
        broker_entry = await enroll(hass)
        auth = broker_entry.runtime_data.auth
        flow = hass.config_entries.flow
        form = await flow.async_init(
            DOMAIN,
            context={"source": SOURCE_RECONFIGURE, "entry_id": broker_entry.entry_id},
        )
        radio.next_messages.put(("Status", _STATUS))
        submit = flow.async_configure(
            form["flow_id"],
            {"password": USER["password"], "mqtt_reports": ["settings"]},
        )
    else:
        https = await _https(hass)
        auth = https.runtime_data.auth
        options = hass.config_entries.options
        form = await options.async_init(https.entry_id)
        submit = options.async_configure(
            form["flow_id"], {"partition": "1", "mqtt_listener": "communicator"}
        )
    panel.pause = "list"
    async with asyncio.timeout(5):
        pending = asyncio.create_task(submit)
        try:
            await panel.started.wait()
            panel.fail["Token"] = (
                200,
                {
                    "access_token": "new",
                    "refresh_token": "new-grant",
                    "refresh_token_expires_in": 7200,
                },
            )
            with auth.track():
                await auth.client.refresh()
            assert auth.entry.data["refresh_token"] == "new-grant"
        finally:
            panel.fail.clear()
            panel.resume.set()
        result = await pending
    await hass.async_block_till_done()
    if native:
        assert result["reason"] == "reconfigure_successful"
    else:
        assert result["type"] == "create_entry"
        assert https.options["partition"] == 1
    assert pin_count(radio) == 0


@pytest.mark.parametrize(
    ("key", "replacement"),
    [
        ("password", "different"),
        ("panel_code", "9999"),
        (CONF_DEVICE_SERIAL, "99999"),
        (CONF_MQTT_BLOCK, True),
    ],
)
async def test_stale_native_form(
    hass: HomeAssistant, broker: Broker, panel: Panel, key: str, replacement: str | bool
) -> None:
    """Only the refresh pair is exempt, including when several fields changed."""
    broker.messages.put(("Status", _STATUS))
    entry = await enroll(hass)
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    panel.calls.clear()
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, key: replacement, "refresh_token": "rotated"}
    )
    result = await flow.async_configure(form["flow_id"], {"password": USER["password"]})
    assert result["reason"] == "session_changed"
    assert entry.data[key] == replacement and not panel.calls["Token"]
    assert len(broker.clients) == 1 and pin_count(broker) == 0


@pytest.mark.parametrize("order", ["direct", "filtered", "late"])
async def test_native_post_connect_budget(
    hass: HomeAssistant,
    panel: Panel,
    broker: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    order: str,
) -> None:
    """Connection time is free; waiting for an unauthorized row is not."""
    monkeypatch.setattr(mqtt, "_INITIAL_TIMEOUT", 1.0)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]

    def client(*args: Any, **kwargs: Any) -> Mock:
        c = broker.client(*args, **kwargs)

        def connect(*_args: Any, **_kwargs: Any) -> int:
            if order != "late":
                time.sleep(0.65)  # Only the broker worker blocks.
            return paho.MQTT_ERR_SUCCESS

        c.connect.side_effect = connect
        return c

    monkeypatch.setattr(paho, "Client", client)
    pending = asyncio.create_task(
        enroll(hass, panel_code=PANEL["panel_code"], mqtt_reports=["updates"])
    )
    try:
        await eventually(lambda: pin_count(broker) == 1)
        if order == "late":
            await asyncio.sleep(0.65)
        if order != "direct":
            broker.messages.put(("Panel", _DENIED))
        await asyncio.sleep(0.65)
    finally:
        broker.messages.put(("Panel", _PST))
        entry = await asyncio.wait_for(pending, 4)
    assert pin_count(broker) == len(broker.clients) == 1
    assert "initial_deadline" not in repr(events)
    if order == "late":
        assert entry.state is ConfigEntryState.SETUP_ERROR
        assert entry.data[CONF_MQTT_BLOCK]
        assert events[-1]["reason"] == "initial_timeout"
        assert events[-1]["snapshot_count"] == 0
        return
    assert entry.state is ConfigEntryState.LOADED
    assert not entry.data.get(CONF_MQTT_BLOCK)
    assert list(entry.runtime_data.data.partitions) == [2]
    assert events[-1]["event"] == "update"
    assert events[-1]["snapshot_count"] == 1


@pytest.mark.parametrize("reports", [["updates"], ["settings"]])
async def test_native_private_readiness(
    hass: HomeAssistant,
    broker: Broker,
    events: list[dict[str, Any]],
    reports: list[str],
) -> None:
    """An opted-in suffix can start the feed without identifying the reading."""
    broker.messages.put(("Info", b'{"ICC":"89000000000000006783"}'))
    entry = await enroll(hass, include_sim_suffix=True, mqtt_reports=reports)
    assert entry.state is ConfigEntryState.LOADED
    assert reading(hass, "sim_last_four") == "••••6783"
    diag = await async_get_config_entry_diagnostics(hass, entry)
    ready = diag["last_mqtt"]
    assert ready["event"] == "ready" and ready["snapshot_count"] == 1
    assert ready["last_snapshot_at"] and ready["startup"]["messages_decoded"] == 1
    assert [e["event"] for e in events if e["event"] in ("update", "ready")] == [
        "ready"
    ]
    assert events[-1] == {"config_entry_id": entry.entry_id, **ready}
    for private in (
        "changed_fields",
        "reported_fields",
        "sim_last_four",
        "ICC",
        "6783",
    ):
        assert private not in repr(ready)

    # A later private change must neither publish an event nor advance the
    # public counter. A public reading must still be reported normally.
    before = list(events)
    broker.messages.put(("Info", b'{"ICC":"89000000000000004321"}'))
    await eventually(lambda: reading(hass, "sim_last_four") == "••••4321")
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert events == before and diag["last_mqtt"] == ready
    broker.messages.put(("Info", b'{"FWV":"v3"}'))
    await eventually(
        lambda: entry.runtime_data.data.communicator.firmware_version == "v3"
    )
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["last_mqtt"]["snapshot_count"] == 2
    if "updates" in reports:
        assert events[-1]["changed_fields"] == ["firmware_version"]
    else:
        assert events == before
    assert "4321" not in repr(diag["last_mqtt"])


@pytest.mark.parametrize("reports", [[], ["updates"], ["settings"]])
async def test_native_sim_only_clear(
    hass: HomeAssistant,
    broker: Broker,
    events: list[dict[str, Any]],
    reports: list[str],
) -> None:
    """Clearing the last private value clears the sensor, not the connection."""
    broker.messages.put(("Info", b'{"ICC":"89000000000000006783"}'))
    entry = await enroll(hass, include_sim_suffix=True, mqtt_reports=reports)
    assert entry.state is ConfigEntryState.LOADED
    assert reading(hass, "sim_last_four") == "••••6783"
    before = list(events)
    diag = await async_get_config_entry_diagnostics(hass, entry)
    summary = diag.get("last_mqtt")

    broker.messages.put(("Info", b'{"ICC":null}'))
    await eventually(lambda: reading(hass, "sim_last_four") == "unavailable")
    assert entry.runtime_data.data.communicator.sim_last_four is None
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.last_update_success
    assert events == before
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag.get("last_mqtt") == summary

    broker.messages.put(("Info", b'{"ICC":"89000000000000004321"}'))
    await eventually(lambda: reading(hass, "sim_last_four") == "••••4321")
    assert len(broker.clients) == 1 and not broker.clients[0].disconnect.called
    assert events == before
