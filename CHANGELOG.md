# Changelog

## Unreleased

Changes since [0.1.0.0](https://github.com/RenierM26/fsk_armme/releases/tag/0.1.0.0).
These features are on `main`, not in the 0.1.0.0 download.

### Marketplace

- Look for **FSK ArmME (MiFalcon)** in the Marketplace and **Add integration**.
  The new name does not change existing entries, devices or entity IDs.
- Classify ArmME under **Security & safety → Alarm systems**.

### Before upgrading

- **Home Assistant Core 2026.12.3 or later is required**, up from 2025.10.0.
  Upgrade Core first. If you cannot, keep the previous integration release.
- Check automations for an explicit `disarmed` state. Exit delay is now
  `arming`; incomplete or conflicting reports are not proof of disarming.
  A missing AC fault reading does not mean power has returned.
- Keep your existing config entry. Its device and entity unique IDs, selected
  partition and polling interval are retained. Changing the partition changes
  which zones the existing sensors and bypass switches target.

### Panel status and controls

- Use the async [pyfskelec 0.3.3](https://pypi.org/project/pyfskelec/0.3.3/)
  client. Map sleep to Night and all stay profiles to Home. Report missing
  readings as unavailable and expose supported panel and zone faults.
- Check capabilities and partition permissions before sending a command.
  Verify the resulting state without replaying the command. If a result is
  unconfirmed, check the panel or ArmME app before trying again.
- Stop automatic attempts after a refused Open with the saved panel code,
  including during cancellation. An uncertain Open or Close requires
  independent confirmation that the old session ended. See
  [session recovery](README.md#session-recovery).
- Find zone bypass switches under **Configuration** on the device page.
  Integration diagnostics explain blocked access without reporting zone
  names or alarm activity.

## [0.1.0.0](https://github.com/RenierM26/fsk_armme/releases/tag/0.1.0.0) — 2025-10-12

Initial release with UI setup, partition controls, zone sensors and bypass
switches, and communicator diagnostics. See the
[original installation guide](https://github.com/RenierM26/fsk_armme/blob/0.1.0.0/README.md).
