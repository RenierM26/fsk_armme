"""Exercise automatic session recovery using the real HA setup and SDK transaction paths."""

import asyncio
from datetime import UTC, datetime

import pytest
from homeassistant.config_entries import SOURCE_RECONFIGURE, SOURCE_USER, ConfigEntryState
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable

from custom_components.fsk_armme import session_recovery
from custom_components.fsk_armme.const import CONF_SESSION_UNCONFIRMED, DOMAIN

from .conftest import PANEL, USER

GARAGE = "alarm_control_panel.test_panel_garage"


class RecoveryClock:
    """Drive only the integration's recovery timers, not Core polling or SDK clocks."""

    def __init__(self):
        self.now = 1800000000
        self.timers = {}

    def schedule(self, hass, delay, job):
        assert job.cancel_on_shutdown
        self.timers[job] = self.now + delay
        return lambda: self.timers.pop(job, None)

    async def advance(self, hass, seconds):
        self.now += seconds
        for job, due in list(self.timers.items()):
            if due <= self.now:
                del self.timers[job]
                hass.async_run_hass_job(job, datetime.fromtimestamp(self.now, UTC))
        await hass.async_block_till_done()


@pytest.fixture
def clock(monkeypatch):
    clock = RecoveryClock()
    monkeypatch.setattr(session_recovery, "time", lambda: clock.now)
    monkeypatch.setattr(session_recovery, "async_call_later", clock.schedule)
    return clock


@pytest.mark.parametrize("endpoint", ["Open", "Close"])
async def test_automatic_recovery_after_initial_failure(hass, panel, clock, endpoint):
    """Core unloads setup callbacks on failure; the one-shot retry must survive."""
    panel.fail[endpoint] = (503, {})
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER}, data=USER)
    result = await flow.async_configure(result["flow_id"], PANEL)
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert len(clock.timers) == 1
    panel.fail.clear()
    await clock.advance(hass, 299)
    assert panel.calls["Open"] == 1
    await clock.advance(hass, 1)
    assert entry.state is ConfigEntryState.LOADED
    assert panel.calls["Open"] == 2
    assert panel.calls["Close"] == (2 if endpoint == "Close" else 1)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert hass.states.get(GARAGE).state == "disarmed"
    assert not clock.timers


@pytest.mark.parametrize("command", ["poll", "arm", "bypass"])
async def test_quiet_period_survives_reload_no_replay(hass, entry, panel, clock, command):
    """Even manual refreshes and reloading options cannot shorten the quiet period."""
    panel.fail["Close"] = (503, {})
    coordinator = entry.runtime_data
    if command == "poll":
        await coordinator.async_refresh()
        assert isinstance(coordinator.last_exception, UpdateFailedUnreachable)
    else:
        with pytest.raises(HomeAssistantError) as err:
            if command == "arm":
                await coordinator.async_set_mode(2, "away", None)
            else:
                await coordinator.async_set_bypass(2, False)
        assert err.value.translation_key == "session"
    assert hass.states.get(GARAGE).state == "unavailable"
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert len(clock.timers) == 1
    panel.fail.clear()
    counts = panel.calls.copy()
    await clock.advance(hass, 200)
    for _ in range(2):
        await coordinator.async_refresh()
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_mode(2, "disarm", None)
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_bypass(1, True)
    for _ in range(2):
        assert not await hass.config_entries.async_reload(entry.entry_id)
        assert len(clock.timers) == 1
    await clock.advance(hass, 99)
    assert panel.calls == counts
    # The app changes state while HA is offline. Recovery must read it back.
    panel.partitions[1]["AwayArmed"] = command != "arm"
    await clock.advance(hass, 1)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.last_update_success
    assert hass.states.get(GARAGE).state == ("disarmed" if command == "arm" else "armed_away")
    assert not clock.timers
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert panel.calls["AwayArm"] == int(command == "arm")
    assert panel.calls["Disarm"] == 0
    assert panel.calls["ZoneBypass"] == int(command == "bypass")
    assert CONF_SESSION_UNCONFIRMED not in entry.data


