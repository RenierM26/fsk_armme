"""Exercise automatic status recovery with a configured session lifetime."""

import asyncio

import pytest

from custom_components.fsk_armme import session_recovery
from custom_components.fsk_armme.const import (
    CONF_OPEN_REJECTED,
    CONF_REVIEWED_SESSION_ID,
    CONF_SESSION_UNCONFIRMED,
    DOMAIN,
)
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from .conftest import PANEL, Panel, assert_entry_state, require_state
from .test_automatic_recovery import GARAGE, RecoveryClock
from .test_monitoring import configure, sensor
from .test_partition_options import fields


@pytest.fixture
def timer(monkeypatch: pytest.MonkeyPatch) -> RecoveryClock:
    """Drive only the integration timer, independently of the wall clock."""
    clock = RecoveryClock()
    monkeypatch.setattr(session_recovery, "monotonic", lambda: clock.now, raising=False)
    monkeypatch.setattr(session_recovery, "async_call_later", clock.schedule)
    return clock


@pytest.mark.parametrize(
    ("endpoint", "action"),
    [("Open", "poll"), ("Close", "poll"), ("Close", "arm"), ("Close", "bypass")],
)
async def test_recover_status_only(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    timer: RecoveryClock,
    endpoint: str,
    action: str,
) -> None:
    """A fresh observation, not a replay, restores service after expiry."""
    await configure(hass, entry, session_timeout="5")
    original = entry.runtime_data
    panel.calls.clear()
    panel.fail[endpoint] = (503, {})
    if action == "poll":
        await original.async_refresh()
    else:
        operation = (
            original.async_set_mode(2, "away", None)
            if action == "arm"
            else original.async_set_bypass(2, False)
        )
        with pytest.raises(HomeAssistantError):
            await operation
    assert require_state(hass, GARAGE).state == "unavailable"
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    registry = ir.async_get(hass)
    key = f"access_{entry.entry_id}"
    issue = registry.async_get_issue(DOMAIN, key)
    assert issue and issue.translation_key == "session_retry"
    panel.fail.clear()
    before = panel.calls.copy()
    await timer.advance(hass, 299)
    await original.async_refresh()
    with pytest.raises(HomeAssistantError):
        await original.async_set_mode(2, "disarm", PANEL["panel_code"])
    assert panel.calls == before
    panel.partitions[1]["AwayArmed"] = action != "arm"
    await timer.advance(hass, 1)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert entry.runtime_data is not original
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert registry.async_get_issue(DOMAIN, key) is None
    assert require_state(hass, GARAGE).state == (
        "disarmed" if action == "arm" else "armed_away"
    )
    assert panel.calls["Open"] == 2
    assert panel.calls["Close"] == before["Close"] + 1
    assert panel.calls["ZoneStatus"] == before["ZoneStatus"] + 1
    assert panel.calls["AwayArm"] == int(action == "arm")
    assert panel.calls["ZoneBypass"] == int(action == "bypass")
    assert panel.calls["Disarm"] == 0
    assert not timer.timers


async def test_opt_in_from_existing_repair(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, timer: RecoveryClock
) -> None:
    """Setting a timeout in setup error starts a full wait on a current guard."""
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    await timer.advance(hass, 300)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    guard = entry.data[CONF_SESSION_UNCONFIRMED]
    panel.fail.clear()
    panel.calls.clear()
    await configure(hass, entry, session_timeout="10")
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert entry.data[CONF_SESSION_UNCONFIRMED] == guard
    await timer.advance(hass, 599)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert not panel.calls
    await timer.advance(hass, 1)
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert CONF_SESSION_UNCONFIRMED not in entry.data


@pytest.mark.parametrize(
    "change", ["replacement", "revoked", "no_capacity", "rejected"]
)
async def test_guarded_probe_denial(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    timer: RecoveryClock,
    change: str,
) -> None:
    """A saved timeout never overrides identity, capability, access or code checks."""
    await configure(hass, entry, session_timeout="5")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    panel.calls.clear()
    if change == "replacement":
        panel.devices[0]["SerialNo"] = "OTHER"
    elif change == "revoked":
        panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    elif change == "no_capacity":
        panel.capability.pop("Partitions")
    else:
        panel.fail["Open"] = 200, {"Succeeded": False}
    await timer.advance(hass, 300)
    assert panel.calls["Open"] == int(change == "rejected")
    assert not panel.calls["ZoneStatus"]
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    if change == "rejected":
        assert entry.data[CONF_OPEN_REJECTED]
        assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
        panel.fail.clear()
        await timer.advance(hass, 3600)
        assert not await hass.config_entries.async_reload(entry.entry_id)
        assert panel.calls["Open"] == 1
        issue = ir.async_get(hass).async_get_issue(DOMAIN, f"access_{entry.entry_id}")
        assert issue and issue.translation_key == "open_rejected"


