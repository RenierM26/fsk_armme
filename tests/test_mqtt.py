"""Exercise real HA setup, the threaded SDK and patched Paho, never a broker."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from importlib.metadata import version
import json
from queue import Empty, Queue
from threading import get_ident
from typing import Any
from unittest.mock import Mock, patch

from paho.mqtt import client as paho
import pytest

from custom_components.fsk_armme import mqtt
from custom_components.fsk_armme.const import CONF_MQTT_BLOCK, DOMAIN
from custom_components.fsk_armme.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    ConfigEntryState,
)
from homeassistant.const import __version__ as core_version
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import (
    device_registry as dr,
    entity_registry as er,
    issue_registry as ir,
)
from homeassistant.helpers.translation import async_translate_state
from homeassistant.loader import async_get_integration

from .conftest import DEVICE, USER, Panel, require_state
from .test_config_flow import user_flow
from .test_partition_options import fields

_SERIAL = "00098765"
_PANEL = {"panel_code": "001234"}
_STATUS = b'{"GNW":"test-carrier","GCM":"LTE","GSS":0,"WIC":true,"WIS":true,"ALI":1}'
_INFO = b'{"ICC":"89000000000000000042","FWV":"v1","GFW":"v2"}'
_PST = b'{"PST":[{"IND":7,"STA":1},{"IND":2,"STA":0}],"ZST":[{"IND":4,"STA":1}]}'
type Frame = tuple[str, bytes] | None


class Broker:
    """Drive the SDK's synchronous network loop with exact synthetic frames."""

    def __init__(self) -> None:
        """Record all publications and disconnects across successive connections."""
        self.clients: list[Mock] = []
        self.messages: Queue[Frame] = Queue()
        self.next_messages: Queue[Frame] = Queue()
        self.thread_ids: set[int] = set()
        self.overlap = False

    def client(self, *args: Any, **kwargs: Any) -> Mock:
        """Use the actual SDK subscription/connection callbacks on a worker."""
        self.thread_ids.add(get_ident())
        if self.clients and not self.clients[-1].disconnect.called:
            self.overlap = True
        c = Mock()
        if self.clients:
            self.messages = self.next_messages
            self.next_messages = Queue()
        inbound = self.messages
        self.clients.append(c)
        c.connect.return_value = paho.MQTT_ERR_SUCCESS
        c.subscribe.return_value = (paho.MQTT_ERR_SUCCESS, 1)
        c.publish.return_value.rc = paho.MQTT_ERR_SUCCESS
        accepted = Mock(is_failure=False)
        ready = False

        def poll(timeout: float) -> int:
            nonlocal ready
            if not ready:
                c.on_connect(c, None, None, accepted, None)
                count = len(c.subscribe.call_args.args[0])
                c.on_subscribe(c, None, 1, [accepted] * count, None)
                ready = True
                return 0
            try:
                frame = inbound.get(timeout=min(timeout, 0.02))
            except Empty:
                return 0
            if frame is None:
                return paho.MQTT_ERR_CONN_LOST
            channel, payload = frame
            c.on_message(
                c,
                None,
                Mock(
                    topic=f"Dev/ArmMe/v1/Out/98765/{channel}",
                    payload=payload,
                    retain=False,
                ),
            )
            return 0

        c.loop.side_effect = poll
        return c


@pytest.fixture
def broker(monkeypatch: pytest.MonkeyPatch, panel: Panel) -> Broker:
    """Replace Paho before enrollment and advertise a non-REST communicator."""
    panel.devices = [dict(DEVICE, SerialNo=_SERIAL, IsRest=False, PartitionAccess=[])]
    fake = Broker()
    monkeypatch.setattr(paho, "Client", fake.client)
    return fake


async def enroll(hass: HomeAssistant, **options: Any) -> mqtt.MqttEntry:
    """Opt in to broker monitoring using Core's real config flow."""
    result = await user_flow(hass)
    assert result["step_id"] == "mqtt_device", result
    result = await hass.config_entries.flow.async_configure(result["flow_id"], options)
    assert result["type"] is FlowResultType.CREATE_ENTRY, result
    await hass.async_block_till_done()
    entry: mqtt.MqttEntry = result["result"]
    return entry


def entity(hass: HomeAssistant, key: str, kind: str = "sensor") -> str | None:
    """Resolve a stable broker entity without relying on translated names."""
    return er.async_get(hass).async_get_entity_id(kind, DOMAIN, f"{_SERIAL}-{key}")


