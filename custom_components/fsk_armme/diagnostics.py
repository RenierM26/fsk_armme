"""Allowlisted support data: no credentials, addresses, names or alarm activity."""

from datetime import datetime
from importlib.metadata import version
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import __version__ as core_version
from homeassistant.core import HomeAssistant
from homeassistant.loader import async_get_integration

from .const import CONF_MQTT_BLOCK, CONF_PANEL_CODE, CONF_SESSION_TIMEOUT, DOMAIN
from .coordinator import ArmmeConfigEntry
from .mqtt import MqttEntry, is_mqtt
from .session_recovery import blocked_reason, timeout_seconds


def _time(value: datetime | None) -> str | None:
    """Use UTC to the nearest whole second; do not export event histories."""
    return value.isoformat(timespec="seconds") if value else None


def _package_versions(mqtt: bool) -> dict[str, str]:
    """Read only distribution versions, not installation paths or URLs."""
    packages = {"pyfskelec": version("pyfskelec")}
    if mqtt:
        packages["paho_mqtt"] = version("paho-mqtt")
    return packages


def _mqtt_details(entry: MqttEntry) -> dict[str, Any]:
    """Show the subscription mode without topics, addresses or subscriber IDs."""
    details: dict[str, Any] = {
        "read_only": True,
        "panel_monitoring": entry.data.get(CONF_PANEL_CODE) is not None,
        "session_blocked": bool(entry.data.get(CONF_MQTT_BLOCK)),
    }
    if entry.state is ConfigEntryState.LOADED:
        monitor = entry.runtime_data
        radio = monitor.data.communicator
        details.update(
            last_update_success=monitor.last_update_success,
            connection_status=monitor.connection_status,
            access_check_seconds=monitor.access_interval,
            last_access_check=_time(monitor.last_access_check),
            last_communicator_change=_time(monitor.last_communicator_change),
            reported={
                "communicator_firmware": radio.firmware_version is not None,
                "modem_firmware": radio.gsm_firmware_version is not None,
                "cellular_signal": radio.gsm_signal_strength is not None,
                "wifi_router": radio.wifi_connected is not None,
                "wifi_server": radio.wifi_server is not None,
                "confirmed_path": radio.active_path is not None,
            },
        )
    return details


async def async_get_config_entry_diagnostics(
    hass: HomeAssistant, entry: ArmmeConfigEntry | MqttEntry
) -> dict[str, Any]:
    """Report support and connectivity, never the raw entry or a panel snapshot."""
    integration = await async_get_integration(hass, DOMAIN)
    packages = await hass.async_add_executor_job(_package_versions, is_mqtt(entry))
    common: dict[str, Any] = {
        "entry_state": entry.state.value,
        "versions": {
            "core": core_version,
            "integration": integration.version,
            **packages,
        },
    }
    if is_mqtt(entry):
        return {**common, "transport": "mqtt", **_mqtt_details(entry)}
    common.update(
        transport="https",
        session_guard=blocked_reason(entry),
        session_timeout_seconds=timeout_seconds(
            entry.options.get(CONF_SESSION_TIMEOUT)
        ),
    )
    if entry.state is not ConfigEntryState.LOADED:
        return common
    coordinator = entry.runtime_data
    capability = coordinator.capability
    health = coordinator.poll_health
    wifi = coordinator.wifi
    snapshot = coordinator.data
    return {
        **common,
        "last_update_success": coordinator.last_update_success,
        "connection_status": coordinator.connection_status,
        "poll_health": {
            "last_partition_read": "single"
            if snapshot.single_partition is not None
            else "bulk",
            "last_success": _time(health.last_success),
            "last_duration_ms": health.last_duration_ms,
            "consecutive_failures": health.consecutive_failures,
            "last_communicator_update": _time(health.last_communicator),
            "communicator_cached": snapshot.communicator_cached,
            "communicator_available": snapshot.communicator is not None
            and coordinator.last_update_success,
        },
        "wifi": {
            "mode": wifi.mode if wifi.enabled else "off",
            "last_check": _time(wifi.checked_at),
            "status": wifi.report.status.value,
            "network": wifi.report.network.value,
            "signal": wifi.signal_result,
            "scan_throttle_remaining_seconds": wifi.scan_wait_seconds,
            "signal_available": wifi.signal_bars is not None
            and coordinator.last_update_success,
        },
        "reported": {
            "serial_ready": snapshot.health.serial_ready,
            "serial_state": snapshot.health.serial_state,
            "wireless_enabled": snapshot.health.wireless_enabled,
            "always_available_enabled": snapshot.health.always_available_enabled,
            "communicator_ac_failure": snapshot.health.communicator_ac_failure,
        },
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
            "serial": capability.is_serial,
            "panel": capability.has_panel,
            "communicator_inputs": capability.com_inputs,
            "communicator_outputs": capability.com_outputs,
            "panel_outputs": capability.panel_outputs,
            "partitions": capability.partitions,
            "partition_status": capability.partition_status,
            "partition_all_status": capability.partition_all_status,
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
