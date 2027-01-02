"""Keep recovery bound to the verified panel, incident format and setup outcome."""

from time import time
from uuid import uuid4

import pytest

from custom_components.fsk_armme import session_recovery
from custom_components.fsk_armme.const import (
    CONF_DEVICE_SERIAL,
    CONF_SESSION_UNCONFIRMED,
    DOMAIN,
)
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from .conftest import PANEL, Panel, assert_entry_state
from .test_automatic_recovery import RecoveryClock, confirm_after_review
from .test_config_flow import user_flow
from .test_monitoring import configure
from .test_recovery_guard import CREDENTIALS, reconfigure
from .test_target_integrity import properties


@pytest.fixture
def timer(monkeypatch: pytest.MonkeyPatch) -> RecoveryClock:
    """Run the timeout without advancing unrelated Home Assistant timers."""
    clock = RecoveryClock()
    monkeypatch.setattr(session_recovery, "monotonic", lambda: clock.now)
    monkeypatch.setattr(session_recovery, "async_call_later", clock.schedule)
    return clock


def repair(hass: HomeAssistant, entry: ArmmeConfigEntry) -> str | None:
    """Find the current guidance for this entry alone."""
    issue = ir.async_get(hass).async_get_issue(DOMAIN, f"access_{entry.entry_id}")
    return issue.translation_key if issue and issue.active else None


@pytest.mark.parametrize("path", ["recovery", "options", "command"])
async def test_malformed_labels_do_not_erase_verified_identity(
    hass: HomeAssistant, panel: Panel, timer: RecoveryClock, path: str
) -> None:
    """After discovering FIRST, never send the saved code to SECOND."""
    del panel.devices[0]["SerialNo"]
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL, control_policy="full")
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.unique_id == "42"
    assert not entry.data[CONF_DEVICE_SERIAL]
    if path == "recovery":
        await configure(hass, entry, session_timeout="30s")
        panel.fail["Close"] = (503, {})
        await entry.runtime_data.async_refresh()
        panel.fail.clear()
    guard = entry.data.get(CONF_SESSION_UNCONFIRMED)
    panel.devices[0]["SerialNo"] = "FIRST"
    properties(panel, "FIRST", UserNames="not a name map")
    panel.calls.clear()
    if path == "recovery":
        await timer.advance(hass, 30)
        assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    elif path == "options":
        options = hass.config_entries.options
        form = await options.async_init(entry.entry_id)
        result = await options.async_configure(form["flow_id"], {"partition": "1"})
        assert result["errors"] == {"base": "cannot_verify_partition"}
        options.async_abort(form["flow_id"])
    else:
        with pytest.raises(HomeAssistantError):
            await entry.runtime_data.async_set_mode(2, "away", None)
    assert panel.calls["list"] == panel.calls["GetDeviceProperties"] == 1
    assert not panel.calls["Open"]
    saved = entry.data[CONF_DEVICE_SERIAL]
    panel.devices[0]["SerialNo"] = "SECOND"
    properties(panel, "SECOND")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert (saved, entry.data[CONF_DEVICE_SERIAL], panel.calls["Open"]) == (
        "FIRST",
        "FIRST",
        0,
    )
    assert entry.unique_id == "42"
    assert entry.data.get(CONF_SESSION_UNCONFIRMED) == guard
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    panel.devices[0]["SerialNo"] = "FIRST"
    properties(panel, "FIRST")
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert panel.calls.get("Open", 0) == 1
    assert CONF_SESSION_UNCONFIRMED not in entry.data
    assert repair(hass, entry) is None


@pytest.mark.parametrize("version", [None, True, 2, "1"])
async def test_untrusted_session_never_opts_in(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    timer: RecoveryClock,
    version: object,
) -> None:
    """The exact 0.2.0 and 0.3.1 format cannot establish provenance."""
    guard: dict[str, object] = {"id": uuid4().hex, "review_at": time() + 300}
    if version is not None:
        guard["version"] = version
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_SESSION_UNCONFIRMED: guard}
    )
    panel.calls.clear()
    await configure(hass, entry, session_timeout="30s")
    await timer.advance(hass, 600)
    await hass.config_entries.async_reload(entry.entry_id)
    assert not panel.calls
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert entry.data[CONF_SESSION_UNCONFIRMED] == guard
    assert repair(hass, entry) == "session_manual"
    await confirm_after_review(hass, entry, panel)
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert repair(hass, entry) is None


