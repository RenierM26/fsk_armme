"""Small, in-memory troubleshooting summaries without raw exception details."""

from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable
from homeassistant.util import dt as dt_util

from .const import DOMAIN


class FailureReason(StrEnum):
    """Fixed categories safe to show in entity history and support downloads."""

    AUTH = "auth"
    INVALID_CODE = "invalid_code"
    DEVICE_MISSING = "device_missing"
    INVALID_LABELS = "invalid_labels"
    BAD_CAPABILITY = "bad_capability"
    INVALID_PARTITION = "invalid_partition"
    CANNOT_CONNECT = "cannot_connect"
    OPEN_NOT_SENT = "open_not_sent"
    OPEN_REJECTED = "open_rejected"
    SESSION = "session"
    UNAVAILABLE = "unavailable"
    POLL_FAILED = "poll_failed"
    ACCESS_CHANGED = "access_changed"
    ACCESS_CHECK_FAILED = "access_check_failed"
    MQTT_DISCONNECTED = "mqtt_disconnected"
    MQTT_STOPPED = "mqtt_stopped"


def setup_reason(domain: str | None, key: str | None) -> FailureReason | None:
    """Never return a provider message, placeholder or unrecognized error key."""
    if domain != DOMAIN or key is None:
        return None
    if key in ("session_retry", "session_manual"):
        return FailureReason.SESSION
    return FailureReason(key) if key in FailureReason else None


def poll_reason(error: HomeAssistantError | OSError) -> FailureReason:
    """Report only as much as the failed operation established."""
    if isinstance(error, OSError):
        return FailureReason.CANNOT_CONNECT
    reason = setup_reason(error.translation_domain, error.translation_key)
    if reason is FailureReason.CANNOT_CONNECT and isinstance(
        error, UpdateFailedUnreachable
    ):
        # Only a pre-send Open failure uses this combination.
        return FailureReason.OPEN_NOT_SENT
    return reason or FailureReason.POLL_FAILED


@dataclass(slots=True)
class MonitoringIncident:
    """Keep one outage per coordinator, not an event log or a heartbeat."""

    reason: FailureReason | None = None
    started_at: datetime | None = None
    recovered_at: datetime | None = None

    def fail(self, reason: FailureReason) -> None:
        """Keep the onset across failed retries, but report the latest cause."""
        if self.started_at is None or self.recovered_at is not None:
            self.started_at = dt_util.utcnow()
            self.recovered_at = None
        self.reason = reason

    def recover(self, when: datetime) -> None:
        """Only the first successful poll after a failure marks recovery."""
        if self.started_at is not None and self.recovered_at is None:
            self.recovered_at = when

    def attributes(self) -> dict[str, str]:
        """Expose whole-second UTC timestamps only after a failure."""
        if self.reason is None or self.started_at is None:
            return {}
        details = {
            "last_failure_reason": self.reason.value,
            "failure_started_at": self.started_at.isoformat(timespec="seconds"),
        }
        if self.recovered_at is not None:
            details["recovered_at"] = self.recovered_at.isoformat(timespec="seconds")
        return details
