"""Keep uncertain panel sessions and rejected codes blocked across reloads."""

from datetime import datetime
from math import ceil
from time import monotonic, time
from typing import TYPE_CHECKING, TypedDict, TypeGuard
from uuid import uuid4

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later
from homeassistant.util.hass_dict import HassKey

from .const import (
    CONF_OPEN_REJECTED,
    CONF_REVIEWED_SESSION_ID,
    CONF_SESSION_TIMEOUT,
    CONF_SESSION_UNCONFIRMED,
    DOMAIN,
    SESSION_TIMEOUT_30S,
)

if TYPE_CHECKING:
    from .coordinator import ArmmeConfigEntry
    from .mqtt import MqttEntry

# Escalation is not evidence of session expiry. Only an explicitly configured
# provider lifetime permits a fresh status check, never a retry of Open or Close.
_REVIEW_DELAY = 5 * 60
_INCIDENT_VERSION = 1
_WAITING: HassKey[dict[str, tuple[str, float]]] = HassKey(f"{DOMAIN}_session_waits")


def timeout_seconds(value: object) -> int:
    """Only the explicit seconds preset is shorter than five whole minutes."""
    if value == SESSION_TIMEOUT_30S:
        return 30
    if type(value) is int and 5 <= value <= 1440:
        return value * 60
    return 0


class _Incident(TypedDict):
    """Only explicitly versioned incidents can allow automatic recovery."""

    version: int
    id: str
    review_at: float


def _known_incident(guard: object) -> TypeGuard[_Incident]:
    """0.2.0 and 0.3.1 wrote identical unversioned markers. Never infer provenance."""
    return (
        isinstance(guard, dict)
        and guard.keys() == {"version", "id", "review_at"}
        and type(guard["version"]) is int
        and guard["version"] == _INCIDENT_VERSION
        and isinstance(guard["id"], str)
        and len(guard["id"]) == 32
        and type(guard["review_at"]) in (int, float)
        and 0 < guard["review_at"] < float("inf")
        and all(c in "0123456789abcdef" for c in guard["id"])
    )


def blocked_reason(entry: ArmmeConfigEntry) -> str | None:
    """Check before creating a client, polling or issuing a command."""
    if entry.data.get(CONF_OPEN_REJECTED):
        return "open_rejected"
    if CONF_SESSION_UNCONFIRMED in entry.data:
        if not _known_incident(entry.data[CONF_SESSION_UNCONFIRMED]):
            return "session_manual"
        if timeout_seconds(entry.options.get(CONF_SESSION_TIMEOUT)):
            return "session_retry"
        return "session"
    return None


@callback
def async_retry_after(hass: HomeAssistant, entry: ArmmeConfigEntry) -> float | None:
    """Count elapsed time per incident; a restart waits the full interval again."""
    if blocked_reason(entry) != "session_retry":
        return None
    incident = entry.data[CONF_SESSION_UNCONFIRMED]["id"]
    waits = hass.data.setdefault(_WAITING, {})
    now = monotonic()
    if entry.entry_id not in waits or waits[entry.entry_id][0] != incident:
        waits[entry.entry_id] = (incident, now)
    # Never infer expiry from review_at or from wall time advancing.
    seconds = timeout_seconds(entry.options[CONF_SESSION_TIMEOUT])
    return max(0.0, waits[entry.entry_id][1] + seconds - now)


@callback
def session_wait_seconds(hass: HomeAssistant, entry: ArmmeConfigEntry) -> int | None:
    """Inspect an existing wait without starting one or scheduling a retry."""
    if (
        entry.state not in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)
        or blocked_reason(entry) != "session_retry"
    ):
        return None
    wait = hass.data.get(_WAITING, {}).get(entry.entry_id)
    if wait is None or wait[0] != entry.data[CONF_SESSION_UNCONFIRMED]["id"]:
        return None
    seconds = timeout_seconds(entry.options[CONF_SESSION_TIMEOUT])
    return max(0, ceil(wait[1] + seconds - monotonic()))


