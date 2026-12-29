"""Regress the SDK 0.5 boundaries with real watchers and a simulated broker."""

from copy import deepcopy
from threading import Event
from typing import Any
from unittest.mock import patch

from pyfskelec import (
    ArmMERequestError,
    MqttFailureReason,
    MqttRequestError,
    mqtt as sdk_mqtt,
)
from pyfskelec.async_client import AsyncArmMEClient
import pytest

from custom_components.fsk_armme import mqtt
from custom_components.fsk_armme.const import CONF_MQTT_BLOCK
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from custom_components.fsk_armme.mqtt import listener_blocked
from custom_components.fsk_armme.mqtt_trace import failure_code, last_attempt
from homeassistant.core import HomeAssistant

from .conftest import PANEL, Panel

# The Wi-Fi simulator also exports a "radio" fixture. Bind the MQTT one
# locally so full-suite collection cannot substitute the recovery clock.
from .test_app_transport import _https, _native, radio as radio
from .test_automatic_recovery import RecoveryClock
from .test_monitoring import configure
from .test_mqtt import _PST, _STATUS, Broker, enroll, eventually
from .test_mqtt_lifecycle import _ACK, _DENIED, pin_count
from .test_panel_zones import _panel
from .test_pr22_regressions import _recover

pytest_plugins = (
    "tests.test_mqtt",
    "tests.test_app_transport",
    "tests.test_session_expiry",
)


@pytest.mark.parametrize("native", [True, False])
@pytest.mark.parametrize("reply", ["radio", "ack", "duplicate", "hidden"])
async def test_reload_during_renewal(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    native: bool,
    reply: str,
) -> None:
    """Only a panel reply after renewal can clear the guard on a clean reload."""
    now = 0.0
    monkeypatch.setattr(sdk_mqtt, "monotonic", lambda: now)
    radio.messages.put(("Panel", _ACK))
    radio.messages.put(("Panel", _PST))
    if native:
        panel.devices[0].update(IsRest=False, PartitionAccess=[{"Partition": 2}])
        monitor = await enroll(
            hass, panel_code=PANEL["panel_code"], mqtt_reports=["settings", "updates"]
        )
        entry_id = monitor.entry_id
    else:
        entry = await _https(hass)
        await configure(
            hass, entry, mqtt_listener="panel", mqtt_listener_topics=["settings"]
        )
        entry_id = entry.entry_id
    await eventually(lambda: any(e.get("partition_count") == 1 for e in events))
    assert pin_count(radio) == 1
    now = 170.0
    await eventually(lambda: pin_count(radio) == 2)
    if reply != "radio":
        radio.messages.put(
            ("Panel", {"ack": _ACK, "duplicate": _PST, "hidden": _DENIED}[reply])
        )
    # A communicator delta still contains cached partitions. It is not a reply.
    radio.messages.put(("Status", _STATUS))
    radio.messages.put(("Settings", b'{"ATT":5}'))
    await eventually(lambda: events[-1]["event"] == "diagnostic")
    latest = last_attempt(hass, entry_id)
    assert latest is not None
    assert await hass.config_entries.async_unload(entry_id)
    pending = reply == "radio"
    saved = hass.config_entries.async_get_entry(entry_id)
    assert saved is not None
    assert bool(saved.data.get(CONF_MQTT_BLOCK)) is (native and pending)
    assert listener_blocked(hass, entry_id) is (not native and pending)
    assert len(radio.clients) == 1 and pin_count(radio) == 2
    assert latest["snapshot_count"] == 2
    live = latest["live"]
    assert isinstance(live, dict)
    assert live["panel_request_pending"] is pending
    assert live["panel_request_answered"] is not pending
    assert live["panel_replies"] == 2 + int(not pending)
    assert live["messages_decoded"] == 2
    if pending:
        radio.next_messages.put(("Panel", _PST))
        assert await hass.config_entries.async_setup(entry_id) is not native
        await hass.async_block_till_done()
        assert pin_count(radio) == 2 and len(radio.clients) == 1