@pytest.mark.parametrize("failure", ["serial", "access", "labels", "outage"])
async def test_repair_matches_recovery_outcome(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    timer: RecoveryClock,
    failure: str,
) -> None:
    """Stopped verification must not promise a scheduled automatic retry."""
    await configure(hass, entry, session_timeout="30s")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    guard = entry.data[CONF_SESSION_UNCONFIRMED]
    assert repair(hass, entry) == "session_retry"
    panel.fail.clear()
    panel.calls.clear()
    if failure == "serial":
        panel.devices[0]["SerialNo"] = "REPLACEMENT"
    elif failure == "access":
        panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    elif failure == "labels":
        properties(panel, "TEST-42", UserNames="invalid")
    else:
        panel.fail["GetDeviceProperties"] = (503, {})
    await timer.advance(hass, 30)
    assert not panel.calls["Open"]
    assert entry.data[CONF_SESSION_UNCONFIRMED] == guard
    if failure == "outage":
        assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
        assert repair(hass, entry) == "session_retry"
    else:
        assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
        assert repair(hass, entry) == "session_verification_failed"
    panel.devices[0].update(SerialNo="TEST-42", PartitionAccess=[{"Partition": -1}])
    panel.fail.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert repair(hass, entry) is None


@pytest.mark.parametrize("guard", [{}, None])
async def test_missing_marker_fields_need_confirmation(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, guard: object
) -> None:
    """Do not confuse the presence of a damaged record with no record."""
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_SESSION_UNCONFIRMED: guard}
    )
    panel.calls.clear()
    await configure(hass, entry, session_timeout="30s")
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert not panel.calls
    assert repair(hass, entry) == "session_manual"
    # Check the exact record, including an empty dict or JSON null.
    form = await reconfigure(hass, entry)
    assert form["step_id"] == "reconfigure"
    flow = hass.config_entries.flow
    denied = await flow.async_configure(
        form["flow_id"], dict(CREDENTIALS, session_ended=False)
    )
    assert denied["errors"] == {"session_ended": "confirmation_required"}
    assert entry.data[CONF_SESSION_UNCONFIRMED] == guard
    assert not panel.calls
    confirmed = await flow.async_configure(
        form["flow_id"], dict(CREDENTIALS, session_ended=True)
    )
    assert confirmed["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert_entry_state(entry, ConfigEntryState.LOADED)
    assert panel.calls["Open"] == 1


@pytest.mark.parametrize("status", [401, 503])
async def test_dismissed_wait_does_not_hide_required_action(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    timer: RecoveryClock,
    status: int,
) -> None:
    """A stopped recovery needs attention even if the user dismissed the wait."""
    await configure(hass, entry, session_timeout="30s")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    registry = ir.async_get(hass)
    key = f"access_{entry.entry_id}"
    registry.async_ignore(DOMAIN, key, True)
    panel.fail.clear()
    panel.calls.clear()
    panel.fail["GetDeviceProperties"] = status, {}
    await timer.advance(hass, 30)
    assert not panel.calls["Open"]
    issue = registry.async_get_issue(DOMAIN, key)
    assert issue is not None
    if status == 401:
        assert issue.translation_key == "session_reauth"
        assert issue.dismissed_version is None
    else:
        assert issue.translation_key == "session_retry"
        assert issue.dismissed_version is not None


async def test_dismissed_repair_survives_registry_restore(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, timer: RecoveryClock
) -> None:
    """Restoring a non-persistent issue loses the reason, not the dismissal."""
    await configure(hass, entry, session_timeout="30s")
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    registry = ir.async_get(hass)
    key = f"access_{entry.entry_id}"
    dismissed = registry.async_ignore(DOMAIN, key, True).dismissed_version
    assert dismissed is not None
    panel.fail.clear()
    panel.calls.clear()

    await registry.async_load()
    restored = registry.async_get_issue(DOMAIN, key)
    assert restored is not None and restored.translation_key is None
    assert restored.dismissed_version == dismissed
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.SETUP_RETRY)
    assert not panel.calls
    pending = registry.async_get_issue(DOMAIN, key)
    assert pending is not None and pending.active
    assert pending.translation_key == "session_retry"
    assert pending.dismissed_version == dismissed

    # Once the reason is known again, a real outcome change must surface.
    panel.devices[0]["SerialNo"] = "REPLACEMENT"
    await timer.advance(hass, 30)
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert_entry_state(entry, ConfigEntryState.SETUP_ERROR)
    assert not panel.calls["Open"]
    stopped = registry.async_get_issue(DOMAIN, key)
    assert stopped is not None and stopped.active
    assert stopped.translation_key == "session_verification_failed"
    assert stopped.dismissed_version is None
