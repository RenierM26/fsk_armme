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
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import ArmmeConfigEntry, ArmmeDataUpdateCoordinator
from .entity import ArmmeEntity, async_discover_rows, partition_name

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
    entry: ArmmeConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Discover reported partitions and keep a missing selection unavailable."""
    coordinator = entry.runtime_data

    def discover() -> Iterator[tuple[str, Callable[[], ArmmeEntity]]]:
        numbers = set(range(1, len(coordinator.data.partitions) + 1))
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
        if self.coordinator.can_control(self._number) and cap.partition_all_status:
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
        status = self.coordinator.partition_status(self._number)
        if status is None:
            return None
        return _STATES[status.alarm_state_for(self.coordinator.capability)]

    @property
    def extra_state_attributes(self) -> dict[str, list[int]] | None:
        """Retain the profile numbers when multiple stays map to Home."""
        status = self.coordinator.partition_status(self._number)
        if status is not None and status.active_stay_profiles:
            return {"active_stay_profiles": sorted(status.active_stay_profiles)}
        return None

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
