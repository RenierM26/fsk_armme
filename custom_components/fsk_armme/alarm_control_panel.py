"""One alarm control panel per ArmME partition."""

from collections.abc import Callable, Iterator
from functools import partial

from pyfskelec import AlarmState, supported_modes, valid_panel_code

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
        features = AlarmControlPanelEntityFeature(0)
        if not self.coordinator.can_control(self._number):
            return features
        modes = supported_modes(
            self.coordinator.device, self.coordinator.capability, self._number
        )
        if "stay" in modes:
            features |= AlarmControlPanelEntityFeature.ARM_HOME
        if self.coordinator.stay_only:
            return features
        if "away" in modes:
            features |= AlarmControlPanelEntityFeature.ARM_AWAY
        if "sleep" in modes:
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
        row = self.coordinator.alarm_observation(self._number)
        return _STATES[row.alarm_state] if row is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        """Serialize the SDK's numbered Stay flags on this alarm, not new entities."""
        row = self.coordinator.alarm_observation(self._number)
        if row is None:
            return None
        active = row.active_stay_profiles
        profiles = row.stay_profiles
        if not profiles:
            return {"active_stay_profiles": list(active)} if active else None
        return {
            "stay_profiles": {
                str(profile.number): {"name": profile.name, "active": profile.active}
                for profile in profiles
            },
            "active_stay_profiles": list(active) if active is not None else None,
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
        """Disarm with the action code or entity default supplied by Home Assistant."""
        self.coordinator.check_command_policy("disarm")
        if not valid_panel_code(code):
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="invalid_code"
            )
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
