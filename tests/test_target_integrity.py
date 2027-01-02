"""Regression cases for ArmME 0.3.0 using only the integration's loopback panel."""

import asyncio
from contextlib import suppress
import json

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.auth import auth_manager_from_config
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, Unauthorized

from .conftest import PANEL, Panel, require_state
from .test_config_flow import user_flow
from .test_controls import BYPASS, GARAGE, command
from .test_partition_options import fields
from .test_recovery_guard import CREDENTIALS, reconfigure


def properties(panel: Panel, serial: str = "", /, **labels: object) -> None:
    """Replace the simulator's device metadata."""
    panel.fail["GetDeviceProperties"] = (
        200,
        {"DeviceId": 42, "DeviceConfig": json.dumps(labels), "SerialNo": serial},
    )


@pytest.mark.parametrize(
    ("entity_id", "service", "endpoint", "armed"),
    [
        pytest.param(GARAGE, "alarm_arm_away", "AwayArm", False, id="arm"),
        pytest.param(GARAGE, "alarm_disarm", "Disarm", True, id="disarm"),
        pytest.param(BYPASS, "turn_on", "ZoneBypass", False, id="zone"),
    ],
)
async def test_revoked_during_healthy_polling(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    entity_id: str,
    service: str,
    endpoint: str,
    armed: bool,
) -> None:
    """Recheck live account scope before sending a command."""
    panel.calls.clear()
    panel.partitions[1]["AwayArmed"] = armed
    panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    data = {"code": PANEL["panel_code"]} if service == "alarm_disarm" else {}
    with suppress(HomeAssistantError):
        await command(hass, entity_id, service, **data)
    assert panel.calls[endpoint] == 0, dict(panel.calls)
    assert panel.calls["Open"] == 1  # The poll only.
    assert require_state(hass, GARAGE).attributes["supported_features"] == 0


async def test_initial_selection_renamed(hass: HomeAssistant, panel: Panel) -> None:
    """The submitted name should match the target of the first zone session."""
    form = await user_flow(hass)
    assert (
        fields(form)["partition"]["selector"]["select"]["options"][1]["label"]
        == "2 — Garage"
    )
    properties(panel, PartitionNames={"1": "Garage", "2": "House"})
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    assert panel.calls["Open"] == 0, (result["type"], dict(panel.calls))
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "partition_names_changed"}
    assert (
        fields(result)["partition"]["selector"]["select"]["options"][1]["label"]
        == "2 — House"
    )
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["result"].runtime_data.partition == 2
    assert panel.calls["Open"] == 1


