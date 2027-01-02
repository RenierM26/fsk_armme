"""Configure one ArmME panel per entry, retaining the v1 schema."""

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import probatio
from pyfskelec import (
    ArmMEAuthError,
    ArmMERequestError,
    DeviceCapability,
    DeviceSummary,
    PanelIdentityError,
    valid_panel_code,
)
from pyfskelec.async_client import AsyncArmMEClient
from pyfskelec.models import DeviceConfigNames
from pyfskelec.mqtt import armme_mqtt_serial, resolve_armme_mqtt_device

from homeassistant.config_entries import (
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
    OptionsFlowWithReload,
)
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    SelectOptionDict,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .api import (
    async_bind_serial,
    async_get_panel_metadata,
    automatic_inventory,
    configured_partition,
    create_client,
    matches_entry,
    partition_number,
    whole_number,
)
from .auth import form_data, refresh_data
from .const import (
    COMMUNICATOR_INTERVAL,
    CONF_ALLOW_ZONE_BYPASS,
    CONF_AUTOMATIC,
    CONF_COM_INTERVAL,
    CONF_DEVICE_ID,
    CONF_DEVICE_NAME,
    CONF_DEVICE_SERIAL,
    CONF_EXTRA_PARTITIONS,
    CONF_MQTT,
    CONF_MQTT_BLOCK,
    CONF_MQTT_LISTENER,
    CONF_MQTT_LISTENER_FILTER,
    CONF_MQTT_LISTENER_REQUEST_SETTINGS,
    CONF_MQTT_LISTENER_TOPICS,
    CONF_MQTT_PREVIEW,
    CONF_MQTT_REPORTS,
    CONF_OPEN_REJECTED,
    CONF_PANEL_CODE,
    CONF_PARTITION,
    CONF_PENDING_ASSIGNMENT,
    CONF_POLICY,
    CONF_READ_ONLY,
    CONF_REVIEWED_SESSION_ID,
    CONF_SESSION_ENDED,
    CONF_SESSION_TIMEOUT,
    CONF_SESSION_UNCONFIRMED,
    CONF_SIM_SUFFIX,
    CONF_STAY_ONLY,
    CONF_UPDATE_INTERVAL,
    CONF_WIFI,
    DEFAULT_PARTITION,
    DOMAIN,
    MIN_UPDATE_INTERVAL,
    POLICIES,
    SESSION_TIMEOUT_30S,
    WIFI_MODES,
)
from .coordinator import ArmmeConfigEntry
from .mqtt import needs_https_restore
from .mqtt_trace import DIAGNOSTIC_TOPICS
from .session_recovery import require_credentials, timeout_seconds

_REPORTS = SelectSelector(
    SelectSelectorConfig(
        options=["updates", *(name.lower() for name in DIAGNOSTIC_TOPICS)],
        multiple=True,
        mode=SelectSelectorMode.DROPDOWN,
        translation_key=CONF_MQTT_REPORTS,
    )
)
_SECRET = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
_DEFAULT_COM = int(COMMUNICATOR_INTERVAL.total_seconds())
# Fall back to a validated number rather than building an unbounded list.
_MAX_CHOICES = 256
# Even an empty or malformed stored marker requires explicit confirmation.
_NO_SESSION = object()


class _ControlSelector(SelectSelector):
    """Accept old boolean requests, but never expose a profile setting in the UI."""

    def __call__(self, data: object) -> str:
        if isinstance(data, bool):
            return "restricted" if data else "legacy"
        return str(super().__call__(data))


class _ManualSchema(probatio.Schema):
    """Keep legacy submissions valid without advertising a per-profile field."""

    def __call__(self, data: Any, **kwargs: Any) -> Any:
        if (
            isinstance(data, dict)
            and CONF_STAY_ONLY in data
            and CONF_POLICY not in data
        ):
            data = data.copy()
            data[CONF_POLICY] = data.pop(CONF_STAY_ONLY)
        return super().__call__(data, **kwargs)


class _OptionsSchema(probatio.Schema):
    """Accept old client submissions without advertising a polling setting."""

    def __call__(self, data: Any, **kwargs: Any) -> Any:
        if not isinstance(data, dict) or CONF_UPDATE_INTERVAL not in data:
            return super().__call__(data, **kwargs)
        current = data.copy()
        interval = current.pop(CONF_UPDATE_INTERVAL)
        # Pass only this retired field to the existing range checks. Core
        # must still validate every other field and reject unknown keys.
        validated = super().__call__(current, **kwargs)
        validated[CONF_UPDATE_INTERVAL] = interval
        return validated


class _ManualOptionsSchema(_ManualSchema, _OptionsSchema):
    """Manual options also accept legacy Stay-only clients."""


def _listener_off(entry: ArmmeConfigEntry) -> dict[str, Any]:
    """Never forward replacement HTTPS credentials to a second connection."""
    options = dict(entry.options)
    if CONF_MQTT_LISTENER in options:
        options[CONF_MQTT_LISTENER] = "off"
    options.pop(CONF_MQTT_LISTENER_TOPICS, None)
    options.pop(CONF_MQTT_LISTENER_FILTER, None)
    options.pop(CONF_MQTT_LISTENER_REQUEST_SETTINGS, None)
    return options


def _policy_field(policy: str) -> probatio.Required:
    if policy not in POLICIES and policy not in ("legacy", "restricted"):
        policy = "monitor"
    return probatio.Required(
        CONF_POLICY, default="legacy" if policy == "restricted" else policy
    )


