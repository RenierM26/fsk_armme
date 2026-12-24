"""One HTTPS polling and command lifecycle per ArmME config entry."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Literal

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from pyfskelec import (
    ArmMEAuthError,
    ArmMERequestError,
    CommandRejectedError,
    DeviceCapability,
    DeviceProperties,
    DeviceSummary,
    PanelSessionError,
    PartitionStatus,
    ZoneStatus,
)
from pyfskelec.async_client import MonitoringSnapshot

from .api import create_client, matches_entry, valid_panel_code
from .const import (
    CONF_DEVICE_ID,
    CONF_PANEL_CODE,
    CONF_PARTITION,
    CONF_UPDATE_INTERVAL,
    DEFAULT_PARTITION,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MIN_UPDATE_INTERVAL,
)

_LOGGER = logging.getLogger(__name__)

type ArmmeConfigEntry = ConfigEntry[ArmmeDataUpdateCoordinator]
type Mode = Literal["stay", "away", "sleep", "disarm"]


class ArmmeDataUpdateCoordinator(DataUpdateCoordinator[MonitoringSnapshot]):
    """Share immutable snapshots; never retain a panel session ID."""

    device: DeviceSummary
    properties: DeviceProperties
    capability: DeviceCapability

    def __init__(self, hass: HomeAssistant, entry: ArmmeConfigEntry) -> None:
        """Reuse v1 option keys and the partition fallback used by older entries."""
        seconds = entry.options.get(CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL.total_seconds())
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="ArmME",
            update_interval=max(MIN_UPDATE_INTERVAL, timedelta(seconds=int(seconds))),
            always_update=False,
        )
        self.entry = entry
        self.partition = int(
            entry.options.get(CONF_PARTITION, entry.data.get(CONF_PARTITION, DEFAULT_PARTITION))
        )
        self.client = create_client(hass)
        # Extend the SDK transaction boundary through state publication and unload.
        self._transaction = asyncio.Lock()
        self._closing = False

    async def _async_setup(self) -> None:
        """Resolve identity and capabilities once, not on every poll."""
        data = self.entry.data
        if not valid_panel_code(data[CONF_PANEL_CODE]):
            raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="invalid_code")
        try:
            await self.client.login_password(data[CONF_USERNAME], data[CONF_PASSWORD])
            device = await self.client.get_device_by_id(int(data[CONF_DEVICE_ID]))
            if device is None or not matches_entry(device, data):
                raise ConfigEntryError(translation_domain=DOMAIN, translation_key="device_missing")
            self.device = device
            self.properties = await self.client.get_device_properties(device.device_id)
            self.capability = await self.client.get_device_capability(device.device_id)
        except ArmMEAuthError:
            raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="auth") from None
        except ArmMERequestError:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from None
        if self.capability.device_type_id != device.device_type_id:
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="bad_capability")
        if self.partition < 1 or (
            self.capability.partitions and self.partition > self.capability.partitions
        ):
            raise ConfigEntryError(translation_domain=DOMAIN, translation_key="invalid_partition")

    async def _async_update_data(self) -> MonitoringSnapshot:
        """Let the SDK own open/read/close, including cancellation and optional COM."""
        async with self._transaction:
            if self._closing:
                raise UpdateFailed("Entry unloading")
            try:
                return await self.client.read_snapshot(
                    self.device, self.entry.data[CONF_PANEL_CODE], partition=self.partition
                )
            except ArmMEAuthError:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="auth"
                ) from None
            except PanelSessionError:
                # On first refresh, do not let HA retry with a fresh, unguarded client.
                raise ConfigEntryError(
                    translation_domain=DOMAIN, translation_key="session"
                ) from None
            except CommandRejectedError:
                raise ConfigEntryError(
                    translation_domain=DOMAIN, translation_key="open_rejected"
                ) from None
            except ArmMERequestError:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="cannot_connect"
                ) from None

    def partition_status(self, number: int) -> PartitionStatus | None:
        """Never substitute the first partition for a missing row."""
        return (
            self.data.partitions[number - 1] if 1 <= number <= len(self.data.partitions) else None
        )

    def zone_status(self, number: int) -> ZoneStatus | None:
        """Zone rows are scoped to the selected partition."""
        if self.data.partition_available and 1 <= number <= len(self.data.zones):
            return self.data.zones[number - 1]
        return None

    def can_control(self, partition: int) -> bool:
        """Only advertise writes on an explicitly supported HTTPS target."""
        cap = self.capability
        return (
            self.device.is_rest is True
            and cap.rest_api is not False
            and cap.has_panel is not False
            and 1 <= partition <= cap.partitions
            and (
                not self.device.partition_access
                or any(access.partition == partition for access in self.device.partition_access)
            )
        )

    def can_bypass(self, zone: int) -> bool:
        """Only expose switches for zones the SDK can verify."""
        cap = self.capability
        return (
            self.can_control(self.partition)
            and cap.zone_bypass
            and cap.zone_status
            and 1 <= zone <= cap.zones
        )

    @asynccontextmanager
    async def _command(self) -> AsyncIterator[None]:
        """Translate failures without logging provider messages or retrying a write."""
        async with self._transaction:
            if self._closing or not self.last_update_success:
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="unavailable")
            try:
                yield
            except asyncio.CancelledError:
                # The SDK settles any in-flight POST, but a cancelled write might
                # still have reached the panel. Only a later read can confirm it.
                self.async_set_update_error(
                    HomeAssistantError(translation_domain=DOMAIN, translation_key="unconfirmed")
                )
                raise
            except ArmMEAuthError:
                self.entry.async_start_reauth(self.hass)
                error = HomeAssistantError(translation_domain=DOMAIN, translation_key="auth")
                self.async_set_update_error(error)
                raise error from None
            except CommandRejectedError:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="rejected"
                ) from None
            except ArmMERequestError as err:
                # A write may have reached the panel. Do not present old data as current.
                key = "session" if isinstance(err, PanelSessionError) else "unconfirmed"
                error = HomeAssistantError(translation_domain=DOMAIN, translation_key=key)
                self.async_set_update_error(error)
                raise error from None

    @callback
    def _publish_observation(self, snapshot: MonitoringSnapshot) -> None:
        """A confirmed row must not reset the full poll timer for unrelated rows."""
        if snapshot != self.data:
            self.data = snapshot
            self.async_update_listeners()

    async def async_set_mode(self, number: int, mode: Mode, code: str | None) -> None:
        """Use the SDK's post-command observation, not an optimistic state."""
        pin = self.entry.data[CONF_PANEL_CODE] if code is None else code
        if not valid_panel_code(pin):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="invalid_code")
        async with self._command():
            if not self.can_control(number) or self.partition_status(number) is None:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="rejected")
            status = await self.client.set_partition_mode(
                self.device, pin, partition=number, mode=mode
            )
            parts = list(self.data.partitions)
            parts[number - 1] = status
            self._publish_observation(replace(self.data, partitions=tuple(parts)))

    async def async_set_bypass(self, number: int, bypass: bool) -> None:
        """Always let the SDK start a new verified transaction for a zone."""
        async with self._command():
            if not self.can_bypass(number) or self.zone_status(number) is None:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="rejected")
            status = await self.client.set_zone_bypass_verified(
                self.device,
                self.entry.data[CONF_PANEL_CODE],
                partition=self.partition,
                zone=number,
                bypass=bypass,
            )
            zones = list(self.data.zones)
            zones[number - 1] = status
            self._publish_observation(replace(self.data, zones=tuple(zones)))

    async def async_drain(self) -> None:
        """Stop accepting work and wait for the current transaction to settle."""
        self._closing = True
        async with self._transaction:
            pass