async def test_repeated_failures_back_off_and_reset(hass, entry, panel, clock):
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    for seconds in (300, 600, 1200, 1800, 1800):
        before = panel.calls["Open"]
        assert len(clock.timers) == 1
        await clock.advance(hass, seconds - 1)
        assert panel.calls["Open"] == before
        assert CONF_SESSION_UNCONFIRMED in entry.data
        await clock.advance(hass, 1)
        assert panel.calls["Open"] == before + 1
    panel.fail.clear()
    await clock.advance(hass, 1800)
    assert not clock.timers
    assert entry.state is ConfigEntryState.LOADED
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    panel.fail["Open"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert list(clock.timers.values()) == [clock.now + 300]


async def test_failed_recovery_read_does_not_restore_access(hass, entry, panel, clock):
    panel.fail["Open"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    panel.fail["ZoneStatus"] = (503, {})
    await clock.advance(hass, 300)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert CONF_SESSION_UNCONFIRMED in entry.data
    assert list(clock.timers.values()) == [clock.now + 600]
    panel.fail.clear()
    await clock.advance(hass, 600)
    assert entry.state is ConfigEntryState.LOADED
    assert CONF_SESSION_UNCONFIRMED not in entry.data


async def test_legacy_guard_and_cancelled_timer_on_unload(hass, entry, panel, clock):
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_SESSION_UNCONFIRMED: True}
    )
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert list(clock.timers.values()) == [clock.now + 300]
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not clock.timers
    await clock.advance(hass, 240)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert list(clock.timers.values()) == [clock.now + 60]
    assert panel.calls["Open"] == 1
    await clock.advance(hass, 60)
    assert entry.state is ConfigEntryState.LOADED
    assert panel.calls["Open"] == 2


async def test_old_manual_form_cannot_clear_next_failure(hass, entry, panel, clock):
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    await clock.advance(hass, 300)
    result = await flow.async_configure(form["flow_id"], {"session_ended": True})
    assert result["reason"] == "session_changed"
    assert CONF_SESSION_UNCONFIRMED in entry.data
    assert panel.calls["Open"] == 3
    assert list(clock.timers.values()) == [clock.now + 600]


async def test_recovery_checks_identity_before_open(hass, entry, panel, clock):
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    panel.devices[0]["SerialNo"] = "OTHER"
    await clock.advance(hass, 300)
    assert panel.calls["Open"] == 2
    assert CONF_SESSION_UNCONFIRMED in entry.data
    assert not clock.timers
    assert entry.state is ConfigEntryState.SETUP_ERROR


async def test_real_ha_timer_restores_status_without_user_action(hass, entry, panel, monkeypatch):
    """Use a shortened delay but real timer, entry reload, listener and panel requests."""
    monkeypatch.setattr(session_recovery, "_INITIAL_DELAY", 1)
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert hass.states.get(GARAGE).state == "unavailable"
    panel.fail.clear()
    panel.partitions[1]["AwayArmed"] = True
    loaded = asyncio.Event()

    def state_changed():
        if entry.state is ConfigEntryState.LOADED:
            loaded.set()

    remove = entry.async_on_state_change(state_changed)
    try:
        async with asyncio.timeout(8):
            await loaded.wait()
            await hass.async_block_till_done()
    finally:
        remove()
    assert hass.states.get(GARAGE).state == "armed_away"
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert not any(panel.calls[name] for name in ("AwayArm", "Disarm", "ZoneBypass"))


async def test_options_reload_during_failed_close_recovers_once(hass, entry, panel, clock):
    """The old client records the failed Close while the new setup owns the retry."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    panel.pause = "Close"
    panel.fail["Close"] = (503, {})
    unloading = asyncio.Event()

    def on_state_change():
        if entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS:
            unloading.set()

    remove = entry.async_on_state_change(on_state_change)
    try:
        async with asyncio.timeout(8):
            command = asyncio.create_task(entry.runtime_data.async_set_mode(2, "away", None))
            await panel.started.wait()
            await options.async_configure(form["flow_id"], {"partition": 1, "update_interval": 30})
            await unloading.wait()
            panel.resume.set()
            with pytest.raises(HomeAssistantError) as exc:
                await command
            assert exc.value.translation_key == "session"
            await hass.async_block_till_done()
    finally:
        remove()
    assert len(clock.timers) == 1
    assert panel.calls["Open"] == 2
    panel.fail.clear()
    await clock.advance(hass, 300)
    assert entry.state is ConfigEntryState.LOADED
    assert entry.runtime_data.partition == 1
    assert panel.calls["AwayArm"] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert not clock.timers


async def test_unload_cancels_timer_and_preserves_other_listeners(hass, entry, panel, clock):
    panel.fail["Open"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert len(clock.timers) == 1
    states = []
    remove = entry.async_on_state_change(lambda: states.append(entry.state))
    try:
        assert await hass.config_entries.async_unload(entry.entry_id)
    finally:
        remove()
    assert not clock.timers
    await clock.advance(hass, 3600)
    assert panel.calls["Open"] == 2
    assert ConfigEntryState.UNLOAD_IN_PROGRESS in states


async def test_disabled_entry_stays_offline(hass, entry, panel, clock):
    from homeassistant.config_entries import ConfigEntryDisabler

    panel.fail["Open"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert entry.disabled_by is ConfigEntryDisabler.USER
    await clock.advance(hass, 3600)
    assert not clock.timers
    assert panel.calls["Open"] == 2
