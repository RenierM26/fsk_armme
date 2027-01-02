# Changelog

## Unreleased

## [0.6.0](https://github.com/RenierM26/fsk_armme/releases/tag/0.6.0) — 2027-01-02

### Upgrading from 0.5.0

- **Breaking change for Disarm:** Before upgrading, review automations,
  scripts and scenes that disarm a partition. Supply a numeric `code` with
  the action or deliberately configure a default code on that alarm entity
  in Home Assistant. Scenes restoring `disarmed` do not pass a code, so the
  partition stays armed without an entity default. A default lets anyone
  with control of the entity disarm without typing a code.
- **Breaking change for zone bypass switches:** New and upgraded HTTPS
  entries require explicit permission to bypass or restore zones. Review
  automations, scripts and scenes that use the switches. Already bypassed
  zones stay bypassed. Check them on the keypad or in ArmME. To allow
  changes, enable **Configure → Allow zone bypass switches** with Full
  or unrestricted legacy controls and Read-only mode off. Anyone who can
  control these switches can then use the saved code without entering a PIN.
- Back up your configuration. Update in Marketplace/HACS or replace the
  entire `custom_components/fsk_armme` directory and restart Home Assistant.
  Keep the existing entry and primary partition. The minimum is still
  **Home Assistant Core 2026.12.3**. Home Assistant installs
  [pyfskelec 0.5.0](https://pypi.org/project/pyfskelec/0.5.0/) automatically.
  See [Controls and safety](README.md#controls-and-safety).

### Setup, polling and session recovery

- New manual HTTPS entries now default to **Monitor only**, like automatic
  discovery. Existing alarm control policies, entity IDs and monitoring
  settings are preserved. Bypass status remains available where reported.
- To switch from **Monitor only** to manual alarm controls, select **Arm
  only** or **Full where supported** and clear **Read-only mode**. Correcting
  the panel code format during setup preserves an eligible bypass selection
  for the same panel and primary partition only.
- Home Assistant now manages the HTTPS schedule instead of an interval
  field in Configure. Existing intervals are preserved. New entries use
  30 seconds. For another schedule, see [Custom polling](README.md#custom-polling).
  Diagnostics distinguish the polling preference from the saved interval.
- Clarified setup, reauthentication and MQTT options. After the manual
  session review timer fires, a slow clock or a later clock rollback
  cannot restore the short confirmation form. Automatic recovery deadlines
  are unchanged.

## [0.5.0](https://github.com/RenierM26/fsk_armme/releases/tag/0.5.0) — 2026-12-29

### Upgrading from 0.4.0

- **Breaking change, including manual entries:** If the panel explicitly
  excludes a zone from a partition, its zone sensors and, on the primary,
  its bypass switch can become unavailable at the first assignment check.
  No IDs are deleted or renumbered. Review affected automations, scripts,
  dashboards and helpers before upgrading.
- Update in Marketplace/HACS or replace the entire `custom_components/fsk_armme`
  directory and restart Home Assistant. Keep your entry and primary partition.
  The minimum remains **Home Assistant Core 2026.12.3**. Home Assistant
  installs [pyfskelec 0.5.0](https://pypi.org/project/pyfskelec/0.5.0/) automatically.
- Existing HTTPS entries keep their monitoring settings and control limits.
  Automatic discovery and the MQTT event listener are opt-in for these entries.
  See [installation and upgrades](README.md#installation-and-upgrades).
- **PR #21 previews only:** Retired MQTT overrides do not enable the new
  listener. If you selected MQTT only for an HTTPS panel, confirm the old
  session ended, then use **Reconfigure** to resume HTTPS in Monitor only.

### HTTPS partitions, zones and controls

- On HTTPS panels without zone assignment support, automatic discovery
  requests the primary zone list once per poll instead of fetching and
  repeating it for every partition.
  Explicit manual feeds, alarm monitoring and bypass targets are unchanged.
  [Review old automatic copies](README.md#monitoring-options) before updating:
  they stop reporting but are not deleted or reassigned.
- Add automatic HTTPS discovery for [#19](https://github.com/RenierM26/fsk_armme/issues/19)
  with the panel inventory introduced in
  [pyfskelec 0.3.10](https://github.com/RenierM26/pyfskelec/releases/tag/0.3.10).
  Discover assigned partitions, zone membership and named Stay profiles in
  one guarded session per poll. Combine newly discovered activity only with
  explicit shared identity. Keep existing scoped IDs, names and visibility.
  Add redacted discovery counts.
- Offer Monitor only, Arm only and Full where supported rather than per-profile
  options. On individual-status panels only verified arming is supported.
  New automatic entries default to monitoring. Existing entries keep their
  settings and restrictions; opt in under Configure.

- Use each partition's alarm for Stay. Arm home selects Stay 1, and the
  admin-only numbered action still targets the alarm. Automatic discovery
  reports profile names and flags on the alarm instead of adding separate
  buttons and binary sensors. [Migrate preview references](README.md#numbered-stay-profiles)
  before updating. Existing alarm IDs and control policies are unchanged.

- Use the [SDK single-partition reader](https://github.com/RenierM26/pyfskelec/pull/42)
  on HTTPS panels without bulk status that advertise individual status
  ([#19](https://github.com/RenierM26/fsk_armme/issues/19)). Monitor the
  configured primary and accessible extras by their actual numbers. The
  diagnostic download includes the
  advertised status flags and the last successful read route.
- Recheck primary access on the single-partition route after 15 minutes,
  even without extra partitions. A denied primary stops the whole batch
  before opening a session. Recheck after five minutes on the existing login.

- Limit automatic recovery to the verified primary and skip unsupported zone
  reads. Check returning zone feeds before publishing them, keep Wi-Fi status
  between refreshes, and offer manual monitoring when the panel doesn't
  advertise the capabilities needed for discovery.
- Reuse the SDK view until readings, scope or metadata change. Verified
  HTTPS commands check capabilities once instead of twice. Each still
  checks identity, labels, access and local policy before opening the
  panel and verifies the requested state after a write. Home Assistant
  enforces its own permissions and Wi-Fi scan limits.

### Authentication and MQTT monitoring

- Keep open Configure and MQTT Reconfigure forms valid across routine HTTPS
  token rotation. Credential, identity and permission changes still invalidate
  stale selections.
- [Resume HTTPS sign-in](README.md#account-authentication) from a refresh
  token stored with the entry credentials. Save rotations even after a
  failed read or cancellation, drain in-flight account checks on unload,
  and report grant timing and counts without secrets. Existing entries
  acquire a token on sign-in; no entity migration is required.
- Distinguish MQTT broker credentials, permissions, temporary outages,
  client ID and protocol refusals. Only a native MQTT credential rejection
  prompts for reauthentication. Broker refusals never reset HTTPS. Core
  can retry a broker-unavailable refusal for PIN-free native monitoring.

- Add [read-only cloud MQTT monitoring](README.md#armme-mqtt) for explicitly
  non-REST devices. The default requires no panel code. Opt in to panel
  monitoring for partition states and panel-wide zone activity. A failed
  PIN session blocks unattended reconnect until reconfigured.
- Show the transport and device ID before requesting a panel code. Handle
  MQTT shutdown during reload and reconnect after a first communicator-only
  reading. Reordering unchanged partition assignments does not interrupt monitoring.
- Report cellular and Wi-Fi link data and firmware from MQTT. The optional
  masked SIM suffix is off by default. Never infer an active SIM.

- Follow the app's account transport selection. On MQTT devices, opt in
  to [event reports](README.md#mqtt-event-reports) and startup counters in
  `fsk_armme_mqtt` and `last_mqtt` diagnostics. Listen passively for Settings,
  Wifi, Request and WTT. Explain known setup failures in Home Assistant.
- Add an opt-in [MQTT event listener](README.md#mqtt-events-alongside-https)
  under Configure for compatible HTTPS panels. Choose communicator events
  without a panel code, or include panel alarm events using the saved code.
  The second connection never supplies entities or controls. After the
  broker accepts the subscription it waits for late events without a
  first-state timeout. Access checks continue even during silence.
- Report observed panel connections as `panel_acknowledged` separately from
  subscriptions and state. See `last_mqtt.live` for ongoing counts, including
  ignored messages. The HTTPS listener can optionally use a wildcard for this
  communicator or request settings once at startup. Both are off by default.

- Track the latest MQTT panel request independently of earlier replies.
  An unanswered renewal now blocks PIN replay across clean reloads in
  both modes, even with reports off. Confirm the old session has ended,
  then use **Reconfigure** for native MQTT or switch the HTTPS listener
  **Off** and save before opting in again.
- Keep the final MQTT diagnostics and `stopped` event in sync with the PIN
  guard when a renewal or reply completes during unload. Document the SDK
  counter limitation for acknowledgements with filtered partition rows.

- Clear the masked SIM sensor when the communicator explicitly clears its
  only reading, without publishing a new MQTT event.
- Use the SDK's single 15-second post-connect deadline for native MQTT
  startup, including when the first rows are outside the account's access.

- Report a single generic `ready` when only a private reading starts native
  monitoring. Keep private values and field names out of MQTT reports.
- Block automatic replays of an unanswered MQTT listener PIN, including on
  HTTPS label reloads. To retry, turn the listener off, save, confirm the
  previous session ended, then opt in again.
- Wait for authorized data before reporting MQTT readiness without extending
  native startup. Keep snapshot counts and timestamps current even with
  status events disabled. Explain which partitions can send alarm events in
  Configure and the [listener guide](README.md#mqtt-events-alongside-https).

### Diagnostics and connectivity

- Show communicator firmware rather than the panel version or date in
  Device info. Update MQTT panel firmware and configuration version during
  account checks without counting them as communicator activity.
- Use the SDK to verify MQTT device identity, scope partitions before
  startup and classify broker failures. An acknowledgement does not
  establish that an authorized state was delivered.

- Add [monitoring health](README.md#monitoring-health) for both transports,
  optional panel details, communicator AC failure and separate outcomes for
  Wi-Fi status, IP and signal checks. Poll duration and last successful poll
  sensors are disabled by default. No additional requests.
- Expand diagnostic downloads with local timing, software versions, recovery
  and cache information without credentials, device identifiers, addresses,
  Wi-Fi network names or alarm activity.

- Show monitoring mode, the latest failure reason and outage timing in
  [Monitoring status](README.md#monitoring-health). Add setup, session wait
  and HTTPS partition coverage details to support downloads. Device downloads
  also count disabled, unavailable, unknown and reporting entities by platform.
  No new panel requests or subscriptions.

- Rename the HTTPS **Active communication path** sensor to **Confirmed
  communication link**. A connected Wi-Fi server link does not establish the
  active route. Existing entity IDs and the raw `wifi` state are unchanged;
  review automations that used this as a failover signal. Native MQTT still
  requires an explicit active-link report.

- Add opt-in local IPv4, gateway and netmask sensors to HTTPS monitoring,
  with or without signal scans. Addresses and SIM suffixes can be recorded
  in Home Assistant history when enabled.
- Add optional [Wi-Fi diagnostics](README.md#monitoring-options). **Status only**
  distinguishes router and server connections and shows Wi-Fi support,
  Wi-Fi enabled and Sigfox enabled. **Status and signal bars** also scans for the
  configured network. Missing readings do not imply cellular failover.
- Keep the 15-minute scan limit across entry reloads and failed session
  closures. Keep unexpired bars when status expires during a normal poll.
  Expire old bars locally even between polls. A cancelled replacement scan
  does not renew a previous reading.
- Wi-Fi diagnostics default to **Off**. Enabling them adds requests inside
  normal primary polls, not extra sessions.

## [0.4.0](https://github.com/RenierM26/fsk_armme/releases/tag/0.4.0) — 2026-12-26

### Upgrading from 0.3.1

- Update in Marketplace or replace the entire `custom_components/fsk_armme`
  folder and restart Home Assistant. Keep the existing entry. Entity IDs,
  partitions, permissions and polling settings are unchanged. The minimum
  remains **Home Assistant Core 2026.12.3** and the SDK remains pyfskelec 0.3.6.
- If a session was already blocked, verify independently that it ended
  before confirming it in **Reconfigure**. If unsure, leave it blocked.

### Session recovery

- Add optional [automatic status recovery](README.md#session-recovery)
  after a confirmed session timeout. In **Configure**, choose **30 seconds**
  or a longer timeout only if it covers the maximum session lifetime for
  your panel. Manual recovery remains the default.
- Only new, versioned session records qualify. ArmME rechecks panel identity
  and access, reads fresh status and requires a confirmed Close. It never
  replays commands and stops automatic attempts if the code is rejected.
- Repairs distinguish waiting from failed verification and required manual action.
  Dismissed Repairs stay dismissed after a restart unless the outcome changes.
- Retain the first verified serial even when invalid panel labels prevent
  recovery, a command or a partition change.

## [0.3.1](https://github.com/RenierM26/fsk_armme/releases/tag/0.3.1) — 2026-12-25

### Upgrading from 0.3.0

- Update in Marketplace or replace the entire `custom_components/fsk_armme`
  folder and restart Home Assistant. Keep your existing entry. The minimum
  remains **Home Assistant Core 2026.12.3**. Home Assistant installs
  pyfskelec 0.3.6 automatically.
- User calls to `fsk_armme.arm_stay_profile` now require administrator access.
  Standard alarm permissions are unchanged. Updating does not clear a
  [blocked session](README.md#session-recovery).

### Panel identity and access

- Verify the account assignment, panel identity and labels before controls.
  Refuse unverifiable targets without replaying commands. Use pyfskelec
  0.3.6 to show the state that prevented a mode change without opening
  another session. PIN and session safeguards remain separate.
- Recheck setup and new monitoring targets before saving. Stale names
  disable controls until rediscovery, even if Configure is cancelled.
  Other settings can still be saved offline. Invalid optional labels
  no longer prevent entities from loading.
- Keep the first verified serial even if setup later fails a capability
  or partition check, a command is refused or Configure rejects a change.
  A legacy null serial no longer blocks setup. Conflicting serials still
  block access. Existing entry and entity IDs are unchanged.
- Distinguish authentication and connection errors from a missing panel
  during reconfiguration and reauthentication.

### Monitoring and recovery

- Recheck partition access before each setup retry until the first
  successful panel read, even if initial validation succeeded. A denied
  partition no longer blocks commands on other authorized partitions.
  Drop revoked additional partitions' readings and skip their zone requests.
  Recheck saved additional partitions on the first poll at or after
  15 minutes, even in read-only mode. Monitoring resumes without a reload
  when the panel reports a restored partition count and confirms access.
  Known access denials keep the faster five-minute check.
- Zone and partition binary sensors now treat unexpected non-boolean SDK
  flags as unavailable instead of displaying a potentially incorrect state.

## [0.3.0](https://github.com/RenierM26/fsk_armme/releases/tag/0.3.0) — 2026-12-25

### Upgrading from 0.2.0

- The minimum remains **Home Assistant Core 2026.12.3**. Update in
  Marketplace or replace the entire `custom_components/fsk_armme` folder
  and restart Home Assistant. Keep the existing entry. No manual SDK
  installation or entity migration is needed.
- Review automations before changing the primary partition: existing
  zone sensors and bypass switches follow it. To see more zones without
  moving controls, add monitored partitions instead.

### Connection handling and recovery

- Use pyfskelec 0.3.5 for connection handling, control eligibility, panel
  code format and label identity checks. Connection failures during token
  renewal or capability lookup before Open now report a connection error
  rather than an unconfirmed command. Home Assistant retains session
  ownership, polling policy, read-only mode and Repairs.
- Resume polling automatically when a connection failure prevents Open
  from being sent. Recheck the panel identity and permissions on reconnect,
  including after token renewal or command preparation fails. Refresh
  arm modes, bypass availability and entity names after rediscovery.
  Allow a brief interruption while connecting for Close without resending
  a delivered request or replaying a command. For a block saved by 0.2.0,
  [confirm the session ended and use Reconfigure](README.md#session-recovery).
- Surface rejected panel access and unconfirmed sessions in Repairs.
  Dismissing a Repair applies only to that incident. Existing safety
  blocks and manual recovery requirements still apply.

### Monitoring and controls

- Choose a named primary partition when supported. Reject invalid numbers
  without rounding and warn before redirecting existing zone automations.
  Keep existing polling settings, including intervals over 24 hours.
  Stale Configure forms cannot overwrite a newer read-only setting or
  primary partition. Check current names before changing the primary or
  adding a monitored partition, even between polls. Other settings can
  still be saved offline.
- Optionally monitor extra partitions with read-only zone sensors. Each
  adds a separate session per refresh. The primary is still the only
  target for bypass switches. No extra partitions are selected by default.
- Block commands across the entry with read-only mode. Use the new
  `fsk_armme.arm_stay_profile` action for supported numbered profiles;
  normal Arm home still uses profile 1.
- Add optional zone, alarm cause and communicator diagnostics (disabled
  by default), reported bypass state for non-controllable zones and a
  configurable communicator cache (default five minutes).

### Maintenance

- Adopt Core's exception-based entry setup/unload and run CI for the
  minimum supported and latest stable Home Assistant versions.

## [0.2.0](https://github.com/RenierM26/fsk_armme/releases/tag/0.2.0) — 2026-12-24

### Marketplace

- The custom Marketplace repository and **Add integration** now show
  **FSK ArmME (MiFalcon)** instead of **Armme(Beta)**. The new name does
  not change existing entries, devices or entity IDs.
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
