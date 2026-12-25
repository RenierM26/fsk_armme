"""ArmME client construction and validation shared by setup and discovery."""

from collections.abc import Mapping
from typing import Any

from aiohttp import ClientSession
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pyfskelec import DeviceSummary
from pyfskelec.async_client import AsyncArmMEClient
from pyfskelec.models import DeviceConfigNames

from .const import (
    COMMUNICATOR_INTERVAL,
    CONF_DEVICE_ID,
    CONF_DEVICE_SERIAL,
    CONF_PARTITION,
    DEFAULT_PARTITION,
)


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


def configured_partition(entry: ConfigEntry) -> int | None:
    """Retain the data-only v1 fallback without guessing an invalid saved target."""
    return partition_number(
        entry.options.get(CONF_PARTITION, entry.data.get(CONF_PARTITION, DEFAULT_PARTITION))
    )


async def async_get_panel_names(client: AsyncArmMEClient, device_id: int) -> DeviceConfigNames:
    """Never label selectors, zones or controls with another panel's metadata."""
    properties = await client.get_device_properties(device_id)
    if properties.device_id != device_id:
        return DeviceConfigNames.from_json_string(None)
    return properties.names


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


def valid_panel_code(code: object) -> bool:
    """Match the SDK's PIN format without converting away leading zeroes."""
    return isinstance(code, str) and code.isascii() and code.isdecimal()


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
        and (not data.get(CONF_DEVICE_SERIAL) or device.serial_no == data[CONF_DEVICE_SERIAL])
    )
