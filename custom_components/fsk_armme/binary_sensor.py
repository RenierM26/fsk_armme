"""ArmME zone activity and reported panel faults."""

from collections.abc import Callable, Iterator
from functools import partial
from typing import Literal

from pyfskelec import PartitionStatus, StayProfile
from pyfskelec.async_client import MonitoringSnapshot

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .entity import (
    ArmmeEntity,
    MqttEntity,
    async_discover_rows,
    panel_key,
    partition_name,
    zone_name,
)
from .mqtt import MqttCoordinator, MqttEntry, is_mqtt

PARALLEL_UPDATES = 0

# Only add optional diagnostics when the panel actually reports the field.
_PARTITION_FAULTS = (
    "ac_fail",
    "battery_failure",
    "arm_failed",
    "reset_required",
    "not_ready_status",
)
_ALARM_CAUSES = (
    "burglar_alarmed",
    "medical_alarmed",
    "panic_alarmed",
    "silent_alarmed",
    "other_alarmed",
)
_ZONE_FIELDS = ("is_active", "battery_low", "tamper")
_ZONE_DETAILS = (
    "armed",
    "alarmed",
    "supervision_fault",
    "auto_bypassed",
    "manual_bypassed",
)
type Discovery = Iterator[tuple[str, Callable[[], ArmmeEntity]]]
type Channel = Literal["inputs", "outputs"]

_HEALTH_FLAGS: dict[str, Callable[[MonitoringSnapshot], bool | None]] = {
    "communicator_ac_failure": lambda data: data.health.communicator_ac_failure,
    "serial_ready": lambda data: data.health.serial_ready,
    "wireless_enabled": lambda data: data.health.wireless_enabled,
    "always_available_enabled": lambda data: data.health.always_available_enabled,
}

