"""ArmME client construction and validation shared by setup and discovery."""

from typing import TYPE_CHECKING

from aiohttp import ClientSession
from pyfskelec import (
    ArmMERequestError,
    DeviceCapability,
    DeviceSummary,
    PanelIdentityError,
    PanelInventory,
    panel_inventory,
    resolve_panel_metadata,
)
from pyfskelec.async_client import AsyncArmMEClient
from pyfskelec.models import DeviceConfigNames

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    COMMUNICATOR_INTERVAL,
    CONF_DEVICE_ID,
    CONF_DEVICE_SERIAL,
    CONF_PARTITION,
    DEFAULT_PARTITION,
)

if TYPE_CHECKING:
    from .coordinator import ArmmeConfigEntry
    from .mqtt import MqttEntry


def automatic_inventory(
    device: DeviceSummary, capability: DeviceCapability, names: DeviceConfigNames
) -> PanelInventory | None:
    """Require verified HTTPS, capacity and a status route before discovery."""
    if (
        device.is_rest is not True
        or not capability.partitions
        or not (capability.partition_status or capability.partition_all_status)
    ):
        return None
    try:
        return panel_inventory(device, capability, names)
    except ArmMERequestError:
        return None


def whole_number(value: object) -> int | None:
    """Accept numeric strings and integers, never booleans or truncated decimals."""
    if type(value) is int:
        return value
    if isinstance(value, str) and value.isascii() and value.isdecimal():
        try:
            return int(value)
        except ValueError:
            return None
    return None


def partition_number(value: object, limit: int = 0) -> int | None:
    """Respect both the reported capacity and a signed 64-bit storage bound."""
    number = whole_number(value)
    if number is None or not 1 <= number <= (1 << 63) - 1:
        return None
    return number if not limit or number <= limit else None


def configured_partition(entry: ArmmeConfigEntry | MqttEntry) -> int | None:
    """Retain the data-only v1 fallback without guessing an invalid saved target."""
    return partition_number(
        entry.options.get(
            CONF_PARTITION, entry.data.get(CONF_PARTITION, DEFAULT_PARTITION)
        )
    )


async def async_get_panel_metadata(
    client: AsyncArmMEClient,
    device: DeviceSummary,
    *,
    verify_id: bool = False,
    numeric_fallback: bool = False,
) -> tuple[DeviceSummary, DeviceConfigNames]:
    """Verify identity separately so callers can bind it before checking labels."""
    properties = await client.get_device_properties(device.device_id)
    return resolve_panel_metadata(
        device, properties, verify_id=verify_id, numeric_fallback=numeric_fallback
    )


def create_client(
    hass: HomeAssistant,
    *,
    communicator_seconds: float = COMMUNICATOR_INTERVAL.total_seconds(),
    session: ClientSession | None = None,
) -> AsyncArmMEClient:
    """Borrow HA's connection pool; the client keeps tokens per entry."""
    return AsyncArmMEClient(
        session if session is not None else async_get_clientsession(hass),
        communicator_interval=communicator_seconds,
    )


def matches_entry(device: DeviceSummary, entry: ArmmeConfigEntry) -> bool:
    """Never send the saved code to a different panel after rediscovery."""
    serial = entry.data.get(CONF_DEVICE_SERIAL)
    return (
        device.https_eligible
        and device.device_id == int(entry.data[CONF_DEVICE_ID])
        and (
            not serial
            or device.serial_no == serial
            # Older SDKs stringified JSON null in both enrollment fields.
            # Only migrate this pair when the panel still reports no serial.
            or (serial == entry.unique_id == "None" and not device.serial_no)
        )
    )


@callback
def async_bind_serial(
    hass: HomeAssistant, entry: ArmmeConfigEntry, device: DeviceSummary
) -> None:
    """Remember a verified late serial or normalize legacy null, never rename IDs."""
    if device.serial_no != entry.data.get(CONF_DEVICE_SERIAL, "") and matches_entry(
        device, entry
    ):
        hass.config_entries.async_update_entry(
            entry, data={**entry.data, CONF_DEVICE_SERIAL: device.serial_no}
        )


async def async_get_bound_panel(
    client: AsyncArmMEClient, entry: ArmmeConfigEntry, *, verify_id: bool = False
) -> tuple[DeviceSummary, DeviceConfigNames]:
    """Resolve the stored identity before using a saved PIN or accepting labels."""
    device = await client.get_device_by_id(int(entry.data[CONF_DEVICE_ID]))
    if device is None or not device.https_eligible:
        raise PanelIdentityError("Missing device")
    device, names = await async_get_panel_metadata(client, device, verify_id=verify_id)
    if not matches_entry(device, entry):
        raise PanelIdentityError("Changed device")
    return device, names
