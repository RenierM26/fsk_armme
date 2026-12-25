"""Distinguish an unreachable ArmME host from a lost session acknowledgement."""

import asyncio
from datetime import timedelta
import socket
from time import monotonic
from typing import Never, TypedDict, Unpack

import aiohttp
from aiohttp.connector import Connection
from aiohttp.tracing import Trace
from pyfskelec import async_client
import pytest

from custom_components.fsk_armme.const import (
    CONF_OPEN_REJECTED,
    CONF_SESSION_UNCONFIRMED,
    DOMAIN,
)
from custom_components.fsk_armme.coordinator import (
    ArmmeConfigEntry,
    ArmmeDataUpdateCoordinator,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import issue_registry as ir

from .conftest import Panel, assert_entry_state, require_state
from .test_monitoring import configure, sensor
from .test_polling import GARAGE


class ConnectOptions(TypedDict):
    """Keyword arguments aiohttp passes to the connector."""

    traces: list[Trace]
    timeout: aiohttp.ClientTimeout


def _assert_update_failed(coordinator: ArmmeDataUpdateCoordinator) -> None:
    """Check this poll without narrowing the result of the next one."""
    assert not coordinator.last_update_success


def fail_connections(
    monkeypatch: pytest.MonkeyPatch, endpoint: str, count: int
) -> list[str]:
    """Refuse connections before aiohttp has a socket to send a POST on."""
    original = aiohttp.BaseConnector.connect
    attempts: list[str] = []

    async def connect(
        self: aiohttp.BaseConnector,
        req: aiohttp.ClientRequest,
        **kwargs: Unpack[ConnectOptions],
    ) -> Connection:
        if req.url.path == f"/api/DeviceConnection/{endpoint}":
            attempts.append(endpoint)
            if len(attempts) <= count:
                raise aiohttp.ClientConnectorError(
                    req.connection_key, OSError("offline")
                )
        return await original(self, req, **kwargs)

    monkeypatch.setattr(aiohttp.BaseConnector, "connect", connect)
    return attempts


async def test_unreachable_host_recovers_on_poll(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A real refused connection, followed by another offline poll, is not a session."""
    coordinator = entry.runtime_data
    with socket.socket() as offline, monkeypatch.context() as patch:
        offline.bind(("127.0.0.1", 0))
        patch.setattr(
            async_client,
            "DEFAULT_BASE_URL",
            f"http://127.0.0.1:{offline.getsockname()[1]}",
        )
        for _ in range(2):
            await coordinator.async_refresh()
            assert CONF_SESSION_UNCONFIRMED not in entry.data
            _assert_update_failed(coordinator)
            assert require_state(hass, GARAGE).state == "unavailable"
            assert panel.calls["Open"] == panel.calls["Close"] == 1
    panel.partitions[1]["AwayArmed"] = True
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert require_state(hass, GARAGE).state == "armed_away"
    assert panel.calls["Open"] == panel.calls["Close"] == 2


@pytest.mark.parametrize("stage", ["token", "capability", "extra"])
async def test_rediscovery_after_failed_preparation(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    """Re-read discovery data before the next session, including in multi-partition polls."""
    if stage == "extra":
        await configure(hass, entry, extra_partitions=["1"])
    coordinator = entry.runtime_data
    panel.calls.clear()
    if stage == "capability":
        panel.fail["GetDeviceCapability"] = 503, {}
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_mode(2, "away", None)
    else:
        expired = monotonic() + 3601
        monkeypatch.setattr(async_client, "monotonic", lambda: expired)
        panel.fail["Token"] = 503, {}
        await coordinator.async_refresh()
    _assert_update_failed(coordinator)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert panel.calls["Open"] == 0
    panel.fail.clear()
    panel.calls.clear()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert entry.runtime_data is coordinator
    assert coordinator.last_update_success
    assert panel.calls["list"] == panel.calls["GetDeviceCapability"] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == (2 if stage == "extra" else 1)
    assert panel.calls["AwayArm"] == 0


async def test_first_open_offline_uses_ha_setup_retry(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Network loss between discovery and the first Open is a retry, not a setup error."""
    fail_connections(monkeypatch, "Open", 1)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert panel.calls["Open"] == 1
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert panel.calls["Open"] == panel.calls["Close"] == 2


@pytest.mark.parametrize("action", ["arm", "bypass"])
async def test_offline_command_is_not_queued(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    action: str,
) -> None:
    """Only the next regular read may reconnect, not a pending command."""
    coordinator = entry.runtime_data
    fail_connections(monkeypatch, "Open", 1)
    if action == "arm":
        operation = coordinator.async_set_mode(2, "away", "0099")
    else:
        operation = coordinator.async_set_bypass(1, True)
    with pytest.raises(HomeAssistantError):
        await operation
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert require_state(hass, GARAGE).state == "unavailable"
    with pytest.raises(HomeAssistantError):
        await coordinator.async_set_bypass(1, True)
    await coordinator.async_refresh()
    assert require_state(hass, GARAGE).state == "disarmed"
    assert panel.calls["AwayArm"] == panel.calls["ZoneBypass"] == 0
    assert panel.calls["Open"] == panel.calls["Close"] == 2


@pytest.mark.parametrize("stage", ["renewal", "capability", "capability_renewal"])
async def test_offline_preparation_is_not_an_unconfirmed_write(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    stage: str,
) -> None:
    """The SDK can confirm Open was never sent, even on a refresh after a 401."""
    coordinator = entry.runtime_data
    panel.calls.clear()
    if stage == "renewal":
        expired = monotonic() + 3601
        monkeypatch.setattr(async_client, "monotonic", lambda: expired)
    elif stage == "capability_renewal":
        panel.fail["GetDeviceCapability"] = 401, {}
    endpoint = "GetDeviceCapability" if stage == "capability" else "Token"
    original = aiohttp.BaseConnector.connect

    async def offline(
        self: aiohttp.BaseConnector,
        req: aiohttp.ClientRequest,
        **kwargs: Unpack[ConnectOptions],
    ) -> Connection:
        if endpoint in req.url.path.split("/"):
            raise aiohttp.ServerDisconnectedError
        return await original(self, req, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(aiohttp.BaseConnector, "connect", offline)
        with pytest.raises(HomeAssistantError) as failure:
            await coordinator.async_set_mode(2, "away", None)
    assert failure.value.translation_key == "cannot_connect"
    assert panel.calls["Open"] == panel.calls["AwayArm"] == 0
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert require_state(hass, GARAGE).state == "unavailable"
    panel.fail.clear()
    await coordinator.async_refresh()
    assert panel.calls["list"] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert panel.calls["AwayArm"] == 0
    assert require_state(hass, GARAGE).state == "disarmed"


async def test_close_connects_once_link_returns(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A brief outage before sending Close must not strand a confirmed session."""
    connections = fail_connections(monkeypatch, "Close", 1)
    await entry.runtime_data.async_refresh()
    assert connections == ["Close", "Close"]
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert entry.runtime_data.last_update_success


async def test_outage_during_status_read_recovers_after_cleanup(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failed read plus failed socket acquisition for Close can recover safely."""
    monkeypatch.setattr(async_client, "_CLOSE_DELAYS", (0,))
    fail_connections(monkeypatch, "Close", 1)
    panel.fail["PartitionStatusAll"] = 503, {}
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "unavailable"
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    panel.fail.clear()
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "disarmed"
    assert panel.calls["Open"] == panel.calls["Close"] == 3


@pytest.mark.parametrize("endpoint", ["Open", "Close"])
async def test_reply_lost_after_dispatch_stays_blocked(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    endpoint: str,
) -> None:
    """A closed socket after the POST arrived is not proof of non-delivery."""
    original = aiohttp.ClientResponse.start

    async def start(
        self: aiohttp.ClientResponse, connection: Connection
    ) -> aiohttp.ClientResponse:
        response = await original(self, connection)
        if self.url.path == f"/api/DeviceConnection/{endpoint}":
            self.close()
            raise aiohttp.ServerDisconnectedError
        return response

    monkeypatch.setattr(aiohttp.ClientResponse, "start", start)
    await entry.runtime_data.async_refresh()
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    assert panel.calls["Open"] == 2
    assert panel.calls["Close"] == (2 if endpoint == "Close" else 1)
    before = panel.calls.copy()
    await entry.runtime_data.async_refresh()
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert panel.calls == before


async def test_scheduled_poll_reconnects_without_reload(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Let Core do the next poll without pressing retry or calling refresh again."""
    coordinator = entry.runtime_data
    coordinator.update_interval = timedelta(seconds=2)
    fail_connections(monkeypatch, "Open", 1)
    await coordinator.async_refresh()
    _assert_update_failed(coordinator)
    assert require_state(hass, GARAGE).state == "unavailable"
    panel.partitions[1]["AwayArmed"] = True
    recovered = asyncio.Event()
    remove = coordinator.async_add_listener(recovered.set)
    try:
        await asyncio.wait_for(recovered.wait(), timeout=6)
    finally:
        remove()
    assert entry.runtime_data is coordinator
    assert require_state(hass, GARAGE).state == "armed_away"
    assert panel.calls["Open"] == panel.calls["Close"] == 2


async def test_setup_timer_reconnects_without_user_action(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Let the real ConfigEntryNotReady retry run after a refused connection."""
    fail_connections(monkeypatch, "Open", 1)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    loaded = asyncio.Event()

    def check_loaded() -> None:
        if entry.state is ConfigEntryState.LOADED:
            loaded.set()

    remove = entry.async_on_state_change(check_loaded)
    try:
        await asyncio.wait_for(loaded.wait(), timeout=15)
    finally:
        remove()
    assert require_state(hass, GARAGE).state == "disarmed"
    assert panel.calls["Open"] == panel.calls["Close"] == 2


async def test_reconnect_rechecks_identity_and_refusal(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not use a saved PIN on another panel, or reopen after a new rejection."""
    coordinator = entry.runtime_data
    fail_connections(monkeypatch, "Open", 1)
    await coordinator.async_refresh()
    serial = panel.devices[0]["SerialNo"]
    panel.devices[0]["SerialNo"] = "DIFFERENT"
    await coordinator.async_refresh()
    _assert_update_failed(coordinator)
    assert panel.calls["Open"] == 1
    panel.devices[0]["SerialNo"] = serial
    panel.fail["Open"] = 200, {"Succeeded": False}
    await coordinator.async_refresh()
    assert entry.data[CONF_OPEN_REJECTED]
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    panel.fail.clear()
    await coordinator.async_refresh()
    assert panel.calls["Open"] == 2
    _assert_update_failed(coordinator)


@pytest.mark.parametrize(
    "before_send", [True, False], ids=["connecting", "waiting_for_reply"]
)
async def test_total_timeout_requires_connection_evidence(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    before_send: bool,
) -> None:
    """The same total timeout is retryable during connect but not after dispatch."""
    coordinator = entry.runtime_data
    with monkeypatch.context() as patch:
        patch.setattr(coordinator.client, "_timeout", aiohttp.ClientTimeout(total=0.15))
        if before_send:
            # A new loopback endpoint forces a fresh connector instead of pool reuse.
            patch.setattr(async_client, "DEFAULT_BASE_URL", "http://127.0.0.1:1")

            async def stall(
                self: aiohttp.TCPConnector,
                req: aiohttp.ClientRequest,
                traces: list[Trace],
                _timeout: aiohttp.ClientTimeout,
            ) -> Never:
                await asyncio.Future[Never]()

            patch.setattr(aiohttp.TCPConnector, "_create_connection", stall)
        else:
            panel.pause = "Open"
        try:
            await coordinator.async_refresh()
        finally:
            panel.resume.set()
    _assert_update_failed(coordinator)
    assert panel.calls["Open"] == (1 if before_send else 2)
    assert bool(entry.data.get(CONF_SESSION_UNCONFIRMED)) is not before_send
    await coordinator.async_refresh()
    assert panel.calls["Open"] == 2
    assert coordinator.last_update_success is before_send


async def test_cancelled_unsent_open_recovers(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Let the SDK settle a cancelled Open that never acquired a connection."""
    coordinator = entry.runtime_data
    started = asyncio.Event()
    release = asyncio.Event()

    async def refuse(
        self: aiohttp.BaseConnector,
        req: aiohttp.ClientRequest,
        **kwargs: Unpack[ConnectOptions],
    ) -> Never:
        started.set()
        await release.wait()
        raise aiohttp.ClientConnectorError(req.connection_key, OSError("offline"))

    with monkeypatch.context() as patch:
        patch.setattr(aiohttp.BaseConnector, "connect", refuse)
        poll = asyncio.create_task(coordinator.async_refresh())
        await asyncio.wait_for(started.wait(), timeout=2)
        poll.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await poll
    _assert_update_failed(coordinator)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert panel.calls["Open"] == 1
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert panel.calls["Open"] == panel.calls["Close"] == 2


async def test_unsent_close_does_not_permit_reopening(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the network never returns for Close there really is an open session."""
    monkeypatch.setattr(async_client, "_CLOSE_DELAYS", (0, 0))
    attempts = fail_connections(monkeypatch, "Close", 3)
    await entry.runtime_data.async_refresh()
    assert len(attempts) == 3
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == 2
    assert panel.calls["Close"] == 1


async def test_command_and_close_are_each_sent_once(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An outage during cleanup must never replay a write or a delivered Close."""
    monkeypatch.setattr(async_client, "_CLOSE_DELAYS", (0, 0))
    attempts = fail_connections(monkeypatch, "Close", 2)
    await entry.runtime_data.async_set_mode(2, "away", None)
    assert len(attempts) == 3
    assert panel.calls["AwayArm"] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert require_state(hass, GARAGE).state == "armed_away"
    assert CONF_SESSION_UNCONFIRMED not in entry.data


async def test_extra_reconnect_preserves_monitoring_options(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Losing the first connection stops the batch without raising a Repair."""
    await configure(
        hass, entry, extra_partitions=["1"], read_only=True, communicator_interval=0
    )
    coordinator = entry.runtime_data
    other = sensor(hass, "partition-1-zone-1")
    panel.calls.clear()
    fail_connections(monkeypatch, "Open", 1)
    await coordinator.async_refresh()
    assert (
        require_state(hass, other).state
        == require_state(hass, GARAGE).state
        == "unavailable"
    )
    assert panel.calls["Open"] == 0
    assert (
        ir.async_get(hass).async_get_issue(DOMAIN, f"access_{entry.entry_id}") is None
    )

    await coordinator.async_refresh()
    assert coordinator.partition == 2 and coordinator.extra_partitions == (1,)
    assert require_state(hass, other).state == "on"
    assert require_state(hass, GARAGE).state == "disarmed"
    assert panel.calls["Open"] == panel.calls["Close"] == panel.calls["ComStatus"] == 2
    with pytest.raises(ServiceValidationError) as error:
        await coordinator.async_set_mode(2, "stay", None, stay_id=2)
    assert error.value.translation_key == "read_only"
    assert panel.calls["StayArm"] == 0


async def test_reconnect_honors_revoked_extra_access(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Do not use cached access for an extra partition after reconnecting."""
    await configure(hass, entry, extra_partitions=["1"])
    other = sensor(hass, "partition-1-zone-1")
    panel.calls.clear()
    fail_connections(monkeypatch, "Open", 1)
    await entry.runtime_data.async_refresh()
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.extra_partitions == ()
    assert panel.calls["Open"] == panel.calls["Close"] == panel.calls["ZoneStatus"] == 1
    assert require_state(hass, other).state == "unavailable"
    assert require_state(hass, GARAGE).state == "disarmed"


async def test_access_change_during_optional_read_stops_batch(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A changed set of targets must not be mixed into an existing poll."""
    await configure(hass, entry, extra_partitions=["1"])
    coordinator = entry.runtime_data
    panel.calls.clear()
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    panel.fail["ZoneStatus"] = 503, {}
    await coordinator.async_refresh()
    _assert_update_failed(coordinator)
    assert coordinator.extra_partitions == ()
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert panel.calls["list"] == 1
    panel.fail.clear()
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.extra_zones == {}
    assert panel.calls["Open"] == panel.calls["Close"] == 2


async def test_lost_close_after_reconnect_reports_repair(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pre-connect failure must not excuse the next transaction's lost Close."""
    await configure(hass, entry, extra_partitions=["1"])
    panel.calls.clear()
    fail_connections(monkeypatch, "Open", 1)
    await entry.runtime_data.async_refresh()
    panel.fail["Close"] = 503, {}
    await entry.runtime_data.async_refresh()
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"access_{entry.entry_id}")
    assert issue is not None
    assert issue.active and issue.translation_key == "session"
    panel.fail.clear()
    await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == panel.calls["Close"] == 1


async def test_pin_change_during_reconnect_stops_open(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Never pair a new code with a login started before reconfiguration."""
    coordinator = entry.runtime_data
    fail_connections(monkeypatch, "Open", 1)
    await coordinator.async_refresh()
    panel.pause = "GetDeviceCapability"
    async with asyncio.timeout(5):
        poll = asyncio.create_task(coordinator.async_refresh())
        try:
            await panel.started.wait()
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, "panel_code": "0099"}
            )
        finally:
            panel.resume.set()
        await poll
    _assert_update_failed(coordinator)
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert [p["PanelCode"] for name, p in panel.posts if name == "Open"][-1] == "0099"
