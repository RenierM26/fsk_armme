"""Offline regression tests for RenierM26/fsk_armme#9 at 60667f2.

Run from the integration repository with the usual test dependencies:
    python3 -m pytest -q tests/test_pr9_review.py

Each test asserts the desired behavior. The last case also fails on 0.2.0.
"""

from contextlib import suppress
import json

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir

from .conftest import PANEL, USER, Panel, require_state
from .test_config_flow import user_flow
from .test_controls import BYPASS, command
from .test_monitoring import configure, sensor
from .test_partition_options import fields


async def test_stale_form_keeps_read_only(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """An older cache edit must not undo a subsequent decision to block commands."""
    options = hass.config_entries.options
    old = await options.async_init(entry.entry_id)
    defaults = {key: field["default"] for key, field in fields(old).items()}
    assert defaults["read_only"] is False
    await configure(hass, entry, partition="1", read_only=True)
    assert entry.runtime_data.read_only
    assert entry.runtime_data.partition == 1

    await options.async_configure(
        old["flow_id"], dict(defaults, communicator_interval="60")
    )
    await hass.async_block_till_done()
    with suppress(HomeAssistantError):
        await command(hass, BYPASS, "turn_on")
    assert [p["Partition"] for name, p in panel.posts if name == "ZoneBypass"] == []
    assert entry.runtime_data.read_only
    assert entry.runtime_data.partition == 1


async def test_repair_for_distinct_incident_is_visible(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Dismissing a code rejection must not hide an unconfirmed session after recovery."""
    registry = ir.async_get(hass)
    panel.fail["Open"] = 200, {"Succeeded": False}
    await entry.runtime_data.async_refresh()
    issue = next(
        issue
        for issue in registry.issues.values()
        if issue.config_entry_id == entry.entry_id
        and issue.translation_key == "open_rejected"
    )
    registry.async_ignore(DOMAIN, issue.issue_id, True)

    panel.fail.clear()
    panel.fail["Close"] = 503, {}
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    result = await flow.async_configure(
        form["flow_id"], {"password": USER["password"], "panel_code": "0099"}
    )
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert entry.data["session_unconfirmed"]
    assert "open_rejected" not in entry.data
    current = next(
        issue
        for issue in registry.issues.values()
        if issue.config_entry_id == entry.entry_id
        and issue.translation_key == "session"
    )
    assert current.active
    assert current.dismissed_version is None


async def test_options_ignore_another_panels_names(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Use the same identity check in Configure as in initial setup."""
    panel.fail["GetDeviceProperties"] = (
        200,
        {
            "DeviceId": 43,
            "DeviceConfig": json.dumps(
                {"PartitionNames": {"1": "Other site", "2": "Other office"}}
            ),
        },
    )
    form = await user_flow(hass)
    expected = [{"value": "1", "label": "1"}, {"value": "2", "label": "2"}]
    assert fields(form)["partition"]["selector"]["select"]["options"] == expected
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.data["device_id"] == 42
    options = fields(await hass.config_entries.options.async_init(entry.entry_id))
    assert options["partition"]["selector"]["select"]["options"] == expected
    assert options["extra_partitions"]["selector"]["select"]["options"] == expected


async def test_read_only_preserves_existing_long_poll(
    hass: HomeAssistant, entry: ArmmeConfigEntry
) -> None:
    """Version 0.2.0 accepted a two-day interval."""
    hass.config_entries.async_update_entry(
        entry, options={"partition": 2, "update_interval": 172800}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    result = await options.async_configure(form["flow_id"], {"read_only": True})
    assert result["type"] is FlowResultType.CREATE_ENTRY, result.get("errors")
    await hass.async_block_till_done()
    assert entry.runtime_data.read_only
    assert entry.options["update_interval"] == 172800


async def test_partial_report_does_not_register_fallback_bypass(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A missing primary partition row is temporary and does not revoke bypass support."""
    assert sensor(hass, "zone-1-bypassed") is None
    row = panel.partitions.pop()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert require_state(hass, BYPASS).state == "unavailable"
    panel.partitions.append(row)
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert require_state(hass, BYPASS).state == "off"
    assert sensor(hass, "zone-1-bypassed") is None


async def test_unknown_limit_rejects_unserializable_partition(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The config entry must fit in Home Assistant storage even without a panel limit."""
    panel.capability.pop("Partitions")
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL, partition="1000000000000000000000")
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"partition": "invalid_partition"}
    assert not hass.config_entries.async_entries(DOMAIN)
    assert panel.calls["Open"] == 0
