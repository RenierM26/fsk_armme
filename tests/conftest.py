"""Run the real HA entry and the installed SDK against a loopback ArmME server."""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator
import json
from pathlib import Path
from typing import TypedDict

from aiohttp import web
from aiohttp.resolver import ThreadedResolver
from aiohttp.test_utils import TestServer
from pyfskelec import async_client
import pytest

from custom_components.fsk_armme.const import DOMAIN
from custom_components.fsk_armme.coordinator import ArmmeConfigEntry
from homeassistant import bootstrap, config_entries, loader
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, State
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
DISARMED: dict[str, int] = {
    "AwayArmed": False,
    "Alarmed": False,
    "StayArmed1": False,
    "StayArmed2": False,
    "SleepArmed": False,
    "AcFail": False,
}
USER = {"username": "test@example.invalid", "password": "example-password"}


class PanelInput(TypedDict):
    """Inputs submitted by the simulator's device step."""

    device_id: str
    panel_code: str
    partition: int


class ComReport(TypedDict, total=False):
    """Optional communicator telemetry returned by the simulator."""

    SystemVoltage: str
    VersionNumber: str
    Inputs: list[bool]
    Outputs: list[bool]


class PanelPost(TypedDict, total=False):
    """Fields recorded from the different SDK request bodies."""

    PanelCode: str
    SessionId: str
    Partition: int
    StayId: int
    ZoneId: int
    State: bool


PANEL: PanelInput = {"device_id": "42", "panel_code": "001234", "partition": 2}


class Panel:
    """State changes only after a simulated command, never on a GET."""

    def __init__(self) -> None:
        """Initialize simulated reports and request controls."""
        self.calls: Counter[str] = Counter()
        self.posts: list[tuple[str, PanelPost]] = []
        self.paths: list[str] = []
        self.fail: dict[str, tuple[int, object]] = {}
        self.devices = [dict(DEVICE)]
        self.capability = dict(CAPABILITY)
        self.partitions = [dict(DISARMED, Partition=1), dict(DISARMED, Partition=2)]
        self.assignments: dict[int, object] = {}
        self.arm_feedback: dict[str, int] = {}
        self.zones = [
            {"IsActive": True, "Bypassed": False, "ZoneId": 1},
            {"IsActive": False, "Bypassed": True, "ZoneId": 2},
        ]
        self.com: ComReport = {"SystemVoltage": "13.5 V", "VersionNumber": "1.2.3"}
        self.pause = ""
        self.started = asyncio.Event()
        self.resume = asyncio.Event()

    async def respond(self: Panel, request: web.Request) -> web.Response:
        """Serve only the API surface used by the integration."""
        path = request.path
        name = "Token" if path == "/Token" else path.split("/")[3]
        if name == "Wifi":
            name = path.split("/")[4]
        self.paths.append(path)
        self.calls[name] += 1
        if request.method == "POST" and name != "Token":
            payload: PanelPost = await request.json()
            self.posts.append((name, payload))
        if name == self.pause:
            self.started.set()
            await self.resume.wait()
        if name in self.fail:
            status, body = self.fail[name]
            return web.json_response(body, status=status)
        if name == "ZonePartitionStatus":
            assert request.method == "GET"
            number = int(path.split("/")[7])
            return web.json_response(self.assignments.get(number, []))
        if name == "PartitionStatus":
            number = int(path.split("/")[7])
            if not 1 <= number <= len(self.partitions):
                return web.json_response({"Succeeded": False}, status=404)
            return web.json_response(self.partitions[number - 1])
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
            part.update(self.arm_feedback)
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
async def panel(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Panel]:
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
def config_dir(tmp_path: Path) -> Path:
    """Expose the checkout to Core in a temporary configuration directory."""
    (tmp_path / "custom_components").symlink_to(
        Path(__file__).resolve().parents[1] / "custom_components"
    )
    return tmp_path


@pytest.fixture
async def hass(
    config_dir: Path, panel: Panel, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[HomeAssistant]:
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
async def entry(hass: HomeAssistant) -> ArmmeConfigEntry:
    """Enroll a writable legacy entry with explicit zone controls for command tests."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}, data=USER
    )
    assert result["step_id"] == "device", result
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], dict(PANEL, control_policy="legacy", allow_zone_bypass=True)
    )
    assert result["type"] is FlowResultType.CREATE_ENTRY
    await hass.async_block_till_done()
    entry: ArmmeConfigEntry = result["result"]
    assert entry.state is config_entries.ConfigEntryState.LOADED
    return entry


def require_state(hass: HomeAssistant, entity_id: str | None) -> State:
    """Require both a registered entity ID and a published state."""
    assert entity_id is not None
    state = hass.states.get(entity_id)
    assert state is not None, entity_id
    return state


def assert_entry_state(entry: ArmmeConfigEntry, expected: ConfigEntryState) -> None:
    """Check the current state afresh across asynchronous entry transitions."""
    assert entry.state is expected