def reading(hass: HomeAssistant, key: str, kind: str = "sensor") -> str:
    """Read the value actually published, not just the latest SDK cache."""
    return require_state(hass, entity(hass, key, kind)).state


async def eventually(condition: Callable[[], bool]) -> None:
    """Allow a push to cross the worker/loop boundary under a bounded deadline."""
    # These predicates span HA state writes, registry updates and worker exits;
    # none of the three alone can signal that the transition completed.
    async with asyncio.timeout(4):
        while not condition():  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def test_mqtt_communicator(
    hass: HomeAssistant,
    panel: Panel,
    broker: Broker,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Pin-free means no Panel subscription, commands, HTTPS sessions or ICCID."""
    broker.messages.put(("Status", _STATUS))
    entry = await enroll(hass)
    assert entry.state == ConfigEntryState.LOADED
    assert "panel_code" not in entry.data
    assert get_ident() not in broker.thread_ids
    (c,) = broker.clients
    assert c.subscribe.call_args.args[0] == [
        ("Dev/ArmMe/v1/Out/98765/Status", 0),
        ("Dev/ArmMe/v1/Out/98765/Info", 0),
    ]
    c.publish.assert_called_once_with(
        "Dev/ArmMe/v1/In/98765/Info", b'{"REQ":true}', qos=2, retain=False
    )
    assert reading(hass, "active_path") == "wifi"
    assert reading(hass, "gsm_carrier") == "test-carrier"
    assert reading(hass, "gsm_carrier_mode") == "LTE"
    assert reading(hass, "gsm_signal_strength") == "0"
    assert reading(hass, "wifi_router", "binary_sensor") == "on"
    assert reading(hass, "wifi_server", "binary_sensor") == "on"
    broker.messages.put(("Info", _INFO))
    broker.messages.put(("Panel", _PST))
    broker.messages.put(("Status", b'{"GNW":"next"}'))
    await eventually(lambda: reading(hass, "gsm_carrier") == "next")
    assert reading(hass, "active_path") == "unavailable"
    assert reading(hass, "active_link") == "1"
    assert reading(hass, "gsm_firmware_version") == "v2"
    assert reading(hass, "com_version") == "v1"
    assert entity(hass, "sim_last_four") is None
    assert not entry.runtime_data.data.partitions
    assert entry.runtime_data.data.communicator.sim_last_four is None
    assert not panel.calls["Open"] and not panel.posts
    details = await async_get_config_entry_diagnostics(hass, entry)
    monitor = entry.runtime_data
    assert monitor.last_access_check and monitor.last_communicator_change
    assert details == {
        "transport": "mqtt",
        "entry_state": "loaded",
        "versions": {
            "core": core_version,
            "integration": (await async_get_integration(hass, DOMAIN)).version,
            "pyfskelec": await hass.async_add_executor_job(version, "pyfskelec"),
            "paho_mqtt": await hass.async_add_executor_job(version, "paho-mqtt"),
        },
        "read_only": True,
        "panel_monitoring": False,
        "session_blocked": False,
        "last_update_success": True,
        "connection_status": "monitoring",
        "access_check_seconds": 120,
        "last_access_check": monitor.last_access_check.isoformat(timespec="seconds"),
        "last_communicator_change": monitor.last_communicator_change.isoformat(
            timespec="seconds"
        ),
        "reported": {
            "communicator_firmware": True,
            "modem_firmware": True,
            "cellular_signal": True,
            "wifi_router": True,
            "wifi_server": True,
            "confirmed_path": False,
        },
    }
    exported = json.dumps(details)
    for private in (
        *USER.values(),
        _PANEL["panel_code"],
        _SERIAL,
        "98765",
        entry.entry_id,
        "Dev/ArmMe",
        "89000000000000000042",
        "0042",
        "next",
        "Test panel",
        "test-only",
        "test-refresh",
    ):
        assert private not in exported
    assert "89000000000000000042" not in caplog.text
    assert USER["password"] not in caplog.text
    await hass.config_entries.async_unload(entry.entry_id)
    c.disconnect.assert_called_once()


async def test_mqtt_options(
    hass: HomeAssistant,
    broker: Broker,
) -> None:
    """Only explicit consent exposes a masked suffix; an option reload joins first."""
    broker.messages.put(("Info", _INFO))
    entry = await enroll(hass)
    assert entity(hass, "sim_last_four") is None
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    assert form["step_id"] == "init_mqtt"
    assert form["data_schema"] is not None
    assert set(form["data_schema"].schema) == {"include_sim_suffix"}
    broker.next_messages.put(("Info", _INFO))
    saved = await options.async_configure(form["flow_id"], {"include_sim_suffix": True})
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert len(broker.clients) == 2 and not broker.overlap
    assert reading(hass, "sim_last_four") == "••••0042"
    assert "0042" not in repr(await async_get_config_entry_diagnostics(hass, entry))
    assert "89000000000000000042" not in str(hass.states.async_all())
    broker.messages.put(("Info", b'{"ICC":null}'))
    await eventually(lambda: reading(hass, "sim_last_four") == "unavailable")


async def test_mqtt_panel(
    hass: HomeAssistant,
    panel: Panel,
    broker: Broker,
) -> None:
    """Optional panel mode exposes sparse live rows, with no writable service."""
    broker.messages.put(("Panel", _PST))
    entry = await enroll(hass, **_PANEL)
    assert entry.state == ConfigEntryState.LOADED
    (c,) = broker.clients
    assert [x.args[1] for x in c.publish.call_args_list] == [
        b'{"CON":{"ACT":true,"PIN":"001234"}}',
        b'{"PST":{"REQ":true}}',
        b'{"REQ":true}',
    ]
    assert entity(hass, "partition-1", "alarm_control_panel") is None
    assert reading(hass, "partition-7", "alarm_control_panel") == "armed_away"
    assert reading(hass, "partition-2", "alarm_control_panel") == "disarmed"
    assert reading(hass, "mqtt-zone-4", "binary_sensor") == "on"
    assert not hass.states.async_all("switch")
    broker.messages.put(
        ("Panel", b'{"PST":[{"IND":2,"STA":256}],"ZST":[{"IND":9,"STA":0}]}')
    )
    await eventually(lambda: entity(hass, "mqtt-zone-9", "binary_sensor") is not None)
    await hass.async_block_till_done()
    assert reading(hass, "partition-2", "alarm_control_panel") == "triggered"
    assert reading(hass, "mqtt-zone-9", "binary_sensor") == "off"
    assert reading(hass, "mqtt-zone-4", "binary_sensor") == "on"
    alarm = entity(hass, "partition-7", "alarm_control_panel")
    assert require_state(hass, alarm).attributes["supported_features"] == 0
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "alarm_control_panel", "alarm_disarm", {"entity_id": alarm}, blocking=True
        )
    assert c.publish.call_count == 3 and not panel.posts


async def test_mqtt_scoped_monitoring(
    hass: HomeAssistant,
    panel: Panel,
    broker: Broker,
) -> None:
    """Never guess the partition for a global zone or expose an unassigned row."""
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    broker.messages.put(("Panel", _PST))
    entry = await enroll(hass, **_PANEL)
    assert entry.state == ConfigEntryState.LOADED
    assert reading(hass, "partition-2", "alarm_control_panel") == "disarmed"
    assert entity(hass, "partition-7", "alarm_control_panel") is None
    assert entity(hass, "mqtt-zone-4", "binary_sensor") is None
    assert not entry.runtime_data.data.zones


@pytest.mark.parametrize("initial", [True, False])
async def test_mqtt_failed_panel_session(
    hass: HomeAssistant, panel: Panel, broker: Broker, initial: bool
) -> None:
    """Persist an uncertain/refused PIN block even across manual reload."""
    broker.messages.put(
        ("Panel", b'{"CON":{"STA":false,"ERR":5}}' if initial else _PST)
    )
    entry = await enroll(hass, **_PANEL)
    if not initial:
        assert entry.state == ConfigEntryState.LOADED
        broker.messages.put(None)
        await eventually(lambda: not entry.runtime_data.last_update_success)
        assert reading(hass, "partition-7", "alarm_control_panel") == "unavailable"
    assert entry.data[CONF_MQTT_BLOCK] is True
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, "access_" + entry.entry_id)
        is not None
    )
    await hass.config_entries.async_reload(entry.entry_id)
    assert len(broker.clients) == 1
    assert not panel.posts
    assert broker.clients[0].disconnect.called
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    broker.next_messages.put(("Status", _STATUS))
    result = await flow.async_configure(form["flow_id"], {"password": "example-new"})
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert CONF_MQTT_BLOCK not in entry.data
    assert "panel_code" not in entry.data
    assert len(broker.clients) == 2 and not broker.overlap
    assert broker.clients[-1].publish.call_count == 1
    assert reading(hass, "gsm_carrier") == "test-carrier"


async def test_mqtt_lost_link_rechecks_identity(
    hass: HomeAssistant, panel: Panel, broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only established PIN-free loss reconnects; start with an empty cache."""
    monkeypatch.setattr(mqtt, "_RECONNECT_DELAY", 0.05)
    broker.messages.put(("Status", _STATUS))
    entry = await enroll(hass)
    broker.messages.put(None)
    broker.next_messages.put(("Info", _INFO))
    await eventually(lambda: len(broker.clients) == 2)
    await hass.async_block_till_done()
    assert reading(hass, "gsm_carrier") == "unavailable"
    assert reading(hass, "gsm_firmware_version") == "v2"
    assert not broker.overlap
    panel.devices[0]["SerialNo"] = "00098766"
    broker.messages.put(None)
    await eventually(lambda: entry.state == ConfigEntryState.SETUP_ERROR)
    assert len(broker.clients) == 2 and not panel.posts


@pytest.mark.parametrize(
    "change", [{"IsRest": True}, {"Enabled": False}, {"SerialNo": "00098766"}]
)
async def test_mqtt_device_changed_before_setup(
    hass: HomeAssistant, panel: Panel, broker: Broker, change: dict[str, object]
) -> None:
    """Confirm discovery immediately before opening a broker connection."""
    result = await user_flow(hass)
    assert result["step_id"] == "mqtt_device"
    panel.devices[0].update(change)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], _PANEL)
    await hass.async_block_till_done()
    assert result["result"].state == ConfigEntryState.SETUP_ERROR
    assert not broker.clients and not panel.posts


