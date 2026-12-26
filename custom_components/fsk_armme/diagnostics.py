"""Allowlisted support data: no credentials, addresses, names or alarm activity."""

from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from .coordinator import ArmmeConfigEntry
from .mqtt import MqttEntry, is_mqtt


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ArmmeConfigEntry | MqttEntry
) -> dict[str, Any]:
    """Report support and connectivity, never the raw entry or a panel snapshot."""
    if entry.state is not ConfigEntryState.LOADED:
        return {"entry_state": entry.state.value}
    if is_mqtt(entry):
        return {
            "transport": "mqtt",
            "read_only": True,
            "last_update_success": entry.runtime_data.last_update_success,
        }
    coordinator = entry.runtime_data
    capability = coordinator.capability
    return {
        "last_update_success": coordinator.last_update_success,
        "poll_seconds": coordinator.update_interval.total_seconds()
        if coordinator.update_interval
        else None,
        "communicator_seconds": coordinator.communicator_seconds,
        "read_only": coordinator.read_only,
        "extra_partition_count": len(coordinator.extra_partitions),
        "bypass": {
            "blocked_reason": coordinator.bypass_blocked_reason,
            "reported_zones": len(coordinator.data.zones),
            "controllable_zones": (
                0
                if coordinator.bypass_blocked_reason
                else min(len(coordinator.data.zones), capability.zones)
            ),
        },
        "capabilities": {
            "partitions": capability.partitions,
            "zones": capability.zones,
            "stay_profiles": capability.stay_arms,
            "away": capability.away_arm,
            "stay": capability.stay_arm,
            "sleep": capability.sleep_arm,
            "disarm": capability.disarm,
            "zone_bypass": capability.zone_bypass,
            "zone_status": capability.zone_status,
            "zone_partition_status": capability.zone_partition_status,
        },
    }
