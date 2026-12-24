# FSK ArmME (MiFalcon) for Home Assistant

[![Integration tests](https://github.com/RenierM26/fsk_armme/actions/workflows/tests.yaml/badge.svg)](https://github.com/RenierM26/fsk_armme/actions/workflows/tests.yaml)
[![Donate](https://img.shields.io/badge/donate-Coffee-yellow.svg)](https://www.buymeacoffee.com/renierm)

Arm and disarm individual partitions, check zone activity and manage zone
bypass on FSK Electronics ArmME (MiFalcon) alarm panels. This unofficial
integration connects to the ArmME cloud over HTTPS using
[pyfskelec](https://github.com/RenierM26/pyfskelec). No MQTT broker is needed.

[![Open FSK ArmME in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=RenierM26&repository=fsk_armme&category=integration)

**Installing from Marketplace?** The [published release](https://github.com/RenierM26/fsk_armme/releases/latest)
**0.1.0.0** is listed as **Armme(Beta)**. After [installation](#installation-and-upgrades),
follow the [0.1.0.0 configuration steps](https://github.com/RenierM26/fsk_armme/blob/0.1.0.0/README.md#configuration).

**This page describes `main`**, including [unreleased changes](CHANGELOG.md#unreleased).
Use Home Assistant Core **2026.12.3 or later** and an enabled ArmME panel
with HTTPS support. MQTT-only panels are not supported. If installing from
source, record the commit: `main` still has the same version number as 0.1.0.0.

[Installation](#installation-and-upgrades) · [Screenshots](#device-preview) ·
[Entities](#what-the-entities-show) · [Session recovery](#session-recovery) ·
[Troubleshooting](#troubleshooting)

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

Choose **one** installation method:

- **Marketplace:** Open the custom repository with the badge above, or use
  **Settings → Marketplace → Add from link** and paste
  `https://github.com/RenierM26/fsk_armme`. If prompted, connect GitHub and
  reopen the link. Add the repository as an **Integration**, install the
  release and restart Home Assistant.
- **Manual:** Copy the entire
  [`custom_components/fsk_armme`](custom_components/fsk_armme) directory
  from the revision you chose into `config/custom_components/` and restart
  Home Assistant. Don't mix files from different versions.

On `main`, Home Assistant installs [pyfskelec 0.3.3](https://pypi.org/project/pyfskelec/0.3.3/)
with async support. If you used a PR preview, update the entire component and
restart Home Assistant. No manual SDK reinstall is needed.

**Setting up `main`?** Go to **Settings → Devices & services → Add integration**.
Search for **FSK**, **ArmME** or **MiFalcon**. Choose **FSK ArmME (MiFalcon)**
and sign in with your ArmME account. Select the panel, enter its numeric
panel code (including leading zeroes) and choose the partition whose zones
you want to monitor. The first poll checks panel access. Configure each
panel only once.

**Already using ArmME?** Keep the existing config entry. The update retains the
device identifier, entity unique IDs, partition option and polling interval.
Do not remove and re-add the panel. Under **Configure**, changing the selected
partition changes which zones the existing zone entities and bypass switches
refer to. Review any automations using them before changing partitions.

## Device preview

These screenshots show the `main` version with a **simulated panel**.
Select a partition under **Controls** to see its
[available alarm modes](docs/images/partition-modes.png). Compare **Sensors**
with **Configuration** to distinguish zone activity from bypass. Here the
gate is inactive, but its bypass switch is on.

![Garage armed away, house disarmed, front door active and gate bypassed](docs/images/controls.png)
![Diagnostic readings including a low gate battery, SIM signal and system voltage](docs/images/diagnostics.png)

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

## Session recovery

**A poll failed or was cancelled.** Entities become unavailable. If the SDK
confirmed cleanup, normal polling can recover automatically. Home Assistant
never repeats a command or resends an earlier Close.

**Open or Close was unconfirmed.** The integration blocks new sessions,
even across reloads and restarts. A runtime failure appears as a setup
error after five minutes. That timer does not contact the panel or prove
that the old session expired.

1. Verify independently that the previous session ended. **If you cannot
   verify this, leave the session blocked.**
2. Go to **Settings → Devices & services → FSK ArmME (MiFalcon) → Reconfigure**.
   Confirm the session ended and correct the code if needed. A reload or
   account reauthentication is not confirmation.

**Open was explicitly refused.** Automatic attempts with the saved code stop,
including when Open was part of an arm or bypass command. Check the code
and permissions before resubmitting. A rejected action or a different
one-off code does not invalidate the saved code. These rules also apply
when a request is cancelled. An old code's refusal cannot block a
replacement code, but changing the code never clears an uncertain session.

After a rejection, an older build's pending retry, or a prolonged outage,
**Reconfigure** asks for your password and panel code. Service resumes only
after a fresh status read and confirmed Close.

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

## Help and contributions

- [Report a bug](https://github.com/RenierM26/fsk_armme/issues/new?template=bug_report.yml)
  with your Core version, release or commit, and what you observed. For a
  bypass issue, the `bypass.blocked_reason` field is often enough. **Do not
  post raw diagnostics, logs, credentials, identifiers or alarm activity.**
- For a suspected vulnerability, follow [private reporting guidance](SECURITY.md).
- See [Contributing](CONTRIBUTING.md) for local checks and how to use
  the simulated panel. No cloud account or real alarm is needed.

Licensed under [GPL-3.0](LICENSE).