async def test_mqtt_revoked(
    hass: HomeAssistant, panel: Panel, broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed assignment stops even a quiet subscription, without PIN replay."""
    monkeypatch.setattr(mqtt, "_ACCESS_INTERVAL", timedelta(seconds=0.15))
    broker.messages.put(("Panel", _PST))
    entry = await enroll(hass, **_PANEL)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await eventually(lambda: broker.clients[0].disconnect.called)
    assert reading(hass, "partition-7", "alarm_control_panel") == "unavailable"
    assert len(broker.clients) == 1 and not panel.posts
    assert entry.data.get(CONF_MQTT_BLOCK)


async def test_mqtt_reauth(hass: HomeAssistant, panel: Panel, broker: Broker) -> None:
    """A changed transport or serial cannot inherit an entry's credentials."""
    broker.messages.put(("Info", _INFO))
    entry = await enroll(hass)
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={"source": SOURCE_REAUTH, "entry_id": entry.entry_id},
        data=entry.data,
    )
    assert USER["password"] not in repr(form["data_schema"])
    password = {"password": "example-new"}
    panel.devices[0]["IsRest"] = True
    result = await flow.async_configure(form["flow_id"], password)
    assert result["errors"] == {"base": "device_missing"}
    assert entry.data["password"] == USER["password"]
    panel.devices[0]["IsRest"] = False
    broker.next_messages.put(("Status", _STATUS))
    result = await flow.async_configure(form["flow_id"], password)
    assert result["reason"] == "reauth_successful"
    await hass.async_block_till_done()
    assert not broker.overlap and len(broker.clients) == 2
    assert reading(hass, "gsm_carrier") == "test-carrier"


