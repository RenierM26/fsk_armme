"""Named HTTPS profile actions routed through the admin-only entity service."""

from collections.abc import Callable, Iterator
from functools import partial

from pyfskelec import StayProfile

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .entity import ArmmeEntity, async_discover_rows, panel_key, partition_name

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Offer named actions only where the control policy permits them."""
    coordinator = entry.runtime_data

    def discover() -> Iterator[tuple[str, Callable[[], ArmmeEntity]]]:
        if (inventory := coordinator.inventory) is None:
            return
        for partition in inventory.partitions:
            for profile in inventory.profiles:
                if coordinator.can_arm_profile(partition, profile):
                    yield (
                        f"{partition}-{profile.number}",
                        partial(ProfileButton, coordinator, partition, profile),
                    )

    async_discover_rows(coordinator, async_add_entities, discover)


class ProfileButton(ArmmeEntity, ButtonEntity):
    """Never let a generic button press skip alarm service authorization."""

    _attr_translation_key = "arm_profile"

    def __init__(
        self,
        coordinator: ArmmeDataUpdateCoordinator,
        partition: int,
        profile: StayProfile,
    ) -> None:
        """Bind to the partition number and Stay ID, not a translated name."""
        super().__init__(
            coordinator, f"partition-{partition}-stay-{profile.number}-arm"
        )
        self._partition = partition
        self._profile = profile
        self._attr_translation_placeholders = {
            "partition": partition_name(coordinator, partition),
            "profile": profile.name,
        }

    @property
    def available(self) -> bool:
        """Require a current row and a supported, writable target."""
        return super().available and self.coordinator.can_arm_profile(
            self._partition, self._profile
        )

    async def async_press(self) -> None:
        """Forward the original caller context and wait for verified read-back."""
        context = self._context
        entry = self.coordinator.entry
        key = panel_key(self.coordinator)
        registry = er.async_get(self.hass)
        target = registry.async_get_entity_id(
            "alarm_control_panel", DOMAIN, f"{key}-partition-{self._partition}"
        )
        if (
            not self.available
            or context is None
            or not target
            or not (row := registry.async_get(target))
            or row.disabled
            or row.config_entry_id != entry.entry_id
        ):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="unavailable"
            )
        await self.hass.services.async_call(
            DOMAIN,
            "arm_stay_profile",
            {"entity_id": target, "profile": self._profile.number},
            blocking=True,
            context=context,
        )
