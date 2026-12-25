"""ArmME client construction and validation shared by setup and discovery."""

from dataclasses import replace
from typing import TYPE_CHECKING

from aiohttp import ClientSession
from pyfskelec import ArmMERequestError, DeviceSummary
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


def configured_partition(entry: ArmmeConfigEntry) -> int | None:
    """Retain the data-only v1 fallback without guessing an invalid saved target."""
    return partition_number(
        entry.options.get(
            CONF_PARTITION, entry.data.get(CONF_PARTITION, DEFAULT_PARTITION)
        )
    )


class PanelIdentityError(ArmMERequestError):
    """The requested device and the provider's metadata disagree."""


async def async_get_panel_metadata(
    client: AsyncArmMEClient,
    device: DeviceSummary,
    *,
    verify: bool = False,
    numeric_fallback: bool = False,
) -> tuple[DeviceSummary, DeviceConfigNames]:
    """Reject conflicting identities and keep bad optional labels out of entities."""
    properties = await client.get_device_properties(device.device_id)
    if (
        device.serial_no
        and properties.serial_no
        and properties.serial_no != device.serial_no
    ):
        raise PanelIdentityError("Inconsistent serial numbers")
    if properties.device_id != device.device_id:
        if verify and (not numeric_fallback or properties.serial_no):
            raise PanelIdentityError("Unexpected device ID")
        # As in v1, an unrelated properties response supplies no names.
        return device, DeviceConfigNames.from_json_string(None)
    if not device.serial_no and properties.serial_no:
        device = replace(device, serial_no=properties.serial_no)
    names = properties.names_for(device.device_id, serial_no=device.serial_no)
    if verify and names.invalid_fields:
        raise PanelIdentityError("Cannot verify panel labels")
    return device, names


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


def eligible(device: DeviceSummary) -> bool:
    """Only discover enabled panels addressable by this HTTPS integration."""
    return (
        device.enabled
        and device.device_id > 0
        and device.device_type_id > 0
        and device.is_rest is not False
    )


def matches_entry(device: DeviceSummary, entry: ArmmeConfigEntry) -> bool:
    """Never send the saved code to a different panel after rediscovery."""
    serial = entry.data.get(CONF_DEVICE_SERIAL)
    return (
        eligible(device)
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
    client: AsyncArmMEClient, entry: ArmmeConfigEntry, *, verify: bool = False
) -> tuple[DeviceSummary, DeviceConfigNames]:
    """Resolve the stored identity before using a saved PIN or accepting labels."""
    device = await client.get_device_by_id(int(entry.data[CONF_DEVICE_ID]))
    if device is None or not eligible(device):
        raise PanelIdentityError("Missing device")
    device, names = await async_get_panel_metadata(client, device, verify=verify)
    if not matches_entry(device, entry):
        raise PanelIdentityError("Changed device")
    return device, names
