"""Check session protection with real HA setup and SDK transactions."""

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime

import pytest

from custom_components.fsk_armme import session_recovery
from custom_components.fsk_armme.const import (
    CONF_REVIEWED_SESSION_ID,
    CONF_SESSION_UNCONFIRMED,
    DOMAIN,
)
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryDisabler,
    ConfigEntryState,
)
from homeassistant.core import HassJob, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.update_coordinator import UpdateFailedUnreachable

from .conftest import PANEL, USER, Panel, assert_entry_state, require_state

GARAGE = "alarm_control_panel.test_panel_garage"


class RecoveryClock:
    """Drive only the integration's recovery timers, not Core polling or SDK clocks."""

    def __init__(self) -> None:
        """Start the test clock with no scheduled jobs."""
        self.now = 1800000000
        self.timers: dict[HassJob[[datetime], None], float] = {}

    def schedule(
        self, hass: HomeAssistant, delay: float, job: HassJob[[datetime], None]
    ) -> Callable[[], None]:
        """Record the job and its simulated deadline."""
        assert job.cancel_on_shutdown
        self.timers[job] = self.now + delay

        def cancel() -> None:
            self.timers.pop(job, None)

        return cancel

    async def advance(self, hass: HomeAssistant, seconds: int) -> None:
        """Advance simulated time and run due callbacks."""
        self.now += seconds
        for job, due in list(self.timers.items()):
            if due <= self.now:
                del self.timers[job]
                hass.async_run_hass_job(job, datetime.fromtimestamp(self.now, UTC))
        await hass.async_block_till_done()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> RecoveryClock:
    """Replace only the recovery timer and its wall clock."""
    clock = RecoveryClock()
    monkeypatch.setattr(session_recovery, "time", lambda: clock.now)
    monkeypatch.setattr(session_recovery, "async_call_later", clock.schedule)
    return clock


