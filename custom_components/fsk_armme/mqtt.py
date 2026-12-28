"""ArmME's own WSS push feed. Only explicit enrollment can select the broker."""

import asyncio
from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
import logging
from threading import Event, Thread
from typing import Any, Literal, TypeIs

from pyfskelec import ArmMEAuthError, ArmMERequestError, DeviceSummary, valid_panel_code
from pyfskelec.async_client import AsyncArmMEClient
from pyfskelec.mqtt import (
    ArmMEMqttSnapshot,
    MqttCommunicatorStatus,
    armme_mqtt_serial,
    watch_armme_panel,
)

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import (
    CONF_PASSWORD,
    CONF_USERNAME,
    EVENT_HOMEASSISTANT_STOP,
    Platform,
)
from homeassistant.core import Event as HassEvent, HomeAssistant, callback
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import configured_partition, create_client
from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_SERIAL,
    CONF_MQTT,
    CONF_MQTT_BLOCK,
    CONF_MQTT_ONLY,
    CONF_MQTT_PANEL,
    CONF_OPEN_REJECTED,
    CONF_PANEL_CODE,
    CONF_SESSION_UNCONFIRMED,
    CONF_SIM_SUFFIX,
    DOMAIN,
)
from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .health import FailureReason, MonitoringIncident
from .mqtt_trace import MqttTrace, failure_code, failure_key, last_attempt
from .session_recovery import async_clear_block, async_report_block

_LOGGER = logging.getLogger(__name__)
_ACCESS_INTERVAL = timedelta(seconds=120)
_RECONNECT_DELAY = 30
type MqttEntry = ConfigEntry[MqttCoordinator]
type _Exit = Literal["stopped", "lost", "failed"]


def is_mqtt(entry: ArmmeConfigEntry | MqttEntry) -> TypeIs[MqttEntry]:
    """During a reload the running platforms can still use the previous transport."""
    if entry.state is ConfigEntryState.LOADED:
        return isinstance(entry.runtime_data, MqttCoordinator)
    return (
        entry.data.get(CONF_MQTT) is True or entry.options.get(CONF_MQTT_ONLY) is True
    )


def _broker_target(device: DeviceSummary, force: bool) -> DeviceSummary:
    """Override just the SDK's transport selector, never the account record."""
    if force and device.is_rest is True:
        return replace(device, is_rest=False)
    return device


def can_force_mqtt(device: DeviceSummary) -> bool:
    """Opt in only for a known HTTPS panel with a valid broker address."""
    return (
        device.is_rest is True
        and device.device_type_id > 0
        and armme_mqtt_serial(_broker_target(device, True)) is not None
    )


def mqtt_device(
    devices: list[DeviceSummary], device_id: int, serial: str, *, force: bool = False
) -> DeviceSummary | None:
    """Reject changed or ambiguous device IDs and canonical broker addresses."""
    matches = [d for d in devices if d.device_id == device_id]
    if len(matches) != 1 or not serial or matches[0].serial_no != serial:
        return None
    device = matches[0]
    if force and not can_force_mqtt(device):
        return None
    key = armme_mqtt_serial(_broker_target(device, force))
    # Leading zeroes do not distinguish broker addresses across transports.
    if not key or sum(d.serial_no.lstrip("0") == key for d in devices) != 1:
        return None
    return device


def _restricted(device: DeviceSummary) -> bool:
    return bool(device.partition_access) and not any(
        row.partition == -1 for row in device.partition_access
    )


def _failure(reason: str | None = None, *, panel: bool = False) -> ConfigEntryError:
    return ConfigEntryError(
        translation_domain=DOMAIN, translation_key=failure_key(reason, panel=panel)
    )


