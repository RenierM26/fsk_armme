"""One HTTPS polling and command lifecycle per ArmME config entry."""

import asyncio
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import logging
import math
from time import monotonic, perf_counter
from typing import TYPE_CHECKING, Any

from pyfskelec import (
    ArmMEAuthError,
    ArmMERequestError,
    CommandRejectedError,
    ControlTarget,
    DeviceCapability,
    DeviceSummary,
    PanelIdentityError,
    PanelInventory,
    PanelOpenNotSentError,
    PanelOpenRejectedError,
    PanelSessionError,
    PartitionMode,
    PartitionStateRejectedError,
    PartitionStatus,
    WifiMode,
    ZoneAssignments,
    ZoneStatus,
    bypass_blocked_reason as sdk_bypass_blocked_reason,
    control_blocked_reason,
    valid_panel_code,
)
from pyfskelec.async_client import AsyncArmMEClient, MonitoringSnapshot, PanelView
from pyfskelec.models import DeviceConfigNames
from pyfskelec.panel import PartitionView

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    HomeAssistantError,
    ServiceValidationError,
)
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.update_coordinator import (
    DataUpdateCoordinator,
    UpdateFailed,
    UpdateFailedUnreachable,
)
from homeassistant.util import dt as dt_util

from .api import (
    async_bind_serial,
    async_get_bound_panel,
    automatic_inventory,
    configured_partition,
    create_client,
    matches_entry,
)
from .auth import EntryAuth
from .const import (
    COMMUNICATOR_INTERVAL,
    CONF_ALLOW_ZONE_BYPASS,
    CONF_AUTOMATIC,
    CONF_COM_INTERVAL,
    CONF_EXTRA_PARTITIONS,
    CONF_PANEL_CODE,
    CONF_PENDING_ASSIGNMENT,
    CONF_POLICY,
    CONF_READ_ONLY,
    CONF_REVIEWED_SESSION_ID,
    CONF_SESSION_UNCONFIRMED,
    CONF_STAY_ONLY,
    CONF_UPDATE_INTERVAL,
    CONF_WIFI,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MIN_UPDATE_INTERVAL,
    POLICIES,
)
from .health import FailureReason, MonitoringIncident, poll_reason
from .session_recovery import async_retry_after, blocked_reason, defer_session
from .transport import PanelTransport
from .wifi import WifiPolling

if TYPE_CHECKING:
    from .mqtt import MqttCoordinator

_LOGGER = logging.getLogger(__name__)
_ACCESS_RECHECK_INTERVAL = timedelta(minutes=5).total_seconds()
_MONITORING_ACCESS_INTERVAL = timedelta(minutes=15).total_seconds()

type ArmmeConfigEntry = ConfigEntry[ArmmeDataUpdateCoordinator]
type Mode = PartitionMode


@dataclass(slots=True)
class PollHealth:
    """Local poll measurements; never part of alarm snapshot equality."""

    last_success: datetime | None = None
    last_communicator: datetime | None = None
    last_duration_ms: int | None = None
    consecutive_failures: int = 0


