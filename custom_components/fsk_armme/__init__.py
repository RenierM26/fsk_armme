"""Home Assistant integration for ArmME alarm systems."""

import probatio

from homeassistant.components.alarm_control_panel import AlarmControlPanelEntityFeature
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import (
    ConfigEntryAuthFailed,
    ConfigEntryError,
    ConfigEntryNotReady,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.service import async_register_platform_entity_service
from homeassistant.helpers.typing import ConfigType

from .api import whole_number
from .const import CONF_MQTT_BLOCK, CONF_MQTT_EVENTS, DOMAIN, PLATFORMS
from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .entity import async_track_firmware
from .mqtt import MqttCoordinator, MqttEntry, is_mqtt
from .mqtt_trace import clear_attempt
from .session_recovery import (
    async_clear_block,
    async_report_block,
    async_retry_after,
    blocked_reason,
)
from .wifi import clear_scan_deadline

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


def _validate_profile(value: object) -> int:
    """Never round a profile number to another target."""
    if (profile := whole_number(value)) is None or profile < 1:
        raise probatio.Invalid("Expected a positive integer profile")
    return profile


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the targeted action once, not per account or reload."""
    async_register_platform_entity_service(
        hass,
        DOMAIN,
        "arm_stay_profile",
        entity_domain=Platform.ALARM_CONTROL_PANEL,
        schema={probatio.Required("profile"): _validate_profile},
        func="async_arm_stay_profile",
        admin_only=True,
        required_features=[AlarmControlPanelEntityFeature.ARM_HOME],
    )
    return True


async def async_setup_entry(
    hass: HomeAssistant, entry: ArmmeConfigEntry | MqttEntry
) -> None:
    """Authenticate and obtain a complete first snapshot before adding entities."""
    if is_mqtt(entry):
        monitor = MqttCoordinator(hass, entry)
        await monitor.async_start()
        entry.runtime_data = monitor
        async_track_firmware(monitor)
        await hass.config_entries.async_forward_entry_setups(entry, monitor.platforms)
        return
    # A stop during an options reload can arrive after Force MQTT was turned
    # off. Never let the replacement HTTPS coordinator replay that code.
    if entry.data.get(CONF_MQTT_BLOCK):
        async_report_block(hass, entry, "mqtt_stopped")
        raise ConfigEntryError(
            translation_domain=DOMAIN, translation_key="mqtt_session_blocked"
        )
    if reason := blocked_reason(entry):
        delay = async_retry_after(hass, entry)
        if delay is None or delay > 0:
            async_report_block(hass, entry, reason)
        if delay is None:
            raise ConfigEntryError(translation_domain=DOMAIN, translation_key=reason)
        if delay > 0:
            raise ConfigEntryNotReady(
                translation_domain=DOMAIN, translation_key=reason, retry_after=delay
            )
    try:
        coordinator = ArmmeDataUpdateCoordinator(hass, entry, recovering=bool(reason))
        await coordinator.async_config_entry_first_refresh()
    except (ConfigEntryError, ConfigEntryAuthFailed, ConfigEntryNotReady) as err:
        # Only NotReady schedules another setup. Preserve a new code refusal
        # and avoid flashing a pending notice on every failed manual reload.
        if reason == "session_retry" and blocked_reason(entry) == reason:
            if isinstance(err, ConfigEntryAuthFailed):
                reason = "session_reauth"
            elif isinstance(err, ConfigEntryError):
                reason = "session_verification_failed"
            async_report_block(hass, entry, reason)
        raise
    async_clear_block(hass, entry)
    entry.runtime_data = coordinator
    async_track_firmware(coordinator)
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if entry.options.get(CONF_MQTT_EVENTS) is True:
        # HTTPS owns all entities and sessions. Never await a broker response.
        feed = MqttCoordinator(hass, entry, events_for=coordinator)
        coordinator.mqtt_events = feed
        entry.async_create_background_task(
            hass, feed.async_listen(), "ArmME MQTT events"
        )


async def async_remove_entry(
    hass: HomeAssistant, entry: ArmmeConfigEntry | MqttEntry
) -> None:
    """Discard the wait, scan deadline and notice when the user removes the panel."""
    clear_scan_deadline(hass, entry.entry_id)
    clear_attempt(hass, entry.entry_id)
    async_clear_block(hass, entry)


async def async_unload_entry(
    hass: HomeAssistant, entry: ArmmeConfigEntry | MqttEntry
) -> None:
    """Drain in-flight transactions before a replacement client may open the panel."""
    runtime = entry.runtime_data
    platforms = runtime.platforms if isinstance(runtime, MqttCoordinator) else PLATFORMS
    await hass.config_entries.async_unload_platforms_or_raise(entry, platforms)
    await entry.runtime_data.async_drain()