@callback
def async_report_block(
    hass: HomeAssistant, entry: ArmmeConfigEntry | MqttEntry, reason: str
) -> None:
    """Surface persistent guards, not transient network or account errors."""
    if hass.config_entries.async_get_entry(entry.entry_id) is not entry:
        return
    issue_id = f"access_{entry.entry_id}"
    previous = ir.async_get(hass).async_get_issue(DOMAIN, issue_id)
    # Core restores non-persistent issues without a translation key.
    # Only a known change of outcome should override a dismissal.
    if (
        previous
        and previous.dismissed_version
        and previous.translation_key is not None
        and previous.translation_key != reason
    ):
        ir.async_delete_issue(hass, DOMAIN, issue_id)
    ir.async_create_issue(
        hass,
        DOMAIN,
        issue_id,
        config_entry_id=entry.entry_id,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=reason,
        translation_placeholders={"entry": entry.title},
        learn_more_url="https://github.com/RenierM26/fsk_armme#"
        + ("armme-mqtt" if reason == "mqtt_stopped" else "session-recovery"),
    )


@callback
def async_clear_block(hass: HomeAssistant, entry: ArmmeConfigEntry | MqttEntry) -> None:
    """Clear on removal or after a fresh snapshot and confirmed Close."""
    hass.data.get(_WAITING, {}).pop(entry.entry_id, None)
    ir.async_delete_issue(hass, DOMAIN, f"access_{entry.entry_id}")


def require_credentials(entry: ArmmeConfigEntry) -> bool:
    """Never offer stored credentials for a reviewed, rejected or unknown incident."""
    guard = entry.data.get(CONF_SESSION_UNCONFIRMED)
    return (
        bool(entry.data.get(CONF_OPEN_REJECTED))
        or not _known_incident(guard)
        or entry.data.get(CONF_REVIEWED_SESSION_ID) == guard["id"]
        or time() >= guard["review_at"]
    )


@callback
def defer_session(
    hass: HomeAssistant, entry: ArmmeConfigEntry, *, rejected: bool = False
) -> str:
    """Persist the block under the transaction lock, including during unload."""
    key = CONF_OPEN_REJECTED if rejected else CONF_SESSION_UNCONFIRMED
    # Distinguish successive failures even when they happen in the same tick.
    guard: _Incident = {
        "version": _INCIDENT_VERSION,
        "id": uuid4().hex,
        "review_at": time() + _REVIEW_DELAY,
    }
    data = {**entry.data, key: guard}
    if not rejected:
        data.pop(CONF_REVIEWED_SESSION_ID, None)
    hass.config_entries.async_update_entry(entry, data=data)
    reason = blocked_reason(entry)
    assert reason is not None
    # A new guard is a new incident, even when the reason is unchanged.
    # Re-reporting an existing guard at setup must keep its dismissal.
    ir.async_delete_issue(hass, DOMAIN, f"access_{entry.entry_id}")
    async_report_block(hass, entry, reason)
    delay = async_retry_after(hass, entry)
    if entry.state is not ConfigEntryState.LOADED:
        # Failed and replacement setups use Core's setup retry instead.
        return reason

    @callback
    def review_session(_: datetime) -> None:
        # Setup rechecks the persisted block before constructing a client.
        if (
            not hass.is_stopping
            and not entry.disabled_by
            and entry.state is ConfigEntryState.LOADED
            and hass.config_entries.async_get_entry(entry.entry_id) is entry
            and entry.data.get(key) == guard
        ):
            # A completed manual review is final even if wall time rolls back.
            # Keep the versioned incident intact: review is not proof of expiry.
            if delay is None and not rejected:
                hass.config_entries.async_update_entry(
                    entry, data={**entry.data, CONF_REVIEWED_SESSION_ID: guard["id"]}
                )
            hass.config_entries.async_schedule_reload(entry.entry_id)

    cancel_timer = async_call_later(
        hass,
        delay if delay is not None else _REVIEW_DELAY,
        HassJob(review_session, cancel_on_shutdown=True),
    )

    @callback
    def cancel_review() -> None:
        cancel_timer()

    entry.async_on_unload(cancel_review)
    return reason