class MqttCoordinator(DataUpdateCoordinator[ArmMEMqttSnapshot]):
    """One worker and one state cache per connection. HA state stays on the loop."""

    device: DeviceSummary
    firmware_version: str | None = None

    def __init__(
        self,
        hass: HomeAssistant,
        entry: MqttEntry | ArmmeConfigEntry,
        *,
        events_for: ArmmeDataUpdateCoordinator | None = None,
    ) -> None:
        """Keep the synchronous SDK out of the event loop and HA's shared pool."""
        super().__init__(hass, _LOGGER, config_entry=entry, name="ArmME MQTT")
        self.entry = entry
        self._bound: Mapping[str, Any] = entry.data
        self._options = entry.options
        self._events_for = events_for
        self._client: AsyncArmMEClient = (
            events_for.client if events_for is not None else create_client(hass)
        )
        self._stop = Event()
        self._worker = Thread(target=self._watch, name="ArmME MQTT", daemon=True)
        self._ready = asyncio.Event()
        self._finished = asyncio.Event()
        self._started = False
        self._retry_setup = False
        self._startup_failure: str | None = None
        self._received = False
        self.reconnecting = False
        self.incident = MonitoringIncident()
        self.last_access_check: datetime | None = None
        self.last_communicator_change: datetime | None = None
        self._checking = False
        self.forced = (
            events_for is not None or entry.options.get(CONF_MQTT_ONLY) is True
        )
        # The secondary feed never uses a PIN, even with stale MQTT-only options.
        self._code: str | None = (
            self._bound.get(CONF_PANEL_CODE)
            if events_for is None
            and (not self.forced or entry.options.get(CONF_MQTT_PANEL) is True)
            else None
        )
        self._trace = (
            MqttTrace(
                hass,
                entry.entry_id,
                self.panel_monitoring,
                events_only=events_for is not None,
            )
            if self.forced
            else None
        )
        self.include_suffix = (
            events_for is None and entry.options.get(CONF_SIM_SUFFIX) is True
        )
        self.platforms = [Platform.SENSOR, Platform.BINARY_SENSOR]
        if self._code is not None:
            self.platforms.append(Platform.ALARM_CONTROL_PANEL)

    @property
    def panel_monitoring(self) -> bool:
        """Whether a PIN-backed Panel subscription was requested."""
        return self._code is not None

    @property
    def connection_status(self) -> str:
        """Describe local stream health, never an inferred active radio."""
        if self.last_update_success:
            return "monitoring"
        if self.reconnecting:
            return "mqtt_reconnecting"
        return "mqtt_stopped"

    @property
    def monitoring_mode(self) -> str:
        """Explain why a subscription might omit partitions or zones."""
        if self._code is None:
            return "communicator_only"
        return "partitions_only" if _restricted(self.device) else "panel_and_zones"

    @property
    def access_interval(self) -> int:
        """Return how often account permissions are revalidated."""
        return int(_ACCESS_INTERVAL.total_seconds())

    async def _resolve(self) -> DeviceSummary:
        poller = self._events_for
        client = poller.client if poller is not None else self._client
        device = mqtt_device(
            await client.list_devices(),
            self._bound[CONF_DEVICE_ID],
            self._bound[CONF_DEVICE_SERIAL],
            force=self.forced,
        )
        if (
            device is None
            or self.entry.data is not self._bound
            or self.entry.options is not self._options
            or self.entry.unique_id != device.serial_no
            or self._stop.is_set()
            or self.hass.is_stopping
            or (poller is not None and self.entry.runtime_data is not poller)
        ):
            raise _failure("device_or_access_changed")
        return device

    async def async_listen(self) -> None:
        """Keep an optional, PIN-free feed independent of HTTPS setup and retries."""
        assert self._events_for is not None and self._trace is not None
        try:
            await self.async_start()
        except ConfigEntryAuthFailed, ConfigEntryError, ConfigEntryNotReady:
            # The failed attempt has already emitted its fixed category. Never
            # schedule a reload, create a Repair or reauthenticate the HTTPS entry.
            return
        except Exception:
            # An unexpected client error must not escape the background task.
            self._trace.record("failed", "mqtt_stopped")
            await self.async_drain()

    async def async_start(self) -> None:
        """Revalidate the exact account device before handing credentials to WSS."""
        if (
            self._bound.get(CONF_MQTT_BLOCK)
            or self._bound.get(CONF_OPEN_REJECTED)
            or CONF_SESSION_UNCONFIRMED in self._bound
            or (self._code is not None and not valid_panel_code(self._code))
        ):
            # A guarded reload is not a new attempt. Keep the original failure.
            if self._trace and not last_attempt(self.hass, self.entry.entry_id):
                self._trace.record("failed", "session_blocked")
            raise _failure("session_blocked")
        if self._trace:
            self._trace.record("discovering")
        try:
            if self._events_for is None:
                await self._client.login_password(
                    self._bound[CONF_USERNAME], self._bound[CONF_PASSWORD]
                )
            self.device = await self._resolve()
            if self.forced and (self.panel_monitoring or self._events_for is not None):
                target = configured_partition(self.entry)
                if (
                    target is None
                    or not self.device.has_partition_access(target)
                    or (
                        self._events_for is not None
                        and self.device.device_type_id
                        != self._events_for.device.device_type_id
                    )
                ):
                    raise _failure("device_or_access_changed")
            self.last_access_check = dt_util.utcnow()
        except ArmMEAuthError:
            if self._trace:
                self._trace.record("failed", "auth")
            raise ConfigEntryAuthFailed(
                translation_domain=DOMAIN, translation_key="auth"
            ) from None
        except ArmMERequestError:
            if self._trace:
                self._trace.record("failed", "discovery_failed")
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN, translation_key="mqtt_discovery_failed"
            ) from None
        except ConfigEntryError:
            if self._trace:
                self._trace.record("failed", "device_or_access_changed")
            raise
        except asyncio.CancelledError:
            if self._trace:
                self._trace.record("stopped")
            raise

        if self._trace:
            self._trace.advertised_transport = (
                "https" if self.device.is_rest else "mqtt"
            )
            self._trace.record("connecting")

        self.entry.async_on_unload(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._shutdown)
        )
        self._worker.start()
        self.entry.async_on_unload(self.async_drain)
        try:
            await self._ready.wait()
            self._check_start()
            self._started = True
            # Recheck account access independently of incoming status changes.
            self.entry.async_on_unload(
                async_track_time_interval(
                    self.hass,
                    self._check_access,
                    _ACCESS_INTERVAL,
                    cancel_on_shutdown=True,
                )
            )
        except BaseException:
            await self.async_drain()
            raise
        if self._events_for is None:
            async_clear_block(self.hass, self.entry)

    def _check_start(self) -> None:
        """Classify the first reading and any worker exit already seen by Core."""
        if (
            self.entry.data is not self._bound
            or self.entry.options is not self._options
            or self.hass.is_stopping
            or (self._stop.is_set() and not self._retry_setup)
        ):
            raise _failure(self._startup_failure, panel=self.panel_monitoring)
        if self._retry_setup:
            raise ConfigEntryNotReady(
                "ArmME MQTT connection lost", retry_after=_RECONNECT_DELAY
            )

    async def _check_access(self, _: datetime) -> None:
        if self._stop.is_set() or self._checking:
            return
        self._checking = True
        try:
            current = await self._resolve()
            if (
                Counter(current.partition_access)
                != Counter(self.device.partition_access)
                or current.device_type_id != self.device.device_type_id
            ):
                self._ended(False, reason=FailureReason.ACCESS_CHANGED)
                return

            previous = self.device
            self.device = current
            self.last_access_check = dt_util.utcnow()
            if (
                current.version_com != previous.version_com
                or current.version_panel != previous.version_panel
                or current.version_config != previous.version_config
            ):
                # Account metadata can change without a new communicator frame.
                self.async_update_listeners()
        except (ArmMEAuthError, ArmMERequestError, ConfigEntryError) as err:
            if not self._stop.is_set():
                if isinstance(err, ArmMEAuthError):
                    self._ended(False, reason=FailureReason.AUTH)
                elif isinstance(err, ConfigEntryError):
                    self._ended(False, reason=FailureReason.DEVICE_MISSING)
                else:
                    self._ended(False, reason=FailureReason.ACCESS_CHECK_FAILED)
        finally:
            self._checking = False

    def _watch(self) -> None:
        """Only this thread consumes and closes the blocking SDK iterator."""
        # Even exceptions raised during SDK cleanup must be terminal. Do not
        # let the thread log raw SDK or Paho errors, topics or credentials.
        outcome: _Exit = "failed"
        detail = None
        try:
            outcome = self._consume()
        except ArmMERequestError as err:
            detail = failure_code(err)
        except Exception:
            # Do not expose provider or Paho exceptions.
            detail = "mqtt_stopped"
        finally:
            self.hass.loop.call_soon_threadsafe(self._worker_ended, outcome, detail)

    def _consume(self) -> _Exit:
        """Only a normal end requested by Core counts as intentional shutdown."""
        with closing(
            watch_armme_panel(
                _broker_target(self.device, self.forced),
                email=self._bound[CONF_USERNAME],
                password=self._bound[CONF_PASSWORD],
                panel_code=self._code,
                include_sim_suffix=self.include_suffix,
                stop_event=self._stop,
            )
        ) as stream:
            for update in stream:
                if update.snapshot is None:
                    return "lost"
                if self._stop.is_set():
                    return "stopped"
                self.hass.loop.call_soon_threadsafe(self._receive, update.snapshot)
        return "stopped" if self._stop.is_set() else "failed"

    @callback
    def _worker_ended(self, outcome: _Exit, detail: str | None) -> None:
        try:
            if outcome != "stopped":
                self._ended(outcome == "lost", detail=detail)
            elif self._trace:
                self._trace.record("stopped")
        finally:
            self._finished.set()

    @callback
    def _receive(self, snapshot: ArmMEMqttSnapshot) -> None:
        if self._stop.is_set():
            return
        if (
            self.entry.data is not self._bound
            or snapshot.device_id != self.device.device_id
            or (
                self._events_for is not None and self.entry.options is not self._options
            )
        ):
            self._ended(False, reason=FailureReason.DEVICE_MISSING)
            return
        if self._code is None:
            snapshot = replace(snapshot, partitions={}, zones={})
        elif _restricted(self.device):
            # MQTT zone indices have no verified mapping to partitions.
            snapshot = replace(
                snapshot,
                partitions={
                    n: row
                    for n, row in snapshot.partitions.items()
                    if self.device.has_partition_access(n)
                },
                zones={},
            )
        # The SDK yields changes, not heartbeats. Do not timestamp changes
        # to partitions or zones as communicator activity.
        if snapshot.communicator != (
            self.data.communicator if self._received else MqttCommunicatorStatus()
        ):
            self.last_communicator_change = dt_util.utcnow()
        if self._trace:
            self._trace.update(snapshot, self.data if self._received else None)
        self._received = True
        if self._events_for is None:
            self.async_set_updated_data(snapshot)
        else:
            # Only keep a comparison baseline for the next event.
            self.data = snapshot
        self._ready.set()

    @callback
    def _ended(
        self,
        lost: bool,
        *,
        reason: FailureReason = FailureReason.MQTT_STOPPED,
        detail: str | None = None,
    ) -> None:
        if self._trace:
            if lost:
                self._trace.record(
                    "disconnected", FailureReason.MQTT_DISCONNECTED.value
                )
            else:
                self._trace.record("failed", detail or reason.value)
        stopping = self._stop.is_set() or self.hass.is_stopping
        # Persisting a PIN guard replaces entry.data before setup resumes.
        # Keep the first failure on this worker, independent of that identity.
        if not self._started and not stopping:
            self._startup_failure = (
                FailureReason.MQTT_DISCONNECTED.value
                if lost
                else detail or reason.value
            )
        self._stop.set()
        self._ready.set()
        if self._events_for is not None:
            # Never reload, block a PIN or report an outage for the HTTPS entry.
            return
        if self._received and not stopping:
            self.incident.fail(FailureReason.MQTT_DISCONNECTED if lost else reason)
            self.reconnecting = (
                lost and self._code is None and self.entry.data is self._bound
            )
            self.async_set_update_error(UpdateFailed("ArmME MQTT monitoring stopped"))
        if self.entry.data is not self._bound:
            return
        if self._code is not None:
            # A refused PIN or lost session must not be replayed by a reload.
            self.hass.config_entries.async_update_entry(
                self.entry, data={**self._bound, CONF_MQTT_BLOCK: True}
            )
        elif stopping:
            return
        elif lost and self._received:
            if not self._started:
                # Core tears down entry timers when setup fails. Let it retry.
                self._retry_setup = True
                return
            self.entry.async_on_unload(
                async_call_later(self.hass, _RECONNECT_DELAY, self._reconnect)
            )
            return
        async_report_block(self.hass, self.entry, "mqtt_stopped")

    @callback
    def _reconnect(self, _: datetime) -> None:
        if (
            self.entry.state is ConfigEntryState.LOADED
            and self.entry.data is self._bound
            and not self.hass.is_stopping
            and not self.entry.disabled_by
        ):
            self.hass.config_entries.async_schedule_reload(self.entry.entry_id)

    async def _shutdown(self, _: HassEvent) -> None:
        await self.async_drain()

    async def async_drain(self) -> None:
        """Do not let a previous connection race a reload or leave Paho running."""
        self._stop.set()
        self._ready.set()
        if self._worker.ident is None:
            # Discovery may still be in flight as the HTTPS entry unloads.
            if self._trace:
                self._trace.record("stopped")
            return
        # Joining alone does not guarantee the loop processed the exit callback.
        await self._finished.wait()
        if self._worker.is_alive():
            await self.hass.async_add_executor_job(self._worker.join)
