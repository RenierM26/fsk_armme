"""Verified single-zone bypass controls for the selected partition."""

from collections.abc import Callable, Iterator
from functools import partial
from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .entity import ArmmeEntity, async_discover_rows, zone_name

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Keep a stable switch for each reported zone, even with incomplete capabilities."""
    coordinator = entry.runtime_data

    def discover() -> Iterator[tuple[str, Callable[[], ArmmeEntity]]]:
        for number in range(1, len(coordinator.data.zones) + 1):
            if coordinator.automatic and (
                not coordinator.can_bypass(number)
                or coordinator.zone_status(number) is None
            ):
                continue
            if coordinator.zone_membership(number) is not False:
                yield str(number), partial(ArmmeZoneBypassSwitch, coordinator, number)

    async_discover_rows(coordinator, async_add_entities, discover)


class ArmmeZoneBypassSwitch(ArmmeEntity, SwitchEntity):
    """Reflect the reported bypass flag rather than the requested value."""

    _attr_entity_category = EntityCategory.CONFIG
    _attr_translation_key = "zone_bypass"

    def __init__(self, coordinator: ArmmeDataUpdateCoordinator, number: int) -> None:
        """Bind the bypass control to a zone on the primary partition."""
        super().__init__(coordinator, f"zone-{number}-bypass")
        self._number = number
        self._attr_translation_placeholders = {"zone": zone_name(coordinator, number)}

    @property
    def available(self) -> bool:
        """Return whether bypass control is available for this zone."""
        return (
            super().available
            and self.coordinator.can_bypass(self._number)
            and self.coordinator.zone_status(self._number) is not None
        )

    @property
    def is_on(self) -> bool | None:
        """Return the reported bypass state without assuming missing means off."""
        zone = self.coordinator.zone_status(self._number)
        return zone.bypassed if zone else None

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Bypass this zone and verify its state."""
        await self.coordinator.async_set_bypass(self._number, True)

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Remove the bypass and verify the zone state."""
        await self.coordinator.async_set_bypass(self._number, False)
