"""One HTTPS polling and command lifecycle per ArmME config entry."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Literal

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from pyfskelec import (
    ArmMEAuthError,
    ArmMERequestError,
    CommandRejectedError,
    DeviceCapability,
    DeviceProperties,
    DeviceSummary,
    PanelOpenRejectedError,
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
from .session_recovery import blocked_reason, defer_session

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
            # Core takes its comparison snapshot before it waits on our lock.
            # A command may publish a new state or availability in that window.
            always_update=True,
        )
        self.entry = entry
        self.partition = int(
            entry.options.get(CONF_PARTITION, entry.data.get(CONF_PARTITION, DEFAULT_PARTITION))
        )
        self.client = create_client(hass)
        # Extend the SDK transaction boundary through state publication and unload.
        self._transaction = asyncio.Lock()
        self._closing = False
        self._last_published: tuple[bool, MonitoringSnapshot | None] | None = None

    @callback
    def async_update_listeners(self) -> None:
        """Compare with what listeners actually saw, including command errors."""
        current = (self.last_update_success, self.data)
        if current == self._last_published:
            return
        self._last_published = current
        super().async_update_listeners()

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
        try:
            return await self._read_snapshot()
        except asyncio.CancelledError:
            # Core re-raises cancellation without notifying entities, even when
            # it sets last_update_success to False. Publish before that happens.
            key = blocked_reason(self.entry) or "cannot_connect"
            self.async_set_update_error(
                HomeAssistantError(translation_domain=DOMAIN, translation_key=key)
            )
            raise

    @callback
    def _record_open_rejection(self, pin: str) -> bool:
        """Do not block a replacement PIN or mistake a one-off PIN for the saved one."""
        if pin != self.entry.data[CONF_PANEL_CODE]:
            return False
        defer_session(self.hass, self.entry, rejected=True)
        return True

    @callback
    def _record_cancellation(self, pin: str, err: asyncio.CancelledError) -> None:
        """Check the settled transaction before letting the next operation proceed."""
        if self.client.panel_session_pending(self.device.device_id):
            # A pending session belongs to the device, regardless of PIN changes.
            defer_session(self.hass, self.entry)
        elif isinstance(err.__cause__, PanelOpenRejectedError):
            self._record_open_rejection(pin)

    async def _read_snapshot(self) -> MonitoringSnapshot:
        """Check SDK cleanup only for the task that acquired the transaction."""
        async with self._transaction:
            if self._closing:
                raise UpdateFailed("Entry unloading")
            if reason := blocked_reason(self.entry):
                raise UpdateFailedUnreachable(translation_domain=DOMAIN, translation_key=reason)
            pin = self.entry.data[CONF_PANEL_CODE]
            try:
                return await self.client.read_snapshot(self.device, pin, partition=self.partition)
            except asyncio.CancelledError as err:
                self._record_cancellation(pin, err)
                raise
            except ArmMEAuthError:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="auth"
                ) from None
            except (PanelSessionError, PanelOpenRejectedError) as err:
                if isinstance(err, PanelOpenRejectedError):
                    self._record_open_rejection(pin)
                    key = "open_rejected"
                else:
                    defer_session(self.hass, self.entry)
                    key = "session"
                if self.entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
                    raise ConfigEntryError(translation_domain=DOMAIN, translation_key=key) from None
                raise UpdateFailedUnreachable(
                    translation_domain=DOMAIN, translation_key=key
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
        return self._control_blocked_reason(partition) is None

    def _control_blocked_reason(self, partition: int) -> str | None:
        """Use the SDK's account scope without disclosing assignments or roles."""
        if self.device.is_rest is not True:
            return "https_device_not_confirmed"
        if self.capability.rest_api is False:
            return "rest_api_disabled"
        if self.capability.has_panel is False:
            return "panel_not_present"
        if not 1 <= partition <= self.capability.partitions:
            return "partition_not_controllable"
        if not self.device.has_partition_access(partition):
            return "partition_not_in_access_list"
        return None

    @property
    def bypass_blocked_reason(self) -> str | None:
        """Explain capability and access checks without exposing a zone or panel name."""
        if reason := self._control_blocked_reason(self.partition):
            return reason
        if not self.capability.zone_bypass:
            return "zone_bypass_not_advertised"
        if not self.capability.zone_status:
            return "zone_status_not_advertised"
        if self.capability.zones < 1:
            return "zone_count_missing"
        if not self.last_update_success or not self.data.partition_available:
            return "partition_unavailable"
        if not self.data.zones:
            return "no_zone_rows"
        return None

    def can_bypass(self, zone: int) -> bool:
        """Registration is independent of permission to send a verified command."""
        return self.bypass_blocked_reason is None and 1 <= zone <= self.capability.zones

    @asynccontextmanager
    async def _command(self, pin: str) -> AsyncIterator[None]:
        """Translate failures without logging provider messages or retrying a write."""
        async with self._transaction:
            if self._closing or not self.last_update_success or blocked_reason(self.entry):
                raise HomeAssistantError(translation_domain=DOMAIN, translation_key="unavailable")
            try:
                yield
            except asyncio.CancelledError as err:
                # A cancelled write may still have reached the panel.
                self._record_cancellation(pin, err)
                key = blocked_reason(self.entry) or "unconfirmed"
                self.async_set_update_error(
                    HomeAssistantError(translation_domain=DOMAIN, translation_key=key)
                )
                raise
            except ArmMEAuthError:
                self.entry.async_start_reauth(self.hass)
                error = HomeAssistantError(translation_domain=DOMAIN, translation_key="auth")
                self.async_set_update_error(error)
                raise error from None
            except PanelOpenRejectedError:
                if self._record_open_rejection(pin):
                    error = HomeAssistantError(
                        translation_domain=DOMAIN, translation_key="open_rejected"
                    )
                    self.async_set_update_error(error)
                    raise error from None
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="rejected"
                ) from None
            except CommandRejectedError:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="rejected"
                ) from None
            except ArmMERequestError as err:
                # A write may have reached the panel. Do not present old data as current.
                key = "unconfirmed"
                if isinstance(err, PanelSessionError):
                    defer_session(self.hass, self.entry)
                    key = "session"
                error = HomeAssistantError(translation_domain=DOMAIN, translation_key=key)
                self.async_set_update_error(error)
                raise error from None

    @callback
    def _publish_observation(self, snapshot: MonitoringSnapshot) -> None:
        """A confirmed row must not reset the full poll timer for unrelated rows."""
        self.data = snapshot
        self.async_update_listeners()

    async def async_set_mode(self, number: int, mode: Mode, code: str | None) -> None:
        """Use the SDK's post-command observation, not an optimistic state."""
        pin = self.entry.data[CONF_PANEL_CODE] if code is None else code
        if not valid_panel_code(pin):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="invalid_code")
        async with self._command(pin):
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
        pin = self.entry.data[CONF_PANEL_CODE]
        async with self._command(pin):
            if not self.can_bypass(number) or self.zone_status(number) is None:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="rejected")
            status = await self.client.set_zone_bypass_verified(
                self.device,
                pin,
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
