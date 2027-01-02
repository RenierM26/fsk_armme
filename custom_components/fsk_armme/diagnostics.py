"""Allowlisted support data: no credentials, addresses, names or alarm activity."""

from datetime import datetime
from importlib.metadata import version
from typing import Any

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
    EntityStateAttribute,
    __version__ as core_version,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.loader import async_get_integration

from .const import (
    CONF_EXTRA_PARTITIONS,
    CONF_MQTT_BLOCK,
    CONF_MQTT_LISTENER,
    CONF_PANEL_CODE,
    CONF_SESSION_TIMEOUT,
    DOMAIN,
    PLATFORMS,
)
from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .health import setup_reason
from .mqtt import MqttEntry, is_mqtt, listener_blocked
from .mqtt_trace import last_attempt, mqtt_setup_reason
from .session_recovery import blocked_reason, session_wait_seconds, timeout_seconds

# Core can append Repairs to the file separately from the integration data.
ISSUE_KEYS_TO_REDACT = {"entry"}


def _assignment_counts(coordinator: ArmmeDataUpdateCoordinator) -> dict[str, int]:
    """Count only authoritative live rows, never names, numbers or activity."""
    counts = {
        "checked": 0,
        "unavailable": 0,
        "included": 0,
        "excluded": 0,
        "unknown": 0,
    }
    if not coordinator.last_update_success:
        return counts
    for target, rows in {
        coordinator.partition: coordinator.data.zones,
        **coordinator.extra_zones,
    }.items():
        if (
            not coordinator.visible_partition(target)
            or coordinator.partition_status(target) is None
        ):
            continue
        if target in coordinator.zone_assignments:
            counts["checked"] += 1
            if coordinator.zone_assignments[target] is None:
                counts["unavailable"] += 1
        for number in range(1, len(rows) + 1):
            member = coordinator.zone_membership(number, target)
            counts[
                "unknown" if member is None else "included" if member else "excluded"
            ] += 1
    return counts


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
        details["panel_monitoring"] = monitor.panel_monitoring
        radio = monitor.data.communicator
        details.update(monitor.incident.attributes())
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
    listening = entry.options.get(CONF_MQTT_LISTENER) in ("communicator", "panel")
    packages = await hass.async_add_executor_job(
        _package_versions, is_mqtt(entry) or listening
    )
    common: dict[str, Any] = {
        "entry_state": entry.state.value,
        "versions": {
            "core": core_version,
            "integration": integration.version,
            **packages,
        },
    }
    if attempt := last_attempt(hass, entry.entry_id):
        common["last_mqtt"] = attempt
    if entry.state in (ConfigEntryState.SETUP_ERROR, ConfigEntryState.SETUP_RETRY):
        reason = setup_reason(
            entry.error_reason_translation_domain, entry.error_reason_translation_key
        )
        if reason is not None:
            common["setup_failure_reason"] = reason.value
        elif mqtt_reason := mqtt_setup_reason(
            entry.error_reason_translation_domain, entry.error_reason_translation_key
        ):
            common["setup_failure_reason"] = mqtt_reason
    if is_mqtt(entry):
        return {**common, "transport": "mqtt", **_mqtt_details(entry)}
    if listening:
        common["mqtt_listener"] = entry.options[CONF_MQTT_LISTENER]
        common["mqtt_listener_blocked"] = listener_blocked(hass, entry.entry_id)
    common.update(
        transport="https",
        session_guard=blocked_reason(entry),
        session_wait_remaining_seconds=session_wait_seconds(hass, entry),
        session_timeout_seconds=timeout_seconds(
            entry.options.get(CONF_SESSION_TIMEOUT)
        ),
    )
    if entry.state is not ConfigEntryState.LOADED:
        return common
    coordinator = entry.runtime_data
    auth = coordinator.client.auth_diagnostics
    common["https_auth"] = {
        "last_grant_type": auth.last_grant_type,
        "access_expires_at": auth.access_expires_at,
        "refresh_expires_at": auth.refresh_expires_at,
        "last_refresh_at": auth.last_refresh_at,
        "password_logins": auth.password_logins,
        "refreshes": auth.refreshes,
    }
    capability = coordinator.capability
    common["account_transport"] = (
        "https" if coordinator.device.is_rest is True else "unknown"
    )
    health = coordinator.poll_health
    wifi = coordinator.wifi
    snapshot = coordinator.data
    link = snapshot.wifi if coordinator.last_update_success else None
    return {
        **common,
        "last_update_success": coordinator.last_update_success,
        "connection_status": coordinator.connection_status,
        "poll_health": {
            "last_partition_read": coordinator.monitoring_mode,
            **coordinator.incident.attributes(),
            "last_success": _time(health.last_success),
            "last_duration_ms": health.last_duration_ms,
            "consecutive_failures": health.consecutive_failures,
            "last_communicator_update": _time(health.last_communicator),
            "communicator_cached": snapshot.communicator_cached,
            "communicator_available": snapshot.communicator is not None
            and coordinator.last_update_success,
        },
        "partition_monitoring": {
            "primary_assigned": coordinator.device.has_partition_access(
                coordinator.partition
            ),
            "primary_reporting": coordinator.last_update_success
            and coordinator.visible_partition(coordinator.partition)
            and coordinator.partition_status(coordinator.partition) is not None,
            "extras_configured": len(coordinator.extra_partitions)
            if coordinator.automatic
            else len(entry.options.get(CONF_EXTRA_PARTITIONS, ())),
            "extras_eligible": len(coordinator.extra_partitions),
            # A later bulk report may omit an extra whose zone read succeeded.
            "extras_reporting": sum(
                coordinator.partition_status(number) is not None
                for number in (
                    coordinator.extra_partitions
                    if coordinator.automatic
                    else coordinator.extra_zones
                )
            )
            if coordinator.last_update_success
            else 0,
            "access_check_due_in_seconds": coordinator.access_recheck_seconds,
        },
        "wifi": {
            "mode": wifi.mode if wifi.enabled else "off",
            "last_check": _time(wifi.checked_at),
            "status": wifi.report.status.value,
            "router_connected": link.router_connected if link else None,
            "server_connected": link.server_connected if link else None,
            # HTTPS has no active-link indicator. Never infer one from LinkStatus.
            "active_path": None,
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
        "polling_enabled": not entry.pref_disable_polling,
        "poll_seconds": coordinator.update_interval.total_seconds()
        if coordinator.update_interval
        else None,
        "communicator_seconds": coordinator.communicator_seconds,
        "read_only": coordinator.read_only,
        "stay_only": coordinator.stay_only,
        "automatic_discovery": coordinator.automatic,
        "control_policy": "monitor" if coordinator.read_only else coordinator.policy,
        "discovered_partitions": len(coordinator.inventory.partitions)
        if coordinator.inventory
        else None,
        "discovered_profiles": len(coordinator.inventory.profiles)
        if coordinator.inventory
        else None,
        "zone_assignments": _assignment_counts(coordinator),
        "extra_partition_count": len(coordinator.extra_partitions),
        "bypass": {
            "blocked_reason": coordinator.bypass_blocked_reason,
            "reported_zones": len(coordinator.data.zones)
            if coordinator.visible_partition(coordinator.partition)
            else 0,
            "controllable_zones": sum(
                coordinator.can_bypass(number)
                for number in range(1, len(snapshot.zones) + 1)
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


async def async_get_device_diagnostics(
    hass: HomeAssistant, entry: ArmmeConfigEntry | MqttEntry, device: dr.AnyDeviceEntry
) -> dict[str, Any]:
    """Count the selected panel's entities, never return their IDs or readings."""
    if device.config_entry_id != entry.entry_id:
        return {}
    report = await async_get_config_entry_diagnostics(hass, entry)
    if entry.state is ConfigEntryState.LOADED:
        report["monitoring_mode"] = entry.runtime_data.monitoring_mode
    summary: dict[str, dict[str, int]] = {}
    for row in er.async_entries_for_device(
        er.async_get(hass), device.id, include_disabled_entities=True
    ):
        if (
            row.platform != DOMAIN
            or row.config_entry_id != entry.entry_id
            or row.domain not in PLATFORMS
        ):
            continue
        counts = summary.setdefault(
            row.domain,
            {
                "total": 0,
                "diagnostic": 0,
                "disabled": 0,
                "not_loaded": 0,
                "unavailable": 0,
                "unknown": 0,
                "reporting": 0,
            },
        )
        counts["total"] += 1
        if row.entity_category is EntityCategory.DIAGNOSTIC:
            counts["diagnostic"] += 1
        if row.disabled_by is not None:
            counts["disabled"] += 1
        elif (state := hass.states.get(row.entity_id)) is None or state.attributes.get(
            EntityStateAttribute.RESTORED
        ):
            counts["not_loaded"] += 1
        elif state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE):
            counts[state.state] += 1
        else:
            counts["reporting"] += 1
    report["entity_summary"] = summary
    return report
