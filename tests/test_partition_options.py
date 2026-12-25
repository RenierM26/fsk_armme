"""Exercise the real flow schemas, registry and Repairs against a loopback panel."""

import probatio
import pytest

from custom_components.fsk_armme.const import DOMAIN
from homeassistant.config_entries import SOURCE_RECONFIGURE, ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import config_validation as cv, issue_registry as ir

from .conftest import PANEL, USER
from .test_config_flow import user_flow


def fields(form):
    """Use the same representation Home Assistant sends to the browser."""
    schema = probatio.to_field_list(
        form["data_schema"], custom_serializer=cv.custom_serializer
    )
    return {item["name"]: item for item in schema}


async def test_named_partition_does_not_open_panel(hass, panel):
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    form = await user_flow(hass)
    choice = fields(form)["partition"]
    assert choice["default"] == "2"
    assert choice["selector"]["select"]["options"] == [
        {"value": "1", "label": "1 — House"},
        {"value": "2", "label": "2 — Garage"},
    ]
    for value in (3, 1.9, True, 0, -1, "1.9", "3", "1e0"):
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], dict(PANEL, partition=value)
        )
        assert result["errors"] == {"partition": "invalid_partition"}
        assert not hass.config_entries.async_entries(DOMAIN)
        assert panel.calls["Open"] == 0
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL, partition="2", read_only=True)
    )
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.options["partition"] == 2
    assert entry.runtime_data.read_only
    assert panel.calls["Open"] == panel.calls["Close"] == 1


async def test_choose_device_before_fetching_names(hass, panel):
    panel.devices.append(
        dict(panel.devices[0], DeviceId=43, SerialNo="OTHER", Name="Annex")
    )
    form = await user_flow(hass)
    assert form["step_id"] == "select_panel"
    assert not panel.calls["GetDeviceCapability"]
    form = await hass.config_entries.flow.async_configure(
        form["flow_id"], {"device_id": "42"}
    )
    assert form["step_id"] == "device"
    assert len(fields(form)["partition"]["selector"]["select"]["options"]) == 2
    assert panel.calls["GetDeviceCapability"] == 1 and not panel.calls["Open"]


async def test_metadata_errors(hass, panel):
    panel.fail["GetDeviceCapability"] = (401, {})
    form = await user_flow(hass)
    assert form["step_id"] == "user"
    assert form["errors"] == {"base": "invalid_auth"}
    assert USER["password"] not in str(fields(form))
    panel.fail.clear()
    panel.capability.pop("Partitions")
    form = await user_flow(hass)
    assert "selector" not in fields(form)["partition"]
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL, partition=1.9)
    )
    assert result["errors"] == {"partition": "invalid_partition"}
    assert not panel.calls["Open"]
    result = await hass.config_entries.flow.async_configure(form["flow_id"], PANEL)
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is ConfigEntryState.LOADED
    assert not entry.runtime_data.can_control(2)


async def test_options_warning_and_strict_validation(hass, entry, panel):
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    assert form["description_placeholders"] == {"current": "2"}
    data = fields(form)
    assert data["partition"]["default"] == "2"
    assert data["extra_partitions"]["selector"]["select"]["multiple"]
    assert data["communicator_interval"]["default"] == "300"
    for update, field in [
        ({"partition": True}, "partition"),
        ({"partition": 1.9}, "partition"),
        ({"communicator_interval": "-1"}, "communicator_interval"),
        ({"communicator_interval": "1.5"}, "communicator_interval"),
        ({"update_interval": "9999999999999999999999"}, "update_interval"),
    ]:
        result = await options.async_configure(
            form["flow_id"], {"partition": 2, "update_interval": 30, **update}
        )
        assert field in result["errors"]
    options.async_abort(form["flow_id"])
    assert entry.runtime_data.partition == 2 and panel.calls["Open"] == 1


@pytest.mark.parametrize(
    ("endpoint", "failure", "reason"),
    [
        ("Open", (200, {"Succeeded": False}), "open_rejected"),
        ("Close", (503, {}), "session"),
    ],
)
async def test_blocked_session_repair(hass, entry, panel, endpoint, failure, reason):
    registry = ir.async_get(hass)
    key = f"access_{entry.entry_id}"
    panel.fail[endpoint] = failure
    await entry.runtime_data.async_refresh()
    issue = registry.async_get_issue(DOMAIN, key)
    assert issue.config_entry_id == entry.entry_id
    assert issue.translation_key == reason
    assert not issue.is_fixable
    assert PANEL["panel_code"] not in str(issue)
    panel.fail.clear()
    before = panel.calls.copy()
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert panel.calls == before
    assert registry.async_get_issue(DOMAIN, key).translation_key == reason
    flow = hass.config_entries.flow
    result = await flow.async_init(
        DOMAIN, context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    if reason == "session":
        response = {"session_ended": True}
    else:
        response = {"password": USER["password"], "panel_code": "0099"}
    result = await flow.async_configure(result["flow_id"], response)
    assert result["type"] is FlowResultType.ABORT
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert panel.calls["Close"] == before["Close"] + 1
    assert registry.async_get_issue(DOMAIN, key) is None


@pytest.mark.parametrize("target", [2.9, True, "2.9"])
async def test_invalid_saved_target_never_sends_a_command(hass, entry, panel, target):
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "partition": target}
    )
    before = panel.calls.copy()
    with pytest.raises(ServiceValidationError):
        await entry.runtime_data.async_set_bypass(1, True)
    assert panel.calls == before
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_ERROR
    assert panel.calls["Open"] == before["Open"]
    assert panel.calls["ZoneBypass"] == 0


async def test_ordinary_poll_failure_does_not_create_repair(hass, entry, panel):
    panel.fail["ZoneStatus"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert not ir.async_get(hass).async_get_issue(DOMAIN, f"access_{entry.entry_id}")