async def confirm_after_review(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A prolonged or legacy incident requires credentials AND confirmation."""
    flow = hass.config_entries.flow
    before = panel.calls.copy()
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert form["step_id"] == "reconfigure"
    credentials = {"password": USER["password"], "panel_code": PANEL["panel_code"]}
    result = await flow.async_configure(
        form["flow_id"], dict(credentials, session_ended=False)
    )
    assert result["errors"] == {"session_ended": "confirmation_required"}
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    assert panel.calls == before
    result = await flow.async_configure(
        form["flow_id"], dict(credentials, session_ended=True)
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()


@pytest.mark.parametrize("endpoint", ["Open", "Close"])
async def test_initial_failure_requires_confirmation(
    hass: HomeAssistant, panel: Panel, clock: RecoveryClock, endpoint: str
) -> None:
    """An ambiguous first poll must block all automatic replacement clients."""
    panel.fail[endpoint] = (503, {})
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": SOURCE_USER}, data=USER)
    result = await flow.async_configure(result["flow_id"], dict(PANEL))
    await hass.async_block_till_done()
    entry = result["result"]
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert not clock.timers
    panel.fail.clear()
    before = panel.calls.copy()
    await clock.advance(hass, 299)
    assert panel.calls["Open"] == 1
    await clock.advance(hass, 1)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls == before
    await confirm_after_review(hass, entry, panel)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert panel.calls["Open"] == 2
    assert panel.calls["Close"] == (2 if endpoint == "Close" else 1)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert require_state(hass, GARAGE).state == "disarmed"
    assert not clock.timers


@pytest.mark.parametrize("command", ["poll", "arm", "bypass"])
async def test_guard_survives_reload_no_replay(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    clock: RecoveryClock,
    command: str,
) -> None:
    """Neither manual refreshes nor reloading options may lift the guard."""
    panel.fail["Close"] = (503, {})
    coordinator = entry.runtime_data
    if command == "poll":
        await coordinator.async_refresh()
        assert isinstance(coordinator.last_exception, UpdateFailedUnreachable)
    else:
        if command == "arm":
            operation = coordinator.async_set_mode(2, "away", None)
        else:
            operation = coordinator.async_set_bypass(2, False)
        with pytest.raises(HomeAssistantError) as err:
            await operation
        assert err.value.translation_key == "session"
    assert require_state(hass, GARAGE).state == "unavailable"
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert len(clock.timers) == 1
    panel.fail.clear()
    counts = panel.calls.copy()
    await clock.advance(hass, 200)
    for _ in range(2):
        await coordinator.async_refresh()
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_mode(2, "disarm", PANEL["panel_code"])
        with pytest.raises(HomeAssistantError):
            await coordinator.async_set_bypass(1, True)
    for _ in range(2):
        assert not await hass.config_entries.async_reload(entry.entry_id)
        assert not clock.timers
    await clock.advance(hass, 99)
    assert panel.calls == counts
    # The app changes state while HA is offline. Recovery must read it back.
    panel.partitions[1]["AwayArmed"] = command != "arm"
    await clock.advance(hass, 1)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert panel.calls == counts
    await confirm_after_review(hass, entry, panel)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert entry.runtime_data.last_update_success
    assert require_state(hass, GARAGE).state == (
        "disarmed" if command == "arm" else "armed_away"
    )
    assert not clock.timers
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert panel.calls["AwayArm"] == int(command == "arm")
    assert panel.calls["Disarm"] == 0
    assert panel.calls["ZoneBypass"] == int(command == "bypass")
    assert CONF_SESSION_UNCONFIRMED not in entry.data


async def test_repeated_failures_each_require_confirmation(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, clock: RecoveryClock
) -> None:
    """Every failed Close is a separate incident, not authorization for a retry."""
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    for seconds in (300, 600, 1200, 1800, 1800):
        before = panel.calls.copy()
        guard = entry.data[CONF_SESSION_UNCONFIRMED]
        await clock.advance(hass, seconds - 1)
        assert panel.calls == before
        await clock.advance(hass, 1)
        assert panel.calls == before
        assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
        assert not clock.timers
        assert entry.data[CONF_SESSION_UNCONFIRMED] == guard
        await confirm_after_review(hass, entry, panel)
        assert panel.calls["Open"] == before["Open"] + 1
        assert entry.data[CONF_SESSION_UNCONFIRMED] != guard
        assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    panel.fail.clear()
    before = panel.calls.copy()
    await clock.advance(hass, 86400)
    assert not clock.timers
    assert panel.calls == before
    await confirm_after_review(hass, entry, panel)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    panel.fail["Open"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert list(clock.timers.values()) == [clock.now + 300]


async def test_failed_recovery_read_does_not_restore_access(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, clock: RecoveryClock
) -> None:
    """After confirmation a clean Close permits ordinary status retries, not writes."""
    panel.fail["Open"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    panel.fail["ZoneStatus"] = (503, {})
    before = panel.calls.copy()
    await clock.advance(hass, 300)
    assert panel.calls == before
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert CONF_SESSION_UNCONFIRMED in entry.data
    assert not clock.timers
    await confirm_after_review(hass, entry, panel)
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert panel.calls["Close"] == before["Close"] + 1
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert require_state(hass, GARAGE).state == "unavailable"
    panel.fail.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert require_state(hass, GARAGE).state == "disarmed"


async def test_legacy_guard_survives_unload_and_setup(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, clock: RecoveryClock
) -> None:
    """Keep a legacy session block across unloading and setting up the entry."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_SESSION_UNCONFIRMED: True}
    )
    before = panel.calls.copy()
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert not clock.timers
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not clock.timers
    await clock.advance(hass, 240)
    assert not await hass.config_entries.async_setup(entry.entry_id)
    assert not clock.timers
    assert panel.calls["Open"] == 1
    await clock.advance(hass, 60)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert panel.calls == before
    assert entry.data[CONF_SESSION_UNCONFIRMED] is True
    await confirm_after_review(hass, entry, panel)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert panel.calls["Open"] == 2


async def test_old_manual_form_cannot_clear_escalated_failure(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, clock: RecoveryClock
) -> None:
    """Reject a confirmation form opened before the failure escalated."""
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    guard = entry.data[CONF_SESSION_UNCONFIRMED]
    await clock.advance(hass, 300)
    result = await flow.async_configure(form["flow_id"], {"session_ended": True})
    assert result["reason"] == "session_changed"
    assert entry.data[CONF_SESSION_UNCONFIRMED] == guard
    assert panel.calls["Open"] == 2
    assert not clock.timers


async def test_recovery_checks_identity_before_open(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, clock: RecoveryClock
) -> None:
    """Do not send the saved code to a replacement panel during recovery."""
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    panel.devices[0]["SerialNo"] = "OTHER"
    await clock.advance(hass, 300)
    assert panel.calls["Open"] == 2
    assert CONF_SESSION_UNCONFIRMED in entry.data
    assert not clock.timers
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)


