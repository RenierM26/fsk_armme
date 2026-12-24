"""Home Assistant integration for ArmME alarm systems."""

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryError
from homeassistant.helpers import config_validation as cv

from .const import DOMAIN, PLATFORMS
from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .session_recovery import blocked_reason

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup_entry(hass: HomeAssistant, entry: ArmmeConfigEntry) -> bool:
    """Authenticate and obtain a complete first snapshot before adding entities."""
    if reason := blocked_reason(entry):
        raise ConfigEntryError(translation_domain=DOMAIN, translation_key=reason)
    coordinator = ArmmeDataUpdateCoordinator(hass, entry)
    await coordinator.async_config_entry_first_refresh()
    entry.runtime_data = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ArmmeConfigEntry) -> bool:
    """Drain in-flight transactions before a replacement client may open the panel."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False
    await entry.runtime_data.async_drain()
    return True
