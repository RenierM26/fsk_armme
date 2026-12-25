"""Verify the coordinator's per-entry HTTP session lifetime using Home Assistant."""

import asyncio

from custom_components.fsk_armme import transport
from homeassistant.config_entries import ConfigEntryState
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .test_connectivity import fail_connections


async def test_failed_setup_releases_each_session(hass, entry, panel, monkeypatch):
    """Core must detach every failed attempt, not just the last one at shutdown."""
    shared = async_get_clientsession(hass)
    sessions = [entry.runtime_data._transport.session]
    create_session = transport.async_create_clientsession

    def record_session(*args, **kwargs):
        session = create_session(*args, **kwargs)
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
        assert not shared.closed and not shared.connector.closed

    assert await hass.config_entries.async_reload(entry.entry_id)
    assert not sessions[-1].closed
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert all(s.closed for s in sessions)
    assert not shared.closed and not shared.connector.closed


async def test_unload_detaches_only_after_close_settles(
    hass, entry, panel, monkeypatch
):
    """Allow one in-flight Close to finish before Core detaches the session."""
    coordinator = entry.runtime_data
    session = coordinator._transport.session
    shared = async_get_clientsession(hass)
    draining = asyncio.Event()
    drain = coordinator.async_drain

    async def observe_drain():
        draining.set()
        await drain()
        assert not session.closed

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
            assert not session.closed and not unload.done()
        finally:
            panel.resume.set()
        await poll
        assert await unload

    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert session.closed and session.connector is None
    assert not shared.closed and not shared.connector.closed
