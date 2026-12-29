"""ArmME's own WSS push feed. Only explicit enrollment can select the broker."""

import asyncio
from collections import Counter
from collections.abc import Mapping
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
import logging
from threading import Event, Thread
from time import monotonic
from typing import Any, Literal, TypeIs

from pyfskelec import ArmMEAuthError, ArmMERequestError, DeviceSummary, valid_panel_code
from pyfskelec.mqtt import (
    ArmMEMqttDiagnostic,
    ArmMEMqttEventOptions,
    ArmMEMqttInitialTimeout,
    ArmMEMqttSnapshot,
    ArmMEMqttStartup,
    MqttCommunicatorStatus,
    armme_mqtt_serial,
    watch_armme_events,
    watch_armme_panel,
)

from homeassistant.config_entries import (
    SIGNAL_CONFIG_ENTRY_CHANGED,
    ConfigEntry,
    ConfigEntryChange,
    ConfigEntryState,
)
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
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_call_later, async_track_time_interval
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .api import create_client
from .auth import EntryAuth
from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_SERIAL,
    CONF_MQTT,
    CONF_MQTT_BLOCK,
    CONF_MQTT_LISTENER,
    CONF_MQTT_LISTENER_FILTER,
    CONF_MQTT_LISTENER_REQUEST_SETTINGS,
    CONF_MQTT_LISTENER_TOPICS,
    CONF_MQTT_PREVIEW,
    CONF_MQTT_REPORTS,
    CONF_OPEN_REJECTED,
    CONF_PANEL_CODE,
    CONF_SESSION_UNCONFIRMED,
    CONF_SIM_SUFFIX,
    DOMAIN,
)
from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .health import FailureReason, MonitoringIncident
from .mqtt_trace import (
    BROKER_REFUSALS,
    DIAGNOSTIC_TOPICS,
    MqttTrace,
    clear_attempt,
    failure_code,
    failure_key,
    last_attempt,
    startup_details,
)
from .session_recovery import async_clear_block, async_report_block

_LOGGER = logging.getLogger(__name__)
_ACCESS_INTERVAL = timedelta(seconds=120)
_RECONNECT_DELAY = 30
_INITIAL_TIMEOUT = 15.0
type MqttEntry = ConfigEntry[MqttCoordinator]
type _Exit = Literal["stopped", "lost", "failed"]


def is_mqtt(entry: ArmmeConfigEntry | MqttEntry) -> TypeIs[MqttEntry]:
    """Only a new, explicitly enrolled entry can use the broker."""
    return entry.data.get(CONF_MQTT) is True


def needs_https_restore(entry: ArmmeConfigEntry | MqttEntry) -> bool:
    """A retired preview may have no HTTPS code, or a code for another session."""
    return not is_mqtt(entry) and (
        entry.options.get(CONF_MQTT_PREVIEW) is True
        or bool(entry.data.get(CONF_MQTT_BLOCK))
    )


@callback
def listener_blocked(hass: HomeAssistant, entry_id: str) -> bool:
    """An uncertain second PIN session must not be replayed on HA reload."""
    return (
        ir.async_get(hass).async_get_issue(DOMAIN, f"mqtt_listener_{entry_id}")
        is not None
    )


@callback
def async_setup_listener(hass: HomeAssistant, entry: ArmmeConfigEntry) -> None:
    """Start an opt-in event stream, never a second set of platforms or controls."""
    mode = entry.options.get(CONF_MQTT_LISTENER)
    if mode in ("off", "communicator"):
        ir.async_delete_issue(hass, DOMAIN, f"mqtt_listener_{entry.entry_id}")
    if mode not in ("communicator", "panel"):
        return
    if mode == "panel" and listener_blocked(hass, entry.entry_id):
        return
    poller = entry.runtime_data
    listener = poller.mqtt_listener = MqttCoordinator(hass, entry, events_for=poller)
    entry.async_create_background_task(
        hass, listener.async_listen(), "ArmME MQTT events"
    )