@pytest.mark.parametrize("native", [True, False], ids=["native", "listener"])
@pytest.mark.parametrize(
    ("reply", "change"),
    [(False, None), (True, None), (True, "opt_out"), (True, "credentials")],
    ids=["queued", "answered", "opted-out", "credentials-replaced"],
)
async def test_progress_during_unload(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    native: bool,
    reply: bool,
    change: str | None,
) -> None:
    """Only unchanged consent permits late renewal progress in the stopped report."""
    now = 0.0
    monkeypatch.setattr(sdk_mqtt, "monotonic", lambda: now)
    radio.messages.put(("Panel", _PST))
    if native:
        monitor = await _native(hass, panel, code=True)
        worker = monitor.runtime_data
    else:
        entry = await _https(hass)
        await configure(hass, entry, mqtt_listener="panel")
        assert entry.runtime_data.mqtt_listener is not None
        worker = entry.runtime_data.mqtt_listener
    await eventually(lambda: events[-1]["event"] == "update")
    entry_id = worker.entry.entry_id
    (client,) = radio.clients
    on_message = client.on_message
    paused = Event()

    # Hold the broker call, not the HA loop. The real SDK reports progress
    # only when publish returns or when Paho delivers the acknowledgement.
    def finish_during_drain(*args: Any, **kwargs: Any) -> Any:
        paused.set()
        if not worker._stop.wait(5):
            raise TimeoutError
        if reply:
            return on_message(*args, **kwargs)
        return client.publish.return_value

    if reply:
        client.on_message = finish_during_drain
    else:
        client.publish.side_effect = finish_during_drain
    now = 170.0
    if reply:
        await eventually(lambda: worker._pin_pending)
        radio.messages.put(("Panel", _ACK))
    await eventually(paused.is_set)
    before = deepcopy(last_attempt(hass, entry_id))
    assert before is not None and isinstance(before["live"], dict)
    assert before["live"]["panel_request_pending"] is reply
    emitted = deepcopy(events)
    if change == "opt_out":
        options = dict(worker.entry.options)
        if native:
            options["mqtt_reports"] = []
        else:
            options["mqtt_listener"] = "off"
        hass.config_entries.async_update_entry(worker.entry, options=options)
    elif change == "credentials":
        hass.config_entries.async_update_entry(
            worker.entry, data={**worker.entry.data, "password": "changed"}
        )
    assert await hass.config_entries.async_unload(entry_id)
    await hass.async_block_till_done()

    assert bool(worker.entry.data.get(CONF_MQTT_BLOCK)) is (native and not reply)
    assert listener_blocked(hass, entry_id) is (not native and not reply)
    assert pin_count(radio) == 2 and len(radio.clients) == 1
    assert events[:-1] == emitted and events[-1]["event"] == "stopped"
    details = await async_get_config_entry_diagnostics(hass, worker.entry)
    final = details["last_mqtt"]
    assert events[-1] == {"config_entry_id": entry_id, **final}
    assert final["startup"] == before["startup"]
    live = final["live"]
    if change:
        assert live == before["live"]
        return
    assert live["panel_request_pending"] is not reply
    assert live["panel_request_answered"] is reply
    assert live["panel_replies"] == 1 + int(reply)
    assert live["panel_acknowledgements"] == int(reply)


