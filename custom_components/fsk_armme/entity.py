"""Stable registry identifiers and shared row discovery for ArmME."""

from collections.abc import Callable, Iterable

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN
from .coordinator import ArmmeDataUpdateCoordinator
from .mqtt import MqttCoordinator


def panel_key(coordinator: ArmmeDataUpdateCoordinator | MqttCoordinator) -> str:
    """Use the same registry namespace across platforms and upgrades."""
    device = coordinator.device
    return coordinator.entry.unique_id or device.serial_no or str(device.device_id)


class ArmmeBaseEntity[CoordinatorT: ArmmeDataUpdateCoordinator | MqttCoordinator](
    CoordinatorEntity[CoordinatorT]
):
    """Keep v1 unique IDs and the single device shared by all platforms."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: CoordinatorT,
        suffix: str,
        *,
        name: str | None = None,
    ) -> None:
        """Associate the entity with its panel and stable identifier."""
        super().__init__(coordinator)
        device = coordinator.device
        serial = panel_key(coordinator)
        self._attr_unique_id = f"{serial}-{suffix}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, serial)},
            manufacturer="ArmME",
            name=device.name or coordinator.entry.title,
            model=device.device_type_name,
            sw_version=device.version_panel or device.version_com,
        )
        if name is not None:
            self._attr_name = name


class ArmmeEntity(ArmmeBaseEntity[ArmmeDataUpdateCoordinator]):
    """Polling entity backed by the HTTPS coordinator."""


class MqttEntity(ArmmeBaseEntity[MqttCoordinator]):
    """Read-only MQTT entity. Never turn a manual refresh into a panel request."""

    async def async_update(self) -> None:
        """Only the push stream can refresh this entity."""


def partition_name(coordinator: ArmmeDataUpdateCoordinator, number: int) -> str:
    """Resolve a user label without confusing a missing name with a missing row."""
    names = coordinator.names.partition_names or {}
    return names.get(str(number)) or f"Partition {number}"


def zone_name(coordinator: ArmmeDataUpdateCoordinator, number: int) -> str:
    """Use the same label for a zone and its controls."""
    return coordinator.names.zone_names.get(str(number)) or f"Zone {number}"


@callback
def async_discover_rows(
    coordinator: ArmmeDataUpdateCoordinator | MqttCoordinator,
    async_add_entities: AddEntitiesCallback,
    discover: Callable[[], Iterable[tuple[str, Callable[[], Entity]]]],
) -> None:
    """Add rows once, including those missing from a partial first snapshot."""
    known: set[str] = set()

    @callback
    def add_new() -> None:
        if not coordinator.last_update_success:
            return
        entities = []
        for key, factory in discover():
            if key not in known:
                known.add(key)
                entities.append(factory())
        if entities:
            async_add_entities(entities)

    add_new()
    coordinator.entry.async_on_unload(coordinator.async_add_listener(add_new))
