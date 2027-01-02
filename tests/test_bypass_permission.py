"""Entry-level consent for primary zone switches, independent of alarm controls."""

import asyncio
from contextlib import suppress

import pytest

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.auth import auth_manager_from_config
from homeassistant.auth.const import GROUP_ID_USER
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import Context, HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import entity_registry as er

from .conftest import PANEL, USER, Panel, require_state
from .test_controls import BYPASS, command
from .test_monitoring import configure, sensor
from .test_partition_options import fields
from .test_target_integrity import properties


async def _install(
    hass: HomeAssistant, *, automatic: bool = False, **choices: object
) -> ArmmeConfigEntry:
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={**USER, "automatic_discovery": automatic},
    )
    result = await flow.async_configure(form["flow_id"], {**PANEL, **choices})
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    return entry


@pytest.mark.parametrize("automatic", [False, True])
async def test_monitor_default(
    hass: HomeAssistant, panel: Panel, automatic: bool
) -> None:
    """Fresh entries can monitor without authorizing control."""
    entry = await _install(hass, automatic=automatic)
    current = entry.runtime_data
    assert current.read_only and current.policy == "monitor"
    assert not current.can_control(2) and not current.can_bypass(1)
    assert require_state(hass, sensor(hass, "zone-1")).state == "on"
    assert require_state(hass, sensor(hass, "zone-2-bypassed")).state == "on"
    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert fields(form)["allow_zone_bypass"]["default"] is False
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    policy: dict[str, object] = {"control_policy": "full"}
    if not automatic:
        policy["read_only"] = False
    result = await hass.config_entries.options.async_configure(form["flow_id"], policy)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data.can_control(2)
    assert not entry.runtime_data.can_bypass(1)
    assert not panel.calls["ZoneBypass"]


@pytest.mark.parametrize("policy", ["legacy", "full"])
@pytest.mark.parametrize(
    ("service", "number", "requested"), [("turn_on", 1, True), ("turn_off", 2, False)]
)
async def test_switch_opt_in(
    hass: HomeAssistant,
    panel: Panel,
    policy: str,
    service: str,
    number: int,
    requested: bool,
) -> None:
    """Both switch directions require a separate entry permission."""
    entry = await _install(hass, control_policy=policy)
    current = entry.runtime_data
    assert current.can_control(2)
    hass.auth = await auth_manager_from_config(hass, [], [])
    await hass.auth.async_create_user("Owner")
    user = await hass.auth.async_create_user("Member", group_ids=[GROUP_ID_USER])
    assert not user.is_admin
    before = panel.calls.copy()
    target = BYPASS if requested else "switch.test_panel_gate_bypass"
    with suppress(HomeAssistantError):
        await hass.services.async_call(
            "switch",
            service,
            {"entity_id": target},
            blocking=True,
            context=Context(user_id=user.id),
        )
    assert not panel.calls["ZoneBypass"]
    with pytest.raises(ServiceValidationError) as err:
        await current.async_set_bypass(number, requested)
    assert err.value.translation_key == "bypass_disabled"
    assert panel.calls == before
    assert not current.can_bypass(number)
    assert require_state(hass, target).state == "unavailable"
    assert require_state(hass, sensor(hass, f"zone-{number}-bypassed")).state == (
        "off" if requested else "on"
    )
    diag = await async_get_config_entry_diagnostics(hass, entry)
    assert diag["bypass"]["blocked_reason"] == "bypass_disabled"
    assert diag["bypass"]["controllable_zones"] == 0

    # The same user has switch control. This is an entry permission, not a role.
    await configure(hass, entry, allow_zone_bypass=True)
    await hass.services.async_call(
        "switch",
        service,
        {"entity_id": target},
        blocking=True,
        context=Context(user_id=user.id),
    )
    assert panel.calls.get("ZoneBypass") == 1
    assert require_state(hass, target).state == ("on" if requested else "off")


