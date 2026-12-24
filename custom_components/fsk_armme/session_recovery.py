"""Keep uncertain panel sessions and rejected codes blocked across reloads."""

from datetime import datetime
from time import time
from uuid import uuid4

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.helpers.event import async_call_later

from .const import CONF_OPEN_REJECTED, CONF_SESSION_UNCONFIRMED

# Escalate a persistent runtime failure to the entry's setup error in HA.
# This is NOT a session lifetime. Neither the clock nor a reload permits Open.
_REVIEW_DELAY = 5 * 60


def blocked_reason(entry: ConfigEntry) -> str | None:
    """Check before creating a client, polling or issuing a command."""
    if entry.data.get(CONF_SESSION_UNCONFIRMED):
        return "session"
    if entry.data.get(CONF_OPEN_REJECTED):
        return "open_rejected"
    return None


def require_credentials(entry: ConfigEntry) -> bool:
    """Never offer stored credentials after rejection or a legacy timed retry."""
    guard = entry.data.get(CONF_SESSION_UNCONFIRMED)
    return (
        bool(entry.data.get(CONF_OPEN_REJECTED))
        or not isinstance(guard, dict)
        or "review_at" not in guard
        or time() >= guard["review_at"]
    )


@callback
def defer_session(hass: HomeAssistant, entry: ConfigEntry, *, rejected: bool = False) -> None:
    """Persist the block under the transaction lock, including during unload."""
    key = CONF_OPEN_REJECTED if rejected else CONF_SESSION_UNCONFIRMED
    # Distinguish successive failures even when they happen in the same tick.
    guard = {"id": uuid4().hex, "review_at": time() + _REVIEW_DELAY}
    hass.config_entries.async_update_entry(entry, data={**entry.data, key: guard})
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
