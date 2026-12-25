"""Verify partition choices at save time without depending on the poll timer."""

import asyncio
import json

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import Panel
from .test_connectivity import fail_connections
from .test_options_labels import rename_first
from .test_partition_options import fields


@pytest.mark.parametrize("missed_poll", [False, True])
@pytest.mark.parametrize("selection", [{"partition": "1"}, {"extra_partitions": ["1"]}])
async def test_fresh_choices_on_save(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    missed_poll: bool,
    selection: dict[str, str | list[str]],
) -> None:
    """Check current properties even when the last poll did not update names."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    rename_first(panel)
    if missed_poll:
        fail_connections(monkeypatch, "Open", 1)
    await entry.runtime_data.async_refresh()
    assert entry.runtime_data.last_update_success is not missed_poll
    saved = entry.options
    panel.calls.clear()
    result = await options.async_configure(form["flow_id"], selection)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "partition_names_changed"}
    assert entry.options is saved
    assert panel.calls["GetDeviceProperties"] == 1
    assert panel.calls["Open"] == panel.calls["Close"] == 0
    for key in ("partition", "extra_partitions"):
        assert (
            fields(result)[key]["selector"]["select"]["options"][0]["label"]
            == "1 — Studio"
        )
    assert fields(result)["partition"]["default"] == "2"
    assert fields(result)["extra_partitions"]["default"] == []

    # An explicit selection from the refreshed form is checked again.
    confirmed = await options.async_configure(result["flow_id"], selection)
    assert confirmed["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    selected = selection.get("partition", "2")
    assert isinstance(selected, str)
    assert entry.runtime_data.partition == int(selected)
    assert entry.runtime_data.extra_partitions == (
        (1,) if "extra_partitions" in selection else ()
    )
    assert panel.calls["GetDeviceProperties"] == 3  # Two checks, one normal setup.


@pytest.mark.parametrize(
    "failure",
    [
        (503, {}),
        (401, {}),
        (200, {"DeviceId": 43}),
        (200, {"DeviceId": 42, "SerialNo": "different"}),
        (
            200,
            {"DeviceId": 42, "DeviceConfig": json.dumps({"PartitionNames": ["wrong"]})},
        ),
    ],
)
async def test_unverified_target_is_not_saved(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    failure: tuple[int, dict[str, object]],
) -> None:
    """An unavailable or unrelated properties response cannot validate a selection."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    saved = entry.options
    panel.calls.clear()
    panel.fail["GetDeviceProperties"] = failure
    result = await options.async_configure(form["flow_id"], {"partition": "1"})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_verify_partition"}
    assert entry.options is saved and entry.runtime_data.partition == 2
    assert not panel.calls["Open"]
    options.async_abort(form["flow_id"])


@pytest.mark.parametrize(
    "changes", [{"read_only": True}, {"communicator_interval": "60"}]
)
async def test_non_target_edit_works_offline(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    changes: dict[str, str | bool],
) -> None:
    """A failed connection must not prevent saving local options."""
    options = hass.config_entries.options
    panel.calls.clear()
    panel.fail["Token"] = 503, {}
    form = await options.async_init(entry.entry_id)
    assert not panel.calls
    result = await options.async_configure(form["flow_id"], changes)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["partition"] == 2
    assert entry.options.get("read_only") is changes.get("read_only", False)
    assert entry.options.get("communicator_interval") == int(
        changes.get("communicator_interval", 300)
    )
    assert panel.calls["Token"] == 1  # Only the normal entry reload.
    assert panel.calls["GetDeviceProperties"] == panel.calls["Open"] == 0


async def test_settings_change_during_name_lookup(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Another save while the request is pending must still win."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    panel.pause = "GetDeviceProperties"
    panel.calls.clear()
    async with asyncio.timeout(8):
        pending = asyncio.create_task(
            options.async_configure(form["flow_id"], {"partition": "1"})
        )
        try:
            await panel.started.wait()
            hass.config_entries.async_update_entry(
                entry, options={**entry.options, "read_only": True}
            )
        finally:
            panel.resume.set()
        result = await pending
    await hass.async_block_till_done()
    assert (
        result["type"] is FlowResultType.ABORT and result["reason"] == "options_changed"
    )
    assert entry.options["read_only"] and entry.options["partition"] == 2
    assert not panel.calls["Open"]


async def test_second_rename_during_retry(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Recheck a fresh selection even if the name has reverted to the cached one."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    rename_first(panel)
    panel.calls.clear()
    for expected in ("1 — Studio", "1 — House"):
        retry = await options.async_configure(form["flow_id"], {"partition": "1"})
        assert retry["errors"] == {"base": "partition_names_changed"}
        labels = fields(retry)["partition"]["selector"]["select"]["options"]
        assert labels[0]["label"] == expected
        panel.fail.clear()
    assert entry.options["partition"] == 2
    assert panel.calls["GetDeviceProperties"] == 2
    assert not panel.calls["Open"]
    options.async_abort(form["flow_id"])


async def test_drop_extra_offline(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Removing a monitored partition requires no new target check."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    result = await options.async_configure(form["flow_id"], {"extra_partitions": ["1"]})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data.extra_partitions == (1,)
    panel.calls.clear()
    panel.fail["Token"] = 503, {}
    form = await options.async_init(entry.entry_id)
    result = await options.async_configure(form["flow_id"], {"extra_partitions": []})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.options["extra_partitions"] == []
    assert panel.calls["Token"] == 1  # Only the normal entry reload.
    assert not panel.calls["GetDeviceProperties"]
