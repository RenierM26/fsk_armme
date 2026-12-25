"""Distinguish failure to connect from losing a reply to a panel POST."""

import asyncio
from types import SimpleNamespace

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession

_OPEN = "/api/DeviceConnection/Open"
_CLOSE = "/api/DeviceConnection/Close"
_CONNECT_ERRORS = (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError)
_CLOSE_DELAYS = (1, 2, 4, 8)


async def _connecting(
    session: aiohttp.ClientSession, context: SimpleNamespace, params: object
) -> None:
    context.connecting = True


async def _connected(
    session: aiohttp.ClientSession, context: SimpleNamespace, params: object
) -> None:
    context.connecting = False


async def _deliver_close(
    request: aiohttp.ClientRequest, handler: aiohttp.ClientHandlerType
) -> aiohttp.ClientResponse:
    """Allow a brief link outage before sending the SDK's single Close."""
    if request.method == "POST" and request.url.path == _CLOSE:
        # Only retry socket acquisition. The original request's total timeout
        # still applies. Never retry a write, a lost response or an HTTP error.
        for delay in _CLOSE_DELAYS:
            try:
                return await handler(request)
            except aiohttp.ClientSSLError:
                raise
            except _CONNECT_ERRORS:
                await asyncio.sleep(delay)
    return await handler(request)


class PanelTransport:
    """Observe one coordinator's serialized requests without retaining request data."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Keep the pool HA-owned, but isolate traces and cleanup per entry."""
        self.open_unsent = False
        trace = aiohttp.TraceConfig()
        trace.on_connection_queued_start.append(_connecting)
        trace.on_connection_queued_end.append(_connected)
        trace.on_connection_create_start.append(_connecting)
        trace.on_connection_create_end.append(_connected)
        trace.on_request_exception.append(self._request_failed)
        # Created during entry setup: Core detaches this session on failed
        # setup and after async_unload_entry drains the transaction. Calling
        # close() ourselves would also close Home Assistant's shared connector.
        self.session = async_create_clientsession(
            hass,
            auto_cleanup=True,
            cookie_jar=aiohttp.DummyCookieJar(),
            trace_configs=[trace],
            middlewares=[_deliver_close],
        )

    async def _request_failed(
        self,
        session: aiohttp.ClientSession,
        context: SimpleNamespace,
        params: aiohttp.TraceRequestExceptionParams,
    ) -> None:
        """Observe connect failures before the SDK strips transport details."""
        # A total timeout is only conclusive while still waiting for the pool
        # or creating the connection. Once connected, assume possible delivery.
        if (
            params.method == "POST"
            and params.url.path == _OPEN
            and (
                isinstance(params.exception, _CONNECT_ERRORS)
                or getattr(context, "connecting", False)
            )
        ):
            self.open_unsent = True
