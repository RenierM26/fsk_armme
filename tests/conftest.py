"""Run the real HA entry and the installed SDK against a loopback ArmME server."""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
import json
from pathlib import Path

from aiohttp import web
from aiohttp.resolver import ThreadedResolver
from aiohttp.test_utils import TestServer
from pyfskelec import async_client
import pytest

from custom_components.fsk_armme.const import DOMAIN
from homeassistant import bootstrap, config_entries, loader
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import aiohttp_client

DEVICE = {
    "DeviceId": 42,
    "DeviceTypeId": 7,
    "Enabled": True,
    "IsRest": True,
    "Name": "Test panel",
    "SerialNo": "TEST-42",
    "DeviceTypeName": "Model",
    "PartitionAccess": [{"Partition": 1}, {"Partition": 2}],
}
CAPABILITY = {
    "DeviceTypeId": 7,
    "Partitions": 2,
    "Zones": 2,
    "StayArms": 2,
    "AwayArm": True,
    "StayArm": True,
    "SleepArm": True,
    "Disarm": True,
    "ZoneStatus": True,
    "ZoneBypass": True,
    "PartitionAllStatus": True,
}
DISARMED = {
    "AwayArmed": False,
    "Alarmed": False,
    "StayArmed1": False,
    "StayArmed2": False,
    "SleepArmed": False,
    "AcFail": False,
}
USER = {"username": "test@example.invalid", "password": "example-password"}
PANEL = {"device_id": "42", "panel_code": "001234", "partition": 2}


class Panel:
    """State changes only after a simulated command, never on a GET."""

    def __init__(self) -> None:
        """Initialize simulated reports and request controls."""
        self.calls = Counter()
        self.posts = []
        self.paths = []
        self.fail = {}
        self.devices = [dict(DEVICE)]
        self.capability = dict(CAPABILITY)
        self.partitions = [dict(DISARMED, Partition=1), dict(DISARMED, Partition=2)]
        self.zones = [
            {"IsActive": True, "Bypassed": False, "ZoneId": 1},
            {"IsActive": False, "Bypassed": True, "ZoneId": 2},
        ]
        self.com = {"SystemVoltage": "13.5 V", "VersionNumber": "1.2.3"}
        self.pause = ""
        self.started = asyncio.Event()
        self.resume = asyncio.Event()

    async def respond(self, request: web.Request) -> web.Response:
        """Serve only the API surface used by the integration."""
        path = request.path
        name = "Token" if path == "/Token" else path.split("/")[3]
        self.paths.append(path)
        self.calls[name] += 1
        if request.method == "POST" and name != "Token":
            payload = await request.json()
            self.posts.append((name, payload))
        if name == self.pause:
            self.started.set()
            await self.resume.wait()
        if name in self.fail:
            status, body = self.fail[name]
            return web.json_response(body, status=status)
        if name in ("AwayArm", "SleepArm", "StayArm", "Disarm"):
            number = payload["Partition"]
            part = dict(DISARMED, Partition=number)
            if name != "Disarm":
                part[
                    {
                        "AwayArm": "AwayArmed",
                        "SleepArm": "SleepArmed",
                        "StayArm": "StayArmed1",
                    }[name]
                ] = True
            self.partitions[number - 1] = part
            return web.json_response({"Succeeded": True})
        if name == "ZoneBypass":
            self.zones[payload["ZoneId"] - 1]["Bypassed"] = payload["State"]
            return web.json_response({"Succeeded": True})
        return web.json_response(
            {
                "Token": {"access_token": "test-only", "refresh_token": "test-refresh"},
                "list": self.devices,
                "GetDeviceProperties": {
                    "DeviceId": 42,
                    "DeviceConfig": json.dumps(
                        {
                            "PartitionNames": {"1": "House", "2": "Garage"},
                            "ZoneNames": {"1": "Front door", "2": "Gate"},
                        }
                    ),
                },
                "GetDeviceCapability": self.capability,
                "Open": {"Succeeded": True, "SS1": 70, "SS2": 0},
                "Close": {"Succeeded": True},
                "ComStatus": self.com,
                "PartitionStatusAll": self.partitions,
                "ZoneStatus": self.zones,
            }[name]
        )


@pytest.fixture
async def panel(monkeypatch) -> AsyncIterator[Panel]:
    """The SDK only contacts this temporary local server."""
    panel = Panel()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", panel.respond)
    async with TestServer(app) as server:
        monkeypatch.setattr(
            async_client, "DEFAULT_BASE_URL", str(server.make_url("/")).rstrip("/")
        )
        yield panel


@pytest.fixture
def config_dir(tmp_path):
    (tmp_path / "custom_components").symlink_to(
        Path(__file__).resolve().parents[1] / "custom_components"
    )
    return tmp_path


@pytest.fixture
async def hass(config_dir, panel, monkeypatch) -> AsyncIterator[HomeAssistant]:
    """Load a fresh registry and settings directory without installing dependencies."""
    hass = HomeAssistant(str(config_dir))
    hass.config.skip_pip = True
    loader.async_setup(hass)
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    await bootstrap.async_load_base_functionality(hass)
    # No mDNS or HTTP server setup is needed to reach a loopback IP.
    monkeypatch.setattr(
        aiohttp_client, "_async_get_or_create_resolver", lambda hass: ThreadedResolver()
    )
    await hass.async_start()
    try:
        yield hass
    finally:
        panel.resume.set()
        for entry in hass.config_entries.async_entries(DOMAIN):
            if entry.state is config_entries.ConfigEntryState.LOADED:
                await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        await hass.async_stop(force=True)


@pytest.fixture
async def entry(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}, data=USER
    )
    assert result["step_id"] == "device", result
    result = await hass.config_entries.flow.async_configure(result["flow_id"], PANEL)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    return entry
