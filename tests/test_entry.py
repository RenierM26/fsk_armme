"""Check setup, the v1 registry contract and request accounting."""

from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession


async def test_entry(hass, entry, panel):
    """Use HA's actual entity registry, device and service setup."""
    assert entry.unique_id == "TEST-42"
    assert entry.version == 1
    assert entry.runtime_data.partition == 2
    assert panel.calls["Open"] == panel.calls["Close"] == 1
    registry = er.async_get(hass)
    entities = er.async_entries_for_config_entry(registry, entry.entry_id)
    assert {entity.unique_id for entity in entities} == {
        "TEST-42-partition-1",
        "TEST-42-partition-2",
        "TEST-42-partition-1-ac-fail",
        "TEST-42-partition-2-ac-fail",
        "TEST-42-zone-1",
        "TEST-42-zone-2",
        "TEST-42-zone-1-bypass",
        "TEST-42-zone-2-bypass",
        "TEST-42-signal_sim1",
        "TEST-42-signal_sim2",
        "TEST-42-com_version",
        "TEST-42-system_voltage",
    }
    assert len({entity.device_id for entity in entities}) == 1
    assert all(entity.device_id is not None for entity in entities)
    assert hass.states.get("alarm_control_panel.test_panel_garage").state == "disarmed"
    assert hass.states.get("binary_sensor.test_panel_front_door").state == "on"
    assert hass.states.get("switch.test_panel_gate_bypass").state == "on"
    assert hass.states.get("sensor.test_panel_system_voltage").state == "13.5"
    assert hass.states.get("sensor.test_panel_sim_2_signal").state in {"0.0", "0"}
    session = async_get_clientsession(hass)
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert not session.closed
    assert "Authorization" not in session.headers
