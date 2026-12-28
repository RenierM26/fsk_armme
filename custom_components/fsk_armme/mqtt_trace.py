"""One sanitized Force MQTT attempt per entry, including failed initial setup."""

from dataclasses import dataclass, field

from pyfskelec.mqtt import ArmMEMqttSnapshot, MqttCommunicatorStatus

from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from .const import DOMAIN

EVENT_MQTT = f"{DOMAIN}_mqtt"
_ATTEMPTS: HassKey[dict[str, dict[str, object]]] = HassKey(f"{DOMAIN}_mqtt_attempts")

# pyfskelec 0.3.8 uses one exception class. Match only known complete messages;
# unknown SDK/Paho text must never be relayed to the bus, logs or a download.
_FAILURES = {
    "Could not configure the MQTT client": "client_setup",
    "MQTT broker connection failed": "connection_failed",
    "MQTT broker rejected the connection": "connection_refused",
    "MQTT subscription could not be requested": "subscription_failed",
    "MQTT broker did not accept all requested topics": "subscription_refused",
    "Could not send MQTT status request": "request_failed",
    "Timed out waiting for the initial MQTT panel state": "initial_timeout",
    "MQTT disconnected before the initial panel state": "early_disconnect",
    "Invalid MQTT panel connection response": "invalid_response",
    "Invalid MQTT panel state": "invalid_response",
    "MQTT panel connection refused or closed": "panel_refused_or_closed",
    "Timed out renewing the MQTT panel connection": "renewal_timeout",
}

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


def failure_code(error: Exception) -> str:
    """Categorize a known SDK failure without exporting exception details."""
    return _FAILURES.get(str(error), "mqtt_stopped")


@callback
def last_attempt(hass: HomeAssistant, entry_id: str) -> dict[str, object] | None:
    """Read the most recent forced attempt without opening a connection."""
    return hass.data.get(_ATTEMPTS, {}).get(entry_id)


@callback
def clear_attempt(hass: HomeAssistant, entry_id: str) -> None:
    """Forget the summary on entry removal."""
    hass.data.get(_ATTEMPTS, {}).pop(entry_id, None)


def _now() -> str:
    return dt_util.utcnow().isoformat(timespec="seconds")


@dataclass(slots=True)
class MqttTrace:
    """Record projected SDK changes, not broker acknowledgements or packets."""

    hass: HomeAssistant
    entry_id: str
    panel_monitoring: bool
    advertised_transport: str | None = None
    started_at: str = field(default_factory=_now)
    snapshot_count: int = 0
    last_snapshot_at: str | None = None
    last_report: dict[str, object] = field(default_factory=dict)
    finished: bool = False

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
        self.hass.data.setdefault(_ATTEMPTS, {})[self.entry_id] = summary
        # Only the local event needs an HA identifier to distinguish entries.
        self.hass.bus.async_fire(
            EVENT_MQTT, {"config_entry_id": self.entry_id, **summary}
        )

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
        if not changed and previous is not None:
            return
        self.snapshot_count += 1
        self.last_snapshot_at = _now()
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