async def test_ambiguous_mqtt_topic(
    hass: HomeAssistant, panel: Panel, broker: Broker
) -> None:
    """Zero padding does not distinguish two devices on the same broker topics."""
    panel.devices.append(dict(DEVICE, SerialNo="98765", DeviceId=49, IsRest=False))
    form = await user_flow(hass)
    assert form["errors"] == {"base": "no_devices"}
    assert not broker.clients and not panel.posts


async def test_mixed_account(hass: HomeAssistant, panel: Panel, broker: Broker) -> None:
    """The user selects a specific transport by device, never by guessing failover."""
    panel.devices.append(dict(DEVICE, DeviceId=47))
    flow = hass.config_entries.flow
    form = await user_flow(hass)
    assert form["step_id"] == "select_panel"
    form = await flow.async_configure(form["flow_id"], {"device_id": "42"})
    assert form["step_id"] == "mqtt_device"
    result = await flow.async_configure(form["flow_id"], {"panel_code": "12x"})
    assert result["errors"] == {"panel_code": "invalid_code"}
    assert not broker.clients and not panel.posts
    broker.messages.put(("Info", _INFO))
    saved = await flow.async_configure(form["flow_id"], {"include_sim_suffix": True})
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert reading(hass, "sim_last_four") == "••••0042"
    form = await user_flow(hass)
    form = await flow.async_configure(form["flow_id"], {"device_id": "42"})
    result = await flow.async_configure(form["flow_id"], {})
    assert result["reason"] == "already_configured"
    assert len(broker.clients) == 1 and not panel.posts


