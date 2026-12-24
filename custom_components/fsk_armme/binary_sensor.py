"""ArmME zone activity and reported panel faults."""

from collections.abc import Callable, Iterator
from functools import partial

from homeassistant.components.binary_sensor import BinarySensorDeviceClass, BinarySensorEntity
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from pyfskelec import PartitionStatus

from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .entity import ArmmeEntity, async_discover_rows, partition_name, zone_name

PARALLEL_UPDATES = 0

# Only add optional diagnostics when the panel actually reports the field.
_PARTITION_FAULTS = (
    "ac_fail",
    "battery_failure",
    "arm_failed",
    "reset_required",
    "not_ready_status",
)
_ZONE_FAULTS = ("battery_low", "tamper")


async def async_setup_entry(
    hass: HomeAssistant, entry: ArmmeConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Discover diagnostics without treating an omitted flag as false."""
    coordinator = entry.runtime_data

    def discover() -> Iterator[tuple[str, Callable[[], ArmmeEntity]]]:
        for kind, rows, fields in (
            ("partition", coordinator.data.partitions, _PARTITION_FAULTS),
            ("zone", coordinator.data.zones, ("is_active", *_ZONE_FAULTS)),
        ):
            for number, row in enumerate(rows, 1):
                for field in fields:
                    if getattr(row, field) is not None:
                        suffix = f"{kind}-{number}"
                        if field != "is_active":
                            suffix += "-" + field.replace("_", "-")
                        yield (
                            suffix,
                            partial(ArmmeBinarySensor, coordinator, suffix, kind, number, field),
                        )

    async_discover_rows(coordinator, async_add_entities, discover)


class ArmmeBinarySensor(ArmmeEntity, BinarySensorEntity):
    """Read a single status flag, scoped to its partition or zone."""

    def __init__(
        self,
        coordinator: ArmmeDataUpdateCoordinator,
        suffix: str,
        kind: str,
        number: int,
        field: str,
    ) -> None:
        is_zone = kind == "zone"
        label = zone_name(coordinator, number) if is_zone else partition_name(coordinator, number)
        super().__init__(coordinator, suffix, name=label if field == "is_active" else None)
        self._row = coordinator.zone_status if is_zone else coordinator.partition_status
        self._number = number
        self._field = field
        if field != "is_active":
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
            self._attr_translation_key = field
            self._attr_translation_placeholders = {"name": label}
            self._attr_device_class = {
                "battery_low": BinarySensorDeviceClass.BATTERY,
                "tamper": BinarySensorDeviceClass.TAMPER,
            }.get(field, BinarySensorDeviceClass.PROBLEM)

    @property
    def available(self) -> bool:
        return super().available and self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        row = self._row(self._number)
        if row is None:
            return None
        # The SDK retains the legacy boolean even for an omitted AC flag.
        if (
            self._field == "ac_fail"
            and isinstance(row, PartitionStatus)
            and not row.ac_fail_reported
        ):
            return None
        return getattr(row, self._field)
