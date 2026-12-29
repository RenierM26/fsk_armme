"""ArmME communicator diagnostics and per-poll SIM signal readings."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime
from functools import partial
import math

from pyfskelec import WifiOutcome
from pyfskelec.async_client import MonitoringSnapshot
from pyfskelec.mqtt import MqttCommunicatorStatus

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import (
    PERCENTAGE,
    EntityCategory,
    UnitOfElectricPotential,
    UnitOfTime,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .entity import ArmmeBaseEntity, ArmmeEntity, MqttEntity, async_discover_rows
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


# Keep the existing registry suffix and enum value for HTTPS automations.
# LinkStatus confirms connectivity, not the active route reported by MQTT.
_CONFIRMED_LINK = ArmmeSensorDescription(
    key="active_path",
    translation_key="confirmed_link",
    device_class=SensorDeviceClass.ENUM,
    options=["wifi"],
    value=lambda data: (
        "wifi"
        if data.wifi is not None
        and data.wifi.router_connected is True
        and data.wifi.server_connected is True
        else None
    ),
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


class HealthSensor(
    ArmmeBaseEntity[ArmmeDataUpdateCoordinator | MqttCoordinator], SensorEntity
):
    """Expose local monitoring state even while the panel is unavailable."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(
        self,
        coordinator: ArmmeDataUpdateCoordinator | MqttCoordinator,
        key: str,
        read: Callable[[], datetime | str | int | None],
        *,
        options: list[str] | None = None,
        poll_metric: bool = False,
        enabled: bool = True,
    ) -> None:
        """Use the same device and never request data from the panel."""
        super().__init__(coordinator, key)
        self._read = read
        self._attr_translation_key = key
        self._attr_entity_registry_enabled_default = enabled
        self._poll_metric = poll_metric
        if options is not None:
            self._attr_device_class = SensorDeviceClass.ENUM
            self._attr_options = options
        elif key in (
            "last_successful_poll",
            "last_communicator_update",
            "last_communicator_change",
        ):
            self._attr_device_class = SensorDeviceClass.TIMESTAMP
        elif key == "poll_duration":
            self._attr_device_class = SensorDeviceClass.DURATION
            self._attr_native_unit_of_measurement = UnitOfTime.MILLISECONDS

    async def async_added_to_hass(self) -> None:
        """Receive poll measurements even on unchanged snapshots or repeated errors."""
        await super().async_added_to_hass()
        if self._poll_metric and isinstance(
            self.coordinator, ArmmeDataUpdateCoordinator
        ):
            self.async_on_remove(
                async_dispatcher_connect(
                    self.hass, self.coordinator.poll_signal, self.async_write_ha_state
                )
            )

    async def async_update(self) -> None:
        """A manual refresh of local diagnostics must not open a panel session."""

    @property
    def native_value(self) -> datetime | str | int | None:
        """Read only local data and bounded, nonempty metadata strings."""
        value = self._read()
        if isinstance(value, datetime) or type(value) is int:
            return value
        if isinstance(value, str) and 0 < len(value.strip()) <= 255:
            return value.strip()
        return None

    @property
    def available(self) -> bool:
        """Show local recovery state and previous success times during outages."""
        return self.native_value is not None


class MonitoringStatusSensor(HealthSensor):
    """Show the monitoring scope and most recent outage without per-poll churn."""

    @property
    def extra_state_attributes(self) -> dict[str, str]:
        """Expose only low-frequency, local details, even while disconnected."""
        return {
            "monitoring_mode": self.coordinator.monitoring_mode,
            **self.coordinator.incident.attributes(),
        }


def _setup_health(
    coordinator: ArmmeDataUpdateCoordinator | MqttCoordinator,
    add: AddEntitiesCallback,
) -> None:
    transport = "mqtt" if isinstance(coordinator, MqttCoordinator) else "https"
    sensors = [
        HealthSensor(
            coordinator, "transport", lambda: transport, options=["https", "mqtt"]
        ),
        MonitoringStatusSensor(
            coordinator,
            "connection_status",
            lambda: coordinator.connection_status,
            poll_metric=True,
            options=[
                "monitoring",
                "poll_failed",
                "open_rejected",
                "session",
                "session_manual",
                "session_retry",
                "mqtt_reconnecting",
                "mqtt_stopped",
            ],
        ),
    ]
    if isinstance(coordinator, MqttCoordinator):
        sensors.append(
            HealthSensor(
                coordinator,
                "last_communicator_change",
                lambda: coordinator.last_communicator_change,
            )
        )
    else:
        health = coordinator.poll_health
        sensors.extend(
            (
                HealthSensor(
                    coordinator,
                    "consecutive_failed_polls",
                    lambda: health.consecutive_failures,
                    poll_metric=True,
                ),
                HealthSensor(
                    coordinator,
                    "last_successful_poll",
                    lambda: health.last_success,
                    poll_metric=True,
                    enabled=False,
                ),
                HealthSensor(
                    coordinator,
                    "poll_duration",
                    lambda: health.last_duration_ms,
                    poll_metric=True,
                    enabled=False,
                ),
                HealthSensor(
                    coordinator,
                    "last_communicator_update",
                    lambda: health.last_communicator,
                    poll_metric=True,
                ),
            )
        )
        wifi = coordinator.wifi
        if wifi.enabled:
            outcomes = [outcome.value for outcome in WifiOutcome]
            sensors.append(
                HealthSensor(
                    coordinator,
                    "wifi_status_result",
                    lambda: wifi.report.status.value,
                    options=outcomes,
                )
            )
            if wifi.mode in ("network", "full"):
                sensors.append(
                    HealthSensor(
                        coordinator,
                        "wifi_network_result",
                        lambda: wifi.report.network.value,
                        options=outcomes,
                    )
                )
            if wifi.scans_enabled:
                sensors.append(
                    HealthSensor(
                        coordinator,
                        "wifi_signal_result",
                        lambda: wifi.signal_result,
                        options=[*outcomes, "deferred"],
                    )
                )
    add(sensors)

    def discover() -> Iterator[tuple[str, Callable[[], HealthSensor]]]:
        metadata: dict[str, Callable[[], str | int | None]] = {
            "panel_firmware": lambda: coordinator.device.version_panel,
            "configuration_version": lambda: coordinator.device.version_config,
        }
        if isinstance(coordinator, ArmmeDataUpdateCoordinator):
            metadata["serial_protocol"] = lambda: coordinator.capability.serial_protocol
            if coordinator.data.health.serial_state is not None:
                yield (
                    "serial_state",
                    partial(
                        HealthSensor,
                        coordinator,
                        "serial_state",
                        lambda: (
                            coordinator.data.health.serial_state
                            if coordinator.last_update_success
                            else None
                        ),
                    ),
                )
            metadata["panel_firmware"] = lambda: (
                coordinator.device.version_panel or coordinator.capability.version_panel
            )
        for key, read in metadata.items():
            if isinstance(value := read(), str) and 0 < len(value.strip()) <= 255:
                yield key, partial(HealthSensor, coordinator, key, read)

    async_discover_rows(coordinator, add, discover)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry | MqttEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Retain all four v1 diagnostic IDs even if a value is temporarily absent."""
    _setup_health(entry.runtime_data, async_add_entities)
    if is_mqtt(entry):
        _setup_mqtt(entry.runtime_data, async_add_entities)
        return
    coordinator = entry.runtime_data
    sensors = [ArmmeSensor(coordinator, description) for description in SENSORS]
    if coordinator.wifi.enabled:
        sensors.append(ArmmeSensor(coordinator, _CONFIRMED_LINK))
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
