"""One alarm control panel per ArmME partition."""

from collections.abc import Callable, Iterator
from functools import partial

from pyfskelec import AlarmState

from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
    CodeFormat,
)
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .entity import ArmmeEntity, MqttEntity, async_discover_rows, partition_name
from .mqtt import MqttCoordinator, MqttEntry, is_mqtt

PARALLEL_UPDATES = 1

_STATES = {
    AlarmState.DISARMED: AlarmControlPanelState.DISARMED,
    AlarmState.ARMED_AWAY: AlarmControlPanelState.ARMED_AWAY,
    AlarmState.ARMED_STAY: AlarmControlPanelState.ARMED_HOME,
    AlarmState.ARMED_SLEEP: AlarmControlPanelState.ARMED_NIGHT,
    AlarmState.ARMING: AlarmControlPanelState.ARMING,
    AlarmState.TRIGGERED: AlarmControlPanelState.TRIGGERED,
    AlarmState.UNKNOWN: None,
    AlarmState.ARM_FAILED: None,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ArmmeConfigEntry | MqttEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Discover reported partitions and keep a missing selection unavailable."""
    if is_mqtt(entry):
        _setup_mqtt(entry.runtime_data, async_add_entities)
        return
    coordinator = entry.runtime_data

    def discover() -> Iterator[tuple[str, Callable[[], ArmmeEntity]]]:
        numbers = set(coordinator.partition_statuses)
        if coordinator.inventory is not None:
            numbers.update(coordinator.inventory.partitions)
        if not coordinator.automatic or coordinator.visible_partition(
            coordinator.partition
        ):
            numbers.add(coordinator.partition)
        for number in sorted(numbers):
            yield str(number), partial(ArmmeAlarmControlPanel, coordinator, number)

    async_discover_rows(coordinator, async_add_entities, discover)


class ArmmeAlarmControlPanel(ArmmeEntity, AlarmControlPanelEntity):
    """Expose supported HTTPS modes without guessing an incomplete status."""

    _attr_code_format = CodeFormat.NUMBER
    _attr_code_arm_required = False

    def __init__(self, coordinator: ArmmeDataUpdateCoordinator, number: int) -> None:
        """Initialize the alarm controls for one partition."""
        super().__init__(
            coordinator, f"partition-{number}", name=partition_name(coordinator, number)
        )
        self._number = number

    @property
    def supported_features(self) -> AlarmControlPanelEntityFeature:
        """Advertise current modes and access, including after rediscovery."""
        cap = self.coordinator.capability
        features = AlarmControlPanelEntityFeature(0)
        if not self.coordinator.can_control(self._number):
            return features
        if self.coordinator.stay_only:
            return AlarmControlPanelEntityFeature.ARM_HOME
        if cap.partition_all_status or (
            cap.partition_status and self.coordinator.arm_only
        ):
            if cap.away_arm:
                features |= AlarmControlPanelEntityFeature.ARM_AWAY
            if cap.stay_arm and cap.stay_arms >= 1:
                features |= AlarmControlPanelEntityFeature.ARM_HOME
            if cap.sleep_arm:
                features |= AlarmControlPanelEntityFeature.ARM_NIGHT
        return features

    @property
    def available(self) -> bool:
        """Return whether the latest report includes this partition."""
        return (
            super().available
            and self.coordinator.partition_status(self._number) is not None
        )

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        """Map the reported partition mode to a Home Assistant alarm state."""
        if (
            not self.coordinator.automatic
            and self._number not in self.coordinator.observed_grants
        ):
            return None
        status = self.coordinator.partition_status(self._number)
        if status is None:
            return None
        return _STATES[status.alarm_state_for(self.coordinator.capability)]

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Describe the numbered Stay modes behind this partition's Home state."""
        if (
            not self.coordinator.automatic
            and self._number not in self.coordinator.observed_grants
        ):
            return None
        status = self.coordinator.partition_status(self._number)
        if status is None:
            return None
        active = sorted(status.active_stay_profiles)
        inventory = self.coordinator.inventory
        if not inventory or not inventory.profiles:
            return {"active_stay_profiles": active} if active else None

        # Keys are stable across label edits and JSON serialization. An absent
        # flag must not be treated as confirmation that the profile is off.
        profiles = {
            str(profile.number): {
                "name": profile.name,
                "active": profile.active(status),
            }
            for profile in inventory.profiles
        }
        complete = all(row["active"] is not None for row in profiles.values())
        return {
            "stay_profiles": profiles,
            "active_stay_profiles": active if active or complete else None,
        }

    async def async_alarm_arm_home(self, code: str | None = None) -> None:
        """Arm the partition using the default stay profile."""
        await self.coordinator.async_set_mode(self._number, "stay", code)

    async def async_arm_stay_profile(self, profile: int) -> None:
        """Select an explicit stay profile without changing the Home default."""
        await self.coordinator.async_set_mode(
            self._number, "stay", self.code_or_default_code(None), stay_id=profile
        )

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        """Arm the partition in away mode."""
        await self.coordinator.async_set_mode(self._number, "away", code)

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        """Arm the partition using the panel's sleep mode."""
        await self.coordinator.async_set_mode(self._number, "sleep", code)

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        """Disarm this partition."""
        await self.coordinator.async_set_mode(self._number, "disarm", code)


def _setup_mqtt(coordinator: MqttCoordinator, add: AddEntitiesCallback) -> None:
    def discover() -> Iterator[tuple[str, Callable[[], MqttPartition]]]:
        for number in sorted(coordinator.data.partitions):
            yield str(number), partial(MqttPartition, coordinator, number)

    async_discover_rows(coordinator, add, discover)


class MqttPartition(MqttEntity, AlarmControlPanelEntity):
    """Monitor the reported partition index without exposing any controls."""

    _attr_supported_features = AlarmControlPanelEntityFeature(0)
    _attr_code_arm_required = False
    _attr_translation_key = "mqtt_partition"

    def __init__(self, coordinator: MqttCoordinator, number: int) -> None:
        """Bind the entity to the reported number, not its row position."""
        super().__init__(coordinator, f"partition-{number}")
        self._attr_translation_placeholders = {"number": str(number)}
        self._number = number

    @property
    def available(self) -> bool:
        """Require a current report from this connection."""
        return super().available and self._number in self.coordinator.data.partitions

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        """Conflicting or missing modes must not be interpreted as disarmed."""
        row = self.coordinator.data.partitions.get(self._number)
        return _STATES[row.alarm_state_for()] if row is not None else None

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        """Home Assistant exposes Disarm even for an alarm with zero features."""
        raise ServiceValidationError(
            translation_domain=DOMAIN, translation_key="read_only"
        )
