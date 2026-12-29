"""Exercise the installed SDK and Core's actual entry lifecycle against loopback."""

import asyncio
from time import monotonic, time
from typing import Any

from aiohttp import web
from pyfskelec import async_client
import pytest

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from .conftest import USER, Panel
from .test_app_transport import _https
from .test_monitoring import configure
from .test_mqtt import _STATUS, Broker, eventually

pytest_plugins = ("tests.test_mqtt", "tests.test_app_transport")


class Grants:
    """Issue distinct single-use synthetic credentials on the test server."""

    def __init__(self) -> None:
        """Capture only the grant kind and synthetic refresh values."""
        self.requests: list[str] = []
        self.reject_refresh = False
        self.reject_password = False
        self.access_only = False

    @property
    def latest(self) -> str:
        """Identify the replacement credential in the most recent response."""
        return f"synthetic-refresh-{len(self.requests)}"


@pytest.fixture(autouse=True)
def grants(monkeypatch: pytest.MonkeyPatch) -> Grants:
    """Add a rotating token issuer without replacing the SDK's HTTP requests."""
    issuer = Grants()
    original = Panel.respond

    async def respond(self: Panel, request: web.Request) -> web.Response:
        if request.path != "/Token":
            return await original(self, request)
        form = await request.post()
        refresh = form["grant_type"] == "refresh_token"
        if refresh:
            assert "password" not in form
            issuer.requests.append(str(form["refresh_token"]))
        else:
            assert form["grant_type"] == "password" and "refresh_token" not in form
            issuer.requests.append("password")
        response = await original(self, request)
        if "Token" in self.fail:
            return response
        reject = issuer.reject_refresh if refresh else issuer.reject_password
        if reject:
            return web.json_response({"error": "invalid_grant"}, status=400)
        if issuer.access_only:
            return web.json_response({"access_token": "access-only"})
        return web.json_response(
            {
                "access_token": "synthetic-access",
                "refresh_token": issuer.latest,
                "refresh_token_expires_in": 86400,
            }
        )

    monkeypatch.setattr(Panel, "respond", respond)
    return issuer


def expire_access(monkeypatch: pytest.MonkeyPatch) -> None:
    """Advance the SDK's monotonic clock, not the Home Assistant timer wheel."""
    future = monotonic() + 3700
    monkeypatch.setattr(async_client, "monotonic", lambda: future)


async def test_reload(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    grants: Grants,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Save only the restart credential and reuse the latest rotation every reload."""
    assert grants.requests == ["password", "synthetic-refresh-1"]
    assert entry.data["refresh_token"] == grants.latest
    assert entry.data["refresh_expires_at"] > time() + 86000
    assert "synthetic-access" not in repr(entry.data)
    before = entry.runtime_data
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data is not before
    await entry.runtime_data.async_refresh()
    assert grants.requests == ["password", "synthetic-refresh-1", "synthetic-refresh-2"]
    assert entry.data["refresh_token"] == grants.latest
    diag = await async_get_config_entry_diagnostics(hass, entry)
    auth = diag["https_auth"]
    assert auth["last_grant_type"] == "refresh_token"
    assert auth["refresh_expires_at"] == entry.data["refresh_expires_at"]
    assert auth["access_expires_at"] > auth["last_refresh_at"] > 0
    assert auth["password_logins"] == 0 and auth["refreshes"] == 1
    for secret in (
        "synthetic-access",
        "synthetic-refresh-",
        USER["password"],
        USER["username"],
    ):
        assert secret not in repr((diag, caplog.text))


@pytest.mark.parametrize(
    "case", ["legacy", "partial", "damaged", "expired", "rejected"]
)
async def test_fallback_before_open(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    grants: Grants,
    case: str,
) -> None:
    """Only unusable credentials permit a single password login before panel work."""
    data = dict(entry.data)
    saved = grants.latest
    if case == "legacy":
        del data["refresh_token"], data["refresh_expires_at"]
    elif case == "partial":
        del data["refresh_expires_at"]
    elif case == "damaged":
        data["refresh_expires_at"] = False
    elif case == "expired":
        data["refresh_expires_at"] = time() + 110
    else:
        grants.reject_refresh = True
    hass.config_entries.async_update_entry(entry, data=data)
    panel.calls.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert grants.requests[2:] == (
        [saved, "password"] if case == "rejected" else ["password"]
    )
    assert entry.data["refresh_token"] == grants.latest
    assert panel.calls["Open"] == panel.calls["Close"] == 1


@pytest.mark.parametrize(
    "status,body",
    [
        (503, {}),
        (401, {}),
        (400, {"error": "invalid_client"}),
        (200, {"unexpected": "sensitive"}),
    ],
)
async def test_ambiguous_refresh_failure(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    grants: Grants,
    status: int,
    body: dict[str, str],
) -> None:
    """Do not erase a usable credential or retry a password on ambiguous responses."""
    saved = dict(entry.data)
    panel.fail["Token"] = (status, body)
    panel.calls.clear()
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    assert saved == entry.data and grants.requests[2:] == [saved["refresh_token"]]
    assert not panel.calls["Open"]
    panel.fail.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert grants.requests[-1] == saved["refresh_token"]


async def test_password_refused_after_invalid_grant(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, grants: Grants
) -> None:
    """Discard a rejected token but don't loop or submit a PIN on failed fallback."""
    grants.reject_refresh = grants.reject_password = True
    panel.calls.clear()
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert grants.requests[2:] == ["synthetic-refresh-2", "password"]
    assert (
        entry.data["refresh_token"] is None and entry.data["refresh_expires_at"] is None
    )
    assert not panel.calls["Open"]


async def test_reconfiguration_replaces_credential(
    hass: HomeAssistant, entry: ArmmeConfigEntry, grants: Grants
) -> None:
    """A new password grant without a refresh token must remove the old secret."""
    grants.access_only = True
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"password": "replacement", "panel_code": "0099"}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert (
        entry.data["refresh_token"] is None and entry.data["refresh_expires_at"] is None
    )
    assert grants.requests[2:] == ["password", "password"]