def mqtt_device(
    devices: list[DeviceSummary],
    device_id: int,
    serial: str,
    *,
    alongside: bool = False,
) -> DeviceSummary | None:
    """Reject changed or ambiguous device IDs and canonical broker addresses."""
    matches = [d for d in devices if d.device_id == device_id]
    if len(matches) != 1 or not serial or matches[0].serial_no != serial:
        return None
    device = matches[0]
    key = armme_mqtt_serial(device, alongside_https=alongside)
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
        self._https = events_for
        self._options = entry.options
        self.auth = events_for.auth if events_for else EntryAuth(hass, entry)
        self._stop = Event()
        self._worker = Thread(target=self._watch, name="ArmME MQTT", daemon=True)
        self._ready = asyncio.Event()
        self._finished = asyncio.Event()
        self._started = False
        self._retry_setup = False
        self._startup_failure: str | None = None
        self._received = False
        self._pin_pending = False
        self._filtered_timer: asyncio.TimerHandle | None = None
        self.reconnecting = False
        self.incident = MonitoringIncident()
        self.last_access_check: datetime | None = None
        self.last_communicator_change: datetime | None = None
        self._code: str | None = (
            self._bound.get(CONF_PANEL_CODE)
            if events_for is None or entry.options.get(CONF_MQTT_LISTENER) == "panel"
            else None
        )
        reports = entry.options.get(
            CONF_MQTT_LISTENER_TOPICS if events_for else CONF_MQTT_REPORTS
        )
        if not isinstance(reports, (tuple, list)):
            reports = ()
        self._request_settings = (
            events_for is not None
            and self._options.get(CONF_MQTT_LISTENER_REQUEST_SETTINGS) is True
        )
        self._topics = tuple(
            name
            for name in DIAGNOSTIC_TOPICS
            if name.lower() in reports
            or (self._request_settings and name == "Settings")
        )
        self._trace = (
            MqttTrace(
                hass,
                entry.entry_id,
                self.panel_monitoring,
                emit_updates=events_for is not None or "updates" in reports,
                emit_alarms=events_for is not None and self.panel_monitoring,
                live=ArmMEMqttStartup() if events_for is not None else None,
            )
            if events_for is not None or self._topics or "updates" in reports
            else None
        )
        self.include_suffix = (
            events_for is None and entry.options.get(CONF_SIM_SUFFIX) is True
        )
        self.platforms = [Platform.SENSOR, Platform.BINARY_SENSOR]
        if self._code is not None:
            self.platforms.append(Platform.ALARM_CONTROL_PANEL)

    @property
    def _bound(self) -> Mapping[str, Any]:
        return self.auth.data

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

    async def async_listen(self) -> None:
        """A secondary stream cannot fail or delay HTTPS setup."""
        if self._stop.is_set():
            return
        try:
            await self.async_start()
        except ConfigEntryAuthFailed, ConfigEntryError, ConfigEntryNotReady:
            # async_start has already recorded a sanitized failure.
            return

    @callback
    def _check_consent(self, _: ConfigEntryChange, entry: ConfigEntry) -> None:
        """Stop even a silent worker when options or credentials are replaced."""
        if entry is self.entry and not self.auth.saving:
            self._accepting()

    def _matches_https(self, device: DeviceSummary) -> bool:
        """Never consume a previous grant after an HTTPS access change."""
        poller = self._https
        return poller is None or (
            self.entry.runtime_data is poller
            and self.entry.unique_id == device.serial_no
            and poller.device.is_rest is True
            and poller.device.device_id == device.device_id
            and poller.device.serial_no == device.serial_no
            and poller.device.device_type_id == device.device_type_id
            and Counter(poller.device.partition_access)
            == Counter(device.partition_access)
            and poller.visible_partition(poller.partition)
        )

    @callback
    def _check_https(self) -> None:
        """Stop on scope changes even if the broker isn't sending messages."""
        self._accepting()

    async def _resolve(self) -> DeviceSummary:
        async with self.auth.access_lock:
            with self.auth.track():
                devices = await self.auth.client.list_devices()
        device = mqtt_device(
            devices,
            int(self._bound[CONF_DEVICE_ID]),
            self._bound.get(CONF_DEVICE_SERIAL, ""),
            alongside=self._https is not None,
        )
        if (
            self._stop.is_set()
            or self.hass.is_stopping
            or device is None
            or self.entry.data is not self._bound
            or self.entry.options is not self._options
            or self.entry.unique_id != device.serial_no
            or not self._matches_https(device)
        ):
            raise _failure("device_or_access_changed")
        return device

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
        else:
            clear_attempt(self.hass, self.entry.entry_id)
        try:
            if self._https is None:
                await self.auth.async_login(create_client(self.hass))
            self.device = await self._resolve()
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
            self._trace.advertised_transport = "https" if self._https else "mqtt"
            self._trace.record("connecting")

        self.entry.async_on_unload(
            self.hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, self._shutdown)
        )
        if self._https:
            self.entry.async_on_unload(
                self._https.async_add_listener(self._check_https)
            )
            self.entry.async_on_unload(
                async_dispatcher_connect(
                    self.hass, SIGNAL_CONFIG_ENTRY_CHANGED, self._check_consent
                )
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
        finally:
            if self._filtered_timer is not None:
                self._filtered_timer.cancel()
        if self._https is None:
            async_clear_block(self.hass, self.entry)

    def _check_start(self) -> None:
        """Check the subscription or first state and any early worker exit."""
        if (
            self._https is None
            and self.entry.data is self._bound
            and self.entry.options is self._options
            and not self.hass.is_stopping
        ):
            # Only native monitoring depends on the broker. A side listener
            # must never reauthenticate or reload a working HTTPS entry.
            if self._startup_failure == "broker_bad_credentials":
                raise ConfigEntryAuthFailed(
                    translation_domain=DOMAIN,
                    translation_key="mqtt_broker_bad_credentials",
                )
            if (
                self._startup_failure == "broker_server_unavailable"
                and not self.panel_monitoring
            ):
                raise ConfigEntryNotReady(
                    translation_domain=DOMAIN,
                    translation_key="mqtt_broker_server_unavailable",
                )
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
        if self._stop.is_set() or self.auth.access_lock.locked():
            return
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
            if not self._https and (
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

    def _watch(self) -> None:
        """Only this thread consumes and closes the blocking SDK iterator."""
        # Even exceptions raised during SDK cleanup must be terminal. Do not
        # let the thread log raw SDK or Paho errors, topics or credentials.
        outcome: _Exit = "failed"
        detail = None
        startup = None
        try:
            outcome = self._consume()
        except ArmMEMqttInitialTimeout as err:
            detail = "initial_timeout"
            startup = err.startup
        except ArmMERequestError as err:
            detail = failure_code(err)
        except Exception:
            # Do not expose provider or Paho exceptions.
            detail = "mqtt_stopped"
        finally:
            self.hass.loop.call_soon_threadsafe(
                self._worker_ended, outcome, detail, startup
            )

    def _consume(self) -> _Exit:
        """Only a normal end requested by Core counts as intentional shutdown."""
        if self._https:
            scope = self._options.get(CONF_MQTT_LISTENER_FILTER)
            stream = watch_armme_events(
                self.device,
                email=self._bound[CONF_USERNAME],
                password=self._bound[CONF_PASSWORD],
                panel_code=self._code,
                stop_event=self._stop,
                on_subscribed=self._subscribed,
                options=ArmMEMqttEventOptions(
                    on_progress=self._progress,
                    wildcard="+"
                    if scope == "single_level"
                    else "#"
                    if scope == "multi_level"
                    else None,
                    request_settings=self._request_settings,
                ),
                on_diagnostic=self._observe if self._topics else None,
                diagnostic_topics=self._topics or None,
            )
        else:
            stream = watch_armme_panel(
                self.device,
                email=self._bound[CONF_USERNAME],
                password=self._bound[CONF_PASSWORD],
                panel_code=self._code,
                include_sim_suffix=self.include_suffix,
                timeout=_INITIAL_TIMEOUT,
                stop_event=self._stop,
                on_diagnostic=self._observe if self._topics else None,
                diagnostic_topics=self._topics or None,
            )
        with closing(stream):
            for update in stream:
                if update.snapshot is None:
                    return "lost"
                if self._stop.is_set():
                    return "stopped"
                self.hass.loop.call_soon_threadsafe(
                    self._receive,
                    update.snapshot,
                    update.startup,
                    update.initial_deadline,
                )
        return "stopped" if self._stop.is_set() else "failed"

    def _progress(self, report: ArmMEMqttStartup) -> None:
        """Only immutable counters cross from Paho to the HA loop."""
        self.hass.loop.call_soon_threadsafe(self._receive_progress, report)

    @callback
    def _receive_progress(self, report: ArmMEMqttStartup) -> None:
        if report.panel_acknowledgements:
            self._pin_pending = False
        if self._trace is not None and self._accepting():
            self._trace.progress(report)

    def _subscribed(self, startup: ArmMEMqttStartup) -> None:
        """Transfer only the broker acknowledgement, never a synthetic reading."""
        self.hass.loop.call_soon_threadsafe(self._receive_subscribed, startup)

    @callback
    def _receive_subscribed(self, startup: ArmMEMqttStartup) -> None:
        """Begin permission checks even if the first real event is hours away."""
        # A reload can request shutdown before this queued callback runs.
        # Remember the PIN even when we can no longer accept events.
        self._pin_pending = (
            startup.panel_request_queued and not startup.panel_acknowledgements
        )
        if not self._accepting():
            return
        if self._trace:
            self._trace.startup = startup_details(startup)
            self._trace.record("subscribed")
        self._ready.set()

    def _observe(self, report: ArmMEMqttDiagnostic) -> None:
        """Transfer only the SDK's immutable diagnostic, never a broker frame."""
        self.hass.loop.call_soon_threadsafe(self._receive_diagnostic, report)

    @callback
    def _accepting(self) -> bool:
        """Don't consume an old subscription or strand setup after consent changes."""
        if self._stop.is_set():
            return False
        if (
            self.entry.options is not self._options
            or self.hass.is_stopping
            or (self._https and self.entry.data is not self._bound)
        ):
            self._stop.set()
            self._ready.set()
            return False
        if not self._matches_https(self.device):
            self._ended(False, reason=FailureReason.ACCESS_CHANGED)
            return False
        if self.entry.data is not self._bound:
            self._ended(False, reason=FailureReason.DEVICE_MISSING)
            return False
        return True

    @callback
    def _receive_diagnostic(self, report: ArmMEMqttDiagnostic) -> None:
        """Ignore late reports after consent changes, access loss or shutdown."""
        if (
            self._trace is not None
            and report.topic in self._topics
            and self._accepting()
        ):
            self._trace.diagnostic(report, restricted=_restricted(self.device))

    @callback
    def _worker_ended(
        self,
        outcome: _Exit,
        detail: str | None,
        startup: ArmMEMqttStartup | None = None,
    ) -> None:
        try:
            if self._trace and startup is not None:
                self._trace.startup = startup_details(startup)
            if outcome != "stopped":
                self._ended(outcome == "lost", detail=detail)
            elif self._trace:
                # A clean worker exit is not a panel reply. In particular,
                # HTTPS can reload us automatically after a label change.
                if (
                    self._pin_pending
                    and self.entry.options.get(CONF_MQTT_LISTENER) == "panel"
                    and all(
                        self.entry.data.get(key) == self._bound.get(key)
                        for key in (CONF_USERNAME, CONF_PASSWORD, CONF_PANEL_CODE)
                    )
                ):
                    self._block_listener()
                self._trace.record("stopped")
        finally:
            self._finished.set()

    @callback
    def _block_listener(self) -> None:
        """Persist an independent guard until the user opts out of panel events."""
        if (
            self.panel_monitoring
            and self.hass.config_entries.async_get_entry(self.entry.entry_id)
            is self.entry
        ):
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                f"mqtt_listener_{self.entry.entry_id}",
                config_entry_id=self.entry.entry_id,
                is_fixable=False,
                is_persistent=True,
                severity=ir.IssueSeverity.WARNING,
                translation_key="mqtt_listener_stopped",
                translation_placeholders={"entry": self.entry.title},
            )

    @callback
    def _filtered_timeout(self) -> None:
        """Fail closed if the SDK saw state but none was authorized for this entry."""
        if not self._received and not self._stop.is_set():
            self._ended(False, detail="initial_timeout")

    @callback
    def _receive(
        self,
        snapshot: ArmMEMqttSnapshot,
        startup: ArmMEMqttStartup | None = None,
        initial_deadline: float | None = None,
    ) -> None:
        if not self._accepting():
            return
        if snapshot.device_id != self.device.device_id:
            self._ended(False, reason=FailureReason.DEVICE_MISSING)
            return
        if self._code is None:
            snapshot = replace(snapshot, partitions={}, zones={})
        elif self._https:
            # As in the SDK, a valid Panel state reply need not include CON.
            # Status, Info and passive diagnostics do not answer a PIN.
            if snapshot.partitions or snapshot.zones:
                self._pin_pending = False
            poller = self._https
            # MQTT zones carry no verified mapping to HTTPS assignments.
            snapshot = replace(
                snapshot,
                partitions={
                    n: row
                    for n, row in snapshot.partitions.items()
                    if n in (poller.partition, *poller.extra_partitions)
                    and poller.visible_partition(n)
                },
                zones={},
            )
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
        # The event loop may process a queued state before a timer that
        # fell due during the same turn. A late row cannot revive startup.
        if (
            not self._received
            and self._filtered_timer is not None
            and self.hass.loop.time() >= self._filtered_timer.when()
        ):
            self._filtered_timeout()
            return
        if self._trace and not self._received and startup is not None:
            self._trace.startup = startup_details(startup)
        if not (snapshot.partitions or snapshot.zones) and (
            (self._https is None and self.panel_monitoring)
            # After startup, an empty communicator can clear the last SIM reading.
            or (
                not self._received and snapshot.communicator == MqttCommunicatorStatus()
            )
        ):
            # The SDK stops waiting at the first raw state. Keep only the
            # remainder of its post-connect budget, even across the handoff
            # to HA's loop. An optional listener is already ready at SUBACK.
            if (
                self._https is None
                and not self._received
                and self._filtered_timer is None
            ):
                if (
                    initial_deadline is None
                    or (remaining := initial_deadline - monotonic()) <= 0
                ):
                    self._filtered_timeout()
                    return
                self._filtered_timer = self.hass.loop.call_later(
                    remaining, self._filtered_timeout
                )
            return
        # The SDK yields changes, not heartbeats. Do not timestamp changes
        # to partitions or zones as communicator activity.
        if snapshot.communicator != (
            self.data.communicator if self._received else MqttCommunicatorStatus()
        ):
            self.last_communicator_change = dt_util.utcnow()
        if self._trace:
            self._trace.update(snapshot, self.data if self._received else None)
        self._received = True
        if self._https:
            # Private delta baseline only. Never notify entities or trigger a poll.
            self.data = snapshot
        else:
            self.async_set_updated_data(snapshot)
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
        if not self._started and detail in BROKER_REFUSALS:
            # No subscription or PIN was sent. Don't create a false session
            # incident or mark a working HTTPS grant as invalid.
            return
        if self._https:
            # Do not mutate the entry, reload HTTPS or retry an uncertain PIN.
            # This independent guard survives restarts until the user opts out.
            self._block_listener()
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
        # A scheduled list_devices() call may still be rotating the account
        # grant. Finish persisting it before Core detaches the HTTP session.
        async with self.auth.access_lock:
            pass
        if self._worker.ident is None:
            if self._trace:
                self._trace.record("stopped")
            return
        # Joining alone does not guarantee the loop processed the exit callback.
        await self._finished.wait()
        if self._worker.is_alive():
            await self.hass.async_add_executor_job(self._worker.join)
