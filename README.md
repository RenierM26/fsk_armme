# ArmME for Home Assistant

[![Integration tests](https://github.com/RenierM26/fsk_armme/actions/workflows/tests.yaml/badge.svg)](https://github.com/RenierM26/fsk_armme/actions/workflows/tests.yaml)
[![Donate](https://img.shields.io/badge/donate-Coffee-yellow.svg)](https://www.buymeacoffee.com/renierm)

Monitor and control an ArmME (MiFalcon) alarm panel in Home Assistant using
[pyfskelec](https://github.com/RenierM26/pyfskelec). This unofficial
integration uses the ArmME cloud over HTTPS. It does not require an MQTT broker.

**Supported version:** latest stable Home Assistant Core, currently **2026.12.3**.
Earlier Core versions are not supported. Use an enabled panel that supports the
ArmME HTTPS API. MQTT-only devices are not supported.

## Breaking changes for existing installations

The minimum Core version increases from **2025.10.0 to 2026.12.3**. Upgrade
Core first or keep the previous ArmME release. The integration will not load
on unsupported versions, so automations that depend on its entities may stop
working.

Check automations before upgrading. Match `disarmed` explicitly instead of
assuming “not armed away” means safe. Other armed modes, `arming`, `unknown`
and `unavailable` are distinct. A missing power reading is **not** a cleared
AC fault. Do not automatically retry an unconfirmed action.

## Installation and upgrades

> **PR preview:** This branch temporarily pins the checksummed source of
> [pyfskelec #26](https://github.com/RenierM26/pyfskelec/pull/26) for
> distinguishing refused sessions from rejected actions. It includes the
> [panel-wide access fix](https://github.com/RenierM26/pyfskelec/pull/25).
> Neither fix is in the PyPI 0.3.1 wheel.
> Restart Home Assistant after updating the entire component so Core installs
> the pinned requirement. If you manage dependencies manually, install the
> exact SDK requirement from `requirements-test.txt` before restarting. Plain
> pip may skip a same-version build; from this repository's root, in the
> existing dev environment with the 0.3.1 async dependencies installed, use:
>
> ```bash
> python -m pip install --force-reinstall --no-deps "$(grep '^pyfskelec' requirements-test.txt)"
> ```

1. In **Settings → Marketplace**, add `https://github.com/RenierM26/fsk_armme`
   as a custom integration repository. Install **ArmME** and restart Home Assistant.
   For a manual installation, copy the entire `custom_components/fsk_armme`
   directory into `config/custom_components/` and restart.
2. For a new panel, open **Settings → Devices & services → Add integration**,
   choose **ArmME**, and sign in with your ArmME account.
3. Select the panel, enter its numeric panel code (including any leading zeroes)
   and choose the partition whose zones you want to monitor. The first poll
   checks panel access. Configure each panel only once.

**Already using ArmME?** Keep the existing config entry. The update retains the
device identifier, entity unique IDs, partition option and polling interval.
Do not remove and re-add the panel. Under **Configure**, changing the selected
partition changes which zones the existing zone entities and bypass switches
refer to. Review any automations using them before changing partitions.

## What the entities show

- **Alarm panels** — one per reported partition. Away maps to Armed away, all
  stay profiles map to Armed home, and sleep maps to Armed night. The
  `active_stay_profiles` attribute identifies active profiles. Exit delay
  appears as Arming. Conflicting or incomplete mode reports and failed arming
  show Unknown, not Disarmed. A missing partition is Unavailable.
- **Zones** — an activity sensor and a bypass switch for each reported
  zone of the selected partition. Missing rows are unavailable, not inactive.
  A zone ID that contradicts its position invalidates the poll rather than
  attributing its readings to another zone.
- **Diagnostics** — partition AC failure plus battery failure, arming failure,
  reset required, not ready, zone tamper and low battery when reported.
  The communicator provides voltage and firmware; SIM readings come from the
  panel connection.

The default poll interval is 30 seconds (minimum 15). Each refresh uses one
managed panel session. A successful communicator reading is reused for up to
five minutes; a failed refresh makes those diagnostics unavailable without
discarding fresh alarm and zone data. This is polling, not an event history.
Short-lived changes between polls may not be observed.

## Controls and safety

- The integration checks panel capabilities and partition access. Home uses
  stay profile 1. Night uses sleep, when supported. The SDK checks support and
  current state again before writing. It skips an already satisfied request.
- If no action code is supplied, the integration uses the configured panel
  code. Bypass switches use that stored code too. Restrict access to these
  entities and protect your Home Assistant configuration and backups.
- An acknowledgement alone is not success. The SDK sends a command at most
  once and checks the resulting state before confirming it. If an action is
  **unconfirmed**, check the panel or the ArmME app before trying again.
  An exit delay can outlast the confirmation window.
- A failed or cancelled poll makes entities unavailable. If the SDK
  confirmed cleanup, normal polling can recover automatically. Home Assistant
  never repeats a command or resends an earlier Close.
- If Open or Close is **unconfirmed**, the integration will not open a new
  session, even after a reload or restart. ArmME provides no way to verify
  expiry from elapsed time. After five minutes a runtime failure appears as
  a setup error in Home Assistant; this does not contact the panel.
- Verify independently that the previous session has ended. Then go to
  **Settings → Devices & services → ArmME → Reconfigure**. Confirm the
  session ended and correct the panel code if needed. If you cannot verify
  that the session ended, leave it blocked. A reload or account
  reauthentication is not confirmation.
- After a rejection, an older build's pending retry, or a prolonged outage,
  Reconfigure asks for your password and panel code. A rejected Open stops
  automatic attempts with the saved code, including when opening a session
  for an alarm or bypass command. A rejected action or a different one-off
  code does not invalidate the saved code. Check the code and permissions
  before resubmitting. Service resumes only after a fresh status read and
  confirmed Close.

## Troubleshooting

**Bypass switches** are under **Configuration** on the device page. They
keep their entity IDs even if write support is incomplete. If a switch is
unavailable, check the selected partition and account permissions, then look
at `bypass` in the integration diagnostics. The counts compare reported
zones with controllable ones. The SDK requires both `ZoneBypass` and
`ZoneStatus`, the zone count and an accessible HTTPS partition.
`ZonePartitionStatus` alone does not confirm bypass support.

ArmME can assign access to the entire panel (`Partition: -1`) or list specific
partitions. Keep a **positive** partition number in **Configure** in either
case. A panel-wide assignment never changes the selected target.
`partition_not_in_access_list` means that the account lists other partitions
but not the selected one. Check sharing permissions in ArmME and reload the
integration after a change. Do not switch partitions just to clear this
warning: doing so retargets the existing zone entities.

Use **Reconfigure** to change the password or panel code. When prompted to
reauthenticate, use the same ArmME account. Neither flow switches an existing
entry to a different panel. If panel access is refused, check the code,
selected partition and permissions in ArmME.

For [bug reports](https://github.com/RenierM26/fsk_armme/issues), include the
Core version, symptom and integration diagnostics. Review any logs before
sharing. Do not post raw requests, account details, codes or alarm activity.

## Development

Use Python 3.14 in a clean virtual environment. Tests use Home Assistant's
config flows, registries, coordinator and services with a local ArmME simulator.
No cloud credentials or physical alarm are required.

```bash
python -m pip install -r requirements-test.txt
python -m pip check
ruff check .
ruff format --check .
python -m mypy custom_components/fsk_armme
python -m pytest -q --cov=custom_components.fsk_armme --cov-report=term-missing
```

Licensed under [GPL-3.0](LICENSE).
