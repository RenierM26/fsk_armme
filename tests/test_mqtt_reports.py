"""Observe only app-recognized reports from the SDK, without a live broker."""

import asyncio
from typing import Any
from unittest.mock import Mock

from paho.mqtt import client as paho
from pyfskelec import mqtt as sdk_mqtt
import pytest

from custom_components.fsk_armme.const import CONF_MQTT_REPORTS, DOMAIN
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from custom_components.fsk_armme.mqtt_trace import EVENT_MQTT, last_attempt
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import Event, HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.util import dt as dt_util

from .conftest import PANEL, USER, Panel
from .test_mqtt import (
    _INFO,
    _PST,
    _SERIAL,
    _STATUS,
    Broker,
    enroll,
    eventually,
    reading,
)

pytest_plugins = ("tests.test_mqtt",)


@pytest.fixture
def reports(hass: HomeAssistant) -> list[dict[str, Any]]:
    """Read actual HA bus events, independently of the diagnostic download."""
    events: list[dict[str, Any]] = []

    @callback
    def receive(event: Event) -> None:
        events.append(dict(event.data))

    hass.bus.async_listen(EVENT_MQTT, receive)
    return events


async def test_extra_reports(
    hass: HomeAssistant,
    panel: Panel,
    broker: Broker,
    reports: list[dict[str, Any]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Do not convert a report to a usable snapshot or leak private fields."""
    broker.messages.put(
        (
            "Settings",
            b'{"SPA":true,"SPU":false,"ATT":0,"ZNS":[{"name":"private-a"}],"PIN":"private-b"}',
        )
    )
    broker.messages.put(("Request", b'{"value":"private-c"}'))
    broker.messages.put(
        (
            "Wifi",
            b'{"SET":{"PWD":"private-d"},"INF":{"IP":"private-e"},"NSD":{"NTS":[{"SSID":"private-f"}]}}',
        )
    )
    broker.messages.put(
        ("WTT", b'{"SET":{},"CMD":{"secret":"private-g"},"other":"private-h"}')
    )
    broker.messages.put(("Settings", b'{"ATT":"private-i"}'))
    broker.messages.put(("Panel", _PST))
    broker.messages.put(("Status", _STATUS))
    entry = await enroll(
        hass, mqtt_reports=["updates", "wifi", "request", "wtt", "settings"]
    )
    assert entry.state is ConfigEntryState.LOADED
    (client,) = broker.clients
    assert [
        key.rsplit("/", 1)[1] for key, qos in client.subscribe.call_args.args[0]
    ] == [
        "Status",
        "Info",
        "Settings",
        "Wifi",
        "Request",
        "WTT",
    ]
    client.publish.assert_called_once_with(
        "Dev/ArmMe/v1/In/98765/Info", b'{"REQ":true}', qos=2, retain=False
    )
    assert [event["event"] for event in reports] == [
        "discovering",
        "connecting",
        *["diagnostic"] * 4,
        "update",
    ]
    assert [
        event["last_diagnostic"] for event in reports if event["event"] == "diagnostic"
    ] == [
        {
            "topic": "Settings",
            "settings": {
                "send_panel_account_code": True,
                "send_power_up": False,
                "auto_test_timer": 0,
                "zone_count": 1,
            },
        },
        {"topic": "Request"},
        {"topic": "Wifi", "sections": ["SET", "INF", "NSD"], "network_count": 1},
        {"topic": "WTT", "sections": ["SET", "CMD"]},
    ]
    assert all(e["snapshot_count"] == 0 for e in reports[:-1])
    assert reports[-1]["startup"] == {
        "connack_accepted": True,
        "suback_accepted": True,
        "info_request_queued": True,
        "messages_before_request": 0,
        "messages_received": 7,
        "messages_retained": 0,
        "messages_decoded": 1,
        "messages_diagnostic": 4,
        "messages_ignored": 2,
    }
    assert reports[-1]["snapshot_count"] == 1
    assert reading(hass, "active_path") == "wifi"
    broker.messages.put(("Info", _INFO))
    await eventually(lambda: reports[-1]["snapshot_count"] == 2)
    assert reports[-1]["startup"] == reports[-2]["startup"]
    assert reports[-1]["changed_fields"] == ["firmware_version", "gsm_firmware_version"]
    assert not entry.runtime_data.data.partitions
    before = entry.runtime_data.data
    broker.messages.put(("Wifi", b'{"NSD":{"NTS":[]}}'))
    await eventually(lambda: reports[-1]["diagnostic_counts"]["Wifi"] == 2)
    assert reports[-1]["last_diagnostic"] == {
        "topic": "Wifi",
        "sections": ["NSD"],
        "network_count": 0,
    }
    assert reports[-1]["snapshot_count"] == 2 and entry.runtime_data.data is before
    assert reports[-1]["config_entry_id"] == entry.entry_id
    details = await async_get_config_entry_diagnostics(hass, entry)
    assert entry.entry_id not in repr(details)
    assert details["last_mqtt"]["diagnostic_counts"] == {
        "Wifi": 2,
        "Request": 1,
        "WTT": 1,
        "Settings": 1,
    }
    for private in (
        "private-",
        *USER.values(),
        _SERIAL,
        "Dev/ArmMe",
        "89000000000000000042",
        "test-carrier",
    ):
        assert private not in repr((reports, details, caplog.text))
    assert not panel.calls["Open"] and not panel.posts
    await hass.config_entries.async_remove(entry.entry_id)
    assert last_attempt(hass, entry.entry_id) is None


@pytest.mark.parametrize("receipt", [True, False])
async def test_reports_cannot_satisfy_startup(
    hass: HomeAssistant,
    broker: Broker,
    reports: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    receipt: bool,
) -> None:
    """Distinguish silence from receiving only a diagnostic on a failed entry."""
    if receipt:
        broker.messages.put(("Request", b"{}"))

    def clock() -> float:
        if (
            broker.clients
            and broker.clients[0].publish.called
            and broker.messages.empty()
        ):
            return 20.0
        return 0.0

    monkeypatch.setattr(sdk_mqtt, "monotonic", clock)
    entry = await enroll(hass, mqtt_reports=["request"])
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert reports[-1]["reason"] == "initial_timeout"
    assert reports[-1]["snapshot_count"] == 0
    assert reports[-1]["startup"]["messages_received"] == int(receipt)
    assert reports[-1]["startup"]["messages_diagnostic"] == int(receipt)
    assert reports[-1]["startup"]["messages_decoded"] == 0
    details = await async_get_config_entry_diagnostics(hass, entry)
    assert details["last_mqtt"]["startup"] == reports[-1]["startup"]
    assert details["setup_failure_reason"] == "initial_timeout"
    assert broker.clients[0].disconnect.called


async def test_topic_scope(
    hass: HomeAssistant, panel: Panel, broker: Broker, reports: list[dict[str, Any]]
) -> None:
    """Select single topics, withhold channel totals for restricted users and stop on unload."""
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    broker.messages.put(("Status", _STATUS))
    entry = await enroll(hass, mqtt_reports=["settings"])
    assert reports[-1]["event"] == "ready"
    assert [
        path.split("/")[-1] for path, _ in broker.clients[0].subscribe.call_args.args[0]
    ] == ["Status", "Info", "Settings"]
    broker.messages.put(("Wifi", b'{"SET":{}}'))
    broker.messages.put(("Settings", b'{"ZNS":[1],"INP":[1],"OTS":[1],"CSD":false}'))
    await eventually(lambda: reports[-1]["event"] == "diagnostic")
    assert reports[-1]["diagnostic_counts"] == {"Settings": 1}
    assert reports[-1]["last_diagnostic"]["settings"] == {"suppress_dial_tone": False}
    monitor = entry.runtime_data
    assert await hass.config_entries.async_unload(entry.entry_id)
    count = len(reports)
    monitor._receive_diagnostic(sdk_mqtt.ArmMEMqttDiagnostic(topic="Settings"))
    await hass.async_block_till_done()
    assert len(reports) == count and reports[-1]["event"] == "stopped"


async def test_report_consent(
    hass: HomeAssistant, broker: Broker, reports: list[dict[str, Any]]
) -> None:
    """Default off; reconfigure without extra topics; clearing the opt-in stops events."""
    broker.messages.put(("Status", _STATUS))
    entry = await enroll(hass)
    assert not reports
    for selected in (["updates"], []):
        flow = hass.config_entries.flow
        form = await flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        assert (
            form["data_schema"] is not None
            and CONF_MQTT_REPORTS in form["data_schema"].schema
        )
        broker.next_messages.put(("Status", _STATUS))
        result = await flow.async_configure(
            form["flow_id"], {"password": USER["password"], CONF_MQTT_REPORTS: selected}
        )
        assert (
            result["type"] is FlowResultType.ABORT
            and result["reason"] == "reconfigure_successful"
        )
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.LOADED
        assert [
            path.split("/")[-1]
            for path, _ in broker.clients[-1].subscribe.call_args.args[0]
        ] == ["Status", "Info"]
        assert reports[-1]["event"] == ("update" if selected else "stopped")
    assert not broker.overlap and len(broker.clients) == 3


@pytest.mark.parametrize(
    "cause", ["subscription_refused", "connection_refused", "mqtt_stopped"]
)
async def test_broker_refusal(
    hass: HomeAssistant,
    broker: Broker,
    reports: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    cause: str,
) -> None:
    """A refused extra subscription cannot send an Info request or a PIN."""

    def client(*args: Any, **kwargs: Any) -> Mock:
        c = broker.client(*args, **kwargs)

        def reject(timeout: float) -> int:
            if cause == "mqtt_stopped":
                raise ValueError("sensitive broker response")
            c.on_connect(
                c, None, None, Mock(is_failure=cause == "connection_refused"), None
            )
            if cause == "subscription_refused":
                count = len(c.subscribe.call_args.args[0])
                c.on_subscribe(
                    c,
                    None,
                    1,
                    [Mock(is_failure=False)] * (count - 1) + [Mock(is_failure=True)],
                    None,
                )
            return 0

        c.loop.side_effect = reject
        return c

    monkeypatch.setattr(paho, "Client", client)
    entry = await enroll(hass, panel_code=PANEL["panel_code"], mqtt_reports=["wtt"])
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert reports[-1]["event"] == "failed" and reports[-1]["reason"] == cause
    assert "sensitive broker response" not in repr((reports, caplog.text))
    (c,) = broker.clients
    assert not c.publish.called and c.disconnect.called
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert len(broker.clients) == 1


async def test_change_while_waiting_for_state(
    hass: HomeAssistant, broker: Broker, reports: list[dict[str, Any]]
) -> None:
    """Consent can be withdrawn after connecting but before the first status."""
    task = hass.async_create_task(enroll(hass, mqtt_reports=["updates", "settings"]))
    await eventually(lambda: bool(broker.clients and broker.clients[0].publish.called))
    (entry,) = hass.config_entries.async_entries(DOMAIN)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_MQTT_REPORTS: []}
    )
    broker.messages.put(("Settings", b'{"ATT":10}'))
    broker.messages.put(("Status", _STATUS))
    await asyncio.wait_for(task, timeout=4)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert broker.clients[0].disconnect.called
    assert not any(r["event"] in ("diagnostic", "update", "ready") for r in reports)


async def test_scoped_changes_and_revocation(
    hass: HomeAssistant, panel: Panel, broker: Broker, reports: list[dict[str, Any]]
) -> None:
    """Only granted rows count and a changed grant stops the feed before new reports."""
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    broker.messages.put(("Panel", _PST))
    entry = await enroll(
        hass, panel_code=PANEL["panel_code"], mqtt_reports=["updates", "settings"]
    )
    assert reports[-1]["partition_count"] == 1 and reports[-1]["zone_count"] == 0
    assert reports[-1]["changed_fields"] == ["partitions"]
    assert "armed" not in repr(reports)
    monitor = entry.runtime_data
    panel.devices[0]["PartitionAccess"] = [{"Partition": 7}]
    await monitor._check_access(dt_util.utcnow())
    await eventually(lambda: broker.clients[0].disconnect.called)
    assert (
        reports[-1]["event"] == "failed" and reports[-1]["reason"] == "access_changed"
    )
    count = len(reports)
    monitor._receive_diagnostic(sdk_mqtt.ArmMEMqttDiagnostic(topic="Settings"))
    assert len(reports) == count


async def test_stale_report_reconfigure(hass: HomeAssistant, broker: Broker) -> None:
    """Reconfiguration cannot restore a subscription after options changed."""
    broker.messages.put(("Info", _INFO))
    entry = await enroll(hass, mqtt_reports=["updates", "wifi"])
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, CONF_MQTT_REPORTS: []}
    )
    result = await flow.async_configure(
        form["flow_id"], {"password": USER["password"], "mqtt_reports": ["wifi"]}
    )
    assert (
        result["reason"] == "session_changed" and not entry.options[CONF_MQTT_REPORTS]
    )
    assert len(broker.clients) == 1