async def test_mqtt_broker_rejection_is_terminal(
    hass: HomeAssistant, panel: Panel, broker: Broker, caplog: pytest.LogCaptureFixture
) -> None:
    """Stop before the first frame; never use the HTTPS panel as a fallback."""
    broker.messages.put(None)
    entry = await enroll(hass)
    assert entry.state == ConfigEntryState.SETUP_ERROR
    assert not panel.posts and len(broker.clients) == 1
    assert broker.clients[0].disconnect.called
    assert CONF_MQTT_BLOCK not in entry.data
    assert USER["password"] not in caplog.text


async def test_mqtt_no_pin_retry_when_stream_rejects_renewal(
    hass: HomeAssistant, panel: Panel, broker: Broker
) -> None:
    """Late rejection invalidates sensor readings and blocks the old code."""
    broker.messages.put(("Status", _STATUS))
    broker.messages.put(("Panel", _PST))
    entry = await enroll(hass, **_PANEL)
    assert reading(hass, "active_path") == "wifi"
    broker.messages.put(("Panel", b'{"CON":{"STA":false,"ERR":5}}'))
    await eventually(
        lambda: broker.clients[0].disconnect.called and CONF_MQTT_BLOCK in entry.data
    )
    assert reading(hass, "active_path") == "unavailable"
    assert len(broker.clients) == 1
    assert not panel.posts
    assert broker.clients[0].publish.call_count == 3