async def test_repeated_uncertainty_restarts_wait(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, timer: RecoveryClock
) -> None:
    """Do not reopen early after a failed probe, even on manual reload."""
    await configure(hass, entry, session_timeout="5")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    first = entry.data[CONF_SESSION_UNCONFIRMED]
    await timer.advance(hass, 300)
    second = entry.data[CONF_SESSION_UNCONFIRMED]
    assert first != second
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    panel.fail.clear()
    panel.calls.clear()
    await timer.advance(hass, 299)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert not panel.calls
    await timer.advance(hass, 1)
    panel.fail["ZoneStatus"] = (503, {})
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert entry.data[CONF_SESSION_UNCONFIRMED] == second
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    panel.fail.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert panel.calls["Open"] == panel.calls["Close"] == 2


async def test_one_probe_before_extra_monitoring(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, timer: RecoveryClock
) -> None:
    """Probe the primary alone; extras resume on the next normal refresh."""
    await configure(
        hass, entry, session_timeout="5", extra_partitions=["1"], read_only=True
    )
    extra = sensor(hass, "partition-1-zone-1")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.fail.clear()
    panel.calls.clear()
    panel.paths.clear()
    await timer.advance(hass, 300)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert entry.runtime_data.read_only
    assert [int(p.split("/")[7]) for p in panel.paths if "/ZoneStatus/" in p] == [2]
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert require_state(hass, extra).state == "on"
    assert panel.calls["Open"] == panel.calls["Close"] == 3


async def test_core_retries_without_reload(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    timer: RecoveryClock,
) -> None:
    """Let Core retry a failed initial setup without any user intervention."""
    panel.fail["Close"] = (503, {})
    panel.calls.clear()
    await configure(hass, entry, session_timeout="5")
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert not timer.timers
    panel.fail.clear()
    # Only one simulated second left. Core applies its own retry floor.
    await timer.advance(hass, 299)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls.get("Open", 0) == 1
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    loaded = asyncio.Event()

    def check_setup() -> None:
        if entry.state is ConfigEntryState.LOADED:
            loaded.set()

    remove = entry.async_on_state_change(check_setup)
    try:
        await timer.advance(hass, 1)
        async with asyncio.timeout(15):
            await loaded.wait()
            await hass.async_block_till_done()
    finally:
        remove()
    assert panel.calls.get("Open", 0) == panel.calls.get("Close", 0) == 2
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert require_state(hass, GARAGE).state == "disarmed"


async def test_turning_off_cancels_retry(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, timer: RecoveryClock
) -> None:
    """Withdraw permission while waiting and preserve the original incident."""
    await configure(hass, entry, session_timeout="5")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    guard = entry.data[CONF_SESSION_UNCONFIRMED]
    before = panel.calls.copy()
    panel.fail.clear()
    await timer.advance(hass, 299)
    await configure(hass, entry, session_timeout="0")
    assert not timer.timers
    await timer.advance(hass, 3600)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert entry.data[CONF_SESSION_UNCONFIRMED] == guard
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert panel.calls == before


