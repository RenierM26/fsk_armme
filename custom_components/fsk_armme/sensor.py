"""ArmME communicator diagnostics and per-poll SIM signal readings."""

from collections.abc import Callable
from dataclasses import dataclass
import math

from pyfskelec.async_client import MonitoringSnapshot

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, EntityCategory, UnitOfElectricPotential
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .entity import ArmmeEntity

PARALLEL_UPDATES = 0


@dataclass(frozen=True, kw_only=True)
class ArmmeSensorDescription(SensorEntityDescription):
    """Project a diagnostic from a single snapshot."""

    value: Callable[[MonitoringSnapshot], float | str | None]
    entity_category: EntityCategory = EntityCategory.DIAGNOSTIC


def _voltage(raw: object) -> float | None:
    """Accept numbers and strings such as '13.5 V', never non-finite values."""
    if isinstance(raw, str):
        raw = raw.strip().removesuffix("V").removesuffix("v")
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        return None
    try:
        voltage = float(raw)
    except OverflowError, ValueError:
        return None
    return voltage if math.isfinite(voltage) else None


SENSORS = (
    ArmmeSensorDescription(
        key="system_voltage",
        translation_key="system_voltage",
        device_class=SensorDeviceClass.VOLTAGE,
        native_unit_of_measurement=UnitOfElectricPotential.VOLT,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda data: (
            _voltage(data.communicator.system_voltage) if data.communicator else None
        ),
    ),
    ArmmeSensorDescription(
        key="com_version",
        translation_key="com_version",
        value=lambda data: (
            data.communicator.version_number if data.communicator else None
        ),
    ),
    ArmmeSensorDescription(
        key="signal_sim1",
        translation_key="signal_sim1",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda data: data.signal_sim1,
    ),
    ArmmeSensorDescription(
        key="signal_sim2",
        translation_key="signal_sim2",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        value=lambda data: data.signal_sim2,
    ),
)


_ACTIVE_PATH = ArmmeSensorDescription(
    key="active_path",
    translation_key="active_path",
    device_class=SensorDeviceClass.ENUM,
    options=["wifi"],
    value=lambda data: data.wifi.active_path if data.wifi else None,
)
_WIFI_SIGNAL = ArmmeSensorDescription(
    key="wifi_signal",
    translation_key="wifi_signal",
    native_unit_of_measurement="bars",
    value=lambda data: data.wifi.signal_bars if data.wifi else None,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Retain all four v1 diagnostic IDs even if a value is temporarily absent."""
    coordinator = entry.runtime_data
    sensors = [ArmmeSensor(coordinator, description) for description in SENSORS]
    if coordinator.wifi.mode in ("status", "signal"):
        sensors.append(ArmmeSensor(coordinator, _ACTIVE_PATH))
    if coordinator.wifi.mode == "signal":
        sensors.append(ArmmeSensor(coordinator, _WIFI_SIGNAL))
    async_add_entities(sensors)


class ArmmeSensor(ArmmeEntity, SensorEntity):
    """Represent missing optional telemetry as unavailable, not zero."""

    entity_description: ArmmeSensorDescription

    def __init__(
        self,
        coordinator: ArmmeDataUpdateCoordinator,
        description: ArmmeSensorDescription,
    ) -> None:
        """Bind a diagnostic reading to its sensor description."""
        super().__init__(coordinator, description.key)
        self.entity_description = description

    @property
    def available(self) -> bool:
        """Return whether the snapshot contains this reading."""
        return super().available and self.native_value is not None

    @property
    def native_value(self) -> float | str | None:
        """Read the diagnostic value from the current snapshot."""
        return self.entity_description.value(self.coordinator.data)
