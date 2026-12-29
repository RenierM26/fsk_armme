"""One sanitized ArmME MQTT attempt per entry, including failed initial setup."""

from copy import deepcopy
from dataclasses import dataclass, field

from pyfskelec import (
    MqttConnectionRefusedError,
    MqttFailureReason,
    MqttRefusalReason,
    MqttRequestError,
    PartitionStatus,
)
from pyfskelec.mqtt import (
    ArmMEMqttDiagnostic,
    ArmMEMqttSnapshot,
    ArmMEMqttStartup,
    ArmMEMqttTopic,
    MqttCommunicatorStatus,
)

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

EVENT_MQTT = f"{DOMAIN}_mqtt"
_ATTEMPTS: HassKey[dict[str, dict[str, object]]] = HassKey(f"{DOMAIN}_mqtt_attempts")

# Keep translations and public reason codes stable. Unknown failures (including
# callback errors) never expose the SDK's exception text or a broker payload.
_FAILURES = {
    reason: reason.value
    for reason in (
        MqttFailureReason.CLIENT_SETUP,
        MqttFailureReason.CONNECTION_FAILED,
        MqttFailureReason.CONNECTION_REFUSED,
        MqttFailureReason.SUBSCRIPTION_FAILED,
        MqttFailureReason.SUBSCRIPTION_REFUSED,
        MqttFailureReason.REQUEST_FAILED,
        MqttFailureReason.INITIAL_TIMEOUT,
        MqttFailureReason.EARLY_DISCONNECT,
        MqttFailureReason.INVALID_RESPONSE,
        MqttFailureReason.PANEL_REFUSED_OR_CLOSED,
        MqttFailureReason.RENEWAL_TIMEOUT,
    )
}
_FAILURES[MqttFailureReason.INVALID_STATE] = "invalid_response"
_FAILURES[MqttFailureReason.INVALID_PACKET] = "invalid_response"
_FAILURES[MqttFailureReason.UNEXPECTED_STATE] = "invalid_response"

# Only a typed, known negative CONNACK proves no panel request was sent.
_BROKER_FAILURES: dict[MqttRefusalReason, str] = {
    reason: f"broker_{reason.value}"
    for reason in MqttRefusalReason
    if reason is not MqttRefusalReason.UNKNOWN
}
BROKER_REFUSALS = frozenset(_BROKER_FAILURES.values())

# Exception translations can be used by Core even without a loaded entry.
_SETUP_REASONS = {
    f"mqtt_{code}": code
    for code in (
        *_FAILURES.values(),
        *BROKER_REFUSALS,
        "discovery_failed",
        "device_or_access_changed",
        "session_blocked",
    )
}
_SETUP_REASONS["mqtt_panel_initial_timeout"] = "initial_timeout"


def failure_key(reason: str | None, *, panel: bool = False) -> str:
    """Translate only fixed categories, not arbitrary exception text."""
    if reason == "initial_timeout" and panel:
        return "mqtt_panel_initial_timeout"
    if reason == "mqtt_disconnected":
        return reason
    key = f"mqtt_{reason}"
    return key if key in _SETUP_REASONS else "mqtt_stopped"


def mqtt_setup_reason(domain: str | None, key: str | None) -> str | None:
    """Return the same safe category used in events and diagnostic downloads."""
    return _SETUP_REASONS.get(key) if domain == DOMAIN and key else None


# Attribute names, never arbitrary keys from the radio. No SIM or channel data.
_RADIO_FIELDS = (
    "voltage",
    "voltage_usb",
    "voltage_battery",
    "gsm_signal_strength",
    "gsm_carrier_mode",
    "gsm_carrier",
    "panel_serial_state",
    "wifi_connected",
    "wifi_server",
    "active_link",
    "firmware_version",
    "gsm_firmware_version",
    "active_path",
)


# Only these four SDK labels may ever add a broker subscription.
DIAGNOSTIC_TOPICS: tuple[ArmMEMqttTopic, ...] = ("Settings", "Wifi", "Request", "WTT")
_SETTINGS_FIELDS = (
    "send_panel_account_code",
    "send_power_up",
    "send_rf_auto_test",
    "suppress_dial_tone",
    "auto_test_timer",
    "ac_fail_delay",
    "ac_restore_delay",
    "low_battery_delay",
    "serial_format",
    "serial_no_comms_timer",
    "contact_no_comms_timer",
    "zone_count",
    "input_count",
    "output_count",
)