class ArmmeDataUpdateCoordinator(DataUpdateCoordinator[MonitoringSnapshot]):
    """Share immutable snapshots; never retain a panel session ID."""

    _entry_options: Mapping[str, Any]
    device: DeviceSummary
    firmware_version: str | None = None
    mqtt_listener: MqttCoordinator | None = None
    names: DeviceConfigNames
    capability: DeviceCapability

    def __init__(
        self, hass: HomeAssistant, entry: ArmmeConfigEntry, *, recovering: bool = False
    ) -> None:
        """Reuse v1 option keys and the partition fallback used by older entries."""
        seconds = entry.options.get(
            CONF_UPDATE_INTERVAL, DEFAULT_UPDATE_INTERVAL.total_seconds()
        )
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
        self.auth = EntryAuth(hass, entry)
        self.poll_health = PollHealth()
        self.incident = MonitoringIncident()
        self.poll_signal = f"{DOMAIN}_poll_{entry.entry_id}"
        self._recovering = recovering
        if (partition := configured_partition(entry)) is None:
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="invalid_partition"
            )
        self.partition = partition
        self._allow_zone_bypass = entry.options.get(CONF_ALLOW_ZONE_BYPASS) is True
        self._read_only = entry.options.get(CONF_READ_ONLY, False) is not False
        self._stay_only = entry.options.get(CONF_STAY_ONLY, False)
        self.automatic = entry.options.get(CONF_AUTOMATIC) is True
        policy = entry.options.get(CONF_POLICY, "legacy")
        self.policy = policy if policy in ("legacy", *POLICIES) else "monitor"
        self._panel_view: PanelView | None = None
        self._manual_alarms: dict[int, PartitionView] = {}
        self.inventory: PanelInventory | None = None
        self.identified_zones: dict[int, frozenset[int]] = {}
        self.communicator_seconds = int(
            entry.options.get(CONF_COM_INTERVAL, COMMUNICATOR_INTERVAL.total_seconds())
        )
        self.wifi = WifiPolling(
            hass,
            entry.entry_id,
            entry.options.get(CONF_WIFI, "off"),
            self._signal_expired,
        )
        entry.async_on_unload(self.wifi.async_clear_signal)
        self._transport = PanelTransport(
            hass, self.wifi.scan_sent if self.wifi.scans_enabled else None
        )
        self._needs_rediscovery = False
        self._refresh_access_at: float | None = None
        self.extra_partitions: tuple[int, ...] = ()
        self._zone_partitions: tuple[int, ...] = (self.partition,)
        self.extra_zones: dict[int, tuple[ZoneStatus, ...]] = {}
        self._extra_statuses: dict[int, PartitionStatus] = {}
        # A missing key is due for discovery; None is an inconclusive lookup.
        self.zone_assignments: dict[int, ZoneAssignments | None] = {}
        self._refresh_links = True
        # Extend the SDK transaction boundary through state publication and unload.
        self._transaction = asyncio.Lock()
        self._closing = False
        self._entity_labels: tuple[object, ...] | None = None
        self._last_published: (
            tuple[
                bool,
                MonitoringSnapshot | None,
                dict[int, tuple[ZoneStatus, ...]],
                dict[int, PartitionStatus],
                int | None,
            ]
            | None
        ) = None

    @property
    def client(self) -> AsyncArmMEClient:
        """Return the same account client used for discovery and panel requests."""
        return self.auth.client

    @property
    def connection_status(self) -> str:
        """Report persisted safeguards separately from transient poll failures."""
        return blocked_reason(self.entry) or (
            "monitoring" if self.last_update_success else "poll_failed"
        )

    @property
    def monitoring_mode(self) -> str:
        """Identify the last successful partition read, not a promised capability."""
        return "single" if self.data.single_partition is not None else "bulk"

    @property
    def access_recheck_seconds(self) -> int | None:
        """When an assignment check falls due, not a promise of a new poll."""
        if self._refresh_access_at is None:
            return None
        return max(0, math.ceil(self._refresh_access_at - monotonic()))

    @callback
    def _signal_expired(self) -> None:
        """Expire only the bars, without changing poll timing or availability."""
        if self.data is not None and self.data.wifi is not None:
            self.data = replace(
                self.data, wifi=replace(self.data.wifi, signal_bars=None)
            )
        self.async_update_listeners()

    @callback
    def async_update_listeners(self) -> None:
        """Compare with what listeners actually saw, including command errors."""
        current = (
            self.last_update_success,
            self.data,
            self.extra_zones,
            self._extra_statuses,
            self.wifi.signal_bars,
        )
        if current == self._last_published:
            # Fresh poll statistics do not invalidate alarm or zone data.
            async_dispatcher_send(self.hass, self.poll_signal)
            return
        self._last_published = current
        super().async_update_listeners()

    async def _async_setup(self, *, recheck_access: bool = False) -> None:
        """Resolve identity and capabilities at startup and before resuming polling."""
        state = self.entry.state
        data = self.entry.data
        options = self.entry.options
        if not valid_panel_code(data.get(CONF_PANEL_CODE)):
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="invalid_code"
            )

        def check_entry() -> None:
            """Never combine an old login with replacement credentials or targets."""
            if (
                self._closing
                or self.entry.state is not state
                or self.entry.data is not auth.data
                or self.entry.options is not options
            ):
                raise UpdateFailed("Entry changing")

        try:
            if recheck_access and (
                data is not self.auth.data or options is not self._entry_options
            ):
                raise UpdateFailed("Entry changing")
            auth = self.auth
            if not recheck_access:
                # Drop cached communicator data on reconnect. A scheduled
                # permissions check, in contrast, keeps the client and login.
                if data is not auth.data:
                    auth = EntryAuth(self.hass, self.entry)
                await auth.async_login(
                    create_client(
                        self.hass,
                        communicator_seconds=self.communicator_seconds,
                        session=self._transport.session,
                    )
                )
                check_entry()
            with auth.track():
                device, names = await async_get_bound_panel(
                    auth.client, self.entry, verify_id=self._recovering
                )
                # Bind a verified identity even when later capability checks fail.
                check_entry()
                async_bind_serial(self.hass, self.entry, device)
                auth.data = self.entry.data
                if self._recovering and names.invalid_fields:
                    raise ConfigEntryError(
                        translation_domain=DOMAIN, translation_key="invalid_labels"
                    )
                capability = await auth.client.get_device_capability(device.device_id)
        except PanelIdentityError:
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="device_missing"
            ) from None
        except ArmMEAuthError:
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth"
            ) from None
        except ArmMERequestError:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="cannot_connect"
            ) from None
        if not capability.matches_device(device):
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="bad_capability"
            )
        if self._recovering and not capability.partitions:
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="bad_capability"
            )
        if (capability.partitions and self.partition > capability.partitions) or (
            (self._recovering or data.get(CONF_PENDING_ASSIGNMENT))
            and not device.has_partition_access(self.partition)
        ):
            raise ConfigEntryError(
                translation_domain=DOMAIN, translation_key="invalid_partition"
            )

        check_entry()
        self.auth = auth
        self._entry_options = options
        self.names = names
        self._needs_rediscovery = False
        self._refresh_access_at = None
        try:
            self._set_scope(device, capability)
        except PanelIdentityError:
            self._needs_rediscovery = True
            raise UpdateFailed(
                translation_domain=DOMAIN, translation_key="bad_capability"
            ) from None
        # Keep the previous mapping visible until the new batch is complete.
        self._refresh_links = True

    @callback
    def _set_scope(self, device: DeviceSummary, capability: DeviceCapability) -> None:
        """Apply account and capability changes before publishing any cached rows."""
        inventory = None
        if self.automatic:
            inventory = automatic_inventory(device, capability, self.names)
            if inventory is None:
                raise PanelIdentityError("Invalid automatic discovery metadata")
        if inventory and self.data and self.data.scoped is not None:
            # A newly granted row must be observed again. A sibling command
            # can revoke and restore a grant between two regular polls.
            allowed = inventory.partitions
            self.data = replace(
                self.data,
                scoped={n: row for n, row in self.data.scoped.items() if n in allowed},
            )
            self.zone_assignments = {
                n: row for n, row in self.zone_assignments.items() if n in allowed
            }
            self.identified_zones = {
                n: ids for n, ids in self.identified_zones.items() if n in allowed
            }
        self.inventory = inventory
        self.device = device
        self.capability = capability
        # Access and capabilities can change even if all status rows match.
        self._last_published = None
        # The primary keeps the v1 IDs and remains the sole bypass target.
        self.extra_partitions = tuple(
            sorted(
                {
                    n
                    for n in (
                        inventory.partitions
                        if inventory
                        else self._entry_options.get(CONF_EXTRA_PARTITIONS, ())
                    )
                    if type(n) is int
                    and n != self.partition
                    and 1 <= n <= self.capability.partitions
                    and self.device.has_partition_access(n)
                }
            )
        )

        # Read only the zone feeds we publish. Alarm monitoring still covers
        # every assigned partition. Recompute both scopes on grant changes.
        sources = self.extra_partitions
        if self.automatic and not capability.zone_partition_status:
            # Without a membership route, additional zone lists can repeat
            # the entire panel. Keep only explicitly selected manual feeds.
            manual = self._entry_options.get(CONF_EXTRA_PARTITIONS, ())
            sources = tuple(n for n in sources if n in manual)
        self._zone_partitions = (self.partition, *sources)
        self.extra_zones = {
            n: rows for n, rows in self.extra_zones.items() if n in sources
        }
        self._extra_statuses = {
            number: row
            for number, row in self._extra_statuses.items()
            if number in self.extra_partitions
        }

    def _check_primary_access(self) -> None:
        """Never start a batch whose required primary read would be denied."""
        if (
            not self.automatic and not self.capability.single_partition_only
        ) or self.device.has_partition_access(self.partition):
            return

        # This is a confirmed denial, not a transport error. Keep the login.
        self._recheck_access_within(_ACCESS_RECHECK_INTERVAL)
        raise UpdateFailed(
            translation_domain=DOMAIN,
            translation_key="invalid_partition",
            # A reloaded entry has no normal polling timer until setup succeeds.
            retry_after=(
                _ACCESS_RECHECK_INTERVAL
                if self.entry.state is ConfigEntryState.SETUP_IN_PROGRESS
                else None
            ),
        )

    def _schedule_access_recheck(self, snapshot: MonitoringSnapshot) -> None:
        """Recheck individually requested partitions and denied targets sooner."""
        targets = (
            self.partition,
            *self._entry_options.get(CONF_EXTRA_PARTITIONS, ()),
            *snapshot.partition_statuses,
        )
        if any(
            type(n) is int
            and 1 <= n <= self.capability.partitions
            and not self.device.has_partition_access(n)
            for n in targets
        ):
            self._recheck_access_within(_ACCESS_RECHECK_INTERVAL)
        elif (
            self.automatic
            or snapshot.single_partition is not None
            or self._entry_options.get(CONF_EXTRA_PARTITIONS)
            or self.capability.zone_partition_status
        ):
            self._recheck_access_within(_MONITORING_ACCESS_INTERVAL)

    def _recheck_access_within(self, interval: float) -> None:
        # A newly reported denial can bring the check forward. Ordinary
        # polls must never push an existing deadline further into the future.
        deadline = monotonic() + interval
        if self._refresh_access_at is None or deadline < self._refresh_access_at:
            self._refresh_access_at = deadline

    @callback
    def _record_poll_failure(self, reason: FailureReason) -> None:
        """Record the incident before Core publishes the change in availability."""
        self.incident.fail(reason)
        self.poll_health.consecutive_failures += 1
        # Core skips listeners on consecutive errors, even if a cancelled
        # poll has just settled with a new session or code block.
        if not self.last_update_success:
            async_dispatcher_send(self.hass, self.poll_signal)

    async def _async_update_data(self) -> MonitoringSnapshot:
        """Let the SDK own open/read/close, including cancellation and optional COM."""
        started = perf_counter()
        health = self.poll_health
        try:
            snapshot = await self._read_snapshot()
        except asyncio.CancelledError:
            # Core re-raises cancellation without notifying entities, even when
            # it sets last_update_success to False. Publish before that happens.
            guard = blocked_reason(self.entry)
            error = HomeAssistantError(
                translation_domain=DOMAIN, translation_key=guard or "cannot_connect"
            )
            # Cancellation alone is not evidence of a network failure.
            self._record_poll_failure(
                poll_reason(error) if guard else FailureReason.POLL_FAILED
            )
            self.async_set_update_error(error)
            raise
        except (HomeAssistantError, OSError) as err:
            self._record_poll_failure(poll_reason(err))
            raise
        else:
            health.last_success = dt_util.utcnow()
            self.incident.recover(health.last_success)
            health.last_duration_ms = round((perf_counter() - started) * 1000)
            health.consecutive_failures = 0
            if snapshot.communicator is not None and not snapshot.communicator_cached:
                health.last_communicator = health.last_success
            return snapshot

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
        elif isinstance(err.__cause__, PanelOpenNotSentError):
            self._needs_rediscovery = True
        elif isinstance(err.__cause__, PanelOpenRejectedError):
            self._record_open_rejection(pin)

    async def _read_partition(
        self,
        pin: str,
        number: int,
        links: dict[int, ZoneAssignments | None],
        *,
        wifi: WifiMode = "off",
    ) -> MonitoringSnapshot:
        """Fetch optional membership once per access check, never in a recovery probe."""
        due = (
            self.capability.zone_partition_status
            and self.capability.zones > 0
            and number not in links
            and control_blocked_reason(self.device, self.capability, number) is None
        )
        with self.auth.track():
            snapshot = await self.client.read_snapshot(
                self.device,
                pin,
                partition=number,
                capability=self.capability,
                wifi=wifi,
                include_zone_assignments=due and not self._recovering,
            )
        if due and self._recovering:
            # The probe confirms the primary only. Do not register all panel
            # zones before the first normal poll can check their assignments.
            return replace(snapshot, zones=())
        if due:
            links[number] = snapshot.zone_assignments
        if snapshot.zone_assignments is not None:
            return replace(snapshot, zone_assignments=None)
        return snapshot

    async def _read_primary(
        self, pin: str, links: dict[int, ZoneAssignments | None]
    ) -> MonitoringSnapshot:
        """Publish Wi-Fi readings only after a normal poll has confirmed Close."""
        if (
            self._recovering
            or self.auth.data.get(CONF_PENDING_ASSIGNMENT)
            or self.entry.options is not self._entry_options
            or self.wifi.mode == "off"
        ):
            primary = await self._read_partition(pin, self.partition, links)
        else:
            requested = self.wifi.due()
            primary = await self._read_partition(
                pin, self.partition, links, wifi=requested
            )
            primary = self.wifi.apply(primary, requested)
        if self._recovering and not primary.partition_available:
            raise UpdateFailed(
                translation_domain=DOMAIN,
                translation_key="unavailable",
            )
        if self._recovering or self.auth.data.get(CONF_PENDING_ASSIGNMENT):
            self._confirm_setup()
        return primary

    async def _read_automatic(self, pin: str) -> MonitoringSnapshot:
        """Commit one scoped batch only after confirmed Close and an entry check."""
        pending = self.auth.data.get(CONF_PENDING_ASSIGNMENT)
        recovering = self._recovering
        poll_wifi = self.wifi.enabled and not pending and not recovering
        requested: WifiMode = self.wifi.due() if poll_wifi else "off"
        with self.auth.track():
            batch = await self.client.read_panel(
                self.device,
                pin,
                partition=self.partition,
                capability=self.capability,
                names=self.names,
                include_zone_assignments=self._refresh_links and not recovering,
                # Probe the primary only, without inventing a different account grant.
                partitions=(self.partition,) if recovering else None,
                zone_partitions=None if recovering else self._zone_partitions,
                wifi=requested,
            )
        if (
            self._closing
            or self.entry.data is not self.auth.data
            or self.entry.options is not self._entry_options
        ):
            raise UpdateFailed("Entry changing")
        if recovering:
            if not batch.primary.partition_available:
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="unavailable"
                )
            # Recheck access and membership on the first normal poll.
            self._refresh_access_at = monotonic()
        if pending or recovering:
            self._confirm_setup()
        primary = self._apply_automatic_zones(batch)
        if poll_wifi:
            primary = self.wifi.apply(primary, requested)
        self._schedule_access_recheck(primary)
        self._check_entity_labels()
        return primary

    def _apply_automatic_zones(self, batch: PanelView) -> MonitoringSnapshot:
        """Publish only feeds covered by the current membership check."""
        if self._refresh_links:
            self.zone_assignments = batch.assignments
            self._last_published = None
        elif self.zone_assignments:
            # Membership is refreshed on the access-check schedule.
            batch = replace(batch, assignments=self.zone_assignments)
        self._refresh_links = False
        primary = batch.primary
        if self.capability.zone_partition_status:
            # The SDK records an ID set (possibly empty) for each received
            # feed. A missing key in assignments means it missed the check,
            # unlike None, which is a completed but inconclusive check.
            unchecked = batch.identified_zones.keys() - batch.assignments.keys()
            if unchecked:
                self._refresh_links = True
                if self.partition in unchecked:
                    primary = replace(primary, zones=())
                batch = replace(
                    batch,
                    extra_zones={
                        n: rows
                        for n, rows in batch.extra_zones.items()
                        if n not in unchecked
                    },
                    identified_zones={
                        n: ids
                        for n, ids in batch.identified_zones.items()
                        if n not in unchecked
                    },
                )
        batch = batch.with_previous_zone_ids(self.identified_zones)
        if self.identified_zones != batch.identified_zones:
            self._last_published = None
        self.identified_zones = batch.identified_zones
        self.extra_zones = batch.extra_zones
        self._extra_statuses = {}
        return primary

    async def _read_snapshot(self) -> MonitoringSnapshot:
        """Check SDK cleanup only for the task that acquired the transaction."""
        async with self._transaction:
            if self._closing:
                raise UpdateFailed("Entry unloading")
            if self._recovering:
                # Only the replacement setup may probe. Recheck after login and
                # discovery, which can yield to a credential or options change.
                if (
                    self.entry.state is not ConfigEntryState.SETUP_IN_PROGRESS
                    or self.entry.data is not self.auth.data
                    or self.entry.options is not self._entry_options
                    or async_retry_after(self.hass, self.entry) != 0
                ):
                    raise UpdateFailed("Entry changing")
            elif reason := blocked_reason(self.entry):
                raise UpdateFailedUnreachable(
                    translation_domain=DOMAIN, translation_key=reason
                )
            if self._needs_rediscovery or (
                self._refresh_access_at is not None
                and monotonic() >= self._refresh_access_at
            ):
                # An uncertain session or refused Open is blocked above.
                # Reconnect takes precedence over a scheduled assignment check.
                await self._async_setup(recheck_access=not self._needs_rediscovery)
                if self.entry.state is not ConfigEntryState.LOADED:
                    raise UpdateFailed("Entry changing")
            self._check_primary_access()
            pin = self.entry.data[CONF_PANEL_CODE]
            try:
                if self.automatic:
                    return await self._read_automatic(pin)
                links = {} if self._refresh_links else self.zone_assignments.copy()
                extra: dict[int, tuple[ZoneStatus, ...]] = {}
                statuses: dict[int, PartitionStatus] = {}
                refreshed_at: datetime | None = None
                # Probe the primary once. Extras resume on the next normal poll.
                for number in () if self._recovering else self.extra_partitions:
                    # Each SDK read owns a full session. Never overlap, reuse or
                    # retry it. An uncertain session or refused PIN stops the batch.
                    try:
                        observed = await self._read_partition(pin, number, links)
                    except (
                        PanelSessionError,
                        PanelOpenRejectedError,
                        PanelOpenNotSentError,
                    ):
                        raise
                    except ArmMERequestError:
                        # A non-transport failure (e.g. HTTP 503 during
                        # token renewal) still needs a fresh discovery.
                        self._needs_rediscovery = True
                    else:
                        if (
                            observed.communicator is not None
                            and not observed.communicator_cached
                        ):
                            refreshed_at = dt_util.utcnow()
                        if observed.partition_available:
                            extra[number] = observed.zones
                            if observed.single_partition is not None:
                                statuses[number] = observed.single_partition
                    if (
                        self._closing
                        or self.entry.state
                        not in (
                            ConfigEntryState.LOADED,
                            ConfigEntryState.SETUP_IN_PROGRESS,
                        )
                        or pin != self.entry.data[CONF_PANEL_CODE]
                    ):
                        raise UpdateFailed("Entry changing")
                    if self._needs_rediscovery:
                        targets = self.extra_partitions
                        previous = self.capability
                        await self._async_setup()
                        self._check_primary_access()
                        if (
                            self.extra_partitions != targets
                            or self.capability.zones != previous.zones
                            or self.capability.zone_partition_status
                            != previous.zone_partition_status
                            or self.capability.partition_status
                            != previous.partition_status
                            or self.capability.partition_all_status
                            != previous.partition_all_status
                        ):
                            # Do not combine rows from different access scopes.
                            raise UpdateFailed("Monitored partitions changed")
                # The primary report supersedes earlier rows on bulk panels.
                primary = await self._read_primary(pin, links)
                # The SDK caches ComStatus per device. An extra read may have
                # refreshed the value just reused by the primary in this batch.
                if primary.communicator_cached and refreshed_at is not None:
                    self.poll_health.last_communicator = refreshed_at
                # Publish membership with the corresponding rows. A cancellation
                # or failed primary must not expose a partial mapping to listeners.
                self._refresh_links = False
                if links != self.zone_assignments:
                    self.zone_assignments = links
                    self._last_published = None
                self.extra_zones = extra
                self._extra_statuses = (
                    statuses if primary.single_partition is not None else {}
                )
                # A later grant check can remove controls without erasing
                # the last authorized state. Never copy ungranted bulk rows.
                panel = self._panel_for(primary)
                self._manual_alarms = {
                    n: row
                    for n in panel.partition_statuses
                    if (row := panel.partition(n)) is not None
                }
                self._schedule_access_recheck(primary)
                self._check_entity_labels()
            except asyncio.CancelledError as err:
                self._record_cancellation(pin, err)
                raise
            except ArmMEAuthError:
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN, translation_key="auth"
                ) from None
            except PanelOpenNotSentError:
                self._needs_rediscovery = True
                raise UpdateFailedUnreachable(
                    translation_domain=DOMAIN, translation_key="cannot_connect"
                ) from None
            except (PanelSessionError, PanelOpenRejectedError) as err:
                if isinstance(err, PanelOpenRejectedError):
                    self._record_open_rejection(pin)
                    key = "open_rejected"
                else:
                    key = defer_session(self.hass, self.entry)
                if self.entry.state is ConfigEntryState.SETUP_IN_PROGRESS:
                    if (delay := async_retry_after(self.hass, self.entry)) is not None:
                        raise UpdateFailedUnreachable(
                            translation_domain=DOMAIN,
                            translation_key=key,
                            retry_after=delay,
                        ) from None
                    raise ConfigEntryError(
                        translation_domain=DOMAIN, translation_key=key
                    ) from None
                raise UpdateFailedUnreachable(
                    translation_domain=DOMAIN, translation_key=key
                ) from None
            except ArmMERequestError:
                # An HTTP or parsing error can occur before or after Open.
                # Rediscover before the next poll without replaying the read.
                self._needs_rediscovery = True
                raise UpdateFailed(
                    translation_domain=DOMAIN, translation_key="cannot_connect"
                ) from None
            else:
                return primary

    @callback
    def _confirm_setup(self) -> None:
        """Finish enrollment or recovery only after the SDK confirmed Close."""
        if (
            self.entry.data is not self.auth.data
            or self.entry.options is not self._entry_options
        ):
            raise UpdateFailed("Entry changing")
        data = dict(self.auth.data)
        data.pop(CONF_PENDING_ASSIGNMENT, None)
        if self._recovering:
            del data[CONF_SESSION_UNCONFIRMED]
            data.pop(CONF_REVIEWED_SESSION_ID, None)
            self._recovering = False
        self.hass.config_entries.async_update_entry(self.entry, data=data)
        self.auth.data = self.entry.data

    @callback
    def _check_entity_labels(self) -> None:
        """Rebuild cached names and translation placeholders after a successful read."""
        labels = (
            self.device.name,
            self.device.device_type_name,
            self.names.partition_names,
            self.names.zone_names,
            self.names.input_names,
            self.names.output_names,
            self.names.button_names,
        )
        if self._entity_labels is None:
            self._entity_labels = labels
        elif (
            labels != self._entity_labels
            and not self._closing
            and self.entry.state is ConfigEntryState.LOADED
            and self.entry.runtime_data is self
            and not self.hass.is_stopping
        ):
            # Never await reload under the transaction lock or accept work
            # against labels that no longer describe the current targets.
            self._closing = True
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    def _panel_for(self, snapshot: MonitoringSnapshot) -> PanelView:
        """Bind the supplied observations to current grants, including command updates."""
        # Publication replaces, never mutates, these maps. Compare by
        # identity: an equal reading may still carry a newer grant or label.
        view = self._panel_view
        if (
            view is None
            or view.primary is not snapshot
            or view.extra_zones is not self.extra_zones
            or view.assignments is not self.zone_assignments
            or view.identified_zones is not self.identified_zones
            or view.device is not self.device
            or view.capability is not self.capability
            or view.inventory is not self.inventory
            or view.extra_statuses is not self._extra_statuses
        ):
            view = self._panel_view = PanelView(
                snapshot,
                self.extra_zones,
                self.zone_assignments,
                self.identified_zones,
                device=self.device,
                capability=self.capability,
                inventory=self.inventory,
                extra_statuses=self._extra_statuses,
            )
        return view

    @property
    def panel(self) -> PanelView:
        """Return the current SDK view without any network I/O."""
        return self._panel_for(self.data)

    def alarm_observation(self, number: int) -> PartitionView | None:
        """The last authorized manual observation is for display, never access."""
        if not self.automatic:
            return self._manual_alarms.get(number)
        return self.panel.partition(number)

    @property
    def partition_statuses(self) -> dict[int, PartitionStatus]:
        """Discover only granted observations from this batch."""
        return self.panel.partition_statuses

    def visible_partition(self, number: int) -> bool:
        """Check scope even before the first batch has been published."""
        return self.capability.visible_partition(self.device, number)

    def partition_status(self, number: int) -> PartitionStatus | None:
        """Retain raw legacy positions for access rechecks, not public state."""
        if self.automatic and not self.visible_partition(number):
            return None
        return self.data.partition_status(number, self._extra_statuses)

    def zone_partitions(self, number: int) -> tuple[int, ...]:
        """Return confirmed links for an activity entity."""
        return self.panel.zone_partitions(number)

    def zone_membership(self, number: int, partition: int | None = None) -> bool | None:
        """Keep an unknown assignment distinct from an exclusion."""
        return self.panel.zone_membership(number, partition)

    def zone_status(
        self, number: int, partition: int | None = None
    ) -> ZoneStatus | None:
        """Use only a current, scoped zone reading."""
        return self.panel.zone(number, partition)

    @property
    def read_only(self) -> bool:
        """Close the write gate as soon as the option is saved, including during reload."""
        return (
            self._read_only
            or self.policy not in ("legacy", "arm_only", "full")
            or self.entry.options.get(CONF_POLICY, "legacy")
            not in ("legacy", "arm_only", "full")
            or self.entry.options.get(CONF_READ_ONLY, False) is not False
            or type(self._stay_only) is not bool
            or type(self.entry.options.get(CONF_STAY_ONLY, False)) is not bool
        )

    @property
    def stay_only(self) -> bool:
        """Never widen permissions on a coordinator waiting to reload."""
        return self._stay_only is True or self.entry.options.get(CONF_STAY_ONLY) is True

    @property
    def arm_only(self) -> bool:
        """Keep disarm and bypass blocked during option changes."""
        return (
            self.policy == "arm_only"
            or self.entry.options.get(CONF_POLICY) == "arm_only"
            or (self.capability.single_partition_only and self.policy in POLICIES)
        )

    def can_control(self, partition: int) -> bool:
        """Only advertise writes on an explicitly supported HTTPS target."""
        return self._control_blocked_reason(partition) is None

    def _control_blocked_reason(self, partition: int) -> str | None:
        """Use the SDK's account scope without disclosing assignments or roles."""
        if self.read_only:
            return "read_only"
        # Require matching discovery and observation until the next fresh poll.
        single = self.data is not None and self.data.single_partition is not None
        if self.capability.single_partition_only or single:
            if not (
                (self.stay_only or self.arm_only)
                and self.capability.single_partition_only
                and single
            ):
                return "single_partition_monitoring"
            if not self.device.has_partition_access(self.partition):
                return "partition_not_in_access_list"
        if self.stay_only:
            if not (single or self.capability.partition_all_status):
                return "partition_status_unavailable"
            if self.partition_status(partition) is None:
                return "partition_unavailable"
            if not self.capability.supports_stay(1):
                return "stay_not_advertised"
        return control_blocked_reason(self.device, self.capability, partition)

    @property
    def _bypass_enabled(self) -> bool:
        """Honor revocation immediately, but never grant access before reload."""
        return (
            self._allow_zone_bypass
            and self.entry.options.get(CONF_ALLOW_ZONE_BYPASS) is True
        )

    @property
    def bypass_blocked_reason(self) -> str | None:
        """Explain capability and access checks without exposing a zone or panel name."""
        if reason := self._control_blocked_reason(self.partition):
            return reason
        if self.stay_only:
            return "stay_only"
        if self.arm_only:
            return "arm_only"
        if not self._bypass_enabled:
            return "bypass_disabled"
        if reason := sdk_bypass_blocked_reason(self.capability):
            return reason
        if not self.last_update_success or not self.data.partition_available:
            return "partition_unavailable"
        if not self.data.zones:
            return "no_zone_rows"
        return None

    def can_bypass(self, zone: int) -> bool:
        """Registration is independent of permission to send a verified command."""
        return self.bypass_blocked_reason is None and self.panel.can_bypass(
            self.partition, zone
        )

    @callback
    def async_invalidate_metadata(self) -> None:
        """Stop commands immediately, even if a Configure flow is abandoned."""
        self._needs_rediscovery = True
        self.async_set_update_error(
            HomeAssistantError(translation_domain=DOMAIN, translation_key="unavailable")
        )

    def check_command_policy(self, mode: Mode | None, *, stay_id: int = 1) -> None:
        """Check local restrictions before asking for a code and again after queuing."""
        if self.read_only:
            key = "read_only"
        elif self.stay_only and not (
            mode == "stay" and type(stay_id) is int and stay_id == 1
        ):
            key = "stay_only"
        elif self.arm_only and mode not in ("stay", "away", "sleep"):
            key = "arm_only"
        elif mode is None and not self._bypass_enabled:
            key = "bypass_disabled"
        else:
            return
        raise ServiceValidationError(translation_domain=DOMAIN, translation_key=key)

    def _check_command_entry(self) -> None:
        """Check the entry that supplied this client's credentials and targets."""
        if self.read_only:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="read_only"
            )
        if configured_partition(self.entry) != self.partition:
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="rejected"
            )
        if (
            self._closing
            or self._needs_rediscovery
            or not self.last_update_success
            or self.entry.state is not ConfigEntryState.LOADED
            or self.entry.runtime_data is not self
            or self.entry.data is not self.auth.data
            or self.entry.options is not self._entry_options
            or blocked_reason(self.entry)
        ):
            raise HomeAssistantError(
                translation_domain=DOMAIN, translation_key="unavailable"
            )

    @callback
    def _check_target(self, partition: int, target: ControlTarget) -> None:
        """Apply the SDK's fresh account observation before allowing Open."""
        self._check_command_entry()
        device, names, capability = target.device, target.names, target.capability
        if not matches_entry(device, self.entry):
            raise PanelIdentityError("Changed control identity")
        if device.serial_no != self.device.serial_no:
            # Refuse this action, but pin the first verified serial before
            # rediscovery can encounter a replacement under the numeric ID.
            async_bind_serial(self.hass, self.entry, device)
            raise PanelIdentityError("Changed control identity")
        if (
            names.invalid_fields
            or device.name != self.device.name
            or names.partition_names != self.names.partition_names
            or names.zone_names != self.names.zone_names
            or names.button_names != self.names.button_names
        ):
            raise PanelIdentityError("Changed control labels")
        if device != self.device or capability != self.capability:
            if (
                device.partition_access != self.device.partition_access
                or capability.zone_partition_status
                != self.capability.zone_partition_status
                or capability.zones != self.capability.zones
                or capability.partitions != self.capability.partitions
            ):
                # Refresh links on the next poll, not in a command transaction.
                self._refresh_access_at = monotonic()
            self._set_scope(device, capability)
            self.async_update_listeners()
        if not self.can_control(partition):
            # A verified denial is local to this target, not a lost session.
            # Recheck on the next poll without blocking verified siblings.
            self._refresh_access_at = monotonic()
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="rejected"
            )

    @asynccontextmanager
    async def _command(
        self,
        pin: str,
        partition: int,
        *,
        mode: Mode | None = None,
        stay_id: int = 1,
        zone: int | None = None,
    ) -> AsyncIterator[Callable[[ControlTarget], bool]]:
        """Reject local restrictions before I/O, then approve live SDK metadata."""
        async with self._transaction:
            self.check_command_policy(mode, stay_id=stay_id)
            self._check_command_entry()
            # A cached denial can expire; the SDK checks current grants.
            if self._control_blocked_reason(partition) not in (
                None,
                "partition_not_in_access_list",
            ):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="rejected"
                )
            if mode == "stay" and (type(stay_id) is not int or stay_id < 1):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="invalid_profile"
                )
            if zone is not None and (type(zone) is not int or zone < 1):
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="rejected"
                )
            preparing = True

            @callback
            def approve(target: ControlTarget) -> bool:
                """Use the same live capabilities as the SDK's command check."""
                nonlocal preparing
                self._check_target(partition, target)
                if zone is not None:
                    if not self.can_bypass(zone) or self.zone_status(zone) is None:
                        return False
                elif self.partition_status(partition) is None:
                    return False
                if mode == "stay" and not target.capability.supports_stay(stay_id):
                    raise ServiceValidationError(
                        translation_domain=DOMAIN, translation_key="invalid_profile"
                    )
                preparing = False
                return True

            try:
                with self.auth.track():
                    yield approve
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
                error = HomeAssistantError(
                    translation_domain=DOMAIN, translation_key="auth"
                )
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
            except PanelIdentityError:
                self.async_invalidate_metadata()
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="rejected"
                ) from None
            except CommandRejectedError as err:
                if isinstance(err, PartitionStateRejectedError):
                    # The SDK observed this row before rejecting the write.
                    self._publish_partition(partition, err.status)
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="rejected"
                ) from None
            except ArmMERequestError as err:
                # A write may have reached the panel. Do not present old data as current.
                if isinstance(err, PanelSessionError):
                    key = defer_session(self.hass, self.entry)
                else:
                    # Capability lookup and token renewal can fail before Open.
                    # Do not infer that a command was unsent from a generic error.
                    self._needs_rediscovery = True
                    key = (
                        "cannot_connect"
                        if preparing or isinstance(err, PanelOpenNotSentError)
                        else "unconfirmed"
                    )
                error = HomeAssistantError(
                    translation_domain=DOMAIN, translation_key=key
                )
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
        pin = code
        if pin is None and mode != "disarm":
            pin = self.entry.data[CONF_PANEL_CODE]
        if pin is None or not valid_panel_code(pin):
            if mode == "disarm":
                self.check_command_policy(mode)
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_code"
            )
        async with self._command(pin, number, mode=mode, stay_id=stay_id) as approve:
            status = await self.client.set_partition_mode(
                self.device,
                pin,
                partition=number,
                mode=mode,
                stay_id=stay_id,
                approve_target=approve,
                allow_single_stay=self.capability.single_partition_only
                and self.stay_only,
                allow_single_arm=self.capability.single_partition_only
                and self.arm_only
                and not self.stay_only,
            )
            self._publish_partition(number, status)

    @callback
    def _publish_partition(self, number: int, status: PartitionStatus) -> None:
        """Update only the partition verified by this transaction."""
        if not self.automatic and (row := self.panel.partition(number)) is not None:
            self._manual_alarms[number] = replace(row, status=status)
        if (
            self.data.scoped is None
            and self.data.single_partition is not None
            and number != self.partition
        ):
            # This independent manual read lives outside the primary snapshot.
            self._extra_statuses = {**self._extra_statuses, number: status}
            self.async_update_listeners()
            return
        self._publish_observation(self.data.with_partition(number, status))

    async def async_set_bypass(self, number: int, bypass: bool) -> None:
        """Always let the SDK start a new verified transaction for a zone."""
        pin = self.entry.data[CONF_PANEL_CODE]
        async with self._command(pin, self.partition, zone=number) as approve:
            status = await self.client.set_zone_bypass_verified(
                self.device,
                pin,
                partition=self.partition,
                zone=number,
                bypass=bypass,
                approve_target=approve,
            )
            zones = list(self.data.zones)
            zones[number - 1] = status
            self._publish_observation(replace(self.data, zones=tuple(zones)))

    async def async_drain(self) -> None:
        """Stop accepting work and wait for the current transaction to settle."""
        self._closing = True
        if self.mqtt_listener is not None:
            await self.mqtt_listener.async_drain()
        async with self._transaction:
            pass