async def test_real_ha_timer_only_surfaces_setup_error(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only explicit confirmation can restore service, even with a real HA timer."""
    monkeypatch.setattr(session_recovery, "_REVIEW_DELAY", 1)
    panel.fail["Close"] = (503, {})
    original = entry.runtime_data
    await original.async_refresh()
    assert require_state(hass, GARAGE).state == "unavailable"
    panel.fail.clear()
    panel.partitions[1]["AwayArmed"] = True
    before = panel.calls.copy()
    blocked = asyncio.Event()

    def state_changed() -> None:
        if entry.state is ConfigEntryState.SETUP_ERROR:
            blocked.set()

    remove = entry.async_on_state_change(state_changed)
    try:
        async with asyncio.timeout(8):
            await blocked.wait()
            await hass.async_block_till_done()
    finally:
        remove()
    assert original.client.panel_session_pending(original.device.device_id)
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    assert panel.calls == before
    await confirm_after_review(hass, entry, panel)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert require_state(hass, GARAGE).state == "armed_away"
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert not any(panel.calls[name] for name in ("AwayArm", "Disarm", "ZoneBypass"))


async def test_options_reload_during_failed_close_recovers_once(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, clock: RecoveryClock
) -> None:
    """The drained transaction's guard must block the replacement setup."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    panel.pause = "Close"
    panel.fail["Close"] = (503, {})
    unloading = asyncio.Event()

    def on_state_change() -> None:
        if entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS:
            unloading.set()

    remove = entry.async_on_state_change(on_state_change)
    try:
        async with asyncio.timeout(8):
            command = asyncio.create_task(
                entry.runtime_data.async_set_mode(2, "away", None)
            )
            await panel.started.wait()
            await options.async_configure(
                form["flow_id"], {"partition": 1, "update_interval": 30}
            )
            await unloading.wait()
            panel.resume.set()
            with pytest.raises(HomeAssistantError) as exc:
                await command
            assert exc.value.translation_key == "session"
            await hass.async_block_till_done()
    finally:
        remove()
    assert not clock.timers
    assert panel.calls["Open"] == 2
    panel.fail.clear()
    counts = panel.calls.copy()
    await clock.advance(hass, 300)
    assert panel.calls == counts
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    await confirm_after_review(hass, entry, panel)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert entry.runtime_data.partition == 1
    assert panel.calls["AwayArm"] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == 3
    assert not clock.timers


async def test_unload_cancels_timer_and_preserves_other_listeners(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, clock: RecoveryClock
) -> None:
    """Cancel the review timer without removing unrelated state listeners."""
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


async def test_disabled_entry_stays_offline(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, clock: RecoveryClock
) -> None:
    """Do not restart polling when the user disables a blocked entry."""
    panel.fail["Open"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    await hass.config_entries.async_set_disabled_by(
        entry.entry_id, ConfigEntryDisabler.USER
    )
    await hass.async_block_till_done()
    assert entry.disabled_by is ConfigEntryDisabler.USER
    await clock.advance(hass, 3600)
    assert not clock.timers
    assert panel.calls["Open"] == 2


async def test_manual_review_with_lagging_wall_clock(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    clock: RecoveryClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A completed manual review must not offer the short confirmation form."""
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    before = panel.calls.copy()
    # Core schedules by elapsed time. The wall clock can still be just short.
    monkeypatch.setattr(session_recovery, "time", lambda: clock.now - 0.1)
    await clock.advance(hass, 300)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert CONF_SESSION_UNCONFIRMED in entry.data
    assert panel.calls == before
    await confirm_after_review(hass, entry, panel)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert panel.calls["Open"] == before["Open"] + 1
    assert panel.calls["Close"] == before["Close"] + 1


@pytest.mark.parametrize("stale_form", [False, True])
async def test_manual_review_survives_clock_rollback(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    clock: RecoveryClock,
    monkeypatch: pytest.MonkeyPatch,
    stale_form: bool,
) -> None:
    """Rolling back wall time after review must not revive a short confirmation."""
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    before = panel.calls.copy()
    flow = hass.config_entries.flow
    if stale_form:
        form = await flow.async_init(
            DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
        )
        assert form["step_id"] == "confirm_session"

    await clock.advance(hass, 300)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert session_recovery.require_credentials(entry)
    monkeypatch.setattr(session_recovery, "time", lambda: clock.now - 3600)
    if stale_form:
        result = await flow.async_configure(form["flow_id"], {"session_ended": True})
        assert result["reason"] == "session_changed"
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert session_recovery.require_credentials(entry)
    assert panel.calls == before
    await confirm_after_review(hass, entry, panel)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert CONF_REVIEWED_SESSION_ID not in entry.data
    assert panel.calls["Open"] == before["Open"] + 1
    assert panel.calls["Close"] == before["Close"] + 1