def startup_details(
    report: ArmMEMqttStartup, *, native_panel: bool = False
) -> dict[str, bool | int]:
    """Preserve the first decoded state milestone without publishing its rows."""
    # Native startup historically counted the first decoded panel state even
    # if HA filtered it out. A non-ACK reply proves the SDK decoded state.
    # Keep that milestone on timeout; live counters measure scoped deliveries.
    # SDK 0.5.0 counts CON with only filtered PST rows just like CON alone.
    # Don't infer decoded state from an acknowledgement.
    filtered_first = int(
        native_panel
        and not report.messages_decoded
        and report.panel_replies > report.panel_acknowledgements
    )
    return {
        "connack_accepted": report.connack_accepted,
        "suback_accepted": report.suback_accepted,
        "info_request_queued": report.info_request_queued,
        "messages_received": report.messages_received,
        "messages_retained": report.messages_retained,
        "messages_before_request": report.messages_before_request,
        "messages_decoded": report.messages_decoded + filtered_first,
        "messages_diagnostic": report.messages_diagnostic,
        "messages_ignored": report.messages_ignored - filtered_first,
    }


def _diagnostic_details(
    report: ArmMEMqttDiagnostic, *, restricted: bool
) -> dict[str, object]:
    """Keep only known SDK fields. Never include command contents or channel IDs."""
    details: dict[str, object] = {"topic": report.topic}
    if report.topic == "Settings" and report.settings is not None:
        details["settings"] = {
            key: value
            for key in _SETTINGS_FIELDS
            if not (restricted and key.endswith("_count"))
            and type(value := getattr(report.settings, key)) in (int, bool)
        }
    elif report.topic in ("Wifi", "WTT"):
        allowed = (
            ("SET", "INF", "NSD")
            if report.topic == "Wifi"
            else ("SET", "RED", "LEA", "DEL", "LAC", "DST", "RST", "CMD")
        )
        details["sections"] = [key for key in allowed if key in report.sections]
        if report.topic == "Wifi" and report.network_count is not None:
            details["network_count"] = report.network_count
    return details


def _alarm_flags(row: PartitionStatus) -> list[str]:
    """Use only the SDK's decoded flags, never the broker status word."""
    return [
        name
        for name, active in (
            ("alarm", row.alarmed),
            ("panic", row.panic_alarmed),
            ("silent", row.silent_alarmed),
            ("burglar", row.burglar_alarmed),
            ("medical", row.medical_alarmed),
            ("other", row.other_alarmed),
        )
        if active is True
    ]


def failure_code(error: Exception) -> str:
    """Categorize a known SDK failure without exporting exception details."""
    if isinstance(error, MqttConnectionRefusedError):
        return _BROKER_FAILURES.get(error.reason, "connection_refused")
    if isinstance(error, MqttRequestError):
        return _FAILURES.get(error.failure_reason, "mqtt_stopped")
    return "mqtt_stopped"


@callback
def last_attempt(hass: HomeAssistant, entry_id: str) -> dict[str, object] | None:
    """Read the most recent MQTT attempt without opening a connection."""
    return deepcopy(hass.data.get(_ATTEMPTS, {}).get(entry_id))


@callback
def clear_attempt(hass: HomeAssistant, entry_id: str) -> None:
    """Forget the summary on entry removal."""
    hass.data.get(_ATTEMPTS, {}).pop(entry_id, None)


def _now() -> str:
    return dt_util.utcnow().isoformat(timespec="seconds")


