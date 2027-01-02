# FSK ArmME (MiFalcon) for Home Assistant

[![Integration tests](https://github.com/RenierM26/fsk_armme/actions/workflows/tests.yaml/badge.svg)](https://github.com/RenierM26/fsk_armme/actions/workflows/tests.yaml)
[![Donate](https://img.shields.io/badge/donate-Coffee-yellow.svg)](https://www.buymeacoffee.com/renierm)

Arm and disarm individual partitions, check zone activity and manage zone
bypass on FSK Electronics ArmME (MiFalcon) alarm panels. This unofficial
integration connects to the ArmME cloud via
[pyfskelec](https://github.com/RenierM26/pyfskelec). HTTPS supports polling
and controls. Compatible devices can use [read-only ArmME MQTT](#armme-mqtt)
instead, or [MQTT events alongside HTTPS](#mqtt-events-alongside-https).
Neither requires a local broker.

[![Open FSK ArmME in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=RenierM26&repository=fsk_armme&category=integration)

**[Release 0.6.0](https://github.com/RenierM26/fsk_armme/releases/tag/0.6.0)**
requires **Home Assistant Core 2026.12.3 or later**. The ArmME account
determines whether each device uses HTTPS or read-only MQTT. Existing HTTPS
entries keep their monitoring settings. To try automatic partition discovery
or the optional MQTT listener, open **Configure**.

**Before upgrading to 0.6.0:** Review automations, scripts and scenes that
[disarm or change zone bypass](#controls-and-safety).

- **Disarm** no longer falls back to the panel code saved during setup.
  Supply a numeric `code` with the action. Scenes cannot pass a code.
  An alarm entity’s **Default code** also works, but lets anyone who can
  control that entity disarm without entering a code.
- **Zone bypass switches** require permission, even for existing entries.
  Already bypassed zones stay bypassed. Check them on the keypad or in
  ArmME before updating. To allow bypass and restore on a supported panel,
  see [Allow zone bypass switches](#monitoring-options).

**Breaking change when upgrading from 0.4.0, including manual entries:**
Even with automatic discovery off, zones the panel explicitly excludes from
a partition stop reporting there as soon as the update reads the assignments.
Existing zone sensors and primary bypass switches can become unavailable
immediately. They are not deleted or renumbered. Before updating, check
automations, scripts, dashboards and helpers that depend on these entities.
Keep the same entry and primary partition.

[Update the integration](#installation-and-upgrades) and restart Home Assistant.
[Automatic status recovery](#session-recovery)
is optional. Choose **Configure → Confirmed session timeout** only if you
know the maximum session lifetime for your panel. Existing session blocks
still require one manual confirmation after you verify the session ended.

**Coming from 0.3.0 or 0.2.0?** User calls to the [numbered stay profile
action](#numbered-stay-profiles) require administrator access as of 0.3.1.
Standard alarm permissions are unchanged.

Upgrading from **Armme(Beta)**? Read the
[breaking changes](#breaking-changes-for-existing-installations) first.
If you are staying on **0.1.0.0**, use the
[0.1.0.0 configuration guide](https://github.com/RenierM26/fsk_armme/blob/0.1.0.0/README.md#configuration).

[Installation](#installation-and-upgrades) · [Screenshots](#device-preview) ·
[Monitoring](#monitoring-options) · [Entities](#what-the-entities-show) · [Session recovery](#session-recovery) ·
[Troubleshooting](#troubleshooting)

## Breaking changes for existing installations

Since ArmME 0.2.0, the minimum Core version is **2026.12.3**. If you use
**0.1.0.0**, upgrade Core first or stay on 0.1.0.0. The integration will
not load on unsupported versions, so automations that depend on its entities
may stop working.

Before upgrading from 0.1.0.0, check your automations. Match `disarmed`
explicitly instead of assuming “not armed away” means safe. Other armed
modes, `arming`, `unknown` and `unavailable` are distinct. A missing power
reading is **not** a cleared AC fault. Do not automatically retry an
unconfirmed action.

## Installation and upgrades

Choose **one** installation method:

- **Marketplace:** Open the custom repository with the badge above, or use
  **Settings → Marketplace → Add from link** and paste
  `https://github.com/RenierM26/fsk_armme`. If prompted, connect GitHub and
  reopen the link. Add the repository as an **Integration**, install the
  release and restart Home Assistant.
- **Manual:** Download and extract the source archive from
  [GitHub Releases](https://github.com/RenierM26/fsk_armme/releases).
  Copy the entire [`custom_components/fsk_armme`](custom_components/fsk_armme)
  directory into `config/custom_components/` and restart Home Assistant.
  Don't mix files from different versions.

Home Assistant installs [pyfskelec 0.5.0](https://pypi.org/project/pyfskelec/0.5.0/)
with the async and MQTT extras. No manual SDK installation is needed.

**New installation?** Go to **Settings → Devices & services → Add integration**.
Search for **FSK**, **ArmME** or **MiFalcon**. Choose **FSK ArmME (MiFalcon)**
and sign in with your ArmME account. Check the transport and device ID
on both the panel list and the code prompt, especially if several devices
share a name. For HTTPS panels the list also shows the panel model or
device type when ArmME supplies one. This uses account metadata, not a
login to each panel. For MQTT, follow [ArmME MQTT](#armme-mqtt). For HTTPS, enter
the numeric panel code (including leading zeroes) and choose a primary
partition. **Discover all assigned HTTPS partitions** is suggested at sign-in.
New HTTPS entries start in **Monitor only** with bypass switches disabled,
whether you use [automatic discovery](#monitoring-options) or manual setup.
If ArmME doesn't confirm HTTPS support, partition count and a status route,
turn off discovery on the panel form to monitor a partition manually.
The first poll checks panel access. Configure each panel only once.

**Already using ArmME?** Keep the existing config entry. The update retains the
device identifier, entity unique IDs, partition option, alarm control policy
and [polling interval](#custom-polling). Do not remove and re-add the panel.
Under **Configure**, changing the selected
partition changes which zones the existing zone entities and bypass switches
refer to. Review any automations using them before changing partitions.

## Account authentication

After sign-in, the integration saves the HTTPS refresh token and its expiry
(if supplied) with the credentials in that panel's Home Assistant config
entry. It does not store the access token or the full server response.
**Protect your Home Assistant configuration and backups as credentials.**
No separate token file or manual migration is needed.

On reload or restart, the integration tries the saved refresh token first.
An older entry without a usable token signs in with its stored password.
An expired or explicitly rejected refresh token allows one password login
during setup. A temporary failure does not erase the token or trigger a
password retry. The integration saves a replacement even when the following
read fails or is cancelled. It never retries an alarm command.

MQTT still needs the account email and password on each new connection.
If the optional listener reports `broker_bad_credentials`, HTTPS can keep
working. Use **Reconfigure** to update the password, then explicitly enable
the listener again. A broker refusal never clears the HTTPS login.
Loaded HTTPS entries include `https_auth` in **Download diagnostics**: the last
grant type, expiry and last refresh times (Unix seconds, or null if unknown),
and successful password and refresh counts on the current SDK client.
No token values are included.

## ArmME MQTT

As in the ArmME app's normal startup, the account's device list selects
the transport for entities. Only an enabled device explicitly marked
`IsRest=false` with an unambiguous decimal communicator serial can use
MQTT instead of HTTPS. A numeric serial, failed poll or Wi-Fi change never
switches the transport. Account discovery still uses HTTPS. You do not need
Home Assistant’s MQTT integration. Both MQTT modes use the ArmME account
login over certificate-verified secure WebSockets to ArmME's cloud broker.

### MQTT events alongside HTTPS

**Off by default.** For a loaded HTTPS panel, start listening for
`fsk_armme_mqtt` in **Developer tools → Events**. Then open **Settings →
Devices & services → FSK ArmME → Configure → MQTT event listener**:

- **Communicator events** subscribes to Status and Info and requests
  communicator information. No panel code is sent or Panel data decoded.
- **Panel and communicator events** also opens a second session using the
  saved panel code and requests partition status. Only after a panel reply
  can it renew the session about every 170 seconds. An unanswered initial
  PIN is never repeated. Choose this for alarm events.
- Optionally select **Extra MQTT event reports** for the passive topics
  [described below](#mqtt-event-reports). They do not start a listener by
  themselves.
- **MQTT subscription scope** defaults to **Exact topics**. To compare with
  the app, choose **One level (+)** or **All levels (#)** under this
  communicator only. The broker may refuse wildcards or deliver additional
  messages, even Panel traffic in communicator mode. Unselected messages
  are counted and discarded, not decoded. There is no automatic fallback.
- **Request communicator settings at startup** is off by default. Turn it
  on to send one read-only request after Info each time the listener starts.
  This includes Settings reports even if not selected above. It does not
  change settings, scan Wi-Fi or request alarm access.

Choose **Off** and save to disconnect and forget all listener options.

This adds **events only**. HTTPS remains responsible for every entity,
firmware, poll and command. MQTT never creates duplicate entities, changes
the alarm state, requests an HTTPS refresh or sends control commands.
The listener requires `account_transport: https` (not `unknown`) and a
unique numeric broker address. The account and access are checked before
connecting and every two minutes. An HTTPS route does not guarantee the
broker will deliver data. This is not phone push registration.

**Which partitions send MQTT alarm events?** With automatic discovery off,
only the primary partition and the additional partitions selected in
**Configure** are monitored, and each must still be authorized. A bulk HTTPS
poll can show other alarm entities without enabling MQTT alerts for them.
For example, if partition 2 is primary and you also want alerts for partition
1, select partition 1 under **Additional partitions to monitor**. With
**Discover all assigned partitions** on, MQTT alarm events cover all assigned
partitions.

A change to the alarm flags of a monitored, authorized partition fires
a separate `fsk_armme_mqtt` event. For example:

```yaml
event: alarm
config_entry_id: example_entry
partition: 2
active: true
causes: [panic]
initial: false
```

Filter on `event: alarm` and `active: true` for alerts. `causes` lists the
reported flags: `alarm`, `panic`, `silent`, `burglar`, `medical` or `other`.
An alarm already active on the first observation has `initial: true`;
use `initial: false` to ignore those. Only an observed clear sends
`active: false` with an empty list. Duplicates, missing rows and disconnects
are not clears. Unmapped MQTT zone data is not forwarded.

The `subscribed` event means the broker accepted all selected topics and
the initial requests were queued. It does not confirm panel access or
delivery. **There is no first-event timeout after subscription.** The
listener can stay quiet until something happens. Access checks still run
every two minutes. Connection setup and panel renewals still have deadlines.
Check `last_mqtt.live` in diagnostics to distinguish the following cases.
Downloading diagnostics sends no requests.

- `connack_accepted` confirms broker login; `suback_accepted` confirms the
  subscription. A request marked `queued` has only been accepted locally.
- A `panel_acknowledged` event means a valid positive connection report was
  seen on the communicator's Panel topic. `panel_connection_report` changes
  from `unconfirmed` to `positive`. Reports are shared: this does **not**
  prove that this client's PIN was accepted. A refusal or closure is a
  failure, not an acknowledgement. Communicator-only mode reports
  `not_requested`; a panel request that was never queued shows `not_sent`.
- `panel_request_pending` and `panel_request_answered` describe the **latest**
  open or renewal. A previous positive connection report does not answer a
  new request. `panel_replies` counts valid panel frames, including duplicate
  or out-of-scope rows. They can answer the session without making a row
  visible or firing an alarm. Communicator traffic alone cannot answer it.
  In both monitoring modes, the final `stopped` event and diagnostics include
  renewals and replies that finish during shutdown when live reporting is on
  and consent and access are unchanged. No separate acknowledgement event
  fires during shutdown.
- `messages_received`, `messages_ignored` and `panel_acknowledgements`
  keep counting after the first update. Retained, duplicate and unselected
  data can increase the ignored count without firing an event. An
  acknowledgement without new state counts in `messages_ack_only`, not
  as ignored traffic or an alarm. `snapshot_count: 0` is normal while waiting.
- A nonzero `partition_count` on an `update` is evidence of monitored
  partition data. It may arrive without a connection report. Neither a
  broker subscription nor a settings response establishes alarm delivery.

A failed listener does not reload or disable HTTPS. After an unexpected
panel session stop, a separate Repair prevents automatic PIN retries.
This also applies if the listener stops while the initial PIN or a renewal
is unanswered, even on an automatic reload after a rename.
Set the listener to **Off**, save, confirm the previous session has ended,
then opt in again. Saving replacement HTTPS credentials turns the listener
off. Test event delivery on your hardware before relying on it.

### MQTT as the primary transport

For an account device explicitly routed to MQTT, choose
one of these **read-only** modes on the MQTT setup screen:

- **Leave the panel code blank** for communicator diagnostics. No panel
  topic, PIN or panel session. This is the default.
- **Provide a numeric panel code** to also monitor partition states and zone
  activity. This starts a panel session and resends the code to renew it
  about every 170 seconds while connected. Only reported, accessible
  partition numbers are shown. Zone numbers are global; they appear only
  with panel-wide access, not for restricted accounts. No arm, disarm,
  bypass or settings commands are sent.

The 15-second wait for usable state starts **after the transport connects**.
It includes broker and subscription acknowledgements. Panel monitoring
requires an authorized partition or zone within that window. Filtered
rows neither restart the timer nor trigger `ready` or `update`.
The stream updates cellular carrier, network mode, raw signal (units
unknown), modem and communicator
firmware, Wi-Fi router and server flags and the last reported link code. The
raw code can be older than the carrier. **Active communication path** shows
Wi-Fi only when the same radio message reports link 1 and both Wi-Fi flags
are true. Partial radio updates clear it. No fallback or active SIM is inferred.

**Show the last four SIM card digits** is off by default. Enable it at
setup or choose **Configure → Show the SIM suffix (last four digits)** to
see a masked suffix if a valid ICCID is reported.
An explicit null ICCID makes the sensor unavailable until a valid value
arrives again. The masked suffix may be stored in Home Assistant history.
The complete identifier is never published. A suffix is neither a unique
identifier nor a slot number.

A disconnect makes live MQTT readings unavailable. Local monitoring status and
the previous communicator change time remain visible. A connection lost after the
first **communicator-only** reading can restart after 30 seconds with fresh
discovery and an empty cache, even if the connection drops during setup.
If the broker explicitly reports **server unavailable** during setup,
Home Assistant retries only communicator-only monitoring (no panel code).
Other broker refusals stop that attempt. **Bad credentials** prompts for
reauthentication on a native MQTT entry; **not authorized** means check
broker permissions, not necessarily your password. A rejected client ID or
unsupported protocol points to compatibility. No panel code is sent on
a refused broker connection.
Access is rechecked every two minutes. A failed check or a changed partition
or role stops monitoring; a different order of the same assignments does not.
If a panel code was used, automatic reconnect is blocked after an unexpected
stop, including a loss detected while the entry is reloading. A clean
reload also blocks a retry if a panel open or renewal is still unanswered,
even when reports are off. Check that the session ended, then use
**Reconfigure** to enter credentials again. Leaving the code blank switches
to communicator-only monitoring. This is separate from HTTPS session recovery.

### MQTT event reports

For an MQTT device, open **Developer tools → Events** and listen to
`fsk_armme_mqtt` before setup or **Reconfigure**. Select **MQTT event
reports** at setup or **MQTT event reports after reconnecting** when
reconfiguring. Leave the panel code blank for
communicator-only reporting. If you were monitoring partitions, leaving the
code blank removes that monitoring. Leave all reports unselected to turn
off events and use only the usual subscriptions.

- Start with **Status and firmware changes**. This uses existing subscriptions.
  `update` summarizes changes by field name, Wi-Fi flags and permitted
  partition/zone counts, not the alarm states or individual sensor values.
- Optionally select one or more app message types. A `diagnostic` event
  identifies the message in `last_diagnostic.topic`. **Settings** reports
  flags, raw timers/delays (units not assumed), serial format and, with
  panel-wide access, row counts. **Wi-Fi** reports known section names
  and the network count when present. **Request** reports receipt only,
  not command success. **WTT** reports known section names only.
- These passive topics share the same connection. They add no publications, Wi-Fi
  scans, settings requests or extra panel sessions. A broker can be silent or
  refuse a topic. Refusal of any subscription stops the whole attempt before
  sending the Info request or panel code. Try fewer topics under **Reconfigure**.

Any selection includes connection events. `discovering` and `connecting`
indicate attempts, not success. The first usable reading produces an
`update`, or a generic `ready` if updates are off or the reading contains
only private data such as an opted-in SIM suffix. Later private-only changes
do not produce events or advance the public count. The first state event
and an initial timeout include `startup`: connection and subscription
acceptance, whether the Info request was **queued**, and counts
of received, retained, pre-request, decoded, diagnostic and ignored messages.
These are startup counts, not lifetime totals. On a native panel timeout,
`startup.messages_decoded` can count a first decoded state outside the
selected scope. It does not mean that a usable snapshot arrived.

There is one limit in SDK 0.5.0: a positive acknowledgement (`CON`) in
the same message as only out-of-scope partition rows (`PST`) looks like
an acknowledgement alone. If that is the only message before timeout,
`live.messages_ack_only` is 1 and `startup.messages_decoded` is 0.
The panel answered, but no authorized state was available. The integration
cannot count that filtered state separately without a new SDK signal.

With native panel reports enabled, `last_mqtt.live` also shows the request
status and per-connection counters described [above](#mqtt-events-alongside-https).
Its `messages_decoded` counts only snapshots delivered by the scoped SDK.
Native monitoring omits live counters when the private SIM suffix is enabled
so a private-only change cannot advance a public counter.

For native MQTT monitoring,
`initial_timeout` means no usable state within 15 seconds of transport
connection. For the additional HTTPS listener it applies only before
subscription. Compare `messages_received` with
`messages_diagnostic` and `messages_ignored` to distinguish silence from
other traffic. Diagnostic messages never make the alarm available.

Entry and device diagnostics include the latest attempt under `last_mqtt`,
including per-topic counts when reports arrived. The snapshot count and last
snapshot time keep updating even when status events are off. Downloads do
not reconnect.
The local event also includes Home Assistant's `config_entry_id`. Reports
exclude broker paths, raw messages, credentials, serials, SIM digits, network
names and addresses. Home Assistant may retain events in history.

**Upgrading from a PR #21 preview:** Retired transport overrides and old
report options never enable the listener. A current **MQTT event listener**
selection is preserved. If a previous timeout blocked a PIN session, save
**Off** first and verify session closure before opting in again.
HTTPS polling and controls continue as configured. If you previously chose
**MQTT only** for an HTTPS panel, the entry stays stopped. Confirm that the
old session ended, then use **Reconfigure** with your password and panel
code to resume HTTPS in **Monitor only** mode. Review permissions in
**Configure** before enabling controls. Existing native MQTT entries do
not need migration.

## Monitoring options

The following polling and control options apply to **HTTPS** panels.

ArmME lists partitions during setup without opening a panel session.
The list shows the panel's names and numbers when available. If the count
is unknown, enter a positive whole number. Setup checks your selection
against the account, reported limit and current labels before the first
session. If a selected name changed, review the new name and number and
select the partition again. Missing labels fall back to numbers.

**Automatic discovery:** On an existing entry, open **Settings → Devices &
services → FSK ArmME (MiFalcon) → Configure**, enable **Discover all assigned
partitions** and keep the same primary. Review the control policy before saving.
You don't need to select individual extra partitions or Stay profiles. Existing
entries keep their current mode until you opt in. Turn discovery off to use
manual monitoring again. There is no change to MQTT.

- ArmME uses panel capacity, account assignments and the panel's names. An
  account granted only partitions 2 and 7 gets 2 and 7, not 1 and 2. Each
  assigned partition has one alarm entity. [Stay](#numbered-stay-profiles)
  is its Home mode, not a separate set of buttons and sensors.
- One normal poll uses **one Open and one Close**, not one session per
  partition. There's one bulk status read when supported, otherwise a status
  request per granted partition (including [individual-status panels such as
  the DSC Neo](https://github.com/RenierM26/fsk_armme/issues/19)). Zone reads
  are separate from alarm status. With assignment support, automatic
  discovery still requests each reporting partition's zone list, even
  between assignment checks.
  A failure never triggers a retry on another route. The diagnostics download
  shows `automatic_discovery`, counts, policy and `poll_health.last_partition_read`.
- Hide or disable individual entities under **Settings → Devices & services →
  Entities**. These are Home Assistant preferences, not panel settings or
  access controls. Disabling one entity doesn't stop the shared poll.
- On automatic and individual-status entries, grants are checked on the first
  poll at or after 15 minutes. Loss of the primary pauses the entire batch;
  permission is checked again after five minutes. A new reading is needed
  to restore an automatically discovered partition. A recovery probe checks
  only the primary before normal polling resumes.

**Zone membership:** Where supported, ArmME reads `ZonePartitionStatus` at
discovery and permission checks, not on every poll. If a partition misses
a check, automatic discovery withholds its returning zone feed and requests
membership on the next poll. It never infers identity from matching values
or names.

- **No assignment support** (`zone_partition_status: false`): automatic
  discovery requests only the selected **primary** zone list by default.
  An eight-partition panel needs one `ZoneStatus` request per poll instead
  of eight. Each granted alarm still reports its own modes. ArmME does
  not assume the zones belong to every partition. Extra zone feeds
  explicitly saved in manual mode are still read while access is granted.
  If a panel has different zone lists but cannot report assignments, select
  the additional feeds in manual mode. Bypass always targets the primary.
- An explicit exclusion suppresses the partition's zone sensors and, on the
  primary, its bypass switch. Old excluded entities become unavailable rather
  than being deleted. Review automations using them.
- Automatic discovery combines **activity** only for matching explicit zone
  IDs with positive membership in multiple assigned partitions. The
  `partitions` attribute lists the confirmed links. Existing registered
  secondary sensors keep their IDs and still read their own partition.
  Per-partition flags and bypass targets never move to another partition.
- **Advertised but incomplete assignments:** readings remain scoped. With
  partial account access, automatic discovery withholds zones with missing
  links. With full access, unknown links don't hide
  scoped readings, but they cannot authorize a bypass. Manual mode retains
  separate readings when membership is unknown. An assigned but unreported
  zone is unavailable, not inactive.

**If you tested an earlier automatic discovery build:** Check automations,
scripts, dashboards and helpers that use partition-prefixed zone sensors
before updating. Keep the entry and primary unchanged. After updating the
component and restarting Home Assistant, wait for a successful poll. Old
automatic copies on panels without assignment support are no longer provided,
not renamed or deleted. Under **Settings → Devices & services → Entities**,
filter by **FSK ArmME (MiFalcon)** and **Not provided**. Review the affected
panel, back up your configuration and remove only unused secondary zone
sensors. Do not delete all unavailable entities. Device diagnostics count retained
registry entries in `total` and show restored placeholders under `not_loaded`.

Under **Settings → Devices & services → FSK ArmME (MiFalcon) → Configure**:

- **Primary partition** keeps the existing zone IDs. Changing it redirects
  those sensors **and bypass switches**, including any automations using
  them. Check the current target before saving.
- **Additional partitions to monitor** (manual mode only) adds separately
  identified, read-only zone sensors, not new bypass targets. Each extra
  adds one sequential session per poll. ArmME checks access every 15 minutes
  and withholds a removed target until it is verified again.
- **Control policy** applies to all partitions, services and automations.
  **Monitor only** blocks commands, but polling still uses the panel code.
  **Arm only** permits verified arming but blocks disarm and bypass.
  **Full where supported** also allows disarm on verified bulk panels.
  It does not by itself enable bypass switches. **Individual-status panels
  support arming only**, even under Full. Make sure you can disarm using
  the keypad or ArmME app.
  **Keep existing limits** preserves legacy restrictions, including any
  Stay 1-only limit, until you explicitly choose a new policy.
  In manual mode, saving **Monitor only** also turns on **Read-only mode**.
  To enable alarm controls later, select **Arm only** or **Full where
  supported** and clear **Read-only mode**. Policy changes do not cancel
  commands already in progress.
- **Allow zone bypass switches** is a separate permission for the primary
  partition. It defaults to off, including after an upgrade. To opt in,
  use **Configure**, choose **Full where supported** or keep unrestricted
  legacy controls, clear **Read-only mode** if shown, and enable the switch
  permission. The usual panel capability and zone assignment checks still
  apply. Saving Monitor only, Arm only, Stay 1-only or Read-only mode clears
  this permission. Selecting Full later does not turn it back on.
  When correcting a panel code format error during setup, the checkbox
  stays selected only for the same panel and primary partition.
- **Confirmed session timeout** defaults to **Manual recovery**.
  Choose **30 seconds** or a longer timeout only if you know the maximum
  session lifetime for this panel. See [Session recovery](#session-recovery).
- **HTTPS polling** defaults to 30 seconds for the whole entry. This
  balances alarm update latency against cloud requests and panel sessions.
  Existing entries keep their saved schedule, including longer legacy
  intervals, with the previous 15-second minimum. You no longer set the
  interval in Configure. See [Custom polling](#custom-polling).
- **Communicator cache duration (seconds)** controls the cache, not a
  second poll timer. The default is 300 seconds; 0 requests fresh data on
  every snapshot (once per batch in automatic mode). Maximum: 86400 seconds.
- **Wi-Fi diagnostics** is **Off** by default. **Status only (no scan)**
  checks Wi-Fi support, whether Wi-Fi is enabled, the router connection
  and the server link on the first normal primary poll and then at most
  every five minutes. It also shows whether Sigfox is enabled when the
  panel reports it. **Status and signal bars (includes scan)** also asks
  the panel to scan at most every 15 minutes. The interval starts when a scan
  is sent, even if the scan or session close fails. Reloading the entry or
  changing options does not reset it. Skipped scans do not count. These
  intervals are separate from the communicator cache. A slower polling
  interval delays readings.
  **Status and IP details** adds the local IPv4 address, gateway and
  subnet mask without a scan. **Status, IP details and signal bars** adds
  both on their separate schedules. Address sensors can appear in history;
  the integration omits their values from diagnostic downloads. No mode
  opens extra sessions or runs Wi-Fi checks during commands or recovery.

### Custom polling

To set a different schedule for an HTTPS entry, follow
[Home Assistant’s custom polling instructions](https://www.home-assistant.io/common-tasks/general/#defining-a-custom-polling-interval):

1. Under **Settings → Devices & services → FSK ArmME (MiFalcon)**, open the
   entry’s **⋮ → System options**. Turn off **Enable polling for changes**
   and select **Update**.
2. Create a time-based automation that calls **Update entity**
   (`homeassistant.update_entity`) on **one enabled alarm entity** for the
   entry. This refreshes the shared coordinator, including monitored zones.
   Do not target every entity or schedule requests faster than 15 seconds.
3. Verify that the timestamp advances after each scheduled run. Enable
   the **Last successful poll** diagnostic sensor (disabled by default),
   or compare `data.poll_health.last_success` in two diagnostic downloads
   taken before and after a scheduled run.
4. To return to the built-in schedule, disable the automation and turn
   polling back on.

Without an automation, turning polling off leaves HTTPS readings stale.
It does not prevent setup reads, command verification or a separately
enabled recovery check. Native MQTT monitoring remains push-only.
In an HTTPS diagnostic download, `polling_enabled` reports the Core
polling preference and `poll_seconds` is the built-in interval, not the
schedule of an external automation.

### Communication link

**Confirmed communication link** shows **Wi-Fi connected (active route
unknown)** when HTTPS confirms both router and server connections. Wi-Fi
can be connected while the communicator uses a different radio. HTTPS does
not report which one is carrying traffic. If the server link is unconfirmed,
the sensor is unavailable. Neither SIM signal nor Wi-Fi bars establish a
route. The diagnostic download separates the two connection flags from
`active_path`, which is `null` for HTTPS.

**Upgrading:** This replaces the HTTPS label **Active communication path**.
Existing entity IDs and the raw state `wifi` are unchanged. Use that state
for connectivity only, not for detecting failover. Only [native MQTT](#armme-mqtt)
can report an active path; the optional event listener does not supply
HTTPS entity states.

**Wi-Fi signal** shows the configured network's strength in bars (up to four),
not a percentage or dBm. A signal reading lasts up to 15 minutes independently
of the five-minute status refresh. Home Assistant clears expired bars locally,
even if the next poll is an hour away. A failed router check clears them
sooner. A cancelled scan cannot extend the previous reading. Readings are
published only after the session closes successfully. Reloading
clears the readings, so bars may be unavailable until the next allowed scan.
Network names and scan results are not saved. Missing or expired readings
are unavailable, not zero.

Before enabling automatic discovery, changing the primary partition or
adding a monitored partition, ArmME verifies panel identity, capacity,
partition access and names with the cloud service without opening a panel
session. If a selected name changed, nothing is saved. Check the updated
names and numbers and select the partitions again. If the lookup fails,
keep the current targets and discovery mode to save other settings,
including read-only mode, while offline.

If someone saves different options or Home Assistant discovers a change
to a selected partition while your form is open, reopen **Configure** and
review the choices. Renaming an unselected partition won't interrupt your edits.

## Device preview

These Home Assistant screenshots use a **simulated panel**.
Select a partition under **Controls** to see its
[available alarm modes](docs/images/partition-modes.png). Compare **Sensors**
with **Configuration** to distinguish zone activity from bypass. Here the
gate is inactive, but its bypass switch is on.

![Garage armed away, house disarmed, front door active and gate bypassed](docs/images/controls.png)
![Diagnostic readings including a low gate battery, SIM signal and system voltage](docs/images/diagnostics.png)

## What the entities show

- **Alarm panels** — one per discovered partition. Away maps to Armed away, all
  stay profiles map to Armed home, and sleep maps to Armed night. The
  `active_stay_profiles` attribute identifies active profiles. Exit delay
  appears as Arming. Conflicting or incomplete mode reports and failed arming
  show Unknown, not Disarmed. A missing partition is Unavailable.
- **Zones** — an activity sensor for each discovered zone, plus a bypass switch when control is supported and permitted.
  Missing rows are unavailable, not inactive.
  A zone ID that contradicts its position invalidates the poll rather than
  attributing its readings to another zone.
- **Diagnostics** — partition AC failure plus battery failure, arming failure,
  reset required, not ready, zone tamper and low battery when reported.
  The communicator provides voltage and firmware; SIM readings come from the
  panel connection.

To label an activity sensor as a door, window or motion detector, open
the entity's settings and change **Show as**. This changes the presentation,
not which zone the sensor reads.

**Optional diagnostics:** Enable individual disabled entities
on the device page. ArmME adds these only when reported: zone armed,
alarmed, supervision fault, automatic and manual bypass; partition burglar,
medical, panic, silent and other alarm flags; and communicator inputs and
outputs. These are readings, not commands. Several alarm flags can be on
at once; a generic alarm does not identify a cause or originating zone.
Missing readings are unavailable, not off. Where bypass cannot be
controlled, a separate sensor shows the reported bypass state.

With default settings, each refresh uses one managed panel session.
A successful communicator reading is reused for up to
five minutes; a failed refresh makes those diagnostics unavailable without
discarding fresh alarm and zone data. This is polling, not an event history.
Short-lived changes between polls may not be observed.

### Monitoring health

Look under **Diagnostics** on the device page. These readings use existing
polls, push updates and local counters. They do not start additional panel
sessions, scans or subscriptions.

- **Integration transport** identifies HTTPS or MQTT between Home Assistant
  and ArmME. It is not the panel's active radio. **Monitoring status** shows
  a failed poll, a recovery wait, a rejected code, or a stopped or reconnecting
  MQTT feed separately from the alarm state. Open **Monitoring status** and
  expand **Attributes** for the monitoring mode. HTTPS shows the last successful
  read route (all partitions or individual reads); MQTT shows whether it can
  report just the communicator, assigned partitions, or partitions and zones.
- **After an outage:** Check the failure start time and the most recent reason.
  For example, a connection failure before sending Open is different from an
  unconfirmed session closure. Failed polls do not move the start time. The
  first successful HTTPS poll records when monitoring was restored. A cancelled
  poll counts as a failed poll and reports a confirmed code refusal or an
  unconfirmed session if present. Cancellation alone does not establish a
  network fault. These details describe monitoring, not commands. They reset
  on reload, including when MQTT reconnects through a fresh setup.
- **HTTPS:** Check **Consecutive failed polls** and **Last communicator update**.
  A cached response does not advance the timestamp. A successful poll resets
  the failure count. Enable **Last successful poll** and **Last successful poll
  duration** if needed; they are disabled by default to limit recorder writes.
  Duration measures the complete poll in milliseconds, including waiting for
  other operations, additional partitions and Close. It is not a ping.
- **Device info → Firmware** uses the communicator version from HTTPS
  `ComStatus.VersionNumber` or MQTT `Info.FWV`, falling back to `VersionCom`
  when live firmware is not yet available. The panel version (sometimes a
  date) and cellular modem firmware are separate readings.
- **Panel details:** When reported, see panel firmware, configuration version,
  serial protocol, serial readiness and the raw serial state code. The code
  is not a device serial number. Wireless peripherals are distinct from
  Wi-Fi. The always-available setting is not an uptime guarantee. Communicator
  AC failure is separate from each partition's mains fault. Missing flags
  are unavailable, never assumed clear.
- **Wi-Fi:** When enabled, see the last status check and, where selected,
  address and signal checks. For example, the router may be connected but
  the server link unconfirmed, or the configured network absent from a scan.
  These are outcomes of the last completed checks, not live readings. Signal
  bars still expire after 15 minutes. A deferred scan waits for the existing
  cooldown; it does not represent a failed request.
- **MQTT:** **Last communicator change** records changes in communicator
  data, not a heartbeat. A quiet device can stay connected. The two-minute
  access check also refreshes panel firmware and configuration version when
  reported. Neither version changes nor partition-only updates advance the
  communicator timestamp. Reloads clear monitoring statistics but do not
  reset session safeguards or the scan limit.

For support, use **Settings → Devices & services → FSK ArmME → ⋮ → Download
diagnostics** on the entry. Home Assistant may not offer downloads when
setup fails; check the entry error or **Settings → System → Logs** instead.
The report includes software versions, setup state, transport and session
safeguards. Where available, it includes the setup failure category and remaining
session wait. Loaded entries also report poll and cache health, Wi-Fi outcomes
and remaining scan cooldown, or MQTT subscription mode and the last successful
access check.

- **Missing HTTPS readings:** Check `partition_monitoring` for the last verified
  primary assignment, whether the primary is reporting, and how many extra
  partitions are configured, eligible and reporting. An extra needs both a
  successful read and a row in the final partition status. A failed poll never
  counts cached rows as reporting. The access countdown is when a check becomes due
  on a normal poll, not a scheduled poll or authorization to send a command.
- **Duplicate or missing zones:** Check `zone_assignments`. It counts
  reporting partitions checked and lookups that were unavailable, plus
  included, excluded and unknown zone rows. A shared zone counts once per
  partition. The download contains no assignment lists.
- **Missing entities:** Choose **Download diagnostics** on the **device** for
  an additional `entity_summary` by platform. It distinguishes disabled
  entities from those not loaded (no state or a restored placeholder), unknown
  or unavailable readings, and entities reporting a value. The diagnostic count
  is a subset of the total. Only registered entities are counted.

ArmME's data excludes credentials, identifiers (including SIM suffixes),
addresses, network names, free-form provider messages and alarm activity.
Review the entire file and its filename before sharing: Home Assistant adds
system details and may include device names or internal IDs outside ArmME's data.

## Controls and safety

- Before each control action, ArmME fetches the current account assignment,
  panel identity, capabilities and labels. If it cannot verify the target,
  it does not send the panel code or command for that action. If labels
  changed, controls remain unavailable until metadata refreshes, even if you
  cancel Configure. Entity IDs stay the same.
- Each command verifies its own target. On panels with individual status,
  access to the primary is also required to arm another partition.
  When ArmME reports that an additional monitored partition is no longer
  assigned, its zone sensors become unavailable and polling skips it.
  After a command detects an assignment change, the next poll rechecks
  access. If access is still missing, ArmME checks again on the first
  poll after five minutes and repeats until access returns. Zone sensors
  wait for fresh readings; no command is replayed.
- ArmME saves the first verified serial even if setup then fails to
  confirm capabilities or partition access. The entry and entity IDs stay
  the same. A different serial at the same device ID or conflicting serials
  stop access. Confirm any hardware replacement before configuring a new panel.
- Home uses stay profile 1. Night uses sleep, when supported. The SDK checks
  support and current state before writing. It skips an already satisfied
  request. If the panel state prevents arming, Home Assistant updates the
  status without retrying the command.
- For individual Stay arming, check `capabilities.stay` and
  `capabilities.stay_profiles` in diagnostics. The panel must report
  `StayArm` and at least one profile; the profile count alone is not enough.
  The SDK reads the selected partition before arming and requires explicit
  readiness, alarm and mode information. After a write it checks the same
  partition immediately and up to four more times (five seconds apart during
  exit delay, one second otherwise). No other partition is updated by that
  command. Disarm and bypass are never enabled on this route.
- **Disarm requires a numeric panel code.** Enter it on the keypad or supply
  `code` in the `alarm_control_panel.alarm_disarm` action. Preserve leading
  zeros by passing the code as a string. Before upgrading, review automations,
  scripts and scenes that disarm a partition.
- **Scenes** that restore `disarmed` do not pass a code. Without a default
  code on that partition's alarm entity, the partition stays armed. If you
  prefer not to set a default, remove the alarm from the scene and use a
  separate Disarm action with a code in a script or automation.
- To disarm without typing, set a **Default code** in Home Assistant's
  settings for the intended alarm entity. Home Assistant supplies it when
  the action code is empty or omitted. Anyone who can control that entity
  can then disarm it without entering a code.
- Arming without an action or entity default code uses the configured panel
  code. Restrict access to these entities and protect your Home Assistant
  configuration and backups.
- **Zone bypass is opt-in for each HTTPS entry.** If enabled, anyone who
  can control the switches in Home Assistant can bypass **and restore**
  zones using the stored code without entering a PIN. Leave this off if
  you only need to monitor bypass status. Disabling the permission does not
  change the panel state. Restore any bypassed zones first, or use the
  keypad or ArmME app to restore them later.
- An acknowledgement alone is not success. The SDK sends a command at most
  once and checks the resulting state before confirming it. If an action is
  **unconfirmed**, check the panel or the ArmME app before trying again.
  An exit delay can outlast the confirmation window.

### Numbered stay profiles

Open the partition's alarm and choose **Arm home** for Stay 1 when arming
is allowed. All Stay profiles map to **Armed home**. **Arm night** is Sleep,
not Stay 2. Home Assistant's alarm card has no numbered profile picker.

With automatic discovery, the alarm's `stay_profiles` attribute lists each
advertised profile by number, even in **Monitor only**. For example,
`"2": {"name": "Perimeter", "active": true}` means Stay 2 is active on this
partition. Names fall back to **Stay N**. A missing flag is `null`, not
`false`. The existing `active_stay_profiles` list contains the reported
active numbers. With no active flags, it is `[]` when all are reported off
and `null` when a flag is missing.

**Upgrading from a preview with Stay buttons and sensors?** First check
automations, scripts, dashboards and helpers that reference them. Use the
alarm's `armed_home` state for Home mode or its profile attributes for a
specific Stay flag. Replace button presses with the action below targeting
the same alarm and profile number. Alarm IDs are unchanged. After a restart
and a successful poll, the old preview entities may appear as **Not provided**.
Back up before removing only confirmed unused copies. The integration does
not delete registry entries.

**FSK ArmME (MiFalcon): Arm a stay profile** requires administrator
access for user calls. This restriction does not change permissions for
standard alarm actions. Replace the example entity with the
intended alarm partition:

```yaml
action: fsk_armme.arm_stay_profile
target:
  entity_id: alarm_control_panel.example_partition
data:
  profile: 2
```

Use a whole number from 1 through the panel's advertised limit. The action
uses the entity's default code or the saved panel code. It verifies the
result and does not disarm to switch profiles. Normal **Arm home** still
uses profile 1.

## Session recovery

**Repairs:** Home Assistant reports a refused Open with the
saved code or an uncertain session under **Settings → System → Repairs**.
Dismissing the notice does not unlock the panel. Follow the matching
recovery steps below. The issue clears after a successful first refresh.

**The internet connection dropped.** If the connection fails
while renewing a token, checking command capabilities or connecting for
Open, entities become unavailable. The next scheduled poll starts a fresh
client using the saved refresh token when available. It rechecks panel identity
and partition access before reading status and refreshes communicator data.
During setup, Home Assistant schedules its own retry. Neither case creates
a new Repair. Commands are never queued for later.

After reconnecting, arm modes and bypass availability reflect the current
permissions and capabilities. A read-only bypass sensor becomes unavailable
when its switch works again. If device details or entity labels changed,
Home Assistant reloads the entry once after a successful read to refresh
cached names. Entity IDs stay the same.

If the connection drops mid-session, the SDK allows a short time
to connect for Close, within the original request timeout. It never
resends a delivered Close or replays an alarm command. A failed read can
recover on the next poll when Close was confirmed. If only an additional
zone read fails and cleanup is confirmed, the primary poll can continue
after rediscovery confirms the same monitored partitions. Otherwise the
poll stops rather than mixing reports from different sets of partitions.

**Open or Close was unconfirmed.** If a request may have arrived but its
reply was lost, or an open session could not be closed, the integration
blocks new sessions, even across reloads and restarts. **By default**
a runtime failure appears as a setup error after five minutes. That timer
does not contact the panel or prove that the old session expired.

**Manual recovery (default).** If a session was already blocked before
the upgrade, confirm it manually once. Versions 0.2.0 and 0.3.1 wrote the
same unversioned record, so the integration cannot tell which created it.
Selecting a timeout cannot clear an old, incomplete or unrecognized record.

To recover manually:

1. Verify independently that the previous session ended. **If you cannot
   verify this, leave the session blocked.**
2. Go to **Settings → Devices & services → FSK ArmME (MiFalcon) → Reconfigure**.
   Confirm the session ended and correct the code if needed. After the
   five-minute manual review, you must also enter the account password
   and panel code, even if the system clock moves backward. A reload or
   account reauthentication is not confirmation.

**Automatic status recovery (opt-in).** Under **Settings → Devices &
services → FSK ArmME (MiFalcon) → Configure → Confirmed session timeout**,
choose **30 seconds** if you have confirmed that a disconnected session on
your panel always expires within that time, even if the Open or Close
response was lost. This is separate from the normal polling interval.
For longer timeouts choose a preset or enter whole minutes (5–1440),
rounding up. A bare **30** means **30 minutes**, not 30 seconds.

Waiting too little could overlap sessions. If you do not know the maximum
lifetime, leave **Manual recovery** selected and check with your provider.
A successful login or a working mobile app does not prove closure.

Only new, versioned session records qualify. A full wait starts on first
enabling recovery for such a record, after every new uncertain session and
after a Home Assistant restart. Reloading an entry cannot skip the wait. Home
Assistant's setup backoff may extend it. Select **Manual recovery** to
cancel a pending automatic check.

Home Assistant then signs in, verifies the panel and primary partition,
and uses the saved code for **one fresh primary status read**. A successful
read and confirmed Close clear the Repair. Additional partitions resume on
the next regular poll. No arm, disarm or bypass command is ever replayed.
If an earlier command may have reached the panel, check the actual state
before deciding whether to send a new one.

**If recovery stops**, check the Repair. A temporary outage leaves the
automatic check pending. If verification fails, check the original panel,
its labels and primary partition access in ArmME, then reload the entry.
A verified serial stays bound even if an optional label is malformed.
If authentication fails, follow the reauthentication prompt instead.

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

**Bypass switches** are under **Configuration** on the device page. When
permission is off, existing switches become unavailable and automatic
discovery does not add new ones. Their registered IDs are preserved.
Check `bypass.blocked_reason` in the integration diagnostics:
`bypass_disabled` means the switch permission is off. Also check the
control policy, selected partition and account permissions. The counts
compare reported zones with controllable ones. The SDK requires both `ZoneBypass` and
`ZoneStatus`, the zone count and an accessible HTTPS partition.
`ZonePartitionStatus` alone does not confirm bypass support.

ArmME can assign access to the entire panel (`Partition: -1`) or list specific
partitions. Keep a **positive** partition number in **Configure** in either
case. A panel-wide assignment never changes the selected target.
`partition_not_in_access_list` means that the account lists other partitions
but not the selected one. Check sharing permissions in ArmME. After a change,
wait for the next access check or reload the integration for an immediate
check. Do not switch partitions just to clear this warning: doing so
retargets the existing zone entities.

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
