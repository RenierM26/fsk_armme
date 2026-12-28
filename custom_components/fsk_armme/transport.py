"""Isolate the coordinator's HTTP session on Home Assistant's connection pool."""

from collections.abc import Callable
from types import SimpleNamespace
from typing import TypedDict

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession


class _SessionOptions(TypedDict, total=False):
    """Extra session options used only for entries with scans enabled."""

    trace_configs: list[aiohttp.TraceConfig]


class PanelTransport:
    """Keep the session on the entry, independent of SDK client replacement."""

    def __init__(
        self, hass: HomeAssistant, on_scan: Callable[[], None] | None = None
    ) -> None:
        """Let Core own cleanup on both retries and normal unload."""
        options: _SessionOptions = {}
        if on_scan is not None:
            # The SDK can skip a requested scan or fail after dispatch. Observe
            # only the outgoing method/path; never read or log the payload.
            async def sent(
                _session: aiohttp.ClientSession,
                _context: SimpleNamespace,
                params: aiohttp.TraceRequestHeadersSentParams,
            ) -> None:
                if (
                    params.method == "POST"
                    and params.url.path == "/api/AlarmSystem/Wifi/Scan"
                ):
                    on_scan()

            trace = aiohttp.TraceConfig()
            trace.on_request_headers_sent.append(sent)
            options["trace_configs"] = [trace]

        # Created during entry setup: Core detaches this session on failed
        # setup and after async_unload_entry drains the transaction. Calling
        # close() ourselves would also close Home Assistant's shared connector.
        self.session = async_create_clientsession(
            hass,
            auto_cleanup=True,
            cookie_jar=aiohttp.DummyCookieJar(),
            **options,
        )
