"""Isolate the coordinator's HTTP session on Home Assistant's connection pool."""

import aiohttp

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_create_clientsession


class PanelTransport:
    """Keep the session on the entry, independent of SDK client replacement."""

    def __init__(self, hass: HomeAssistant) -> None:
        """Let Core own cleanup on both retries and normal unload."""
        # Created during entry setup: Core detaches this session on failed
        # setup and after async_unload_entry drains the transaction. Calling
        # close() ourselves would also close Home Assistant's shared connector.
        self.session = async_create_clientsession(
            hass,
            auto_cleanup=True,
            cookie_jar=aiohttp.DummyCookieJar(),
        )
