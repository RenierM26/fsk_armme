"""Keep one HTTPS grant per entry, independent of the MQTT broker login."""

import asyncio
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from typing import Any

from pyfskelec import ArmMERefreshError, ArmMERequestError, RefreshCredential
from pyfskelec.async_client import AsyncArmMEClient

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback

_REFRESH = "refresh_token"
_DEADLINE = "refresh_expires_at"


def refresh_data(client: AsyncArmMEClient) -> dict[str, str | float | None]:
    """Replace the secret and absolute deadline together, including on reauth."""
    credential = client.export_refresh_credential()
    return {
        _REFRESH: credential.refresh_token if credential else None,
        _DEADLINE: credential.expires_at if credential else None,
    }


def form_data(data: Mapping[str, Any]) -> dict[str, Any]:
    """Compare form inputs without the two fields changed by grant rotation."""
    return {
        key: value for key, value in data.items() if key not in (_REFRESH, _DEADLINE)
    }


def _saved(data: Mapping[str, Any]) -> RefreshCredential | None:
    """Never submit a partial record or turn a damaged deadline into no expiry."""
    try:
        return RefreshCredential(data[_REFRESH], data[_DEADLINE])
    except KeyError, ValueError:
        return None


class EntryAuth:
    """Share the SDK client and its exact entry binding with any event listener."""

    client: AsyncArmMEClient

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        """Keep the access token in the SDK; only a refresh grant survives reload."""
        self.hass = hass
        self.entry = entry
        self.data = entry.data
        # A reconnect replaces the SDK client and its transaction lock. Do
        # not let the MQTT listener refresh the previous client concurrently.
        self.access_lock = asyncio.Lock()
        self._writing: Mapping[str, Any] | None = None

    @property
    def saving(self) -> bool:
        """Recognize our own synchronous entry notification, not a consent change."""
        return self._writing is not None and self.entry.data == self._writing

    @callback
    def _save(self) -> None:
        """Never overwrite new credentials, a PIN guard or a removed entry."""
        entries = self.hass.config_entries
        if (
            self.entry.data is not self.data
            or entries.async_get_entry(self.entry.entry_id) is not self.entry
        ):
            return
        updates = refresh_data(self.client)
        if all(self.data.get(k) == v for k, v in updates.items()):
            return
        self._writing = {**self.data, **updates}
        try:
            entries.async_update_entry(self.entry, data=self._writing)
            if self.saving:
                self.data = self.entry.data
        finally:
            self._writing = None

    @contextmanager
    def track(self) -> Iterator[None]:
        """Commit rotations or retirement even after a later failure or cancellation."""
        previous = self.client.export_refresh_credential()
        try:
            yield
        finally:
            if self.client.export_refresh_credential() != previous:
                self._save()

    async def async_login(self, client: AsyncArmMEClient) -> None:
        """Install a fresh client only after a grant; retain a working one on outage."""
        async with self.access_lock:
            if self.entry.data is not self.data:
                raise ArmMERequestError("Entry changed")
            try:
                if (saved := _saved(self.data)) is not None:
                    try:
                        await client.login_refresh(saved)
                    except ArmMERefreshError:
                        # Never reuse a retired grant even if fallback fails.
                        self.client = client
                        self._save()
                        if self.entry.data is not self.data:
                            raise ArmMERequestError("Entry changed") from None
                    else:
                        return
                await client.login_password(
                    self.data[CONF_USERNAME], self.data[CONF_PASSWORD]
                )
            finally:
                # The SDK settles a rotating exchange even on cancellation.
                if client.auth_diagnostics.last_grant_type is not None:
                    self.client = client
                    self._save()
