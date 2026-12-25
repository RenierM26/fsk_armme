"""Check that the ArmME safety guards apply only to the intended changes."""

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from .conftest import USER, Panel
from .test_monitoring import configure


async def test_stale_retry_aborts_without_reloading(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A validation error must not let the old flow adopt newer options."""
    options = hass.config_entries.options
    old = await options.async_init(entry.entry_id)
    retry = await options.async_configure(
        old["flow_id"], {"communicator_interval": "-1"}
    )
    assert retry["errors"] is not None
    assert "communicator_interval" in retry["errors"]
    await configure(hass, entry, read_only=True)
    before = panel.calls.copy()
    current = entry.runtime_data
    result = await options.async_configure(
        old["flow_id"], {"communicator_interval": "60"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "options_changed"
    assert entry.runtime_data is current and current.read_only
    assert current.communicator_seconds == 300
    assert panel.calls == before


async def test_same_reason_new_incident_resets_dismissal_only_once(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A reload preserves dismissal, but a distinct refusal does not."""
    registry = ir.async_get(hass)
    key = f"access_{entry.entry_id}"
    panel.fail["Open"] = 200, {"Succeeded": False}
    await entry.runtime_data.async_refresh()
    previous = entry.data["open_rejected"]
    registry.async_ignore(DOMAIN, key, True)
    before = panel.calls.copy()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert panel.calls == before
    assert entry.data["open_rejected"] == previous
    issue = registry.async_get_issue(DOMAIN, key)
    assert issue is not None
    assert issue.dismissed_version is not None

    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await flow.async_configure(
        form["flow_id"], {"password": USER["password"], "panel_code": "0099"}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert panel.calls["Open"] == before["Open"] + 1
    assert entry.data["open_rejected"] != previous
    issue = registry.async_get_issue(DOMAIN, key)
    assert issue is not None
    assert issue.translation_key == "open_rejected"
    assert issue.active and issue.dismissed_version is None


async def test_legacy_interval_is_not_a_higher_limit(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Keep the old value, but disallow choosing another value over one day."""
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "update_interval": 172800}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    before = panel.calls.copy()
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        form["flow_id"], {"update_interval": "90000"}
    )
    assert result["errors"] == {"update_interval": "interval_too_short"}
    assert entry.options["update_interval"] == 172800
    assert panel.calls == before
    result = await options.async_configure(
        form["flow_id"], {"update_interval": "86400"}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data.update_interval is not None
    assert entry.runtime_data.update_interval.total_seconds() == 86400


async def test_unknown_capacity_cannot_save_oversized_option(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Apply the same storage bound during Configure as at initial setup."""
    panel.capability.pop("Partitions")
    assert await hass.config_entries.async_reload(entry.entry_id)
    before = panel.calls.copy()
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    result = await options.async_configure(form["flow_id"], {"partition": str(1 << 64)})
    assert result["errors"] == {"partition": "invalid_partition"}
    assert entry.options["partition"] == 2
    assert panel.calls == before
    options.async_abort(form["flow_id"])
