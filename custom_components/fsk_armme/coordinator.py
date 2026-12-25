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
    DeviceSummary,
    PanelOpenRejectedError,
    PanelSessionError,
    PartitionStatus,
    ZoneStatus,
)
from pyfskelec.async_client import MonitoringSnapshot
from pyfskelec.models import DeviceConfigNames

from .api import (
    async_get_panel_names,
    configured_partition,
    create_client,
    matches_entry,
    valid_panel_code,
)
from .const import (
    COMMUNICATOR_INTERVAL,
    CONF_COM_INTERVAL,
    CONF_DEVICE_ID,
    CONF_EXTRA_PARTITIONS,
    CONF_PANEL_CODE,
    CONF_READ_ONLY,
    CONF_UPDATE_INTERVAL,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MIN_UPDATE_INTERVAL,
)
from .session_recovery import blocked_reason, defer_session
from .transport import PanelTransport

_LOGGER = logging.getLogger(__name__)

type ArmmeConfigEntry = ConfigEntry[ArmmeDataUpdateCoordinator]
type Mode = Literal["stay", "away", "sleep", "disarm"]


class ArmmeDataUpdateCoordinator(DataUpdateCoordinator[MonitoringSnapshot]):
    """Share immutable snapshots; never retain a panel session ID."""

    device: DeviceSummary
    names: DeviceConfigNames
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
        if (partition := configured_partition(entry)) is None:
            raise ConfigEntryError(translation_domain=DOMAIN, translation_key="invalid_partition")
        self.partition = partition
        self._read_only = entry.options.get(CONF_READ_ONLY, False) is not False
        self.communicator_seconds = int(
            entry.options.get(CONF_COM_INTERVAL, COMMUNICATOR_INTERVAL.total_seconds())
        )
        self._transport = PanelTransport(hass)
        self.extra_partitions: tuple[int, ...] = ()
        self.extra_zones: dict[int, tuple[ZoneStatus, ...]] = {}
        # Extend the SDK transaction boundary through state publication and unload.
        self._transaction = asyncio.Lock()
        self._closing = False
        self._last_published: (
            tuple[bool, MonitoringSnapshot | None, dict[int, tuple[ZoneStatus, ...]]] | None
        ) = None

    @callback
    def async_update_listeners(self) -> None:
        """Compare with what listeners actually saw, including command errors."""
        current = (self.last_update_success, self.data, self.extra_zones)
        if current == self._last_published:
            return
        self._last_published = current
        super().async_update_listeners()

    async def _async_setup(self) -> None:
        """Resolve identity and capabilities at startup or after an unsent Open."""
        data = self.entry.data
        options = self.entry.options
        if not valid_panel_code(data[CONF_PANEL_CODE]):
            raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="invalid_code")
        client = create_client(
            self.hass,
            communicator_seconds=self.communicator_seconds,
            session=self._transport.session,
        )
        try:
            await client.login_password(data[CONF_USERNAME], data[CONF_PASSWORD])
            device = await client.get_device_by_id(int(data[CONF_DEVICE_ID]))
            if device is None or not matches_entry(device, data):
                raise ConfigEntryError(translation_domain=DOMAIN, translation_key="device_missing")
            names = await async_get_panel_names(client, device.device_id)
            capability = await client.get_device_capability(device.device_id)
        except ArmMEAuthError:
            raise ConfigEntryAuthFailed(translation_domain=DOMAIN, translation_key="auth") from None
        except ArmMERequestError:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from None
        if capability.device_type_id != device.device_type_id:
            raise UpdateFailed(translation_domain=DOMAIN, translation_key="bad_capability")
        if capability.partitions and self.partition > capability.partitions:
            raise ConfigEntryError(translation_domain=DOMAIN, translation_key="invalid_partition")

        # A reload or credential change can start while reconnecting. Do not
        # combine the old login with a replacement PIN or changed targets.
        if self._closing or self.entry.data is not data or self.entry.options is not options:
            raise UpdateFailed("Entry changing")
        self.client = client
        self.device = device
        self.names = names
        self.capability = capability
        self._transport.open_unsent = False

        # The primary keeps the v1 IDs and remains the sole bypass target.
        # Extra targets are opt-in and rechecked against current metadata on every load.
        self.extra_partitions = tuple(
            sorted(
                {
                    n
                    for n in options.get(CONF_EXTRA_PARTITIONS, ())
                    if type(n) is int
                    and n != self.partition
                    and 1 <= n <= self.capability.partitions
                    and self.device.has_partition_access(n)
                }
            )
        )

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
    def _record_session_failure(self) -> bool:
        """Persist the guard unless we know that Open never reached the service."""
        if self._transport.open_unsent:
            return False
        defer_session(self.hass, self.entry)
        return True

    @callback
    def _record_cancellation(self, pin: str, err: asyncio.CancelledError) -> None:
        """Check the settled transaction before letting the next operation proceed."""
        if self.client.panel_session_pending(self.device.device_id):
            # A pending session belongs to the device, regardless of PIN changes.
            self._record_session_failure()
        elif isinstance(err.__cause__, PanelOpenRejectedError):
            self._record_open_rejection(pin)

    async def _read_snapshot(self) -> MonitoringSnapshot:
        """Check SDK cleanup only for the task that acquired the transaction."""
        async with self._transaction:
            if self._closing:
                raise UpdateFailed("Entry unloading")
            if reason := blocked_reason(self.entry):
                raise UpdateFailedUnreachable(translation_domain=DOMAIN, translation_key=reason)
            if self._transport.open_unsent:
                # The SDK marks Open pending before it attempts to connect.
                # Only a proven pre-dispatch failure permits a fresh client.
                await self._async_setup()
                if self.entry.state is not ConfigEntryState.LOADED:
                    raise UpdateFailed("Entry changing")
            pin = self.entry.data[CONF_PANEL_CODE]
            try:
                extra: dict[int, tuple[ZoneStatus, ...]] = {}
                for number in self.extra_partitions:
                    # Each SDK read owns a full session. Never overlap, reuse or
                    # retry it. An uncertain session or refused PIN stops the batch.
                    try:
                        observed = await self.client.read_snapshot(
                            self.device, pin, partition=number
                        )
                    except PanelSessionError, PanelOpenRejectedError:
                        raise
                    except ArmMERequestError:
                        # A failed optional read with confirmed cleanup only
                        # invalidates this partition's zone sensors.
                        pass
                    else:
                        if observed.partition_available:
                            extra[number] = observed.zones
                    if (
                        self._closing
                        or self.entry.state
                        not in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_IN_PROGRESS)
                        or pin != self.entry.data[CONF_PANEL_CODE]
                    ):
                        raise UpdateFailed("Entry changing")
                # Read primary last so controls use the latest full panel report.
                primary = await self.client.read_snapshot(
                    self.device, pin, partition=self.partition
                )
                self.extra_zones = extra
                return primary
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
                elif self._record_session_failure():
                    key = "session"
                else:
                    raise UpdateFailedUnreachable(
                        translation_domain=DOMAIN, translation_key="cannot_connect"
                    ) from None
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

    def zone_status(self, number: int, partition: int | None = None) -> ZoneStatus | None:
        """Never substitute the primary row for an unavailable extra partition."""
        if partition is None:
            rows = self.data.zones if self.data.partition_available else ()
        else:
            rows = self.extra_zones.get(partition, ()) if self.partition_status(partition) else ()
        return rows[number - 1] if 1 <= number <= len(rows) else None

    @property
    def read_only(self) -> bool:
        """Close the write gate as soon as the option is saved, including during reload."""
        return self._read_only or self.entry.options.get(CONF_READ_ONLY, False) is not False

    def can_control(self, partition: int) -> bool:
        """Only advertise writes on an explicitly supported HTTPS target."""
        return self._control_blocked_reason(partition) is None

    def _control_blocked_reason(self, partition: int) -> str | None:
        """Use the SDK's account scope without disclosing assignments or roles."""
        if self.read_only:
            return "read_only"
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
            if self.read_only:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="read_only")
            if (
                self._closing
                or self._transport.open_unsent
                or not self.last_update_success
                or blocked_reason(self.entry)
            ):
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
                    key = "session" if self._record_session_failure() else "cannot_connect"
                error = HomeAssistantError(translation_domain=DOMAIN, translation_key=key)
                self.async_set_update_error(error)
                raise error from None

    @callback
    def _publish_observation(self, snapshot: MonitoringSnapshot) -> None:
        """A confirmed row must not reset the full poll timer for unrelated rows."""
        self.data = snapshot
        self.async_update_listeners()

    async def async_set_mode(
        self, number: int, mode: Mode, code: str | None, *, stay_id: int = 1
    ) -> None:
        """Use the SDK's post-command observation, not an optimistic state."""
        pin = self.entry.data[CONF_PANEL_CODE] if code is None else code
        if not valid_panel_code(pin):
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key="invalid_code")
        async with self._command(pin):
            if not self.can_control(number) or self.partition_status(number) is None:
                raise ServiceValidationError(translation_domain=DOMAIN, translation_key="rejected")
            if mode == "stay" and (
                type(stay_id) is not int
                or not self.capability.stay_arm
                or not 1 <= stay_id <= self.capability.stay_arms
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="invalid_profile"
                )
            status = await self.client.set_partition_mode(
                self.device, pin, partition=number, mode=mode, stay_id=stay_id
            )
            parts = list(self.data.partitions)
            parts[number - 1] = status
            self._publish_observation(replace(self.data, partitions=tuple(parts)))

    async def async_set_bypass(self, number: int, bypass: bool) -> None:
        """Always let the SDK start a new verified transaction for a zone."""
        pin = self.entry.data[CONF_PANEL_CODE]
        async with self._command(pin):
            if (
                configured_partition(self.entry) != self.partition
                or not self.can_bypass(number)
                or self.zone_status(number) is None
            ):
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
