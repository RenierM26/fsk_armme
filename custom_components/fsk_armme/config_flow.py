"""Configure one ArmME panel per entry, retaining the v1 schema."""

from collections.abc import Mapping
from typing import Any

import probatio
from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig, TextSelectorType
from pyfskelec import ArmMEAuthError, ArmMERequestError, DeviceSummary

from .api import create_client, eligible, matches_entry, valid_panel_code
from .const import (
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_DEVICE_SERIAL,
    CONF_PANEL_CODE,
    CONF_PARTITION,
    CONF_SESSION_ENDED,
    CONF_SESSION_UNCONFIRMED,
    CONF_UPDATE_INTERVAL,
    DEFAULT_PARTITION,
    DEFAULT_UPDATE_INTERVAL,
    DOMAIN,
    MIN_UPDATE_INTERVAL,
)

_SECRET = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
_PARTITION = probatio.All(probatio.Coerce(int), probatio.Range(min=1))
_DEFAULT_SECONDS = int(DEFAULT_UPDATE_INTERVAL.total_seconds())


class ArmmeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Discover devices without opening the panel during a running entry's reconfiguration."""

    VERSION = 1
    _username = ""
    _password = ""
    _recovery_guard: object = None
    _devices: dict[str, DeviceSummary]

    async def _discover(self, username: str, password: str) -> str | None:
        """Check the account and keep only eligible devices, never a session."""
        client = create_client(self.hass)
        try:
            await client.login_password(username, password)
            devices = await client.list_devices()
        except ArmMEAuthError:
            return "invalid_auth"
        except ArmMERequestError:
            return "cannot_connect"
        self._devices = {str(d.device_id): d for d in devices if eligible(d)}
        return None

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        errors = {}
        if user_input is not None:
            self._username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            if error := await self._discover(self._username, password):
                errors["base"] = error
            elif not self._devices:
                errors["base"] = "no_devices"
            else:
                self._password = password
                return await self.async_step_device()

        return self.async_show_form(
            step_id="user",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_USERNAME, default=self._username): str,
                    probatio.Required(probatio.Secret(CONF_PASSWORD)): _SECRET,
                }
            ),
            errors=errors,
        )

    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Use the original serial-or-ID identity, even on legacy panels."""
        errors = {}
        choices = {
            key: device.name or device.serial_no or f"Device {key}"
            for key, device in self._devices.items()
        }
        selected = next(iter(choices))
        partition = DEFAULT_PARTITION
        if user_input is not None:
            selected = user_input[CONF_DEVICE_ID]
            partition = int(user_input.get(CONF_PARTITION, DEFAULT_PARTITION))
            device = self._devices.get(selected)
            if device is None:
                errors["base"] = "device_missing"
            elif not valid_panel_code(user_input[CONF_PANEL_CODE]):
                errors[CONF_PANEL_CODE] = "invalid_code"
            else:
                await self.async_set_unique_id(device.serial_no or str(device.device_id))
                self._abort_if_unique_id_configured()
                # A panel originally registered without a serial may now report one.
                if any(
                    int(entry.data[CONF_DEVICE_ID]) == device.device_id
                    for entry in self._async_current_entries()
                ):
                    return self.async_abort(reason="already_configured")
                return self.async_create_entry(
                    title=choices[selected],
                    data={
                        CONF_USERNAME: self._username,
                        CONF_PASSWORD: self._password,
                        CONF_PANEL_CODE: user_input[CONF_PANEL_CODE],
                        CONF_DEVICE_ID: device.device_id,
                        CONF_DEVICE_SERIAL: device.serial_no,
                        CONF_DEVICE_NAME: device.name,
                        CONF_PARTITION: partition,
                    },
                    options={CONF_PARTITION: partition, CONF_UPDATE_INTERVAL: _DEFAULT_SECONDS},
                )

        return self.async_show_form(
            step_id="device",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_DEVICE_ID, default=selected): probatio.In(choices),
                    probatio.Required(probatio.Secret(CONF_PANEL_CODE)): _SECRET,
                    probatio.Optional(CONF_PARTITION, default=partition): _PARTITION,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(self, entry_data: Mapping[str, Any]) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return await self._credentials(self._get_reauth_entry(), "reauth_confirm", user_input)

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        entry = self._get_reconfigure_entry()
        if guard := entry.data.get(CONF_SESSION_UNCONFIRMED):
            self._recovery_guard = guard
            return await self.async_step_confirm_session()
        return await self._credentials(entry, "reconfigure", user_input)

    async def async_step_confirm_session(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """A manual confirmation may shorten only the wait that the user saw."""
        entry = self._get_reconfigure_entry()
        if (
            not self._recovery_guard
            or entry.data.get(CONF_SESSION_UNCONFIRMED) != self._recovery_guard
        ):
            return self.async_abort(reason="session_changed")
        if user_input is not None and user_input.get(CONF_SESSION_ENDED) is True:
            data = dict(entry.data)
            data.pop(CONF_SESSION_UNCONFIRMED, None)
            return self.async_update_reload_and_abort(entry, data=data)
        return self.async_show_form(
            step_id="confirm_session",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_SESSION_ENDED, default=False): bool,
                }
            ),
            errors={CONF_SESSION_ENDED: "confirmation_required"} if user_input is not None else {},
        )

    async def _credentials(
        self, entry: ConfigEntry, step: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Do not prefill secrets or switch the existing entry to another panel."""
        errors = {}
        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            code = user_input[CONF_PANEL_CODE]
            if not valid_panel_code(code):
                errors[CONF_PANEL_CODE] = "invalid_code"
            elif error := await self._discover(entry.data[CONF_USERNAME], password):
                errors["base"] = error
            elif not any(matches_entry(d, entry.data) for d in self._devices.values()):
                errors["base"] = "device_missing"
            else:
                return self.async_update_reload_and_abort(
                    entry, data_updates={CONF_PASSWORD: password, CONF_PANEL_CODE: code}
                )

        return self.async_show_form(
            step_id=step,
            data_schema=probatio.Schema(
                {
                    probatio.Required(probatio.Secret(CONF_PASSWORD)): _SECRET,
                    probatio.Required(probatio.Secret(CONF_PANEL_CODE)): _SECRET,
                }
            ),
            errors=errors,
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> OptionsFlow:
        return ArmmeOptionsFlow()


class ArmmeOptionsFlow(OptionsFlowWithReload):
    """Use HA's single reload path when options actually change."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        entry = self.config_entry
        partition = entry.options.get(
            CONF_PARTITION, entry.data.get(CONF_PARTITION, DEFAULT_PARTITION)
        )
        seconds = entry.options.get(CONF_UPDATE_INTERVAL, _DEFAULT_SECONDS)
        errors = {}
        if user_input is not None:
            partition = int(user_input[CONF_PARTITION])
            seconds = int(user_input[CONF_UPDATE_INTERVAL])
            if seconds < MIN_UPDATE_INTERVAL.total_seconds():
                errors[CONF_UPDATE_INTERVAL] = "interval_too_short"
            elif (
                entry.state is ConfigEntryState.LOADED
                and (limit := entry.runtime_data.capability.partitions)
                and partition > limit
            ):
                errors[CONF_PARTITION] = "invalid_partition"
            else:
                return self.async_create_entry(
                    title="",
                    data={
                        **entry.options,
                        CONF_PARTITION: partition,
                        CONF_UPDATE_INTERVAL: seconds,
                    },
                )
        return self.async_show_form(
            step_id="init",
            data_schema=probatio.Schema(
                {
                    probatio.Required(CONF_PARTITION, default=partition): _PARTITION,
                    probatio.Required(CONF_UPDATE_INTERVAL, default=seconds): probatio.Coerce(int),
                }
            ),
            errors=errors,
        )