@dataclass(slots=True)
class MqttTrace:
    """Keep projected SDK startup metadata and changes, never packets."""

    hass: HomeAssistant
    entry_id: str
    panel_monitoring: bool
    emit_updates: bool = True
    emit_alarms: bool = False
    advertised_transport: str | None = None
    diagnostic_counts: dict[str, int] = field(default_factory=dict)
    last_diagnostic: dict[str, object] = field(default_factory=dict)
    started_at: str = field(default_factory=_now)
    snapshot_count: int = 0
    last_snapshot_at: str | None = None
    startup: dict[str, bool | int] | None = None
    live: ArmMEMqttStartup | None = None
    last_report: dict[str, object] = field(default_factory=dict)
    finished: bool = False

    def _live_details(
        self, report: ArmMEMqttStartup, reason: str | None = None
    ) -> dict[str, object]:
        """Describe observations on this connection, not the user's PIN validity."""
        if not self.panel_monitoring:
            panel = "not_requested"
        elif reason == "panel_refused_or_closed":
            panel = "refused_or_closed"
        elif not report.panel_request_queued:
            panel = "not_sent"
        elif report.panel_acknowledgements:
            panel = "positive"
        else:
            panel = "unconfirmed"
        return {
            **startup_details(report),
            "panel_request_queued": report.panel_request_queued,
            "panel_request_pending": report.panel_request_pending,
            "panel_request_answered": report.panel_request_answered,
            "panel_replies": report.panel_replies,
            "settings_request_queued": report.settings_request_queued,
            "panel_connection_report": panel,
            "panel_acknowledgements": report.panel_acknowledgements,
            "messages_ack_only": report.messages_ack_only,
        }

    @callback
    def progress(self, report: ArmMEMqttStartup, *, silent: bool = False) -> None:
        """Refresh live counters, retaining them only for the final event on drain."""
        if self.finished or self.live is None:
            return
        previous, self.live = self.live, report
        if silent:
            return
        if (
            self.emit_alarms
            and report.panel_acknowledgements > previous.panel_acknowledgements
        ):
            self.record("panel_acknowledged")
        elif summary := self.hass.data.get(_ATTEMPTS, {}).get(self.entry_id):
            # Do not replace the last meaningful event or mutate a past bus event.
            summary["live"] = self._live_details(report)

    @callback
    def record(self, event: str, reason: str | None = None) -> None:
        """Publish events only on the HA loop and retain just the latest result."""
        if self.finished:
            return
        self.finished = event in ("failed", "disconnected", "stopped")
        summary = {
            "event": event,
            "reason": reason,
            "advertised_transport": self.advertised_transport,
            "panel_monitoring": self.panel_monitoring,
            "started_at": self.started_at,
            "updated_at": _now(),
            "snapshot_count": self.snapshot_count,
            "last_snapshot_at": self.last_snapshot_at,
            **self.last_report,
        }
        if self.startup is not None:
            summary["startup"] = self.startup.copy()
        if self.live is not None:
            summary["live"] = self._live_details(self.live, reason)
        if self.last_diagnostic:
            summary["diagnostic_counts"] = self.diagnostic_counts.copy()
            summary["last_diagnostic"] = self.last_diagnostic
        self.hass.data.setdefault(_ATTEMPTS, {})[self.entry_id] = summary
        # Only the local event needs an HA identifier to distinguish entries.
        self.hass.bus.async_fire(
            EVENT_MQTT, {"config_entry_id": self.entry_id, **deepcopy(summary)}
        )

    @callback
    def diagnostic(self, report: ArmMEMqttDiagnostic, *, restricted: bool) -> None:
        """Count a projected diagnostic without accepting it as a state reading."""
        if self.finished or report.topic not in DIAGNOSTIC_TOPICS:
            return
        self.diagnostic_counts[report.topic] = (
            self.diagnostic_counts.get(report.topic, 0) + 1
        )
        self.last_diagnostic = _diagnostic_details(report, restricted=restricted)
        self.record("diagnostic")

    @callback
    def update(
        self, current: ArmMEMqttSnapshot, previous: ArmMEMqttSnapshot | None
    ) -> None:
        """Only call after identity checks and filtering to authorized rows."""
        radio = current.communicator
        before = previous.communicator if previous else MqttCommunicatorStatus()
        changed = [
            name
            for name in _RADIO_FIELDS
            if getattr(radio, name) != getattr(before, name)
        ]
        if current.partitions != (previous.partitions if previous else {}):
            changed.append("partitions")
        if current.zones != (previous.zones if previous else {}):
            changed.append("zones")
        # An accepted native reading can contain only private fields. Report
        # readiness once without exposing their names or subsequent changes.
        private_start = (
            not changed and previous is None and self.live is None and radio != before
        )
        if self.finished or not (changed or private_start):
            return
        self.snapshot_count += 1
        self.last_snapshot_at = _now()
        if not self.emit_updates or private_start:
            if self.snapshot_count == 1:
                self.record("ready")
            elif summary := self.hass.data.get(_ATTEMPTS, {}).get(self.entry_id):
                # Refresh the download, not the last event on the bus.
                summary.update(
                    snapshot_count=self.snapshot_count,
                    last_snapshot_at=self.last_snapshot_at,
                    updated_at=self.last_snapshot_at,
                )
            return
        self.last_report = {
            "changed_fields": changed,
            "reported_fields": [
                name for name in _RADIO_FIELDS if getattr(radio, name) is not None
            ],
            "wifi_connected": radio.wifi_connected,
            "wifi_server": radio.wifi_server,
            "partition_count": len(current.partitions),
            "zone_count": len(current.zones),
        }
        self.record("update")
        if self.emit_alarms and not self.finished:
            self._alarm_events(current, previous)

    @callback
    def _alarm_events(
        self, current: ArmMEMqttSnapshot, previous: ArmMEMqttSnapshot | None
    ) -> None:
        """Emit observed flag transitions, not a clear on a missing row or disconnect."""
        for number, row in current.partitions.items():
            before = previous.partitions.get(number) if previous else None
            flags = _alarm_flags(row)
            if flags == (_alarm_flags(before) if before else []):
                continue
            # Event only: do not retain alarm details in the downloadable trace
            # or replay them on a subsequent diagnostic or connection event.
            self.hass.bus.async_fire(
                EVENT_MQTT,
                {
                    "config_entry_id": self.entry_id,
                    "event": "alarm",
                    "partition": number,
                    "active": bool(flags),
                    "causes": flags,
                    "initial": before is None,
                },
            )
