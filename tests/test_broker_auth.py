"""Distinguish broker refusals from HTTPS and panel access with real SDK callbacks."""

import asyncio
from typing import Any
from unittest.mock import Mock

from paho.mqtt import client as paho
from paho.mqtt.enums import ConnackCode
import pytest

from custom_components.fsk_armme.const import CONF_MQTT_BLOCK, DOMAIN
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from custom_components.fsk_armme.mqtt import listener_blocked
from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from .conftest import PANEL, USER, Panel
from .test_account_auth import expire_access
from .test_app_transport import _https
from .test_monitoring import configure
from .test_mqtt import _STATUS, Broker, enroll, eventually

pytest_plugins = ("tests.test_mqtt", "tests.test_app_transport")


def refuse(monkeypatch: pytest.MonkeyPatch, broker: Broker, code: int) -> None:
    """Use the same MQTT 3.1.1 to callback-v2 conversion as Paho."""
    reason = paho.convert_connack_rc_to_reason_code(ConnackCode(code))

    def client(*args: Any, **kwargs: Any) -> Mock:
        c = broker.client(*args, **kwargs)

        def reject(timeout: float) -> int:
            c.on_connect(c, None, None, reason, None)
            return 0

        c.loop.side_effect = reject
        return c

    monkeypatch.setattr(paho, "Client", client)


def reauth_pending(hass: HomeAssistant) -> bool:
    """Check the actual Core flows, not just which exception the worker raised."""
    return any(
        flow["context"]["source"] == SOURCE_REAUTH
        for flow in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    )


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (1, "unsupported_protocol"),
        (2, "invalid_client_id"),
        (3, "server_unavailable"),
        (4, "bad_credentials"),
        (5, "not_authorized"),
    ],
)
@pytest.mark.parametrize("pin", [False, True])
async def test_native_refusals(
    hass: HomeAssistant,
    broker: Broker,
    panel: Panel,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    code: int,
    reason: str,
    pin: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Retry only a PIN-free outage, request credentials for bad passwords only."""
    refuse(monkeypatch, broker, code)
    entry = await enroll(
        hass,
        mqtt_reports=["updates"],
        **({"panel_code": PANEL["panel_code"]} if pin else {}),
    )
    expected = (
        ConfigEntryState.SETUP_RETRY
        if code == 3 and not pin
        else ConfigEntryState.SETUP_ERROR
    )
    assert entry.state is expected
    assert reauth_pending(hass) == (code == 4)
    assert events[-1]["reason"] == f"broker_{reason}"
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["last_mqtt"]["reason"] == f"broker_{reason}"
    assert diag["setup_failure_reason"] == f"broker_{reason}"
    assert (
        entry.data["refresh_token"] == "test-refresh"
        and CONF_MQTT_BLOCK not in entry.data
    )
    assert not panel.posts
    (client,) = broker.clients
    assert (
        not client.subscribe.called
        and not client.publish.called
        and client.disconnect.called
    )
    for secret in (
        "test-refresh",
        USER["password"],
        USER["username"],
        PANEL["panel_code"],
    ):
        assert secret not in repr((diag, events, caplog.text))


@pytest.mark.parametrize("mode", ["communicator", "panel"])
async def test_listener_password_refusal(
    hass: HomeAssistant,
    radio: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    panel: Panel,
) -> None:
    """A stale MQTT password cannot invalidate the HTTPS account or start a PIN session."""
    entry = await _https(hass)
    refuse(monkeypatch, radio, 4)
    await configure(hass, entry, mqtt_listener=mode)
    await eventually(lambda: any(e["event"] == "failed" for e in events))
    assert events[-1]["reason"] == "broker_bad_credentials"
    assert not listener_blocked(hass, entry.entry_id)
    assert not reauth_pending(hass)
    assert entry.state is ConfigEntryState.LOADED
    panel.calls.clear()
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success
    assert not panel.calls["Token"] and panel.calls["Open"] == panel.calls["Close"] == 1
    (client,) = radio.clients
    assert not client.publish.called and not client.subscribe.called
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["https_auth"]["last_grant_type"] == "refresh_token"
    assert diag["last_mqtt"]["reason"] == "broker_bad_credentials"


@pytest.mark.parametrize("via_listener", [True, False])
async def test_rotation_with_live_listener(
    hass: HomeAssistant,
    radio: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    panel: Panel,
    via_listener: bool,
) -> None:
    """Share a single rotation without treating an internal save as revoked consent."""
    entry = await _https(hass)
    await configure(hass, entry, mqtt_listener="communicator")
    await eventually(lambda: any(e["event"] == "subscribed" for e in events))
    listener = entry.runtime_data.mqtt_listener
    assert listener is not None
    panel.calls.clear()
    panel.fail["Token"] = (
        200,
        {
            "access_token": "rotated-access",
            "refresh_token": "rotated-secret",
            "refresh_token_expires_in": 86400,
        },
    )
    expire_access(monkeypatch)
    if via_listener:
        await listener._check_access(dt_util.utcnow())
    await entry.runtime_data.async_refresh()
    assert panel.calls["Token"] == 1 and entry.data["refresh_token"] == "rotated-secret"
    assert entry.runtime_data.last_update_success
    radio.messages.put(("Status", _STATUS))
    await eventually(lambda: any(e["event"] == "update" for e in events))
    assert len(radio.clients) == 1 and not radio.clients[0].disconnect.called
    assert "rotated-secret" not in repr(events)
    assert "rotated-access" not in repr(events)


@pytest.mark.parametrize("alongside", [True, False])
async def test_unload_during_access_refresh(
    hass: HomeAssistant,
    panel: Panel,
    radio: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
    alongside: bool,
) -> None:
    """Drain in-flight account renewal before a new client reads the entry."""
    if alongside:
        https = await _https(hass)
        await configure(hass, https, mqtt_listener="communicator")
        await eventually(lambda: any(e["event"] == "subscribed" for e in events))
        monitor = https.runtime_data.mqtt_listener
        assert monitor is not None
    else:
        panel.devices[0].update(IsRest=False, PartitionAccess=[])
        radio.messages.put(("Status", _STATUS))
        native = await enroll(hass)
        monitor = native.runtime_data
    entry = monitor.entry
    expire_access(monkeypatch)
    panel.fail["Token"] = (
        200,
        {"access_token": "renewed", "refresh_token": "renewed-secret"},
    )
    panel.pause = "Token"
    async with asyncio.timeout(5):
        access = asyncio.create_task(monitor._check_access(dt_util.utcnow()))
        try:
            await panel.started.wait()
            unload = asyncio.create_task(
                hass.config_entries.async_unload(entry.entry_id)
            )
            await eventually(lambda: radio.clients[0].disconnect.called)
            done, _ = await asyncio.wait({unload}, timeout=0.1)
        finally:
            panel.resume.set()
            await access
        assert await unload
    assert not done
    assert entry.data["refresh_token"] == "renewed-secret"
    assert len(radio.clients) == 1
