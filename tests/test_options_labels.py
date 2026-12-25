"""Keep Configure selections tied to the partition labels shown by Home Assistant."""

import json

import pytest

from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from .conftest import Panel
from .test_partition_options import fields
from .test_rediscovery import reconnect


def rename_first(panel: Panel) -> None:
    """Change only the first partition's label in the next discovery response."""
    panel.fail["GetDeviceProperties"] = (
        200,
        {
            "DeviceId": 42,
            "DeviceConfig": json.dumps(
                {
                    "PartitionNames": {"1": "Studio", "2": "Garage"},
                    "ZoneNames": {"1": "Front door", "2": "Gate"},
                }
            ),
        },
    )


@pytest.mark.parametrize(
    "selection",
    [{"partition": "1"}, {"partition": "01"}, {"extra_partitions": ["1"]}],
    ids=["primary", "numeric-alias", "additional"],
)
async def test_selected_label_changed(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    selection: dict[str, str | list[str]],
) -> None:
    """A selected label must still match, even on a retry after a validation error."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    retry = await options.async_configure(
        form["flow_id"], {"communicator_interval": "-1"}
    )
    assert retry["errors"] is not None
    assert "communicator_interval" in retry["errors"]
    for key in ("partition", "extra_partitions"):
        assert (
            fields(retry)[key]["selector"]["select"]["options"][0]["label"]
            == "1 — House"
        )

    rename_first(panel)
    await reconnect(hass, entry, monkeypatch)
    current = entry.runtime_data
    before = panel.calls.copy()
    saved = entry.options
    result = await options.async_configure(form["flow_id"], selection)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "options_changed"
    assert entry.options is saved and entry.runtime_data is current
    assert panel.calls == before


@pytest.mark.parametrize("change", ["unknown_limit", "extra_access"])
async def test_selected_choice_disappeared(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    """An old dropdown selection cannot be carried into a different selector."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    if change == "unknown_limit":
        panel.capability.pop("Partitions")
        selection: dict[str, str | list[str]] = {"partition": "1"}
    else:
        panel.devices[0]["PartitionAccess"] = [{"Partition": 2}]
        selection = {"extra_partitions": ["1"]}
    await reconnect(hass, entry, monkeypatch)
    before = panel.calls.copy()
    result = await options.async_configure(form["flow_id"], selection)
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "options_changed"
    assert panel.calls == before


async def test_unrelated_label_change_allows_save(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unchanged selection remains valid across an unrelated rename and reload."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    rename_first(panel)
    await reconnect(hass, entry, monkeypatch)
    result = await options.async_configure(form["flow_id"], {"read_only": True})
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.runtime_data.read_only and entry.runtime_data.partition == 2


async def test_retry_uses_redisplayed_labels(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A validation retry lets the user choose from the labels now on screen."""
    options = hass.config_entries.options
    form = await options.async_init(entry.entry_id)
    rename_first(panel)
    await reconnect(hass, entry, monkeypatch)
    retry = await options.async_configure(
        form["flow_id"], {"communicator_interval": "-1"}
    )
    choice = fields(retry)["partition"]["selector"]["select"]["options"][0]
    assert choice == {"value": "1", "label": "1 — Studio"}
    result = await options.async_configure(
        retry["flow_id"], {"partition": choice["value"]}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.runtime_data.partition == 1
