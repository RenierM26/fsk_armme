"""Exercise HA's actual user, options, reauth and reconfigure flow managers."""

from datetime import timedelta
from time import monotonic

from pyfskelec import async_client
import pytest

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntryState,
    ConfigFlowResult,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from .conftest import DEVICE, PANEL, USER, Panel


async def user_flow(hass: HomeAssistant) -> ConfigFlowResult:
    """Start interactive discovery with the simulator account."""
    return await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}, data=USER
    )


@pytest.mark.parametrize(
    ("status", "error"), [(401, "invalid_auth"), (502, "cannot_connect")]
)
async def test_discovery_error(
    hass: HomeAssistant, panel: Panel, status: int, error: str
) -> None:
    """Report discovery failures without opening a session or echoing secrets."""
    panel.fail["Token"] = (status, {"Message": "private"})
    result = await user_flow(hass)
    assert result["errors"] == {"base": error}
    assert panel.calls["Open"] == 0
    assert USER["password"] not in repr(result["data_schema"])


@pytest.mark.parametrize(
    "changed", [{"Enabled": False}, {"IsRest": False}, {"DeviceTypeId": 0}]
)
async def test_no_eligible_devices(
    hass: HomeAssistant, panel: Panel, changed: dict[str, int]
) -> None:
    """Refuse setup when none of the returned devices can be used."""
    panel.devices = [dict(DEVICE, **changed)]
    result = await user_flow(hass)
    assert result["errors"] == {"base": "no_devices"}
    assert panel.calls["Open"] == 0


async def test_invalid_pin_and_duplicate(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Reject invalid codes and duplicate entries before opening a session."""
    result = await user_flow(hass)
    for code in ("01-2", "\uff11\uff12\uff13\uff14"):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], dict(PANEL, panel_code=code)
        )
        assert result["errors"] == {"panel_code": "invalid_code"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], dict(PANEL)
    )
    assert result["reason"] == "already_configured"
    assert panel.calls["Open"] == 1


async def test_options_reload_once(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """Apply a partition change once without renaming registered entities."""
    registry = er.async_get(hass)
    before = {
        e.unique_id: e.entity_id
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    options = hass.config_entries.options
    result = await options.async_init(entry.entry_id)
    result = await options.async_configure(
        result["flow_id"], {"partition": 1, "update_interval": 14}
    )
    assert result["errors"] == {"update_interval": "interval_too_short"}
    result = await options.async_configure(
        result["flow_id"], {"partition": 3, "update_interval": 20}
    )
    assert result["errors"] == {"partition": "invalid_partition"}
    result = await options.async_configure(
        result["flow_id"], {"partition": 1, "update_interval": 20}
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    assert entry.runtime_data.partition == 1
    assert entry.runtime_data.update_interval == timedelta(seconds=20)
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    assert any("/ZoneStatus/7/42/001234/1/" in p for p in panel.paths)
    assert before == {
        e.unique_id: e.entity_id
        for e in er.async_entries_for_config_entry(registry, entry.entry_id)
    }


@pytest.mark.parametrize(
    ("source", "step", "reason"),
    [
        (SOURCE_REAUTH, "reauth_confirm", "reauth_successful"),
        (SOURCE_RECONFIGURE, "reconfigure", "reconfigure_successful"),
    ],
)
async def test_credentials_require_same_device(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    source: str,
    step: str,
    reason: str,
) -> None:
    """Accept replacement credentials only for the configured device."""
    flow = hass.config_entries.flow
    result = await flow.async_init(
        DOMAIN,
        context={"source": source, "entry_id": entry.entry_id},
        data=entry.data if source == SOURCE_REAUTH else None,
    )
    assert result["step_id"] == step
    assert "001234" not in repr(result["data_schema"])
    assert USER["password"] not in repr(result["data_schema"])
    credentials = {"password": "new-example", "panel_code": "0089"}
    result = await flow.async_configure(
        result["flow_id"], dict(credentials, panel_code="xxx")
    )
    assert result["errors"] == {"panel_code": "invalid_code"}
    panel.fail["Token"] = (401, {})
    result = await flow.async_configure(result["flow_id"], credentials)
    assert result["errors"] == {"base": "invalid_auth"}
    del panel.fail["Token"]
    panel.devices[0]["SerialNo"] = "OTHER"
    result = await flow.async_configure(result["flow_id"], credentials)
    assert result["errors"] == {"base": "device_missing"}
    assert entry.data["panel_code"] == "001234"
    assert panel.calls["Open"] == 1
    panel.devices[0]["SerialNo"] = "TEST-42"
    result = await flow.async_configure(result["flow_id"], credentials)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == reason
    await hass.async_block_till_done()
    assert entry.data["panel_code"] == "0089"
    assert entry.unique_id == "TEST-42"
    assert entry.options["partition"] == 2
    assert panel.calls["Open"] == 2
    assert any("/ZoneStatus/7/42/0089/2/" in p for p in panel.paths)


async def test_discovery_changes_before_setup(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Stop setup if the selected device changes after discovery."""
    result = await user_flow(hass)
    panel.devices[0]["SerialNo"] = "OTHER"
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    assert result["result"].state is ConfigEntryState.SETUP_ERROR
    assert panel.calls["Open"] == 0


@pytest.mark.parametrize(
    ("endpoint", "status", "body", "state"),
    [
        ("GetDeviceProperties", 503, {}, ConfigEntryState.SETUP_RETRY),
        (
            "GetDeviceCapability",
            200,
            {"DeviceTypeId": 123},
            ConfigEntryState.SETUP_RETRY,
        ),
        ("Open", 200, {"Succeeded": False}, ConfigEntryState.SETUP_ERROR),
        ("Close", 503, {}, ConfigEntryState.SETUP_ERROR),
        ("Open", 401, {}, ConfigEntryState.SETUP_ERROR),
    ],
)
async def test_initial_failure(
    hass: HomeAssistant,
    panel: Panel,
    endpoint: str,
    status: int,
    body: dict[str, object],
    state: ConfigEntryState,
) -> None:
    """Map each setup failure to the expected entry state without replaying Open."""
    panel.fail[endpoint] = (status, body)
    result = await user_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], dict(PANEL)
    )
    await hass.async_block_till_done()
    assert result["result"].state is state
    assert panel.calls["Open"] <= 1
    if status == 401:
        assert any(
            f["context"]["source"] == SOURCE_REAUTH
            for f in hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        )


async def test_optional_read_auth_requires_reauth(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    panel: Panel,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Start one reauthentication flow even for an optional read."""
    now = monotonic() + 301
    monkeypatch.setattr(async_client, "monotonic", lambda: now)
    panel.fail["ComStatus"] = (401, {})
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert not entry.runtime_data.last_update_success
    assert panel.calls["Open"] == panel.calls["Close"] == 2
    flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    assert len(flows) == 1 and flows[0]["context"]["source"] == SOURCE_REAUTH


async def test_existing_entry_partition_and_interval(
    hass: HomeAssistant, entry: ArmmeConfigEntry, panel: Panel
) -> None:
    """A v1 entry may have a data-only partition and a pre-minimum interval."""
    hass.config_entries.async_update_entry(entry, options={"update_interval": 5})
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert entry.runtime_data.partition == 2
    assert entry.runtime_data.update_interval == timedelta(seconds=15)
    assert entry.unique_id == "TEST-42"