async def test_rejected_arm_when_triggered(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Do not keep displaying disarmed after a command reads a triggered panel."""
    assert require_state(hass, GARAGE).state == "disarmed"
    panel.partitions[1]["Alarmed"] = True
    panel.calls.clear()
    with pytest.raises(HomeAssistantError):
        await command(hass, GARAGE, "alarm_arm_away")
    await hass.async_block_till_done()
    assert panel.calls["PartitionStatusAll"] >= 1
    assert panel.calls["AwayArm"] == 0
    observed = require_state(hass, GARAGE).state
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "triggered"
    assert observed == "triggered"


@pytest.mark.usefixtures("entry")
async def test_refused_mode_uses_one_session(hass: HomeAssistant, panel: Panel) -> None:
    """Publish the observed mode without a second session or an arm write."""
    panel.partitions[1]["AwayArmed"] = True
    panel.calls.clear()
    with pytest.raises(HomeAssistantError):
        await command(hass, GARAGE, "alarm_arm_home")
    await hass.async_block_till_done()

    assert require_state(hass, GARAGE).state == "armed_away"
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert panel.calls["PartitionStatusAll"] == 1
    assert panel.calls["StayArm"] == panel.calls["ZoneStatus"] == 0


async def test_serial_disagreement(hass: HomeAssistant, panel: Panel) -> None:
    """Do not label controls with another serial's properties."""
    properties(
        panel,
        "OTHER",
        PartitionNames={"2": "Other site"},
        ZoneNames={"1": "Other zone"},
    )
    form = await user_flow(hass)
    labels = fields(form)["partition"]["selector"]["select"]["options"]
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    names = [s.attributes.get("friendly_name", "") for s in hass.states.async_all()]
    assert not any("Other" in name for name in names), (labels, result["type"], names)
    assert "Other site" not in str(labels)
    assert result["errors"] == {"base": "cannot_verify_partition"}
    assert not panel.calls["Open"]


async def test_malformed_partition_labels(hass: HomeAssistant, panel: Panel) -> None:
    """Bad optional metadata should leave a usable setup or a handled error."""
    properties(panel, PartitionNames=["House", "Garage"])
    form = await user_flow(hass)
    assert form["type"] in (FlowResultType.FORM, FlowResultType.ABORT)
    assert not panel.calls["Open"]


async def test_malformed_zone_labels(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A loaded entry should still have its zone entities after a bad label response."""
    properties(panel, ZoneNames=["Door", "Window"])
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert (
        entry.state != ConfigEntryState.LOADED
        or require_state(hass, BYPASS).state == "off"
    )


async def test_capacity_shrink_before_save(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Avoid replacing a working target with one that has disappeared."""
    options = hass.config_entries.options
    start = await options.async_init(entry.entry_id)
    await options.async_configure(start["flow_id"], {"partition": "1"})
    await hass.async_block_till_done()
    assert entry.runtime_data.partition == 1
    form = await options.async_init(entry.entry_id)
    panel.capability["Partitions"] = 1
    panel.partitions.pop()
    result = await options.async_configure(form["flow_id"], {"partition": "2"})
    await hass.async_block_till_done()
    assert (entry.options["partition"], entry.state) == (1, ConfigEntryState.LOADED), (
        result["type"]
    )
    assert result["type"] in (FlowResultType.FORM, FlowResultType.ABORT)


@pytest.mark.usefixtures("entry")
async def test_admin_stay_profile(hass: HomeAssistant, panel: Panel) -> None:
    """The custom action should require an administrator per the Core review rules."""
    hass.auth = await auth_manager_from_config(hass, [], [])
    owner = await hass.auth.async_create_user("Owner")
    user = await hass.auth.async_create_user("Member", group_ids=[GROUP_ID_USER])
    assert not user.is_admin
    with suppress(Unauthorized):
        await hass.services.async_call(
            "fsk_armme",
            "arm_stay_profile",
            {"entity_id": GARAGE, "profile": 1},
            blocking=True,
            context=Context(user_id=user.id),
        )
    assert not panel.calls.get("StayArm", 0)
    assert owner.is_admin
    await hass.services.async_call(
        "fsk_armme",
        "arm_stay_profile",
        {"entity_id": GARAGE, "profile": 1},
        blocking=True,
        context=Context(user_id=owner.id),
    )
    assert panel.calls["StayArm"] == 1


async def test_original_pin_invalidated_while_waiting(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A command waiting behind a poll should not start after the PIN changes."""
    form = await reconfigure(hass, entry)
    panel.pause = "Close"
    async with asyncio.timeout(8):
        poll = asyncio.create_task(entry.runtime_data.async_refresh())
        await panel.started.wait()
        pending = asyncio.create_task(command(hass, GARAGE, "alarm_arm_away"))
        await asyncio.sleep(0)
        result = await hass.config_entries.flow.async_configure(
            form["flow_id"], CREDENTIALS
        )
        assert result["reason"] == "reconfigure_successful"
        assert entry.data["panel_code"] == CREDENTIALS["panel_code"]
        panel.resume.set()
        await poll
        with suppress(HomeAssistantError):
            await pending
        await hass.async_block_till_done()
    assert not panel.calls["AwayArm"]


async def test_target_without_runtime(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A form shown during setup retry should verify capacity when the cloud recovers."""
    panel.fail["Token"] = (503, {})
    await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    panel.fail.clear()
    result = await options.async_configure(form["flow_id"], {"partition": "3"})
    await hass.async_block_till_done()
    assert entry.options["partition"] == 2, (result["type"], entry.state)


async def test_primary_access_during_selection(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Do not redirect bypass switches after losing access to a candidate primary."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
    result = await options.async_configure(form["flow_id"], {"partition": "1"})
    await hass.async_block_till_done()
    assert entry.options["partition"] == 2, (
        result["type"],
        require_state(hass, BYPASS).state,
    )


async def test_late_serial(hass: HomeAssistant, panel: Panel) -> None:
    """Retain a newly learned serial across subsequent discoveries of the same ID."""
    del panel.devices[0]["SerialNo"]
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.unique_id == "42"
    panel.devices[0]["SerialNo"] = "TEST-42"
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.device.serial_no == "TEST-42"
    assert entry.unique_id == "42"
    assert entry.data["device_serial"] == "TEST-42"
    panel.calls.clear()
    panel.devices[0]["SerialNo"] = "OTHER"
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not panel.calls["Open"], (entry.state, dict(panel.calls))


async def test_label_mismatch_after_abandoning_configure(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Do not leave controls writable with names already known to be wrong."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    properties(
        panel,
        PartitionNames={"1": "Garage", "2": "House"},
        ZoneNames={"1": "Workshop", "2": "Gate"},
    )
    retry = await options.async_configure(form["flow_id"], {"partition": "1"})
    assert retry["errors"] == {"base": "partition_names_changed"}
    assert (
        fields(retry)["partition"]["selector"]["select"]["options"][1]["label"]
        == "2 — House"
    )
    options.async_abort(retry["flow_id"])
    await hass.async_block_till_done()
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert entry.options["partition"] == 2
    control = require_state(hass, GARAGE)
    label = control.attributes["friendly_name"]
    with suppress(HomeAssistantError):
        await command(hass, GARAGE, "alarm_arm_away")
    sent = [p["Partition"] for endpoint, p in panel.posts if endpoint == "AwayArm"]
    assert "House" in label or not sent, (label, sent)


@pytest.mark.parametrize(
    "endpoint", ["list", "GetDeviceProperties", "GetDeviceCapability"]
)
async def test_command_lookup_unavailable(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, endpoint: str
) -> None:
    """An inconclusive preflight sends neither a code nor a command."""
    panel.calls.clear()
    panel.fail[endpoint] = (503, {})
    with pytest.raises(HomeAssistantError) as failure:
        await command(hass, GARAGE, "alarm_arm_away")
    assert failure.value.translation_key == "cannot_connect"
    assert not panel.calls.get("Open", 0)
    assert not panel.calls["AwayArm"]
    assert "session_unconfirmed" not in entry.data
    panel.fail.clear()
    await entry.runtime_data.async_refresh()
    assert panel.calls["Open"] == 1
    assert not panel.calls["AwayArm"]


@pytest.mark.parametrize("source", ["list", "properties"])
async def test_replacement_during_healthy_polling(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, source: str
) -> None:
    """Refuse both an ID reuse and contradictory properties before sending the PIN."""
    panel.calls.clear()
    if source == "list":
        panel.devices[0]["SerialNo"] = "REPLACEMENT"
    else:
        properties(panel, "REPLACEMENT")
    with pytest.raises(HomeAssistantError):
        await command(hass, BYPASS, "turn_on")
    await entry.runtime_data.async_refresh()
    assert not panel.calls["Open"]
    assert not panel.calls["ZoneBypass"]
    assert entry.data["device_serial"] == "TEST-42"


async def test_cancelled_options_disable_stale_controls_immediately(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Do not wait for a poll to stop commands using known stale labels."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    properties(panel, PartitionNames={"1": "Garage", "2": "House"})
    panel.calls.clear()
    retry = await options.async_configure(form["flow_id"], {"partition": "1"})
    assert retry["errors"] == {"base": "partition_names_changed"}
    options.async_abort(retry["flow_id"])
    assert require_state(hass, GARAGE).state == "unavailable"
    with pytest.raises(HomeAssistantError):
        await entry.runtime_data.async_set_mode(2, "away", None)
    assert not panel.calls["Open"]
    assert not panel.calls["AwayArm"]


async def test_settings_change_during_command_preflight(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """The preflight itself cannot bypass a concurrent decision to go read-only."""
    panel.calls.clear()
    panel.pause = "GetDeviceProperties"
    async with asyncio.timeout(6):
        task = asyncio.create_task(entry.runtime_data.async_set_bypass(1, True))
        try:
            await panel.started.wait()
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, "read_only": True}
            )
        finally:
            panel.resume.set()
        with pytest.raises(HomeAssistantError):
            await task
    assert not panel.calls["Open"]
    assert not panel.calls["ZoneBypass"]


@pytest.mark.parametrize("change", ["access", "capacity"])
async def test_initial_assignment_changed(
    hass: HomeAssistant, panel: Panel, change: str
) -> None:
    """Do not commit a primary selection that was removed before submission."""
    form = await user_flow(hass)
    if change == "access":
        panel.devices[0]["PartitionAccess"] = [{"Partition": 1}]
    else:
        panel.capability["Partitions"] = 1
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_verify_partition"}
    assert not hass.config_entries.async_entries("fsk_armme")
    assert not panel.calls["Open"]


async def test_serial_known_only_to_properties(
    hass: HomeAssistant, panel: Panel
) -> None:
    """When the list omits the serial, check the one learned from matching properties."""
    del panel.devices[0]["SerialNo"]
    form = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    properties(panel, "TEST-42")
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.data["device_serial"] == "TEST-42"
    assert entry.unique_id == "42"
    panel.calls.clear()
    properties(panel, "DIFFERENT")
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert not panel.calls["Open"]


async def test_replacement_during_command_preflight(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Even a queued control must use the identity returned by its own lookup."""
    panel.calls.clear()
    panel.pause = "list"
    async with asyncio.timeout(6):
        pending = asyncio.create_task(
            entry.runtime_data.async_set_mode(2, "away", None)
        )
        try:
            await panel.started.wait()
            panel.devices[0]["SerialNo"] = "REPLACEMENT"
        finally:
            panel.resume.set()
        with pytest.raises(HomeAssistantError):
            await pending
    assert not panel.calls["Open"]
    assert not panel.calls["AwayArm"]


@pytest.mark.parametrize("failure", ["removed", "type", "identity", "limit", "auth"])
async def test_setup_target_verification_unavailable(
    hass: HomeAssistant, panel: Panel, failure: str
) -> None:
    """Never downgrade a previously verified selection when a lookup fails."""
    form = await user_flow(hass)
    if failure == "removed":
        panel.devices.clear()
    elif failure == "type":
        panel.capability["DeviceTypeId"] = 99
    elif failure == "identity":
        panel.devices[0]["SerialNo"] = "OTHER"
        properties(panel, PartitionNames={"2": "Other building"})
    elif failure == "limit":
        panel.capability.pop("Partitions")
    else:
        panel.fail["list"] = 401, {}
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], dict(PANEL)
    )
    expected = "invalid_auth" if failure == "auth" else "cannot_verify_partition"
    assert result["errors"] == {"base": expected}
    assert "Other building" not in str(fields(result))
    assert not hass.config_entries.async_entries("fsk_armme")
    assert not panel.calls["Open"]


@pytest.mark.parametrize("change", ["removed", "type", "zone", "partition"])
async def test_command_target_changed_before_open(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, change: str
) -> None:
    """A stale or unverified destination cannot be used between polls."""
    panel.calls.clear()
    if change == "removed":
        panel.devices.clear()
    elif change == "type":
        panel.capability["DeviceTypeId"] = 99
    elif change == "zone":
        properties(
            panel,
            PartitionNames={"1": "House", "2": "Garage"},
            ZoneNames={"1": "Studio"},
        )
    else:
        properties(panel, PartitionNames={"1": "Other", "2": "House"})
    with pytest.raises(HomeAssistantError):
        await command(hass, BYPASS, "turn_on")
    assert not panel.calls["Open"]
    assert not panel.calls["ZoneBypass"]
    assert require_state(hass, BYPASS).state == "unavailable"


@pytest.mark.parametrize(
    "field", ["ZoneNames", "PartitionNames", "InputNames", "OutputNames"]
)
async def test_malformed_maps_cannot_verify_a_target(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, field: str
) -> None:
    """No provider label of the wrong type should become a trusted target."""
    properties(panel, **{field: {"1": 12}})
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert require_state(hass, BYPASS).state == "off"
    panel.calls.clear()
    with pytest.raises(HomeAssistantError):
        await command(hass, BYPASS, "turn_on")
    assert not panel.calls["Open"] and not panel.calls["ZoneBypass"]
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    refusal = await options.async_configure(form["flow_id"], {"partition": "1"})
    assert refusal["errors"] == {"base": "cannot_verify_partition"}
    assert entry.options["partition"] == 2
    assert not panel.calls["Open"]


async def test_confirm_target_without_runtime(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Show new labels and require a fresh selection when retry has no names."""
    panel.fail["Token"] = (503, {})
    assert not await hass.config_entries.async_reload(entry.entry_id)
    assert entry.state is ConfigEntryState.SETUP_RETRY
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    panel.fail.clear()
    panel.calls.clear()
    retry = await options.async_configure(form["flow_id"], {"partition": "1"})
    assert retry["errors"] == {"base": "partition_names_changed"}
    assert entry.options["partition"] == 2
    assert not panel.calls.get("Open", 0)
    result = await options.async_configure(form["flow_id"], {"partition": "1"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["partition"] == 1
    assert entry.runtime_data.partition == 1
    assert panel.calls["Open"] == 1


@pytest.mark.parametrize("source", ["properties", "list"])
async def test_reconfigure_does_not_replace_pin_for_another_panel(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, source: str
) -> None:
    """Do not save a replacement code against a contradictory or missing device."""
    original = entry.data
    form = await reconfigure(hass, entry)
    panel.calls.clear()
    if source == "properties":
        properties(panel, "OTHER")
    else:
        panel.devices.clear()
    result = await hass.config_entries.flow.async_configure(
        form["flow_id"], CREDENTIALS
    )
    assert result["errors"] == {"base": "device_missing"}
    assert entry.data is original
    assert not panel.calls["Open"]
