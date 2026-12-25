"""Keep uncertain panel sessions and rejected codes blocked across reloads."""

from datetime import datetime
from time import time
from typing import TYPE_CHECKING
from uuid import uuid4

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_call_later

from .const import CONF_OPEN_REJECTED, CONF_SESSION_UNCONFIRMED, DOMAIN

if TYPE_CHECKING:
    from .coordinator import ArmmeConfigEntry

# Escalate a persistent runtime failure to the entry's setup error in HA.
# This is NOT a session lifetime. Neither the clock nor a reload permits Open.
_REVIEW_DELAY = 5 * 60


def blocked_reason(entry: ArmmeConfigEntry) -> str | None:
    """Check before creating a client, polling or issuing a command."""
    if entry.data.get(CONF_SESSION_UNCONFIRMED):
        return "session"
    if entry.data.get(CONF_OPEN_REJECTED):
        return "open_rejected"
    return None


@callback
def async_report_block(
    hass: HomeAssistant, entry: ArmmeConfigEntry, reason: str
) -> None:
    """Surface persistent guards, not transient network or account errors."""
    if hass.config_entries.async_get_entry(entry.entry_id) is not entry:
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"access_{entry.entry_id}",
        config_entry_id=entry.entry_id,
        is_fixable=False,
        severity=ir.IssueSeverity.ERROR,
        translation_key=reason,
        translation_placeholders={"entry": entry.title},
        learn_more_url="https://github.com/RenierM26/fsk_armme#session-recovery",
    )


@callback
def async_clear_block(hass: HomeAssistant, entry: ArmmeConfigEntry) -> None:
    """Clear only after a fresh snapshot and confirmed Close."""
    ir.async_delete_issue(hass, DOMAIN, f"access_{entry.entry_id}")


def require_credentials(entry: ArmmeConfigEntry) -> bool:
    """Never offer stored credentials after rejection or a legacy timed retry."""
    guard = entry.data.get(CONF_SESSION_UNCONFIRMED)
    return (
        bool(entry.data.get(CONF_OPEN_REJECTED))
        or not isinstance(guard, dict)
        or "review_at" not in guard
        or time() >= guard["review_at"]
    )


@callback
def defer_session(
    hass: HomeAssistant, entry: ArmmeConfigEntry, *, rejected: bool = False
) -> None:
    """Persist the block under the transaction lock, including during unload."""
    key = CONF_OPEN_REJECTED if rejected else CONF_SESSION_UNCONFIRMED
    # Distinguish successive failures even when they happen in the same tick.
    guard = {"id": uuid4().hex, "review_at": time() + _REVIEW_DELAY}
    hass.config_entries.async_update_entry(entry, data={**entry.data, key: guard})
    if reason := blocked_reason(entry):
        # A new guard is a new incident, even when the reason is unchanged.
        # Re-reporting an existing guard at setup must keep its dismissal.
        ir.async_delete_issue(hass, DOMAIN, f"access_{entry.entry_id}")
        async_report_block(hass, entry, reason)
    if entry.state is not ConfigEntryState.LOADED:
        # Failed and replacement setups already surface the error directly.
        return

    @callback
    def show_setup_error(_: datetime) -> None:
        # Stop polling and surface the recovery instructions in Devices & services.
        # async_setup_entry checks the persisted block before constructing a client.
        if (
            not hass.is_stopping
            and not entry.disabled_by
            and entry.state is ConfigEntryState.LOADED
            and hass.config_entries.async_get_entry(entry.entry_id) is entry
            and entry.data.get(key) == guard
        ):
            hass.config_entries.async_schedule_reload(entry.entry_id)

    cancel_timer = async_call_later(
        hass, _REVIEW_DELAY, HassJob(show_setup_error, cancel_on_shutdown=True)
    )

    @callback
    def cancel_review() -> None:
        cancel_timer()

    entry.async_on_unload(cancel_review)
