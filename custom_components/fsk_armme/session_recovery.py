"""Throttle new status transactions after an ambiguous ArmME Open or Close."""

from datetime import datetime
from time import time

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HassJob, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers.event import async_call_later

from .const import CONF_SESSION_UNCONFIRMED, DOMAIN

# A quiet period, not a claim about the vendor's session lifetime. Neither
# a successful device ping nor the MQTT renewal interval proves HTTPS expiry.
_INITIAL_DELAY = 5 * 60
_MAX_DELAY = 30 * 60
_RETRY_STATES = (ConfigEntryState.LOADED, ConfigEntryState.SETUP_ERROR)


@callback
def _schedule(hass: HomeAssistant, entry: ConfigEntry, retry_at: float) -> None:
    """Schedule one fresh setup; never queue the operation that failed."""
    if entry.state not in (ConfigEntryState.SETUP_IN_PROGRESS, ConfigEntryState.LOADED):
        # Unload is draining a transaction. The next setup reads its deadline.
        return

    active = True

    @callback
    def retry(_: datetime) -> None:
        if not active:
            return
        unsubscribe()
        if (
            hass.is_stopping
            or entry.disabled_by
            or entry.state not in _RETRY_STATES
            or hass.config_entries.async_get_entry(entry.entry_id) is not entry
            or not entry.data.get(CONF_SESSION_UNCONFIRMED)
        ):
            return
        hass.config_entries.async_schedule_reload(entry.entry_id)

    @callback
    def state_changed() -> None:
        # HA also runs unload callbacks on failed setup, before setting
        # SETUP_ERROR. Keep the timer for that case, but not across unload.
        nonlocal active
        if active and entry.state not in _RETRY_STATES:
            active = False
            cancel_timer()
            # Core iterates a live listener list. Removing ourselves inline
            # would skip the next listener's unload notification.
            hass.loop.call_soon(unsubscribe)

    unsubscribe = entry.async_on_state_change(state_changed)
    cancel_timer = async_call_later(
        hass, max(1, retry_at - time()), HassJob(retry, cancel_on_shutdown=True)
    )


@callback
def defer_session(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Persist the quiet period while the coordinator still holds the transaction."""
    previous = entry.data.get(CONF_SESSION_UNCONFIRMED)
    delay = _INITIAL_DELAY
    if isinstance(previous, dict):
        delay = min(2 * previous["delay"], _MAX_DELAY)
    retry_at = time() + delay
    hass.config_entries.async_update_entry(
        entry,
        data={
            **entry.data,
            CONF_SESSION_UNCONFIRMED: {"delay": delay, "retry_at": retry_at},
        },
    )
    _schedule(hass, entry, retry_at)


@callback
def check_session(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Allow one new status-only setup after the deadline, never an early reload."""
    guard = entry.data.get(CONF_SESSION_UNCONFIRMED)
    if not guard:
        return
    if isinstance(guard, dict):
        if time() >= guard["retry_at"]:
            return
        _schedule(hass, entry, guard["retry_at"])
    else:
        # The original PR saved only a boolean, not the time of failure.
        defer_session(hass, entry)
    raise ConfigEntryError(translation_domain=DOMAIN, translation_key="session")


@callback
def confirm_session(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Restore normal operation only after a complete snapshot and confirmed Close."""
    if entry.data.get(CONF_SESSION_UNCONFIRMED):
        data = dict(entry.data)
        del data[CONF_SESSION_UNCONFIRMED]
        hass.config_entries.async_update_entry(entry, data=data)