@pytest.mark.parametrize("operation", ["poll", "command", "rediscovery"])
async def test_rotation_survives_subsequent_failure(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    grants: Grants,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
) -> None:
    """Save a replacement even if a later HTTPS request or write fails."""
    coordinator = entry.runtime_data
    if operation == "rediscovery":
        panel.fail["PartitionStatusAll"] = (503, {})
        await coordinator.async_refresh()
        panel.fail.clear()
    panel.calls.clear()
    expire_access(monkeypatch)
    panel.fail[
        {
            "poll": "PartitionStatusAll",
            "command": "AwayArm",
            "rediscovery": "GetDeviceCapability",
        }[operation]
    ] = (503, {})
    if operation == "command":
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_mode(2, "away", None)
        assert panel.calls["AwayArm"] == 1
    else:
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
    assert grants.requests[2:] == ["synthetic-refresh-2"]
    assert entry.data["refresh_token"] == grants.latest
    assert (
        panel.calls["Open"] == panel.calls["Close"] == int(operation != "rediscovery")
    )
    panel.fail.clear()
    previous = grants.latest
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert grants.requests[-1] == previous
    assert panel.calls["AwayArm"] == int(operation == "command")


@pytest.mark.parametrize("changed", [False, True])
async def test_cancel_rotation(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    grants: Grants,
    monkeypatch: pytest.MonkeyPatch,
    changed: bool,
) -> None:
    """Wait for the SDK exchange but never continue the poll or overwrite a new login."""
    expire_access(monkeypatch)
    panel.calls.clear()
    panel.pause = "Token"
    async with asyncio.timeout(5):
        task = asyncio.create_task(entry.runtime_data.async_refresh())
        try:
            await panel.started.wait()
            if changed:
                hass.config_entries.async_update_entry(
                    entry,
                    data={
                        **entry.data,
                        "password": "new",
                        "refresh_token": "replacement",
                    },
                )
            task.cancel()
            await asyncio.sleep(0)
        finally:
            panel.resume.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert entry.data["refresh_token"] == ("replacement" if changed else grants.latest)
    assert not panel.calls["Open"] and not panel.calls["Close"]
    assert grants.requests[2:] == ["synthetic-refresh-2"]


async def test_running_command_cannot_retry_password(
    entry: ArmmeConfigEntry,
    panel: Panel,
    grants: Grants,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Active transactions never perform password fallback or replay commands."""
    expire_access(monkeypatch)
    grants.reject_refresh = True
    panel.calls.clear()
    with pytest.raises(HomeAssistantError) as error:
        await entry.runtime_data.async_set_mode(2, "away", None)
    assert error.value.translation_key == "auth"
    assert entry.data["refresh_token"] is None
    assert grants.requests[2:] == ["synthetic-refresh-2"]
    assert not panel.calls["Open"] and not panel.calls["AwayArm"]


async def test_recovery_during_listener_rotation(
    hass: HomeAssistant,
    panel: Panel,
    grants: Grants,
    radio: Broker,
    events: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reconnect must wait for the listener's new secret and discard stale telemetry."""
    entry = await _https(hass)
    await configure(hass, entry, mqtt_listener="communicator")
    await eventually(lambda: any(e["event"] == "subscribed" for e in events))
    coordinator = entry.runtime_data
    listener = coordinator.mqtt_listener
    assert listener is not None
    panel.fail["PartitionStatusAll"] = (503, {})
    await coordinator.async_refresh()
    outage_success = coordinator.last_update_success
    assert not outage_success
    panel.fail.clear()
    panel.calls.clear()
    previous = grants.latest
    start = len(grants.requests)
    expire_access(monkeypatch)
    panel.pause = "Token"
    async with asyncio.timeout(5):
        access = asyncio.create_task(listener._check_access(dt_util.utcnow()))
        try:
            await panel.started.wait()
            rotated = grants.latest
            poll = asyncio.create_task(coordinator.async_refresh())
            await asyncio.sleep(0)
        finally:
            panel.resume.set()
        await asyncio.gather(access, poll)
    assert grants.requests[start:] == [previous, rotated]
    assert entry.data["refresh_token"] == grants.latest
    assert panel.calls["ComStatus"] == panel.calls["Open"] == panel.calls["Close"] == 1
    assert coordinator.last_update_success
    radio.messages.put(("Status", _STATUS))
    await eventually(lambda: any(e["event"] == "update" for e in events))
    assert len(radio.clients) == 1 and not radio.clients[0].disconnect.called


async def test_replaced_password_during_refusal(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, grants: Grants
) -> None:
    """A rejected grant cannot trigger fallback with stale or replacement data."""
    grants.reject_refresh = True
    panel.calls.clear()
    panel.pause = "Token"
    async with asyncio.timeout(5):
        reload_entry = asyncio.create_task(
            hass.config_entries.async_reload(entry.entry_id)
        )
        try:
            await panel.started.wait()
            hass.config_entries.async_update_entry(
                entry,
                data={**entry.data, "password": "new", "refresh_token": "replacement"},
            )
        finally:
            panel.resume.set()
        assert not await reload_entry
    assert grants.requests[2:] == ["synthetic-refresh-2"]
    assert entry.data["refresh_token"] == "replacement" and not panel.calls["Open"]
