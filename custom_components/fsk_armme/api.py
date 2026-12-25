"""ArmME client construction and validation shared by setup and discovery."""

from collections.abc import Mapping
from dataclasses import replace
from typing import TYPE_CHECKING, Any

from aiohttp import ClientSession
from pyfskelec import ArmMERequestError, DeviceSummary
from pyfskelec.async_client import AsyncArmMEClient
from pyfskelec.models import DeviceConfigNames

from homeassistant.core import HomeAssistant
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


def _valid_names(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) and isinstance(label, str) for key, label in value.items()
    )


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
    names = properties.names_for(device.device_id)
    # 0.3.5 passes malformed maps through. Newer SDKs sanitize each map
    # independently and report what was discarded via invalid_fields.
    if verify and (
        bool(getattr(names, "invalid_fields", None))
        or any(
            value is not None and not _valid_names(value)
            for value in (
                names.partition_names,
                names.zone_names,
                names.input_names,
                names.output_names,
                names.user_names,
                names.button_names,
                names.panel_output_names,
            )
        )
    ):
        raise PanelIdentityError("Cannot verify panel labels")
    return device, replace(
        names,
        partition_names=names.partition_names
        if _valid_names(names.partition_names)
        else None,
        zone_names=names.zone_names if _valid_names(names.zone_names) else {},
        input_names=names.input_names if _valid_names(names.input_names) else None,
        output_names=names.output_names if _valid_names(names.output_names) else None,
        user_names=names.user_names if _valid_names(names.user_names) else {},
        button_names=names.button_names if _valid_names(names.button_names) else None,
        panel_output_names=names.panel_output_names
        if _valid_names(names.panel_output_names)
        else None,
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


def eligible(device: DeviceSummary) -> bool:
    """Only discover enabled panels addressable by this HTTPS integration."""
    return (
        device.enabled
        and device.device_id > 0
        and device.device_type_id > 0
        and device.is_rest is not False
    )


def matches_entry(device: DeviceSummary, data: Mapping[str, Any]) -> bool:
    """Never send the saved code to a different panel after rediscovery."""
    return (
        eligible(device)
        and device.device_id == int(data[CONF_DEVICE_ID])
        and (
            not data.get(CONF_DEVICE_SERIAL)
            or device.serial_no == data[CONF_DEVICE_SERIAL]
        )
    )


async def async_get_bound_panel(
    client: AsyncArmMEClient, data: Mapping[str, Any], *, verify: bool = False
) -> tuple[DeviceSummary, DeviceConfigNames]:
    """Resolve the stored identity before using a saved PIN or accepting labels."""
    device = await client.get_device_by_id(int(data[CONF_DEVICE_ID]))
    if device is None or not eligible(device):
        raise PanelIdentityError("Missing device")
    device, names = await async_get_panel_metadata(client, device, verify=verify)
    if not matches_entry(device, data):
        raise PanelIdentityError("Changed device")
    return device, names