def _policy_selector(*, legacy: bool) -> SelectSelector:
    options = list(POLICIES)
    if legacy:
        options.append("legacy")
    config = SelectSelectorConfig(
        options=options, mode=SelectSelectorMode.DROPDOWN, translation_key=CONF_POLICY
    )
    return _ControlSelector(config) if legacy else SelectSelector(config)


def _policy_options(
    policy: str, read_only: bool, stay_only: bool, *, allow_bypass: bool = False
) -> dict[str, Any]:
    """Never infer bypass consent from a policy or retain it under a narrower one."""
    return {
        CONF_ALLOW_ZONE_BYPASS: allow_bypass is True
        and not read_only
        and (policy == "full" or (policy == "legacy" and not stay_only)),
        CONF_POLICY: "legacy" if policy == "restricted" else policy,
        CONF_READ_ONLY: read_only or policy == "monitor",
        CONF_STAY_ONLY: policy == "restricted" or (policy == "legacy" and stay_only),
    }


def _device_label(device: DeviceSummary) -> str:
    """Identify the destination without adding its serial to the entry title."""
    transport = "MQTT" if device.is_rest is False else "HTTPS"
    name = device.name or "ArmME"
    if device.is_rest is True:
        # Device list metadata only: never open each panel to identify it.
        for model in (device.panel_type_name, device.device_type_name):
            if isinstance(model, str) and model.strip().casefold() not in ("", "none"):
                if model.strip().casefold() != name.strip().casefold():
                    name = f"{name} · {model.strip()}"
                break
    return f"{name} ({transport} · ID {device.device_id})"


def _partition_choices(count: int, names: Mapping[str, str]) -> list[SelectOptionDict]:
    if not 0 < count <= _MAX_CHOICES:
        return []
    return [
        SelectOptionDict(
            value=str(n),
            label=f"{n} — {label}" if (label := names.get(str(n))) else str(n),
        )
        for n in range(1, count + 1)
    ]


@dataclass(frozen=True, slots=True)
class _Targets:
    """A consistent set of names, capacity and access for one account lookup."""

    device: DeviceSummary
    capability: DeviceCapability
    names: DeviceConfigNames

    @property
    def limit(self) -> int:
        """Return the current partition capacity, or zero if unknown."""
        return self.capability.partitions

    @property
    def supports_automatic(self) -> bool:
        """Use the same discovery requirements as the coordinator."""
        return automatic_inventory(self.device, self.capability, self.names) is not None

    @property
    def choices(self) -> list[SelectOptionDict]:
        """Return the labels for this capacity, or the numeric fallback."""
        return _partition_choices(self.limit, self.names.partition_names or {})

    def permits(self, number: int) -> bool:
        """Never infer a writable assignment from a dropdown choice."""
        return (
            not self.limit or number <= self.limit
        ) and self.device.has_partition_access(number)


async def _async_targets(
    client: AsyncArmMEClient, device_id: int, *, initial_partition: int | None = None
) -> _Targets:
    """Read the current account scope and limits without sending a panel code."""
    device = await client.get_device_by_id(device_id)
    if device is None or not device.https_eligible:
        raise PanelIdentityError("Panel no longer available")
    # A properties outage must never mask a known denial or capacity change.
    if initial_partition is not None and not device.has_partition_access(
        initial_partition
    ):
        raise PanelIdentityError("Partition not assigned")
    capability = await client.get_device_capability(device_id)
    if (
        initial_partition is not None
        and capability.partitions
        and initial_partition > capability.partitions
    ):
        raise PanelIdentityError("Partition no longer available")
    if not capability.matches_device(device):
        raise ArmMERequestError("Unexpected device type")
    device, names = await async_get_panel_metadata(
        client, device, verify_id=True, numeric_fallback=initial_partition is not None
    )
    return _Targets(device, capability, names)


def _labels(choices: list[SelectOptionDict]) -> dict[int, str]:
    return {int(o["value"]): o["label"] for o in choices}


class _PartitionSelector(SelectSelector):
    """Accept integer submissions too; the flow validates bounds with inline errors."""

    def __call__(self, data: object) -> str:
        return str(data)


def _partition_field(
    choices: list[SelectOptionDict],
) -> probatio.Coerce[str] | _PartitionSelector:
    if not choices:
        return probatio.Coerce(str)
    return _PartitionSelector(
        SelectSelectorConfig(options=choices, mode=SelectSelectorMode.DROPDOWN)
    )


class ArmmeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Discover devices without opening the panel during a running entry's reconfiguration."""

    VERSION = 1
    _username = ""
    _password = ""
    _recovery_guard: object = _NO_SESSION
    _rejected_guard: object = None
    _devices: dict[str, DeviceSummary]
    _client: AsyncArmMEClient
    _device_id: str
    _limit = 0
    _choices: list[SelectOptionDict]
    _metadata_pending = False
    _automatic = False
    _bypass_retry_target: tuple[str, int] | None = None
    _mqtt_data: Mapping[str, Any] | None = None
    _mqtt_options: Mapping[str, Any] | None = None
    _preview_options: Mapping[str, Any] | None = None
    _preview_data: Mapping[str, Any] | None = None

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
        self._client = client
        self._devices = {
            str(d.device_id): d
            for d in devices
            if d.https_eligible
            or resolve_armme_mqtt_device(devices, d.device_id, d.serial_no) is not None
        }
        return None

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in and discover panels available to the account."""
        errors = {}
        if user_input is not None:
            self._automatic = user_input.get(CONF_AUTOMATIC, False)
            self._username = user_input[CONF_USERNAME]
            password = user_input[CONF_PASSWORD]
            if error := await self._discover(self._username, password):
                errors["base"] = error
            elif not self._devices:
                errors["base"] = "no_devices"
            else:
                self._password = password
                if len(self._devices) > 1:
                    return await self.async_step_select_panel()
                return await self._prepare_device(next(iter(self._devices)))

        return self.async_show_form(
            step_id="user",
            data_schema=self._user_schema(),
            errors=errors,
        )

    def _user_schema(self) -> probatio.Schema:
        return probatio.Schema(
            {
                probatio.Required(CONF_USERNAME, default=self._username): str,
                probatio.Required(probatio.Secret(CONF_PASSWORD)): _SECRET,
                # Suggest discovery in the UI, without changing clients that
                # submit the older credentials-only step.
                probatio.Optional(
                    CONF_AUTOMATIC, description={"suggested_value": True}
                ): bool,
            }
        )

    async def async_step_select_panel(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Resolve the panel before building its partition list."""
        if user_input is not None:
            return await self._prepare_device(user_input[CONF_DEVICE_ID])
        devices = {key: _device_label(device) for key, device in self._devices.items()}
        return self.async_show_form(
            step_id="select_panel",
            data_schema=probatio.Schema(
                {probatio.Required(CONF_DEVICE_ID): probatio.In(devices)}
            ),
        )

    async def _prepare_device(self, device_id: str) -> ConfigFlowResult:
        """Fetch metadata only, without sending a PIN or opening a session."""
        self._device_id = device_id
        device = self._devices[device_id]
        if device.is_rest is False:
            return await self.async_step_mqtt_device()
        names: dict[str, str] = {}
        self._limit = 0
        self._metadata_pending = False
        try:
            cap = await self._client.get_device_capability(device.device_id)
            if not cap.matches_device(device):
                self._metadata_pending = True
            elif cap.partitions > 0:
                self._limit = cap.partitions
                device, labels = await async_get_panel_metadata(self._client, device)
                self._devices[device_id] = device
                names = labels.partition_names or {}
        except ArmMEAuthError:
            return self.async_show_form(
                step_id="user",
                data_schema=self._user_schema(),
                errors={"base": "invalid_auth"},
            )
        except PanelIdentityError:
            # Do not display any metadata from a contradictory serial.
            names = {}
        except ArmMERequestError:
            self._metadata_pending = True
        self._choices = _partition_choices(self._limit, names)
        if self._automatic:
            self._choices = [
                o for o in self._choices if device.has_partition_access(int(o["value"]))
            ]
        return await self.async_step_device()

    async def async_step_mqtt_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm read-only push; a blank code selects communicator-only mode."""
        device = self._devices[self._device_id]
        title = device.name or f"Device {device.device_id}"
        errors = {}
        if user_input is not None:
            code = user_input.get(CONF_PANEL_CODE)
            if code and not valid_panel_code(code):
                errors[CONF_PANEL_CODE] = "invalid_code"
            else:
                await self.async_set_unique_id(device.serial_no)
                self._abort_if_unique_id_configured()
                if any(
                    int(entry.data[CONF_DEVICE_ID]) == device.device_id
                    or str(entry.data.get(CONF_DEVICE_SERIAL, "")).lstrip("0")
                    == armme_mqtt_serial(device)
                    for entry in self._async_current_entries()
                ):
                    return self.async_abort(reason="already_configured")
                return self.async_create_entry(
                    title=title,
                    data={
                        CONF_MQTT: True,
                        CONF_DEVICE_ID: device.device_id,
                        CONF_DEVICE_SERIAL: device.serial_no,
                        CONF_DEVICE_NAME: device.name,
                        CONF_USERNAME: self._username,
                        CONF_PASSWORD: self._password,
                        **refresh_data(self._client),
                        **({CONF_PANEL_CODE: code} if code else {}),
                    },
                    options={
                        CONF_SIM_SUFFIX: user_input[CONF_SIM_SUFFIX],
                        CONF_MQTT_REPORTS: user_input.get(CONF_MQTT_REPORTS, []),
                    },
                )
        return self.async_show_form(
            step_id="mqtt_device",
            description_placeholders={"device": _device_label(device)},
            data_schema=probatio.Schema(
                {
                    probatio.Optional(probatio.Secret(CONF_PANEL_CODE)): _SECRET,
                    probatio.Required(CONF_SIM_SUFFIX, default=False): bool,
                    probatio.Optional(CONF_MQTT_REPORTS): _REPORTS,
                }
            ),
            errors=errors,
        )

    async def _async_validate_initial(
        self, device: DeviceSummary, target: int
    ) -> str | None:
        """Confirm the selected partition without adopting a replacement panel."""
        try:
            fresh = await _async_targets(
                self._client, device.device_id, initial_partition=target
            )
        except ArmMEAuthError:
            return "invalid_auth"
        except PanelIdentityError:
            return "cannot_verify_partition"
        except ArmMERequestError:
            # Keep Core's existing retry path for a setup that began with
            # unavailable metadata. Never degrade a previously verified choice.
            if (
                not self._automatic
                and self._metadata_pending
                and device.has_partition_access(target)
            ):
                return None
            return "cannot_verify_partition"
        if self._automatic and not fresh.supports_automatic:
            return "automatic_unavailable"
        if (
            fresh.names.invalid_fields
            or fresh.device.device_type_id != device.device_type_id
            or (self._limit and not fresh.limit)
        ):
            return "cannot_verify_partition"
        choices = fresh.choices
        if self._automatic:
            choices = [o for o in choices if fresh.permits(int(o["value"]))]
        changed = _labels(choices).get(target) != _labels(self._choices).get(target)
        if device.serial_no and device.serial_no != fresh.device.serial_no:
            # Never show another serial's labels or adopt its identity. Preserve
            # the original binding for Core's setup error if the choice is unchanged.
            return "cannot_verify_partition" if changed or self._automatic else None
        self._devices[self._device_id] = fresh.device
        self._limit = fresh.limit
        self._choices = choices
        self._metadata_pending = False
        if changed:
            return "partition_names_changed"
        return None

    async def async_step_device(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate the target and retain the serial-or-ID identity of existing panels."""
        errors = {}
        selected = self._device_id
        device = self._devices[selected]
        title = device.name or device.serial_no or f"Device {selected}"
        partition = next(
            (
                int(o["value"])
                for o in self._choices
                if device.has_partition_access(int(o["value"]))
            ),
            DEFAULT_PARTITION,
        )
        read_only = False
        policy = "monitor"
        retry_target = self._bypass_retry_target
        self._bypass_retry_target = None
        if user_input is not None:
            # Only an explicit opt-out on the retry form switches to manual.
            self._automatic = user_input.get(CONF_AUTOMATIC, self._automatic)
            target = partition_number(user_input[CONF_PARTITION], self._limit)
            read_only = user_input.get(CONF_READ_ONLY, False)
            policy = user_input[CONF_POLICY]
            controls = _policy_options(
                policy,
                read_only,
                False,
                allow_bypass=user_input[CONF_ALLOW_ZONE_BYPASS],
            )
            if user_input[CONF_DEVICE_ID] != selected:
                errors["base"] = "device_missing"
            elif target is None:
                errors[CONF_PARTITION] = "invalid_partition"
            elif (
                retry_target is not None
                and retry_target != (selected, target)
                and controls[CONF_ALLOW_ZONE_BYPASS]
            ):
                # A checked default from a code retry belongs to the old target.
                partition = target
                errors[CONF_ALLOW_ZONE_BYPASS] = "confirm_zone_bypass"
            elif not valid_panel_code(user_input[CONF_PANEL_CODE]):
                partition = target
                errors[CONF_PANEL_CODE] = "invalid_code"
                if controls[CONF_ALLOW_ZONE_BYPASS]:
                    self._bypass_retry_target = (selected, target)
            elif error := await self._async_validate_initial(device, target):
                if error == "automatic_unavailable":
                    partition = target
                errors["base"] = error
            else:
                partition = target
                await self.async_set_unique_id(
                    device.serial_no or str(device.device_id)
                )
                self._abort_if_unique_id_configured()
                # A panel originally registered without a serial may now report one.
                if any(
                    int(entry.data[CONF_DEVICE_ID]) == device.device_id
                    for entry in self._async_current_entries()
                ):
                    return self.async_abort(reason="already_configured")
                data = {
                    CONF_USERNAME: self._username,
                    CONF_PASSWORD: self._password,
                    **refresh_data(self._client),
                    CONF_PANEL_CODE: user_input[CONF_PANEL_CODE],
                    CONF_DEVICE_ID: device.device_id,
                    CONF_DEVICE_SERIAL: self._devices[selected].serial_no,
                    CONF_DEVICE_NAME: device.name,
                    CONF_PARTITION: partition,
                    # Even verified metadata can go stale before the first
                    # successful panel read, including during Core retries.
                    CONF_PENDING_ASSIGNMENT: True,
                }
                return self.async_create_entry(
                    title=title,
                    data=data,
                    options={
                        CONF_PARTITION: partition,
                        CONF_AUTOMATIC: self._automatic,
                        **controls,
                    },
                )

        return self.async_show_form(
            step_id="device",
            data_schema=(probatio.Schema if self._automatic else _ManualSchema)(
                {
                    probatio.Required(CONF_DEVICE_ID, default=selected): probatio.In(
                        {selected: _device_label(device)}
                    ),
                    probatio.Required(probatio.Secret(CONF_PANEL_CODE)): _SECRET,
                    probatio.Required(
                        CONF_PARTITION, default=str(partition)
                    ): _partition_field(self._choices),
                    **(
                        {probatio.Required(CONF_AUTOMATIC, default=True): bool}
                        if errors.get("base") == "automatic_unavailable"
                        else {}
                    ),
                    **(
                        {}
                        if self._automatic
                        else {
                            probatio.Required(CONF_READ_ONLY, default=read_only): bool
                        }
                    ),
                    _policy_field(policy): _policy_selector(legacy=not self._automatic),
                    probatio.Required(
                        CONF_ALLOW_ZONE_BYPASS,
                        default=self._bypass_retry_target is not None,
                    ): bool,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Start reauthentication for this entry."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Verify the new credentials against the existing panel."""
        return await self._credentials(
            self._get_reauth_entry(), "reauth_confirm", user_input
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Update credentials without changing the configured panel."""
        entry = self._get_reconfigure_entry()
        if user_input is None:
            self._recovery_guard = entry.data.get(CONF_SESSION_UNCONFIRMED, _NO_SESSION)
            self._rejected_guard = entry.data.get(CONF_OPEN_REJECTED)
            if needs_https_restore(entry):
                self._preview_data = entry.data
                self._preview_options = entry.options
                return await self._credentials(entry, "reconfigure", user_input)
            if self._recovery_guard is not _NO_SESSION and not require_credentials(
                entry
            ):
                return await self.async_step_confirm_session()
        return await self._credentials(entry, "reconfigure", user_input)

    @callback
    def _reconfigure(
        self, entry: ArmmeConfigEntry, updates: Mapping[str, str | float | None]
    ) -> ConfigFlowResult:
        """Apply credentials and confirmation together, never to a newer incident."""
        if (
            entry.data.get(CONF_SESSION_UNCONFIRMED, _NO_SESSION)
            != self._recovery_guard
            or entry.data.get(CONF_OPEN_REJECTED) != self._rejected_guard
        ):
            return self.async_abort(reason="session_changed")
        data = {**entry.data, **updates}
        data.pop(CONF_SESSION_UNCONFIRMED, None)
        data.pop(CONF_REVIEWED_SESSION_ID, None)
        data.pop(CONF_OPEN_REJECTED, None)
        if self._preview_options is not None:
            if (
                entry.data is not self._preview_data
                or entry.options is not self._preview_options
                or CONF_PANEL_CODE not in updates
            ):
                return self.async_abort(reason="session_changed")
            data.pop(CONF_MQTT_BLOCK, None)
            options = _listener_off(entry)
            for key in (
                CONF_MQTT_PREVIEW,
                "mqtt_panel",
                "mqtt_events",
                CONF_SIM_SUFFIX,
            ):
                options.pop(key, None)
            options.update(_policy_options("monitor", True, False))
            return self.async_update_reload_and_abort(entry, data=data, options=options)
        if needs_https_restore(entry):
            return self.async_abort(reason="session_changed")
        return self.async_update_reload_and_abort(
            entry, data=data, options=_listener_off(entry)
        )

    async def async_step_confirm_session(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow an optional code change for a recent failure without a rejection."""
        entry = self._get_reconfigure_entry()
        if self._recovery_guard is _NO_SESSION or require_credentials(entry):
            return self.async_abort(reason="session_changed")
        errors = {}
        if user_input is not None:
            code = user_input.get(CONF_PANEL_CODE)
            if user_input.get(CONF_SESSION_ENDED) is not True:
                errors[CONF_SESSION_ENDED] = "confirmation_required"
            elif code and not valid_panel_code(code):
                errors[CONF_PANEL_CODE] = "invalid_code"
            else:
                return self._reconfigure(entry, {CONF_PANEL_CODE: code} if code else {})
        return self.async_show_form(
            step_id="confirm_session",
            data_schema=probatio.Schema(
                {
                    probatio.Optional(probatio.Secret(CONF_PANEL_CODE)): _SECRET,
                    probatio.Required(CONF_SESSION_ENDED, default=False): bool,
                }
            ),
            errors=errors,
        )

    async def _async_validate_credentials(
        self, entry: ArmmeConfigEntry, password: str
    ) -> str | None:
        """Distinguish missing panels from credential or service failures."""
        if error := await self._discover(entry.data[CONF_USERNAME], password):
            return error
        key = str(entry.data[CONF_DEVICE_ID])
        device = self._devices.get(key)
        if device is None or not device.https_eligible:
            return "device_missing"
        try:
            device, _ = await async_get_panel_metadata(self._client, device)
        except PanelIdentityError:
            return "device_missing"
        except ArmMEAuthError:
            return "invalid_auth"
        except ArmMERequestError:
            return "cannot_connect"
        if not matches_entry(device, entry):
            return "device_missing"
        self._devices[key] = device
        return None

    async def _mqtt_credentials(
        self, entry: ArmmeConfigEntry, step: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Never use HTTPS panel validation for broker credentials or resend an old PIN."""
        if user_input is None:
            self._mqtt_data = form_data(entry.data)
            self._mqtt_options = entry.options
        elif (
            form_data(entry.data) != self._mqtt_data
            or entry.options is not self._mqtt_options
        ):
            return self.async_abort(reason="session_changed")
        errors = {}
        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            code = user_input.get(CONF_PANEL_CODE)
            if code and not valid_panel_code(code):
                errors[CONF_PANEL_CODE] = "invalid_code"
            elif error := await self._discover(entry.data[CONF_USERNAME], password):
                errors["base"] = error
            elif (
                form_data(entry.data) != self._mqtt_data
                or entry.options is not self._mqtt_options
            ):
                return self.async_abort(reason="session_changed")
            else:
                device = self._devices.get(str(entry.data[CONF_DEVICE_ID]))
                if (
                    device is None
                    or armme_mqtt_serial(device) is None
                    or device.serial_no != entry.data[CONF_DEVICE_SERIAL]
                ):
                    errors["base"] = "device_missing"
                else:
                    data = {
                        **entry.data,
                        CONF_PASSWORD: password,
                        **refresh_data(self._client),
                    }
                    data.pop(CONF_MQTT_BLOCK, None)
                    data.pop(CONF_PANEL_CODE, None)
                    if code:
                        data[CONF_PANEL_CODE] = code
                    options = dict(entry.options)
                    if step == "reconfigure":
                        options[CONF_MQTT_REPORTS] = user_input.get(
                            CONF_MQTT_REPORTS, []
                        )
                    return self.async_update_reload_and_abort(
                        entry,
                        data=data,
                        options=options,
                        reload_even_if_entry_is_unchanged=True,
                    )
        return self.async_show_form(
            step_id=step,
            data_schema=probatio.Schema(
                {
                    probatio.Required(probatio.Secret(CONF_PASSWORD)): _SECRET,
                    probatio.Optional(probatio.Secret(CONF_PANEL_CODE)): _SECRET,
                    **(
                        {
                            probatio.Optional(
                                CONF_MQTT_REPORTS,
                                default=list(entry.options.get(CONF_MQTT_REPORTS, [])),
                            ): _REPORTS
                        }
                        if step == "reconfigure"
                        else {}
                    ),
                }
            ),
            errors=errors,
        )

    async def _credentials(
        self, entry: ArmmeConfigEntry, step: str, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Do not prefill secrets or switch the existing entry to another panel."""
        if entry.data.get(CONF_MQTT) is True:
            return await self._mqtt_credentials(entry, step, user_input)
        preview = self._preview_options is not None
        if preview != needs_https_restore(entry):
            return self.async_abort(reason="session_changed")
        errors = {}
        fields: dict[probatio.Required, TextSelector | type[bool]] = {
            probatio.Required(probatio.Secret(CONF_PASSWORD)): _SECRET,
            probatio.Required(probatio.Secret(CONF_PANEL_CODE)): _SECRET,
        }
        confirm = preview or self._recovery_guard is not _NO_SESSION
        if confirm:
            fields[probatio.Required(CONF_SESSION_ENDED, default=False)] = bool
        if user_input is not None:
            password = user_input[CONF_PASSWORD]
            code = user_input[CONF_PANEL_CODE]
            if confirm and user_input.get(CONF_SESSION_ENDED) is not True:
                errors[CONF_SESSION_ENDED] = "confirmation_required"
            elif not valid_panel_code(code):
                errors[CONF_PANEL_CODE] = "invalid_code"
            elif error := await self._async_validate_credentials(entry, password):
                errors["base"] = error
            elif preview != needs_https_restore(entry):
                return self.async_abort(reason="session_changed")
            else:
                device = self._devices[str(entry.data[CONF_DEVICE_ID])]
                updates = {
                    **refresh_data(self._client),
                    CONF_PASSWORD: password,
                    CONF_PANEL_CODE: code,
                    CONF_DEVICE_SERIAL: device.serial_no,
                }
                if step == "reconfigure":
                    return self._reconfigure(entry, updates)
                # Reauthentication alone never confirms an uncertain session.
                return self.async_update_reload_and_abort(
                    entry, data_updates=updates, options=_listener_off(entry)
                )

        return self.async_show_form(
            step_id=step, data_schema=probatio.Schema(fields), errors=errors
        )

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ArmmeConfigEntry) -> OptionsFlow:
        """Return the options flow for an existing panel."""
        return ArmmeOptionsFlow()


class ArmmeOptionsFlow(OptionsFlowWithReload):
    """Use HA's single reload path when options actually change."""

    _original_options: Mapping[str, Any] | None = None
    _original_data: Mapping[str, Any] | None = None
    _displayed_labels: dict[int, str]
    _refreshed: tuple[DeviceConfigNames | None, _Targets] | None = None

    async def async_step_init_mqtt(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Apply only MQTT-specific options to an unchanged entry."""
        return await self.async_step_init(user_input)

    def _selection_changed(
        self, selected: set[int], choices: list[SelectOptionDict]
    ) -> bool:
        """Compare only the selected targets, including the numeric fallback."""
        labels = _labels(choices)
        return any(self._displayed_labels.get(n) != labels.get(n) for n in selected)

    async def _async_fresh_targets(self, data: Mapping[str, Any]) -> _Targets | None:
        """Use a metadata-only client so options never wait behind a panel session."""
        client = create_client(self.hass)
        try:
            await client.login_password(data[CONF_USERNAME], data[CONF_PASSWORD])
            targets = await _async_targets(client, int(data[CONF_DEVICE_ID]))
        except ArmMEAuthError, ArmMERequestError:
            return None
        return targets if matches_entry(targets.device, self.config_entry) else None

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Validate monitoring settings and check changed partition targets."""
        entry = self.config_entry
        # Core replaces the immutable options mapping on each change. Never
        # write stale form defaults over a newer target or read-only decision.
        if user_input is None:
            self._original_options = entry.options
            self._original_data = form_data(entry.data)
        elif self._original_options is not entry.options:
            return self.async_abort(reason="options_changed")

        if entry.data.get(CONF_MQTT) is True:
            if user_input is not None:
                return self.async_create_entry(
                    title="",
                    data={
                        **entry.options,
                        CONF_SIM_SUFFIX: user_input[CONF_SIM_SUFFIX],
                    },
                )
            return self.async_show_form(
                step_id="init_mqtt",
                data_schema=probatio.Schema(
                    {
                        probatio.Required(
                            CONF_SIM_SUFFIX,
                            default=entry.options.get(CONF_SIM_SUFFIX) is True,
                        ): bool,
                    }
                ),
            )
        if needs_https_restore(entry):
            return self.async_abort(reason="mqtt_preview")
        return await self._async_https_options(user_input)

    async def _async_https_options(
        self, user_input: dict[str, Any] | None
    ) -> ConfigFlowResult:
        """Validate the selected partitions, polling and diagnostic options."""
        entry = self.config_entry
        current = configured_partition(entry)
        partition = current
        com = entry.options.get(CONF_COM_INTERVAL, _DEFAULT_COM)
        wifi = entry.options.get(CONF_WIFI, "off")
        read_only = entry.options.get(CONF_READ_ONLY, False) is not False
        stay_only = entry.options.get(CONF_STAY_ONLY, False) is True
        allow_bypass = entry.options.get(CONF_ALLOW_ZONE_BYPASS) is True
        automatic = entry.options.get(CONF_AUTOMATIC) is True
        policy = entry.options.get(CONF_POLICY, "legacy")
        legacy = policy == "legacy"
        if automatic and read_only:
            policy = "monitor"
        timeout = entry.options.get(CONF_SESSION_TIMEOUT, 0)
        saved_extra = entry.options.get(CONF_EXTRA_PARTITIONS, [])
        extra = saved_extra
        state = entry.state
        coordinator = entry.runtime_data if state is ConfigEntryState.LOADED else None
        limit = coordinator.capability.partitions if coordinator else 0
        names = coordinator.names if coordinator else None
        # Retain refreshed choices for a confirmation, including during setup retry.
        device = coordinator.device if coordinator else None
        can_listen = (
            device is not None
            and armme_mqtt_serial(device, alongside_https=True) is not None
            and device.serial_no
            == entry.unique_id
            == entry.data.get(CONF_DEVICE_SERIAL)
        )
        listener = entry.options.get(CONF_MQTT_LISTENER, "off")
        if self._refreshed and self._refreshed[0] is names:
            updated = self._refreshed[1]
            limit = updated.limit
            device = updated.device
            choices = updated.choices
        else:
            choices = (
                _partition_choices(limit, names.partition_names or {}) if names else []
            )
        accessible = {
            int(o["value"])
            for o in choices
            if device and device.has_partition_access(int(o["value"]))
        }
        if automatic:
            choices = [o for o in choices if int(o["value"]) in accessible]
        errors = {}
        if user_input is not None:
            mode = user_input.get(CONF_MQTT_LISTENER, "off")
            allow_bypass = user_input[CONF_ALLOW_ZONE_BYPASS] is True
            if (mode != "off" and not can_listen) or (
                (mode != "off" or allow_bypass)
                and form_data(entry.data) != self._original_data
            ):
                return self.async_abort(reason="options_changed")
            # Rediscovery can replace the coordinator without changing entry.options.
            # Compare only submitted choices, before applying the new panel limit.
            selected_ids = {int(n) for n in user_input.get(CONF_EXTRA_PARTITIONS, ())}
            if not selected_ids.issubset(accessible):
                return self.async_abort(reason="options_changed")
            if CONF_EXTRA_PARTITIONS in user_input:
                extra = sorted(selected_ids)
            if (primary := whole_number(user_input[CONF_PARTITION])) is not None:
                selected_ids.add(primary)
            if self._selection_changed(selected_ids, choices):
                return self.async_abort(reason="options_changed")

            target = partition_number(user_input[CONF_PARTITION], limit)
            interval = whole_number(user_input.get(CONF_UPDATE_INTERVAL))
            cache = whole_number(user_input[CONF_COM_INTERVAL])
            wifi = user_input[CONF_WIFI]
            timeout = user_input[CONF_SESSION_TIMEOUT]
            if timeout != SESSION_TIMEOUT_30S:
                timeout = whole_number(timeout)
            policy = user_input[CONF_POLICY]
            read_only = user_input.get(
                CONF_READ_ONLY, automatic and policy == "legacy" and read_only
            )
            if target is None:
                errors[CONF_PARTITION] = "invalid_partition"
            elif CONF_UPDATE_INTERVAL in user_input and (
                interval is None
                or interval < MIN_UPDATE_INTERVAL.total_seconds()
                # 0.2.0 allowed longer intervals. Only cap new choices.
                or (
                    interval > 86400
                    and interval
                    != whole_number(entry.options.get(CONF_UPDATE_INTERVAL))
                )
            ):
                errors[CONF_UPDATE_INTERVAL] = "interval_too_short"
            elif cache is None or not 0 <= cache <= 86400:
                errors[CONF_COM_INTERVAL] = "invalid_communicator_interval"
            elif timeout != 0 and not timeout_seconds(timeout):
                errors[CONF_SESSION_TIMEOUT] = "invalid_session_timeout"
            elif (
                # Enabling discovery expands the scope even if the primary
                # stays put. Keep unrelated policy changes available offline.
                (user_input[CONF_AUTOMATIC] and not automatic)
                or target != current
                or any(n != target and n not in saved_extra for n in extra)
            ):
                data = entry.data
                fresh = await self._async_fresh_targets(data)
                # Another save, reload or discovery may have won during the lookup.
                if (
                    self.hass.config_entries.async_get_entry(entry.entry_id)
                    is not entry
                    or entry.options is not self._original_options
                    or form_data(entry.data) != form_data(data)
                    or entry.state is not state
                    or (
                        coordinator is not None
                        and entry.runtime_data is not coordinator
                    )
                    or (coordinator is not None and coordinator.names is not names)
                ):
                    return self.async_abort(reason="options_changed")
                if (
                    fresh is not None
                    and coordinator is not None
                    and fresh.device.device_type_id != coordinator.device.device_type_id
                ):
                    fresh = None
                if fresh is not None:
                    # The panel identity is verified independently of whether
                    # this account can select the requested partitions.
                    async_bind_serial(self.hass, entry, fresh.device)
                    if fresh.names.invalid_fields:
                        fresh = None
                if fresh is None:
                    errors["base"] = "cannot_verify_partition"
                elif user_input[CONF_AUTOMATIC] and not fresh.supports_automatic:
                    errors["base"] = "automatic_unavailable"
                elif not fresh.limit or not all(
                    fresh.permits(n) for n in selected_ids | {target}
                ):
                    errors["base"] = "cannot_verify_partition"
                elif self._selection_changed(selected_ids, fresh.choices):
                    errors["base"] = "partition_names_changed"
                    choices = fresh.choices
                    accessible = {
                        int(o["value"])
                        for o in choices
                        if fresh.permits(int(o["value"]))
                    }
                    if automatic:
                        choices = [o for o in choices if int(o["value"]) in accessible]
                    self._refreshed = (names, fresh)
                if coordinator and (
                    fresh is None
                    or fresh.names.partition_names != coordinator.names.partition_names
                    or fresh.names.zone_names != coordinator.names.zone_names
                    or fresh.device != coordinator.device
                    or fresh.limit != coordinator.capability.partitions
                ):
                    coordinator.async_invalidate_metadata()

            if not errors:
                options = _listener_off(entry)
                # New forms leave any existing interval untouched. New entries
                # use the coordinator default rather than storing a copy of it.
                if interval is not None:
                    options[CONF_UPDATE_INTERVAL] = interval
                if mode != "off":
                    options[CONF_MQTT_LISTENER] = mode
                    options[CONF_MQTT_LISTENER_TOPICS] = user_input.get(
                        CONF_MQTT_LISTENER_TOPICS, []
                    )
                    options[CONF_MQTT_LISTENER_FILTER] = user_input.get(
                        CONF_MQTT_LISTENER_FILTER, "exact"
                    )
                    options[CONF_MQTT_LISTENER_REQUEST_SETTINGS] = (
                        user_input.get(CONF_MQTT_LISTENER_REQUEST_SETTINGS) is True
                    )
                return self.async_create_entry(
                    title="",
                    data={
                        **options,
                        CONF_PARTITION: target,
                        CONF_COM_INTERVAL: cache,
                        CONF_WIFI: wifi,
                        CONF_SESSION_TIMEOUT: timeout,
                        CONF_AUTOMATIC: user_input[CONF_AUTOMATIC],
                        **_policy_options(
                            policy, read_only, stay_only, allow_bypass=allow_bypass
                        ),
                        CONF_EXTRA_PARTITIONS: [n for n in extra if n != target],
                    },
                )
            # Never preselect a target the user hasn't verified.
            if "base" in errors:
                extra = saved_extra
            else:
                partition = target or current
            com = cache if cache is not None else com
        fields: dict[
            probatio.Marker, SelectSelector | probatio.Coerce[str] | type[bool]
        ] = {
            probatio.Required(
                CONF_PARTITION,
                default=str(partition) if partition else probatio.UNDEFINED,
            ): _partition_field(choices),
            probatio.Required(CONF_COM_INTERVAL, default=str(com)): probatio.Coerce(
                str
            ),
            probatio.Required(CONF_WIFI, default=wifi): SelectSelector(
                SelectSelectorConfig(
                    options=list(WIFI_MODES),
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_WIFI,
                )
            ),
            probatio.Required(CONF_AUTOMATIC, default=automatic): bool,
            _policy_field(policy): _policy_selector(legacy=legacy),
            probatio.Required(CONF_ALLOW_ZONE_BYPASS, default=allow_bypass): bool,
            probatio.Required(
                CONF_SESSION_TIMEOUT, default=str(timeout or 0)
            ): SelectSelector(
                SelectSelectorConfig(
                    options=["0", SESSION_TIMEOUT_30S, "5", "10", "15", "30", "60"],
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_SESSION_TIMEOUT,
                    custom_value=True,
                )
            ),
        }
        if not automatic:
            fields[probatio.Required(CONF_READ_ONLY, default=read_only)] = bool
        if accessible and not automatic:
            extras = [o for o in choices if int(o["value"]) in accessible]
            selected = [o["value"] for o in extras if int(o["value"]) in extra]
            fields[probatio.Optional(CONF_EXTRA_PARTITIONS, default=selected)] = (
                SelectSelector(
                    SelectSelectorConfig(
                        options=extras, multiple=True, mode=SelectSelectorMode.DROPDOWN
                    )
                )
            )
        if can_listen or listener != "off":
            fields[
                probatio.Required(
                    CONF_MQTT_LISTENER, default=listener if can_listen else "off"
                )
            ] = SelectSelector(
                SelectSelectorConfig(
                    options=["off", "communicator", "panel"] if can_listen else ["off"],
                    mode=SelectSelectorMode.DROPDOWN,
                    translation_key=CONF_MQTT_LISTENER,
                )
            )
            if can_listen:
                fields[
                    probatio.Optional(
                        CONF_MQTT_LISTENER_TOPICS,
                        default=list(entry.options.get(CONF_MQTT_LISTENER_TOPICS, [])),
                    )
                ] = SelectSelector(
                    SelectSelectorConfig(
                        options=[name.lower() for name in DIAGNOSTIC_TOPICS],
                        multiple=True,
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_MQTT_REPORTS,
                    )
                )
                fields[
                    probatio.Required(
                        CONF_MQTT_LISTENER_FILTER,
                        default=entry.options.get(CONF_MQTT_LISTENER_FILTER, "exact"),
                    )
                ] = SelectSelector(
                    SelectSelectorConfig(
                        options=["exact", "single_level", "multi_level"],
                        mode=SelectSelectorMode.DROPDOWN,
                        translation_key=CONF_MQTT_LISTENER_FILTER,
                    )
                )
                fields[
                    probatio.Required(
                        CONF_MQTT_LISTENER_REQUEST_SETTINGS,
                        default=entry.options.get(CONF_MQTT_LISTENER_REQUEST_SETTINGS)
                        is True,
                    )
                ] = bool
        # A validation retry presents a new set of labels to the user.
        self._displayed_labels = _labels(choices)
        return self.async_show_form(
            step_id="init",
            description_placeholders={"current": str(current) if current else "—"},
            data_schema=(_OptionsSchema if automatic else _ManualOptionsSchema)(fields),
            errors=errors,
        )
