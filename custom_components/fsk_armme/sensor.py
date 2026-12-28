"""ArmME communicator diagnostics and per-poll SIM signal readings."""

from collections.abc import Callable
from dataclasses import dataclass
import math

from pyfskelec.async_client import MonitoringSnapshot
from pyfskelec.mqtt import MqttCommunicatorStatus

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
from .entity import ArmmeEntity, MqttEntity
from .mqtt import MqttCoordinator, MqttEntry, is_mqtt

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


_NETWORK = (
    ArmmeSensorDescription(
        key="local_ip",
        translation_key="local_ip",
        value=lambda data: data.wifi.local_ip if data.wifi else None,
    ),
    ArmmeSensorDescription(
        key="gateway_ip",
        translation_key="gateway_ip",
        value=lambda data: data.wifi.gateway_ip if data.wifi else None,
    ),
    ArmmeSensorDescription(
        key="netmask",
        translation_key="netmask",
        value=lambda data: data.wifi.netmask if data.wifi else None,
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry | MqttEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Retain all four v1 diagnostic IDs even if a value is temporarily absent."""
    if is_mqtt(entry):
        _setup_mqtt(entry.runtime_data, async_add_entities)
        return
    coordinator = entry.runtime_data
    sensors = [ArmmeSensor(coordinator, description) for description in SENSORS]
    if coordinator.wifi.enabled:
        sensors.append(ArmmeSensor(coordinator, _ACTIVE_PATH))
    if coordinator.wifi.mode in ("network", "full"):
        sensors.extend(ArmmeSensor(coordinator, item) for item in _NETWORK)
    if coordinator.wifi.scans_enabled:
        signal = ArmmeSensorDescription(
            key="wifi_signal",
            translation_key="wifi_signal",
            native_unit_of_measurement="bars",
            value=lambda _: coordinator.wifi.signal_bars,
        )
        sensors.append(ArmmeSensor(coordinator, signal))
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


_MQTT_VALUES: dict[str, Callable[[MqttCommunicatorStatus], str | int | None]] = {
    "gsm_carrier": lambda com: com.gsm_carrier,
    "gsm_carrier_mode": lambda com: com.gsm_carrier_mode,
    "gsm_signal_strength": lambda com: com.gsm_signal_strength,
    "gsm_firmware_version": lambda com: com.gsm_firmware_version,
    "com_version": lambda com: com.firmware_version,
    "active_link": lambda com: com.active_link,
    "active_path": lambda com: com.active_path,
    "sim_last_four": lambda com: (
        f"••••{com.sim_last_four}" if com.sim_last_four else None
    ),
}


def _setup_mqtt(coordinator: MqttCoordinator, add: AddEntitiesCallback) -> None:
    add(
        MqttRadioSensor(coordinator, key)
        for key in _MQTT_VALUES
        if key != "sim_last_four" or coordinator.include_suffix
    )


class MqttRadioSensor(MqttEntity, SensorEntity):
    """Raw GSM units and the last link code remain distinct from a known path."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: MqttCoordinator, key: str) -> None:
        """Do not publish a missing diagnostic as zero or guess units."""
        super().__init__(coordinator, key)
        self._attr_translation_key = key
        self._read = _MQTT_VALUES[key]
        if key == "active_path":
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = ["wifi"]

    @property
    def native_value(self) -> str | int | None:
        """Limit untrusted provider strings to a valid Home Assistant state."""
        value = self._read(self.coordinator.data.communicator)
        if isinstance(value, str) and (not value.strip() or len(value) > 255):
            return None
        return value

    @property
    def available(self) -> bool:
        """An unconfirmed route stays unavailable."""
        return super().available and self.native_value is not None
