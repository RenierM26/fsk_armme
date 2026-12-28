"""Isolate the coordinator's HTTP session on Home Assistant's connection pool."""

from collections.abc import Callable
from typing import TypedDict

import aiohttp
from pyfskelec.async_client import wifi_scan_trace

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
            options["trace_configs"] = [wifi_scan_trace(on_scan)]

        # Created during entry setup: Core detaches this session on failed
        # setup and after async_unload_entry drains the transaction. Calling
        # close() ourselves would also close Home Assistant's shared connector.
        self.session = async_create_clientsession(
            hass,
            auto_cleanup=True,
            cookie_jar=aiohttp.DummyCookieJar(),
            **options,
        )