_RADIO_FLAGS: dict[str, Callable[[MonitoringSnapshot], bool | None]] = {
    "wifi_supported": lambda data: data.wifi.available if data.wifi else None,
    "wifi_enabled": lambda data: data.wifi.enabled if data.wifi else None,
    "wifi_router": lambda data: data.wifi.router_connected if data.wifi else None,
    "wifi_server": lambda data: data.wifi.server_connected if data.wifi else None,
    "sigfox_enabled": lambda data: data.sigfox_enabled,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry | MqttEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Discover diagnostics without treating an omitted flag as false."""
    if is_mqtt(entry):
        _setup_mqtt(entry.runtime_data, async_add_entities)
        return
    coordinator = entry.runtime_data
    if coordinator.wifi.enabled:
        async_add_entities(ArmmeRadioSensor(coordinator, key) for key in _RADIO_FLAGS)

    # Do not break existing automations or registry preferences when a
    # manually monitored secondary becomes a confirmed shared zone.
    namespace = panel_key(coordinator)
    previous = {
        row.unique_id
        for row in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
        if row.domain == "binary_sensor"
    }

    def zones(partition: int | None = None) -> Discovery:
        prefix = "" if partition is None else f"partition-{partition}-"
        rows = (
            coordinator.data.zones
            if partition is None
            else coordinator.extra_zones[partition]
        )
        target = coordinator.partition if partition is None else partition
        if not coordinator.visible_partition(target):
            return
        inventory = coordinator.inventory
        slots = inventory.zones if inventory else range(1, len(rows) + 1)
        for number in slots:
            member = coordinator.zone_membership(number, partition)
            if member is False:
                continue
            row = coordinator.zone_status(number, partition)
            if row is None and not (
                inventory and (member is True or coordinator.capability.partitions == 1)
            ):
                # Capacity is not evidence of membership on a shared panel.
                continue
            members = coordinator.zone_partitions(number)
            fields: tuple[str, ...] = (*_ZONE_FIELDS, *_ZONE_DETAILS)
            # Missing primary rows temporarily disable switches, not write support.
            if partition is not None or (
                coordinator.data.partition_available
                and not coordinator.can_bypass(number)
            ):
                fields = (*fields, "bypassed")
            for field in fields:
                if (
                    field == "is_active"
                    and target in members
                    and target != members[0]
                    and f"{namespace}-{prefix}zone-{number}" not in previous
                ):
                    continue
                if field != "is_active" and (
                    row is None or getattr(row, field) is None
                ):
                    continue
                suffix = f"{prefix}zone-{number}"
                if field != "is_active":
                    suffix += "-" + field.replace("_", "-")
                yield (
                    suffix,
                    partial(
                        ArmmeBinarySensor,
                        coordinator,
                        suffix,
                        "zone",
                        number,
                        field,
                        partition,
                    ),
                )

    def discover() -> Discovery:
        for key, read in _HEALTH_FLAGS.items():
            if read(coordinator.data) is not None:
                yield key, partial(ArmmeRadioSensor, coordinator, key)
        if (inventory := coordinator.inventory) is not None:
            for n in inventory.partitions:
                for profile in inventory.profiles:
                    yield (
                        f"partition-{n}-stay-{profile.number}",
                        partial(ProfileSensor, coordinator, n, profile),
                    )
        for number, row in coordinator.partition_statuses.items():
            for field in (*_PARTITION_FAULTS, *_ALARM_CAUSES):
                if getattr(row, field) is not None:
                    suffix = f"partition-{number}-" + field.replace("_", "-")
                    yield (
                        suffix,
                        partial(
                            ArmmeBinarySensor,
                            coordinator,
                            suffix,
                            "partition",
                            number,
                            field,
                        ),
                    )
        yield from zones()
        for partition in coordinator.extra_zones:
            yield from zones(partition)
        if (com := coordinator.data.communicator) is not None:
            for channel in ("inputs", "outputs"):
                for number in range(1, len(getattr(com, channel)) + 1):
                    suffix = f"com-{channel}-{number}"
                    yield (
                        suffix,
                        partial(
                            ArmmeComBinarySensor, coordinator, suffix, channel, number
                        ),
                    )

    async_discover_rows(coordinator, async_add_entities, discover)


class ProfileSensor(ArmmeEntity, BinarySensorEntity):
    """Report individual Stay flags without granting any controls."""

    _attr_translation_key = "stay_profile"

    def __init__(
        self, coordinator: ArmmeDataUpdateCoordinator, number: int, profile: StayProfile
    ) -> None:
        """Keep stable identity even with duplicate display names."""
        super().__init__(coordinator, f"partition-{number}-stay-{profile.number}")
        self._number = number
        self._profile = profile
        self._attr_translation_placeholders = {
            "partition": partition_name(coordinator, number),
            "profile": profile.name,
        }

    @property
    def available(self) -> bool:
        """A missing partition is unavailable; a missing flag is unknown."""
        inventory = self.coordinator.inventory
        return (
            super().available
            and inventory is not None
            and self._profile in inventory.profiles
            and self.coordinator.partition_status(self._number) is not None
        )

    @property
    def is_on(self) -> bool | None:
        """Read only the requested numeric slot."""
        row = self.coordinator.partition_status(self._number)
        return self._profile.active(row) if row is not None else None


class ArmmeRadioSensor(ArmmeEntity, BinarySensorEntity):
    """Expose communicator diagnostics once per panel, not per partition."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: ArmmeDataUpdateCoordinator, key: str) -> None:
        """Bind the optional flag to a stable device-level ID."""
        super().__init__(coordinator, key)
        self._attr_translation_key = key
        self._read = _HEALTH_FLAGS.get(key) or _RADIO_FLAGS[key]
        if key in ("wifi_router", "wifi_server"):
            self._attr_device_class = BinarySensorDeviceClass.CONNECTIVITY
        elif key == "communicator_ac_failure":
            self._attr_device_class = BinarySensorDeviceClass.PROBLEM

    async def async_update(self) -> None:
        """New health flags only consume readings already on hand."""
        if self.translation_key not in _HEALTH_FLAGS:
            await super().async_update()

    @property
    def is_on(self) -> bool | None:
        """Return the reported state without guessing a cellular fallback."""
        return self._read(self.coordinator.data)

    @property
    def available(self) -> bool:
        """Do not show an unsuccessful read as a negative signal."""
        return super().available and self.is_on is not None


class ArmmeBinarySensor(ArmmeEntity, BinarySensorEntity):
    """Read a single status flag, scoped to its partition or zone."""

    def __init__(
        self,
        coordinator: ArmmeDataUpdateCoordinator,
        suffix: str,
        kind: str,
        number: int,
        field: str,
        partition: int | None = None,
    ) -> None:
        """Bind a reported flag to its partition or zone."""
        is_zone = kind == "zone"
        label = (
            zone_name(coordinator, number)
            if is_zone
            else partition_name(coordinator, number)
        )
        if partition is not None:
            label = f"{partition_name(coordinator, partition)} · {label}"
        super().__init__(
            coordinator, suffix, name=label if field == "is_active" else None
        )
        self._is_zone = is_zone
        self._partition = partition
        if field in _ZONE_DETAILS or field in _ALARM_CAUSES:
            self._attr_entity_registry_enabled_default = False
        self._number = number
        self._field = field
        if field != "is_active":
            self._attr_entity_category = EntityCategory.DIAGNOSTIC
            self._attr_translation_key = field
            self._attr_translation_placeholders = {"name": label}
            if field in ("armed", "bypassed", "auto_bypassed", "manual_bypassed"):
                return
            self._attr_device_class = {
                "battery_low": BinarySensorDeviceClass.BATTERY,
                "tamper": BinarySensorDeviceClass.TAMPER,
            }.get(field, BinarySensorDeviceClass.PROBLEM)

    @property
    def available(self) -> bool:
        """Return whether the current report includes this flag."""
        return super().available and self.is_on is not None

    @property
    def extra_state_attributes(self) -> dict[str, list[int]] | None:
        """List only confirmed links; never use a name as the zone identity."""
        if self._field == "is_active":
            members = self.coordinator.zone_partitions(self._number)
            if (self._partition or self.coordinator.partition) in members:
                return {"partitions": sorted(members)}
        return None

    @property
    def is_on(self) -> bool | None:
        """Return the reported flag, or None when no reading is available."""
        if (
            self._field == "bypassed"
            and self._partition is None
            and self.coordinator.can_bypass(self._number)
        ):
            # A reporting-only fallback must not duplicate a restored switch.
            return None
        if not self._is_zone and not self.coordinator.visible_partition(self._number):
            return None
        row = (
            self.coordinator.zone_status(self._number, self._partition)
            if self._is_zone
            else self.coordinator.partition_status(self._number)
        )
        if row is None:
            return None
        # The SDK retains the legacy boolean even for an omitted AC flag.
        if (
            self._field == "ac_fail"
            and isinstance(row, PartitionStatus)
            and not row.ac_fail_reported
        ):
            return None
        value = getattr(row, self._field)
        return value if isinstance(value, bool) else None


class ArmmeComBinarySensor(ArmmeEntity, BinarySensorEntity):
    """A read-only communicator channel; an absent row is not an inactive input."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(
        self,
        coordinator: ArmmeDataUpdateCoordinator,
        suffix: str,
        channel: Channel,
        number: int,
    ) -> None:
        """Bind a communicator input or output to its channel."""
        super().__init__(coordinator, suffix)
        self._channel = channel
        self._index = number - 1
        self._attr_translation_key = (
            "com_input" if channel == "inputs" else "com_output"
        )
        names = coordinator.names
        labels = names.input_names if channel == "inputs" else names.output_names
        self._attr_translation_placeholders = {
            "name": (labels or {}).get(str(number)) or str(number)
        }

    @property
    def available(self) -> bool:
        """Return whether the communicator reported this channel."""
        return super().available and self.is_on is not None

    @property
    def is_on(self) -> bool | None:
        """Read the channel from the current communicator report."""
        if (com := self.coordinator.data.communicator) is None:
            return None
        rows = com.inputs if self._channel == "inputs" else com.outputs
        return rows[self._index] if self._index < len(rows) else None


def _setup_mqtt(coordinator: MqttCoordinator, add: AddEntitiesCallback) -> None:
    add(MqttWifiSensor(coordinator, key) for key in ("wifi_router", "wifi_server"))

    def discover() -> Iterator[tuple[str, Callable[[], MqttZone]]]:
        for number in sorted(coordinator.data.zones):
            yield str(number), partial(MqttZone, coordinator, number)

    async_discover_rows(coordinator, add, discover)


class MqttWifiSensor(MqttEntity, BinarySensorEntity):
    """Distinguish a working router association from a working server link."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_device_class = BinarySensorDeviceClass.CONNECTIVITY

    def __init__(self, coordinator: MqttCoordinator, key: str) -> None:
        """Use the same flag labels as the HTTPS transport."""
        super().__init__(coordinator, key)
        self._attr_translation_key = key
        self._server = key == "wifi_server"

    @property
    def is_on(self) -> bool | None:
        """Use only the reported Wi-Fi flag."""
        com = self.coordinator.data.communicator
        return com.wifi_server if self._server else com.wifi_connected

    @property
    def available(self) -> bool:
        """Missing flags are unavailable, not disconnected."""
        return super().available and self.is_on is not None


class MqttZone(MqttEntity, BinarySensorEntity):
    """Monitor a panel-wide MQTT zone, not an HTTPS partition row."""

    _attr_translation_key = "mqtt_zone"

    def __init__(self, coordinator: MqttCoordinator, number: int) -> None:
        """Use a separate ID namespace for the global broker indices."""
        super().__init__(coordinator, f"mqtt-zone-{number}")
        self._attr_translation_placeholders = {"number": str(number)}
        self._number = number

    @property
    def is_on(self) -> bool | None:
        """Return only the reported activity bit."""
        row = self.coordinator.data.zones.get(self._number)
        return row.is_active if row else None

    @property
    def available(self) -> bool:
        """Do not carry old readings into a new session."""
        return super().available and self.is_on is not None