@pytest.mark.parametrize(
    ("automatic", "policy"), [(False, None), (False, "full"), (True, "full")]
)
async def test_upgrade_requires_bypass_consent(
    hass: HomeAssistant, panel: Panel, automatic: bool, policy: str | None
) -> None:
    """Old entries keep alarm control and switch identities, not implicit consent."""
    entry = await _install(
        hass,
        automatic=automatic,
        control_policy=policy or "legacy",
        allow_zone_bypass=True,
    )
    registry = er.async_get(hass)
    uid = "TEST-42-zone-1-bypass"
    switch = registry.async_get_entity_id("switch", DOMAIN, uid)
    assert require_state(hass, switch).state == "off"
    old = dict(entry.options)
    old.pop("allow_zone_bypass")
    if policy is None:
        old.pop("control_policy")
    hass.config_entries.async_update_entry(entry, options=old)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    current = entry.runtime_data
    assert current.can_control(2) and not current.can_bypass(1)
    assert not current.read_only and not current.arm_only
    assert require_state(hass, sensor(hass, "zone-2-bypassed")).state == "on"
    assert registry.async_get_entity_id("switch", DOMAIN, uid) == switch
    form = await hass.config_entries.options.async_init(entry.entry_id)
    assert fields(form)["allow_zone_bypass"]["default"] is False
    result = await hass.config_entries.options.async_configure(
        form["flow_id"], {"allow_zone_bypass": True}
    )
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert registry.async_get_entity_id("switch", DOMAIN, uid) == switch
    assert require_state(hass, switch).state == "off"
    assert not panel.calls["ZoneBypass"]
    assert switch is not None
    await command(hass, switch, "turn_on")
    assert require_state(hass, switch).state == "on"
    writes = [body for endpoint, body in panel.posts if endpoint == "ZoneBypass"]
    assert [(p["Partition"], p["ZoneId"], p["State"]) for p in writes] == [(2, 1, True)]
    await configure(hass, entry, allow_zone_bypass=False)
    assert not entry.runtime_data.can_bypass(1)
    assert require_state(hass, sensor(hass, "zone-1-bypassed")).state == "on"
    assert panel.calls.get("ZoneBypass") == 1


@pytest.mark.parametrize("value", ["true", 1, None])
async def test_bypass_requires_boolean(
    hass: HomeAssistant, panel: Panel, value: object
) -> None:
    """Only the boolean True enables switch control in saved options."""
    entry = await _install(hass, control_policy="full")
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "allow_zone_bypass": value}
    )
    assert type(entry.options["allow_zone_bypass"]) is type(value)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not entry.runtime_data.can_bypass(1)
    before = panel.calls.copy()
    with pytest.raises(ServiceValidationError) as err:
        await entry.runtime_data.async_set_bypass(1, True)
    assert err.value.translation_key == "bypass_disabled"
    assert panel.calls == before


@pytest.mark.parametrize("stage", ["queued", "preflight"])
async def test_revoke_bypass(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel, stage: str
) -> None:
    """Withdrawing permission blocks queued writes and rechecks before Open."""
    coord = entry.runtime_data
    assert coord.can_bypass(1)
    panel.calls.clear()
    panel.pause = "ZoneStatus" if stage == "queued" else "GetDeviceProperties"
    async with asyncio.timeout(6):
        poll = None
        try:
            if stage == "queued":
                poll = asyncio.create_task(coord.async_refresh())
                await panel.started.wait()
            action = asyncio.create_task(coord.async_set_bypass(1, True))
            await panel.started.wait()
            await asyncio.sleep(0)
            assert not action.done()
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, "allow_zone_bypass": False}
            )
            assert not coord.can_bypass(1)
        finally:
            panel.resume.set()
        if poll is not None:
            await poll
        with pytest.raises(HomeAssistantError):
            await action
    assert panel.calls["Open"] == int(stage == "queued")
    assert not panel.calls["ZoneBypass"]