@pytest.mark.parametrize(
    "guard", [True, {"retry_at": 1, "delay": 300}, {"id": "broken", "review_at": 1}]
)
async def test_old_incidents_require_confirmation(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    timer: RecoveryClock,
    guard: object,
) -> None:
    """The timeout must not reinterpret a legacy or unrecognized session block."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_SESSION_UNCONFIRMED: guard}
    )
    before = panel.calls.copy()
    await configure(hass, entry, session_timeout="5")
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    await timer.advance(hass, 86400)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls == before


@pytest.mark.parametrize("value", ["-1", "4", "5.9", "1441", "True"])
async def test_invalid_timeouts(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, value: str
) -> None:
    """Do not truncate, round or silently enable automatic retries."""
    before = panel.calls.copy()
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    result = await options.async_configure(form["flow_id"], {"session_timeout": value})
    assert result["errors"] == {"session_timeout": "invalid_session_timeout"}
    assert not entry.options.get("session_timeout")
    assert panel.calls == before


@pytest.mark.parametrize("endpoint", ["Open", "Close"])
async def test_thirty_second_recovery(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    timer: RecoveryClock,
    endpoint: str,
) -> None:
    """Wait the full 30 seconds, then probe once even when a command was sent."""
    await configure(hass, entry, session_timeout="30s", update_interval=15)
    original = entry.runtime_data
    panel.calls.clear()
    panel.fail[endpoint] = (503, {})
    with pytest.raises(HomeAssistantError):
        await original.async_set_mode(2, "away", None)
    assert panel.calls["AwayArm"] == int(endpoint == "Close")
    panel.fail.clear()
    before = panel.calls.copy()
    await timer.advance(hass, 29)
    await original.async_refresh()
    with pytest.raises(HomeAssistantError):
        await original.async_set_mode(2, "disarm", PANEL["panel_code"])
    assert panel.calls == before
    assert entry.data[CONF_SESSION_UNCONFIRMED]
    assert require_state(hass, GARAGE).state == "unavailable"
    panel.partitions[1]["AwayArmed"] = False
    await timer.advance(hass, 1)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert entry.runtime_data is not original
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert require_state(hass, GARAGE).state == "disarmed"
    assert panel.calls["Open"] == before["Open"] + 1
    assert panel.calls["ZoneStatus"] == before["ZoneStatus"] + 1
    assert panel.calls["Close"] == before["Close"] + 1
    assert panel.calls["AwayArm"] == before["AwayArm"]
    assert not panel.calls["Disarm"]
    assert not timer.timers


async def test_thirty_second_expiry_rechecks_guard_on_reload(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, timer: RecoveryClock
) -> None:
    """A reload cannot shorten the wait or retry a refused code."""
    await configure(hass, entry, session_timeout="30s")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    panel.calls.clear()
    panel.fail.clear()
    await timer.advance(hass, 29)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert not panel.calls
    await timer.advance(hass, 1)
    panel.fail["Open"] = 200, {"Succeeded": False}
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert entry.data[CONF_OPEN_REJECTED]
    assert panel.calls["Open"] == 1
    before = panel.calls.copy()
    panel.fail.clear()
    await timer.advance(hass, 600)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls == before


async def test_recovery_selector_and_units(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, timer: RecoveryClock
) -> None:
    """The browser offers separate 30-second and 30-minute choices."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    field = fields(form)["session_timeout"]
    assert field["default"] == "0"
    selector = field["selector"]["select"]
    assert selector["translation_key"] == "session_timeout"
    assert {"0", "30s", "30"}.issubset(selector["options"])
    await options.async_configure(form["flow_id"], {"session_timeout": "30s"})
    await hass.async_block_till_done()
    form = await options.async_init(entry.entry_id)
    assert fields(form)["session_timeout"]["default"] == "30s"
    await options.async_configure(form["flow_id"], {"session_timeout": "30"})
    await hass.async_block_till_done()
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert list(timer.timers.values()) == [timer.now + 1800]
    before = panel.calls.copy()
    await timer.advance(hass, 30)
    assert panel.calls == before


async def test_automatic_wait_uses_elapsed_time_with_lagging_clock(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    timer: RecoveryClock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wall-clock drift never shortens or extends the confirmed lifetime."""
    await configure(hass, entry, session_timeout="30s")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    before = panel.calls.copy()
    panel.fail.clear()
    monkeypatch.setattr(session_recovery, "time", lambda: 1.0)
    await timer.advance(hass, 29)
    assert panel.calls == before
    assert CONF_SESSION_UNCONFIRMED in entry.data
    await timer.advance(hass, 1)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert panel.calls["Open"] == before["Open"] + 1
    assert panel.calls["Close"] == before["Close"] + 1
    assert not any(panel.calls[k] for k in ("AwayArm", "Disarm", "ZoneBypass"))


@pytest.mark.parametrize("new_incident", [False, True])
async def test_review_does_not_shorten_automatic_wait(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    timer: RecoveryClock,
    monkeypatch: pytest.MonkeyPatch,
    new_incident: bool,
) -> None:
    """Keep review bound to one incident, independent of automatic expiry."""
    monkeypatch.setattr(session_recovery, "time", lambda: timer.now)
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    guard = entry.data[CONF_SESSION_UNCONFIRMED]
    panel.calls.clear()
    await timer.advance(hass, 300)
    assert entry.data[CONF_REVIEWED_SESSION_ID] == guard["id"]
    monkeypatch.setattr(session_recovery, "time", lambda: timer.now - 3600)
    await configure(hass, entry, session_timeout="30s")
    await timer.advance(hass, 29)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert session_recovery.require_credentials(entry)
    assert not panel.calls

    if not new_incident:
        panel.fail.clear()
    await timer.advance(hass, 1)
    recovered = await hass.config_entries.async_reload(entry.entry_id)
    assert recovered is not new_incident
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert CONF_REVIEWED_SESSION_ID not in entry.data
    if new_incident:
        assert entry.data[CONF_SESSION_UNCONFIRMED]["id"] != guard["id"]
        assert not session_recovery.require_credentials(entry)
        assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    else:
        assert CONF_SESSION_UNCONFIRMED not in entry.data
        assert_entry_state(entry, ConfigEntryState.LOADED)
