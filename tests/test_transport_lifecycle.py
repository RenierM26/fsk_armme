"""Verify the coordinator's per-entry HTTP session lifetime using Home Assistant."""

import asyncio

import aiohttp
import pytest

from custom_components.fsk_armme import transport
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import (
    async_create_clientsession,
    async_get_clientsession,
)

from .conftest import Panel
from .test_connectivity import fail_connections


def _assert_session_open(session: aiohttp.ClientSession) -> None:
    """The current session must still have a live connector."""
    assert not session.closed
    assert session.connector is not None
    assert not session.connector.closed


async def test_failed_setup_releases_each_session(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Core must detach every failed attempt, not just the last one at shutdown."""
    shared = async_get_clientsession(hass)
    sessions = [entry.runtime_data._transport.session]

    def record_session(
        hass: HomeAssistant, *, auto_cleanup: bool, cookie_jar: aiohttp.DummyCookieJar
    ) -> aiohttp.ClientSession:
        session = async_create_clientsession(
            hass, auto_cleanup=auto_cleanup, cookie_jar=cookie_jar
        )
        assert session is not shared and session.connector is shared.connector
        sessions.append(session)
        return session

    monkeypatch.setattr(transport, "async_create_clientsession", record_session)
    fail_connections(monkeypatch, "Open", 3)
    for attempt in range(1, 4):
        assert not await hass.config_entries.async_reload(entry.entry_id)
        assert entry.state is ConfigEntryState.SETUP_RETRY
        assert len(sessions) == attempt + 1
        assert all(s.closed and s.connector is None for s in sessions)
        _assert_session_open(shared)

    assert await hass.config_entries.async_reload(entry.entry_id)
    _assert_session_open(sessions[-1])
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert all(s.closed for s in sessions)
    _assert_session_open(shared)


async def test_unload_detaches_only_after_close_settles(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Allow one in-flight Close to finish before Core detaches the session."""
    coordinator = entry.runtime_data
    session = coordinator._transport.session
    shared = async_get_clientsession(hass)
    draining = asyncio.Event()
    drain = coordinator.async_drain

    async def observe_drain() -> None:
        draining.set()
        await drain()
        _assert_session_open(session)

    monkeypatch.setattr(coordinator, "async_drain", observe_drain)
    panel.pause = "Close"
    async with asyncio.timeout(8):
        poll = asyncio.create_task(coordinator.async_refresh())
        try:
            await panel.started.wait()
            unload = asyncio.create_task(
                hass.config_entries.async_unload(entry.entry_id)
            )
            await draining.wait()
            _assert_session_open(session)
            assert not unload.done()
        finally:
            panel.resume.set()
        await poll
        assert await unload

    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert session.closed and session.connector is None
    _assert_session_open(shared)