async def test_no_early_grant(hass: HomeAssistant, panel: Panel) -> None:
    """An old coordinator cannot use a newly granted permission."""
    entry = await _install(hass, control_policy="full")
    coord = entry.runtime_data
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "allow_zone_bypass": True}
    )
    before = panel.calls.copy()
    assert not coord.can_bypass(1)
    with pytest.raises(ServiceValidationError) as err:
        await coord.async_set_bypass(1, True)
    assert err.value.translation_key == "bypass_disabled"
    assert panel.calls == before


async def test_consent_after_code_change(hass: HomeAssistant, panel: Panel) -> None:
    """Do not grant consent for replacement credentials through a stale form."""
    entry = await _install(hass, control_policy="full")
    opts = hass.config_entries.options
    form = await opts.async_init(entry.entry_id)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, "panel_code": "0089"}
    )
    before = panel.calls.copy()
    result = await opts.async_configure(form["flow_id"], {"allow_zone_bypass": True})
    assert result["reason"] == "options_changed"
    assert not entry.options["allow_zone_bypass"]
    assert panel.calls == before


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"control_policy": "monitor"}, "read_only"),
        ({"control_policy": "arm_only"}, "arm_only"),
        ({"read_only": True}, "read_only"),
        ({"stay_only": True}, "stay_only"),
    ],
)
async def test_restricted_policy_drops_consent(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    changes: dict[str, object],
    reason: str,
) -> None:
    """Disallow latent consent while narrowing the command policy."""
    await configure(hass, entry, allow_zone_bypass=True, **changes)
    assert entry.options["allow_zone_bypass"] is False
    before = panel.calls.copy()
    with pytest.raises(ServiceValidationError) as err:
        await entry.runtime_data.async_set_bypass(1, True)
    assert err.value.translation_key == reason
    assert panel.calls == before
    await configure(hass, entry, control_policy="full", read_only=False)
    assert entry.runtime_data.can_control(2)
    assert not entry.runtime_data.can_bypass(1)


async def test_bypass_opt_out_survives_form_error(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Correcting a different field must not undo an unchecked permission."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    assert fields(form)["allow_zone_bypass"]["default"] is True
    retry = await options.async_configure(
        form["flow_id"], {"allow_zone_bypass": False, "update_interval": "1"}
    )
    assert retry["type"] == FlowResultType.FORM
    assert retry["errors"] == {"update_interval": "interval_too_short"}
    assert fields(retry)["allow_zone_bypass"]["default"] is False
    result = await options.async_configure(retry["flow_id"], {"update_interval": "30"})
    assert result["type"] == FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert not entry.runtime_data.can_bypass(1)
    assert not panel.calls["ZoneBypass"]


@pytest.mark.parametrize("policy", ["arm_only", "full"])
async def test_manual_read_only_after_monitor(
    hass: HomeAssistant, panel: Panel, policy: str
) -> None:
    """A policy change alone does not clear the manual Read-only switch."""
    entry = await _install(hass)
    assert entry.options["read_only"] is True
    await configure(hass, entry, control_policy=policy)
    assert entry.runtime_data.read_only and not entry.runtime_data.can_control(2)
    await configure(hass, entry, read_only=False)
    assert entry.runtime_data.can_control(2)
    assert entry.runtime_data.arm_only is (policy == "arm_only")
    assert not entry.runtime_data.can_bypass(1)
    assert not panel.calls["ZoneBypass"]


@pytest.mark.parametrize(
    ("automatic", "policy", "keep"),
    [(False, "full", True), (True, "full", True), (False, "legacy", False)],
)
async def test_bypass_selection_on_code_retry(
    hass: HomeAssistant, panel: Panel, automatic: bool, policy: str, keep: bool
) -> None:
    """Retry the same target, never prefill the code, and honor an explicit opt-out."""
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={**USER, "automatic_discovery": automatic},
    )
    before = panel.calls.copy()
    for attempt in (
        {
            **PANEL,
            "panel_code": "bad-pin",
            "control_policy": policy,
            "allow_zone_bypass": True,
        },
        {"panel_code": "bad-pin"},
    ):
        form = await flow.async_configure(form["flow_id"], attempt)
        assert form["errors"] == {"panel_code": "invalid_code"}
        schema = fields(form)
        assert schema["partition"]["default"] == "2"
        assert schema["control_policy"]["default"] == policy
        assert schema["allow_zone_bypass"]["default"] is True
        assert "bad-pin" not in repr(schema)
        assert panel.calls == before
    correction: dict[str, object] = {"panel_code": PANEL["panel_code"]}
    if not keep:
        correction["allow_zone_bypass"] = False
    result = await flow.async_configure(form["flow_id"], correction)
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.runtime_data.partition == 2
    assert entry.runtime_data.can_bypass(1) is keep
    assert not panel.calls["ZoneBypass"]