async def test_native_ack_with_filtered_state(
    hass: HomeAssistant,
    panel: Panel,
    broker: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An ACK with only out-of-scope rows looks like an ACK alone in SDK 0.5."""
    monkeypatch.setattr(mqtt, "_INITIAL_TIMEOUT", 0.4)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    broker.messages.put(
        ("Panel", b'{"CON":{"STA":true,"ERR":0},"PST":[{"IND":7,"STA":512}]}')
    )
    entry = await enroll(hass, panel_code=PANEL["panel_code"], mqtt_reports=["updates"])
    result = last_attempt(hass, entry.entry_id)
    assert result is not None and result["reason"] == "initial_timeout"
    assert result["snapshot_count"] == 0 and pin_count(broker) == 1
    assert not any(e["event"] in ("ready", "update", "alarm") for e in events)
    live, startup = result["live"], result["startup"]
    assert isinstance(live, dict) and isinstance(startup, dict)
    assert live["panel_replies"] == live["panel_acknowledgements"] == 1
    assert live["messages_ack_only"] == 1
    assert startup["messages_received"] == 1
    assert startup["messages_decoded"] == startup["messages_ignored"] == 0


def test_mqtt_categories_ignore_exception_text() -> None:
    """Only the SDK type, never arbitrary exception text, selects a failure code."""
    err = MqttRequestError(MqttFailureReason.RENEWAL_TIMEOUT)
    err.args = ("private fixture",)
    assert failure_code(err) == "renewal_timeout"
    assert (
        failure_code(ArmMERequestError("MQTT broker connection failed"))
        == "mqtt_stopped"
    )
    assert (
        failure_code(MqttRequestError(MqttFailureReason.INVALID_STATE))
        == "invalid_response"
    )
    assert (
        failure_code(MqttRequestError(MqttFailureReason.PROGRESS_CALLBACK))
        == "mqtt_stopped"
    )


@pytest.mark.parametrize("reports", [[], ["updates"]])
async def test_pending_native_renewal_with_private_readings(
    hass: HomeAssistant,
    broker: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    reports: list[str],
) -> None:
    """Private-only traffic stays private but does not disable the renewal guard."""
    now = 0.0
    monkeypatch.setattr(sdk_mqtt, "monotonic", lambda: now)
    broker.messages.put(("Panel", _PST))
    entry = await enroll(
        hass,
        panel_code=PANEL["panel_code"],
        include_sim_suffix=True,
        mqtt_reports=reports,
    )
    before = last_attempt(hass, entry.entry_id)
    emitted = list(events)
    assert bool(before) is bool(reports)
    now = 170.0
    await eventually(lambda: pin_count(broker) == 2)
    broker.messages.put(("Info", b'{"ICC":"89000000000000006783"}'))
    await eventually(
        lambda: entry.runtime_data.data.communicator.sim_last_four == "6783"
    )
    assert events == emitted and last_attempt(hass, entry.entry_id) == before
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert entry.data[CONF_MQTT_BLOCK]
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert pin_count(broker) == 2 and len(broker.clients) == 1
    assert "6783" not in repr(events)


@pytest.mark.parametrize("frame", [_ACK, _DENIED])
async def test_native_scoped_timeout_counters(
    hass: HomeAssistant,
    panel: Panel,
    broker: Broker,
    monkeypatch: pytest.MonkeyPatch,
    frame: bytes,
) -> None:
    """A hidden panel reading is decoded, but not delivered; a CON alone is neither."""
    monkeypatch.setattr(mqtt, "_INITIAL_TIMEOUT", 0.4)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    broker.messages.put(("Panel", frame))
    broker.messages.put(("Panel", frame))
    entry = await enroll(hass, panel_code=PANEL["panel_code"], mqtt_reports=["updates"])
    result = last_attempt(hass, entry.entry_id)
    assert result is not None and result["reason"] == "initial_timeout"
    assert result["snapshot_count"] == 0
    live, startup = result["live"], result["startup"]
    assert isinstance(live, dict) and isinstance(startup, dict)
    assert live["panel_replies"] == 2 and live["messages_decoded"] == 0
    assert live["messages_ack_only"] == (2 if frame == _ACK else 0)
    assert startup["messages_decoded"] == int(frame == _DENIED)
    assert startup["messages_ignored"] == int(frame == _DENIED)
    assert pin_count(broker) == 1


@pytest.mark.parametrize("bulk", [True, False])
async def test_recovery_preserves_panel_grants(
    hass: HomeAssistant, panel: Panel, timer: RecoveryClock, bulk: bool
) -> None:
    """Pass the real device and primary-only scope for one session, then restore all."""
    _panel(panel)
    panel.capability.update(PartitionAllStatus=bulk)
    panel.devices[0]["PartitionAccess"] = [{"Partition": -1, "Role": 3}]
    with patch.object(
        AsyncArmMEClient,
        "read_panel",
        autospec=True,
        side_effect=AsyncArmMEClient.read_panel,
    ) as read:
        entry = await _recover(hass, panel, timer)
        recovery = read.await_args_list[-1]
        assert recovery.args[1] is entry.runtime_data.device
        assert [
            (row.partition, row.role) for row in recovery.args[1].partition_access
        ] == [(-1, 3)]
        assert recovery.kwargs["partitions"] == (2,)
        assert set(entry.runtime_data.data.partition_statuses) == {2}
        assert panel.calls["PartitionStatus"] == int(not bulk)
        assert panel.calls["ZoneStatus"] == 1
        await entry.runtime_data.async_refresh()
        assert read.await_args_list[-1].kwargs.get("partitions") is None
        assert set(entry.runtime_data.partition_statuses) == set(range(1, 9))


async def test_listener_drops_stale_selection(
    hass: HomeAssistant, radio: Broker, events: list[dict[str, Any]]
) -> None:
    """A narrower HTTPS selection invalidates the frozen MQTT subscription."""
    entry = await _https(hass)
    await configure(hass, entry, mqtt_listener="panel", extra_partitions=["1"])
    await eventually(lambda: any(e["event"] == "subscribed" for e in events))
    poller = entry.runtime_data
    assert poller.extra_partitions == (1,)
    poller.extra_partitions = ()
    poller.async_update_listeners()
    radio.messages.put(("Panel", b'{"PST":[{"IND":1,"STA":512}]}'))
    await eventually(lambda: radio.clients[0].disconnect.called)
    assert not any(e["event"] in {"alarm", "update"} for e in events)
    assert pin_count(radio) == 1 and listener_blocked(hass, entry.entry_id)
    assert poller.last_update_success
