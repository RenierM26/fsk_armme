"""ArmME client construction and validation shared by setup and discovery."""

from collections.abc import Mapping
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from pyfskelec import DeviceSummary
from pyfskelec.async_client import AsyncArmMEClient

from .const import COMMUNICATOR_INTERVAL, CONF_DEVICE_ID, CONF_DEVICE_SERIAL


def create_client(hass: HomeAssistant) -> AsyncArmMEClient:
    """Borrow HA's connection pool; the client keeps tokens per entry."""
    return AsyncArmMEClient(
        async_get_clientsession(hass),
        communicator_interval=COMMUNICATOR_INTERVAL.total_seconds(),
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