@pytest.mark.parametrize("automatic", [False, True])
async def test_pin_retry_does_not_transfer_permission(
    hass: HomeAssistant, panel: Panel, automatic: bool
) -> None:
    """A preselected checkbox is not consent for another primary partition."""
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={**USER, "automatic_discovery": automatic},
    )
    retry = await flow.async_configure(
        form["flow_id"],
        {
            **PANEL,
            "panel_code": "bad-pin",
            "control_policy": "full",
            "allow_zone_bypass": True,
        },
    )
    result = await flow.async_configure(
        retry["flow_id"], {**PANEL, "partition": "1", "allow_zone_bypass": True}
    )
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"allow_zone_bypass": "confirm_zone_bypass"}
    assert fields(result)["partition"]["default"] == "1"
    assert fields(result)["allow_zone_bypass"]["default"] is False
    assert not panel.calls["Open"]
    saved = await flow.async_configure(
        result["flow_id"], {"panel_code": PANEL["panel_code"]}
    )
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = saved["result"]
    assert entry.runtime_data.partition == 1
    assert entry.runtime_data.can_control(1) and not entry.runtime_data.can_bypass(1)
    assert not panel.calls["ZoneBypass"]


@pytest.mark.parametrize(
    "restrictions",
    [
        {"control_policy": "monitor"},
        {"control_policy": "arm_only"},
        {"control_policy": "full", "read_only": True},
    ],
)
async def test_invalid_code_drops_ineligible_bypass_choice(
    hass: HomeAssistant, panel: Panel, restrictions: dict[str, object]
) -> None:
    """Narrow policies cannot preselect bypass on the next attempt."""
    flow = hass.config_entries.flow
    form = await flow.async_init(DOMAIN, context={"source": SOURCE_USER}, data=USER)
    retry = await flow.async_configure(
        form["flow_id"],
        {**PANEL, "panel_code": "bad-pin", "allow_zone_bypass": True, **restrictions},
    )
    assert retry["errors"] == {"panel_code": "invalid_code"}
    assert fields(retry)["allow_zone_bypass"]["default"] is False
    assert not panel.calls["Open"]


async def test_bypass_retry_requires_stable_partition_name(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Recheck the choice if the name changes while the code is being corrected."""
    flow = hass.config_entries.flow
    form = await flow.async_init(DOMAIN, context={"source": SOURCE_USER}, data=USER)
    retry = await flow.async_configure(
        form["flow_id"],
        {
            **PANEL,
            "panel_code": "bad-pin",
            "control_policy": "full",
            "allow_zone_bypass": True,
        },
    )
    assert fields(retry)["allow_zone_bypass"]["default"] is True
    properties(panel, PartitionNames={"1": "Garage", "2": "House"})
    changed = await flow.async_configure(
        retry["flow_id"], {"panel_code": PANEL["panel_code"]}
    )
    assert changed["errors"] == {"base": "partition_names_changed"}
    assert fields(changed)["allow_zone_bypass"]["default"] is False
    assert not panel.calls["Open"]
