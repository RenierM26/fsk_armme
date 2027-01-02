"""Check Home Assistant scheduling and upgrades with real HTTPS coordinators."""

import asyncio
from datetime import timedelta

import pytest

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from custom_components.fsk_armme.diagnostics import async_get_config_entry_diagnostics
from homeassistant.config_entries import SOURCE_USER
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.entity_component import async_update_entity
from homeassistant.helpers.translation import async_get_translations

from .conftest import PANEL, USER, Panel, require_state
from .test_partition_options import fields
from .test_polling import GARAGE


@pytest.mark.parametrize("automatic", [False, True])
async def test_shared_polling_default(
    hass: HomeAssistant, panel: Panel, automatic: bool
) -> None:
    """Neither setup nor Configure should ask a new user to choose a cadence."""
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={**USER, "automatic_discovery": automatic},
    )
    assert "update_interval" not in fields(form)
    result = await flow.async_configure(form["flow_id"], dict(PANEL))
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.runtime_data.update_interval == timedelta(seconds=30)
    assert "update_interval" not in entry.options
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    assert "update_interval" not in fields(form)
    retry = await options.async_configure(
        form["flow_id"], {"communicator_interval": "-1"}
    )
    assert retry["errors"] == {"communicator_interval": "invalid_communicator_interval"}
    assert "update_interval" not in fields(retry)
    saved = await options.async_configure(
        retry["flow_id"], {"communicator_interval": "90"}
    )
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert "update_interval" not in entry.options
    assert entry.runtime_data.update_interval == timedelta(seconds=30)
    assert entry.runtime_data.communicator_seconds == 90
    assert entry.runtime_data.read_only
    assert panel.calls["Open"] == panel.calls["Close"] == 2


@pytest.mark.parametrize(("stored", "effective"), [(5, 15), (45, 45), (172800, 172800)])
async def test_upgrade_keeps_polling_interval(
    hass: HomeAssistant, entry: ArmmeConfigEntry, stored: int, effective: int
) -> None:
    """Do not reset an old override, even one above the former options limit."""
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "update_interval": stored}
    )
    assert await hass.config_entries.async_reload(entry.entry_id)
    opts = hass.config_entries.options
    form = await opts.async_init(entry.entry_id)
    assert "update_interval" not in fields(form)
    saved = await opts.async_configure(form["flow_id"], {"read_only": True})
    assert saved["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["update_interval"] == stored
    assert entry.runtime_data.read_only
    assert entry.runtime_data.update_interval == timedelta(seconds=effective)
    details = await async_get_config_entry_diagnostics(hass, entry)
    assert details["poll_seconds"] == effective
    assert details["polling_enabled"] is True


async def test_core_updates_when_polling_disabled(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """One update_entity target refreshes the panel and leaves scheduling off."""
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert require_state(hass, GARAGE).state == "disarmed"
    panel.calls.clear()
    panel.partitions[1]["AwayArmed"] = True
    await async_update_entity(hass, GARAGE)
    await hass.async_block_till_done()
    assert require_state(hass, GARAGE).state == "armed_away"
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert panel.calls["PartitionStatusAll"] == panel.calls["ZoneStatus"] == 1
    assert not any(panel.calls[k] for k in ("AwayArm", "Disarm", "ZoneBypass"))
    details = await async_get_config_entry_diagnostics(hass, entry)
    assert details["polling_enabled"] is False
    assert details["poll_seconds"] == 30


async def test_options_labels_are_renderable(
    hass: HomeAssistant, entry: ArmmeConfigEntry
) -> None:
    """Custom integrations ship ready-to-display labels, not build-time references."""
    prefix = f"component.{DOMAIN}."
    setup = await async_get_translations(hass, "en", "config", [DOMAIN])
    options = await async_get_translations(hass, "en", "options", [DOMAIN])
    assert setup[prefix + "config.step.device.data.panel_code"]
    assert options[prefix + "options.step.init.data.control_policy"]
    assert prefix + "options.step.init.data.update_interval" not in options
    assert all("[%key:" not in v for v in (*setup.values(), *options.values()))


async def test_external_refresh_respects_session_guard(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A custom schedule cannot use a session whose Close was not confirmed."""
    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    panel.fail["Close"] = (503, {})
    await entry.runtime_data.async_refresh()
    assert require_state(hass, GARAGE).state == "unavailable"
    panel.fail.clear()
    before = panel.calls.copy()
    await async_update_entity(hass, GARAGE)
    await hass.async_block_till_done()
    assert require_state(hass, GARAGE).state == "unavailable"
    assert panel.calls == before


@pytest.mark.parametrize("automatic", [False, True])
async def test_core_polling_stops_and_resumes(
    hass: HomeAssistant,
    panel: Panel,
    automatic: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cross real coordinator deadlines without counting setup as a scheduled poll."""
    flow = hass.config_entries.flow
    form = await flow.async_init(
        DOMAIN,
        context={"source": SOURCE_USER},
        data={**USER, "automatic_discovery": automatic},
    )
    result = await flow.async_configure(form["flow_id"], dict(PANEL))
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.runtime_data.automatic is automatic
    loop_time = hass.loop.time
    offset = 0
    monkeypatch.setattr(hass.loop, "time", lambda: loop_time() + offset)

    async def cross_poll_deadline() -> None:
        # Core schedules on the loop clock, with sub-second jitter. Let timers
        # run first, then drain any background refresh and its state changes.
        nonlocal offset
        offset += 32
        await asyncio.sleep(0)
        await hass.async_block_till_done(wait_background_tasks=True)

    hass.config_entries.async_update_entry(entry, pref_disable_polling=True)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await async_update_entity(hass, GARAGE)
    await hass.async_block_till_done()
    before = panel.calls.copy()
    panel.partitions[1]["AwayArmed"] = True
    await cross_poll_deadline()
    assert panel.calls == before
    assert require_state(hass, GARAGE).state == "disarmed"

    hass.config_entries.async_update_entry(entry, pref_disable_polling=False)
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert require_state(hass, GARAGE).state == "armed_away"
    panel.calls.clear()
    panel.partitions[1]["AwayArmed"] = False
    await cross_poll_deadline()
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    assert panel.calls["PartitionStatusAll"] == 1
    assert require_state(hass, GARAGE).state == "disarmed"
    assert not any(panel.calls[k] for k in ("AwayArm", "Disarm", "ZoneBypass"))