@pytest.mark.parametrize(
    "terminal",
    [
        pytest.param(("Panel", b'{"CON":{"STA":false,"ERR":5}}'), id="refusal"),
        pytest.param(None, id="network-loss"),
    ],
)
async def test_mqtt_drain_during_terminal_disconnect(
    hass: HomeAssistant, broker: Broker, terminal: Frame
) -> None:
    """A terminal worker result must reach Core before an options reload completes."""
    broker.messages.put(("Panel", _PST))
    entry = await enroll(hass, **_PANEL)
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    (client,) = broker.clients
    stopping = entry.runtime_data._stop
    disconnecting = asyncio.Event()

    def disconnect() -> None:
        hass.loop.call_soon_threadsafe(disconnecting.set)
        if not stopping.wait(5):
            raise TimeoutError

    client.disconnect.side_effect = disconnect
    broker.next_messages.put(("Panel", _PST))
    broker.messages.put(terminal)
    await asyncio.wait_for(disconnecting.wait(), timeout=3)
    result = await options.async_configure(
        form["flow_id"], {"include_sim_suffix": True}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert stopping.is_set()
    assert (
        sum(
            b'"PIN"' in call.args[1]
            for connection in broker.clients
            for call in connection.publish.call_args_list
        )
        == 1
    )
    assert len(broker.clients) == 1
    assert entry.data[CONF_MQTT_BLOCK] is True
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert ir.async_get(hass).async_get_issue(DOMAIN, "access_" + entry.entry_id)
    await hass.config_entries.async_reload(entry.entry_id)
    assert len(broker.clients) == 1


async def test_mqtt_normal_panel_reload(hass: HomeAssistant, broker: Broker) -> None:
    """An intentional stop of a healthy feed is not a terminal failure."""
    broker.messages.put(("Panel", _PST))
    entry = await enroll(hass, **_PANEL)
    broker.next_messages.put(("Panel", _PST))
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert CONF_MQTT_BLOCK not in entry.data
    assert len(broker.clients) == 2 and not broker.overlap
    assert reading(hass, "partition-2", "alarm_control_panel") == "disarmed"


async def test_mqtt_access_order_and_role(
    hass: HomeAssistant, panel: Panel, broker: Broker
) -> None:
    """Only actual changes to the multiset of (partition, role) stop monitoring."""
    first = {"Partition": 2, "Role": 1}
    second = {"Partition": 7, "Role": 3}
    panel.devices[0]["PartitionAccess"] = [first, second]
    broker.messages.put(("Panel", _PST))
    entry = await enroll(hass, **_PANEL)
    panel.devices[0]["PartitionAccess"] = [second, first]
    await entry.runtime_data._check_access(datetime.now(UTC))
    assert CONF_MQTT_BLOCK not in entry.data
    assert reading(hass, "partition-7", "alarm_control_panel") == "armed_away"
    assert not broker.clients[0].disconnect.called
    panel.devices[0]["PartitionAccess"] = [second, {**first, "Role": 3}]
    await entry.runtime_data._check_access(datetime.now(UTC))
    assert entry.data[CONF_MQTT_BLOCK] is True
    assert reading(hass, "partition-7", "alarm_control_panel") == "unavailable"


async def test_mqtt_loss_during_start(
    hass: HomeAssistant, panel: Panel, broker: Broker, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Core owns the retry if a PIN-free connection drops before setup resumes."""
    start = mqtt.MqttCoordinator.async_start

    async def start_after_disconnect(coordinator: mqtt.MqttCoordinator) -> None:
        wait = coordinator._ready.wait

        async def wait_for_both_frames() -> bool:
            await wait()
            await eventually(coordinator._stop.is_set)
            return True

        with patch.object(coordinator._ready, "wait", wait_for_both_frames):
            await start(coordinator)

    monkeypatch.setattr(mqtt, "_RECONNECT_DELAY", 1)
    broker.messages.put(("Status", _STATUS))
    broker.messages.put(None)
    broker.next_messages.put(("Info", _INFO))
    with patch.object(mqtt.MqttCoordinator, "async_start", start_after_disconnect):
        entry = await enroll(hass)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert CONF_MQTT_BLOCK not in entry.data
    assert not ir.async_get(hass).async_get_issue(DOMAIN, "access_" + entry.entry_id)
    panel.calls.clear()
    loaded = asyncio.Event()

    def check_setup() -> None:
        if entry.state is ConfigEntryState.LOADED:
            loaded.set()

    remove = entry.async_on_state_change(check_setup)
    try:
        await asyncio.wait_for(loaded.wait(), timeout=10)
    finally:
        remove()
    assert len(broker.clients) == 2 and not broker.overlap
    assert panel.calls["list"] == 1
    assert reading(hass, "gsm_firmware_version") == "v2"
    assert reading(hass, "gsm_carrier") == "unavailable"
    assert all(c.publish.call_count == 1 for c in broker.clients)


async def test_mqtt_same_name_panel_confirmation(
    hass: HomeAssistant, panel: Panel, broker: Broker
) -> None:
    """The selected transport and device ID stay visible when entering a code."""
    panel.devices.extend(
        [
            dict(panel.devices[0], SerialNo="00098766", DeviceId=47),
            dict(DEVICE, DeviceId=49),
        ]
    )
    form = await user_flow(hass)
    choices = dict(fields(form)["device_id"]["options"])
    for key, transport in [("42", "MQTT"), ("47", "MQTT"), ("49", "HTTPS")]:
        assert "Test panel" in choices[key]
        assert transport in choices[key] and key in choices[key]
    flow = hass.config_entries.flow
    selected = await flow.async_configure(form["flow_id"], {"device_id": "47"})
    assert selected["step_id"] == "mqtt_device"
    assert selected["description_placeholders"] == {"device": choices["47"]}
    retry = await flow.async_configure(form["flow_id"], {"panel_code": "bad"})
    assert retry["description_placeholders"] == selected["description_placeholders"]
    assert not broker.clients and not panel.calls["Open"]


@pytest.mark.parametrize("with_pin", [True, False], ids=["pin", "communicator"])
async def test_mqtt_health_after_loss(
    hass: HomeAssistant, broker: Broker, with_pin: bool
) -> None:
    """Explain a stopped or reconnecting feed without disclosing any panel details."""
    broker.messages.put(("Status", _STATUS))
    if with_pin:
        broker.messages.put(("Panel", b'{"PST":[{"IND":2,"STA":0}]}'))
    entry = await enroll(hass, **(_PANEL if with_pin else {}))
    assert reading(hass, "transport") == "mqtt"
    assert reading(hass, "connection_status") == "monitoring"
    last = reading(hass, "last_communicator_change")
    assert datetime.fromisoformat(last).tzinfo
    if with_pin:
        changed_at = entry.runtime_data.last_communicator_change
        broker.messages.put(("Panel", _PST))
        await eventually(lambda: 7 in entry.runtime_data.data.partitions)
        assert entry.runtime_data.last_communicator_change == changed_at
        assert reading(hass, "last_communicator_change") == last
    broker.messages.put(None)
    await eventually(lambda: not entry.runtime_data.last_update_success)
    status = "mqtt_stopped" if with_pin else "mqtt_reconnecting"
    assert reading(hass, "connection_status") == status
    assert reading(hass, "last_communicator_change") == last
    assert reading(hass, "gsm_carrier") == "unavailable"
    details = await async_get_config_entry_diagnostics(hass, entry)
    assert details["connection_status"] == status
    assert details["panel_monitoring"] is with_pin
    assert details["session_blocked"] is with_pin
    assert all(
        value not in json.dumps(details)
        for value in (
            *USER.values(),
            _SERIAL,
            _PANEL["panel_code"],
            "test-carrier",
            "PST",
            "ZST",
            "Dev/ArmMe",
        )
    )
    assert len(broker.clients) == 1


async def test_mqtt_versions_follow_account_checks(
    hass: HomeAssistant, panel: Panel, broker: Broker
) -> None:
    """Refresh old and newly reported versions without simulating broker activity."""
    panel.devices[0]["VersionPanel"] = "v1"
    broker.messages.put(("Status", _STATUS))
    entry = await enroll(hass)
    current = entry.runtime_data
    assert reading(hass, "panel_firmware") == "v1"
    assert entity(hass, "configuration_version") is None
    changed_at = current.last_communicator_change
    assert changed_at is not None
    (client,) = broker.clients
    client.publish.reset_mock()
    panel.calls.clear()
    panel.devices[0].update(VersionPanel="v2", VersionConfig="config-1")
    notified = Mock()
    remove = current.async_add_listener(notified)
    try:
        await current._check_access(datetime.now(UTC))
        await hass.async_block_till_done()
        assert reading(hass, "panel_firmware") == "v2"
        assert reading(hass, "configuration_version") == "config-1"
        notified.assert_called_once_with()
        notified.reset_mock()
        await current._check_access(datetime.now(UTC))
        notified.assert_not_called()
        panel.devices[0]["VersionConfig"] = "config-2"
        await current._check_access(datetime.now(UTC))
        assert reading(hass, "configuration_version") == "config-2"
        notified.assert_called_once_with()
        notified.reset_mock()
        panel.devices[0]["VersionPanel"] = "v3"
        await current._check_access(datetime.now(UTC))
        assert reading(hass, "panel_firmware") == "v3"
        notified.assert_called_once_with()
    finally:
        remove()
    assert current.last_communicator_change == changed_at
    assert panel.calls == {"list": 4}
    client.publish.assert_not_called()


async def test_mqtt_reject_versions_with_changed_access(
    hass: HomeAssistant, panel: Panel, broker: Broker
) -> None:
    """Do not publish metadata from an account response that stops the stream."""
    panel.devices[0]["VersionPanel"] = "approved"
    broker.messages.put(("Status", _STATUS))
    entry = await enroll(hass)
    current = entry.runtime_data
    panel.devices[0].update(
        PartitionAccess=[{"Partition": 7}],
        VersionPanel="changed",
        VersionConfig="unverified",
    )
    await current._check_access(datetime.now(UTC))
    await hass.async_block_till_done()
    assert reading(hass, "connection_status") == "mqtt_stopped"
    assert reading(hass, "panel_firmware") == "approved"
    assert entity(hass, "configuration_version") is None
    assert not panel.calls["Open"]


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("network", "mqtt_disconnected"),
        ("assignments", "access_changed"),
        ("serial", "device_missing"),
        ("outage", "access_check_failed"),
    ],
)
async def test_mqtt_monitoring_incident(
    hass: HomeAssistant, panel: Panel, broker: Broker, change: str, expected: str
) -> None:
    """A download distinguishes quiet, disconnected and revoked feeds without a PIN."""
    broker.messages.put(("Status", _STATUS))
    entry = await enroll(hass)
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, _SERIAL), entry.entry_id
    )
    assert device is not None
    current = entry.runtime_data
    last_change = current.last_communicator_change
    panel.calls.clear()
    (client,) = broker.clients
    client.publish.reset_mock()
    report = await async_get_device_diagnostics(hass, entry, device)
    assert report["monitoring_mode"] == "communicator_only"
    assert "last_failure_reason" not in report
    assert not panel.calls
    if change == "network":
        broker.messages.put(None)
        await eventually(lambda: not current.last_update_success)
    else:
        if change == "assignments":
            panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
        elif change == "serial":
            panel.devices[0]["SerialNo"] = "changed-serial"
        else:
            panel.fail["list"] = 503, {"Message": "private-error"}
        await current._check_access(datetime.now(UTC))
    state = require_state(hass, entity(hass, "connection_status"))
    assert state.attributes["last_failure_reason"] == expected
    assert state.attributes["monitoring_mode"] == "communicator_only"
    assert state.state == (
        "mqtt_reconnecting" if change == "network" else "mqtt_stopped"
    )
    panel.calls.clear()
    report = await async_get_device_diagnostics(hass, entry, device)
    assert report["last_failure_reason"] == expected
    assert report["failure_started_at"] == state.attributes["failure_started_at"]
    assert report["entity_summary"]["sensor"]["unavailable"] > 0
    assert current.last_communicator_change == last_change
    for private in (
        *USER.values(),
        entry.entry_id,
        device.id,
        _SERIAL,
        "changed-serial",
        "private-error",
        "test-carrier",
        "Dev/ArmMe",
        "test_panel",
        "test-refresh",
        "test-only",
    ):
        assert private not in json.dumps(report)
    assert not panel.calls
    assert len(broker.clients) == 1
    client.publish.assert_not_called()


@pytest.mark.parametrize("restricted", [True, False])
async def test_mqtt_monitoring_scope(
    hass: HomeAssistant, panel: Panel, broker: Broker, restricted: bool
) -> None:
    """Explain the absence of zones without exposing subscriptions or individual rows."""
    if restricted:
        panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    broker.messages.put(("Panel", _PST))
    entry = await enroll(hass, **_PANEL)
    state = require_state(hass, entity(hass, "connection_status"))
    assert state.attributes["monitoring_mode"] == (
        "partitions_only" if restricted else "panel_and_zones"
    )
    panel.calls.clear()
    (client,) = broker.clients
    client.publish.reset_mock()
    broker.messages.put(None)
    await eventually(lambda: not entry.runtime_data.last_update_success)
    report = await async_get_config_entry_diagnostics(hass, entry)
    assert report["last_failure_reason"] == "mqtt_disconnected"
    assert report["session_blocked"]
    assert report["connection_status"] == "mqtt_stopped"
    assert _PANEL["panel_code"] not in json.dumps(report)
    assert not panel.calls
    client.publish.assert_not_called()


async def test_mqtt_path_requires_a_reported_route(
    hass: HomeAssistant, broker: Broker
) -> None:
    """Keep the route label for native MQTT, never infer it from Wi-Fi alone."""
    broker.messages.put(("Status", b'{"WIC":true,"WIS":true}'))
    await enroll(hass)
    assert reading(hass, "wifi_server", "binary_sensor") == "on"
    assert reading(hass, "active_path") == "unavailable"

    broker.messages.put(("Status", _STATUS))
    await eventually(lambda: reading(hass, "active_path") == "wifi")
    state = require_state(hass, entity(hass, "active_path"))
    assert state.name.endswith("Active communication path")
    item = er.async_get(hass).async_get(state.entity_id)
    assert item is not None and item.translation_key == "active_path"
    assert (
        async_translate_state(
            hass, state.state, "sensor", DOMAIN, item.translation_key, item.device_class
        )
        == "Wi-Fi"
    )

    broker.messages.put(("Status", b'{"ALI":2,"WIC":true,"WIS":true}'))
    await eventually(lambda: reading(hass, "active_path") == "unavailable")
    assert reading(hass, "wifi_server", "binary_sensor") == "on"
