# Changelog

## 0.1.33

- **A power cut heals itself.** Switching a house's power feed dropped a
  dozen devices, which came back on new addresses. The heal pass an hour
  later repaired nothing: it compared tuya-local's entries against the scan
  cached when the page was last opened, that morning, where every device was
  still exactly where its entry said. Heal now waits for a scan of its own,
  and skips the pass rather than use an old one.
- **Healing starts when devices go dark, not hours later.** The bridge asks
  Home Assistant once a minute (one template render) whether any converted
  device has gone wholly unavailable, and looks for it on the network a
  minute later, then after 2, 4 and 8 minutes, then every 10 minutes for as
  long as it stays dark. So a lamp unplugged for a week is found within ten
  minutes of being plugged in, wherever DHCP puts it. A look is cheap: it
  listens for broadcasts, and only opens tuya-local's settings for dark
  devices it actually hears, so a device that is simply off costs no Home
  Assistant calls at all. The busy subnet probe is never used for this.
- **Heal passes show in the add-on log**, including what each repair changed.
  At the old log level a successful repair left no trace.
- **Moving entity ids pairs far more by itself.** It matched on the entity's
  name, then on the domain when only one was left each side. Tuya's cloud and
  tuya-local often name the same thing differently ("Power-on behavior" /
  "Initial state", "Indicator light mode" / "Light mode", "Socket 1" /
  unnamed), so on one heater plug three of six had to be paired by hand. It
  now also matches on the Tuya datapoint both integrations write into the
  entity's unique_id, then on names that differ only in spelling or by a
  qualifier. Still only where the answer is unambiguous both ways.
- **The last-resort pairing no longer joins unrelated settings.** "One left
  on each side" paired a plug's cloud *Child lock* switch with tuya-local's
  *Overcharge cutoff* switch once everything else had paired. Where both
  datapoints are known and differ, they are left for you to choose.

## 0.1.32

- **Devices tuya-local never discovered can be converted.** Conversion only
  ever continued Home Assistant's discovery flow. A device the bridge could
  see but Home Assistant held no flow for got a disabled checkbox and advice
  to power-cycle it, and a device on another subnet or VLAN was just listed
  as "not discovered". The bridge now opens tuya-local's own setup, the way
  "Add integration" would, and fills it in with the address and key it
  already has. For a device nothing heard at all, tick it, type its address
  from your router's device list, and it converts like any other. A setup
  the bridge opened and could not finish is closed again, not left behind.
- **Conversion no longer stops at `select_type_auto_detected`.** tuya-local
  2026.11 shows the device-type form under that name whenever protocol
  "auto" worked out the version itself. Thanks to @benoit-mahiat (#3).
- **Ready for Home Assistant 2027.12's ingress change.** The page reads the
  standard `X-Forwarded-Prefix` header, falling back to `X-Ingress-Path`,
  which 2027.12 removes.

## 0.1.31

- **Auto-heal now notices a device that has moved.** It judged drift against
  the bridge's own store, but every page load and every heal pass writes the
  latest scan into that store. So once a moved device had been seen at its new
  address, the store agreed with the scan, nothing looked out of date, and the
  tuya-local entry kept pointing at the old address for good. One failed
  repair, or just opening the page, was enough. On one house three bulbs sat
  unavailable for weeks while auto-heal reported nothing to do. Healing now
  reads each entry's actual host, key and protocol from its own options form,
  without submitting anything, and compares the network against that. A
  repair that fails is retried on the next pass instead of being forgotten.

## 0.1.29

- **A device can now replace one from any integration.** The swap found its
  pair by looking for the same Tuya id twice, which only works when the same
  cloud knows the device. LEDVANCE bulbs reach Home Assistant through
  SmartThings — a SmartThings uuid, no Tuya id anywhere — so five converted
  bulbs sat there reporting "needs both a cloud and a local device in Home
  Assistant", which is true and useless. It now asks which device the
  converted one replaces, ranked by name with the likeliest first, and
  remembers the answer so it is asked once.
- **Re-sync brings the entry back itself.** Saving the options left an entry
  in `setup_retry` retrying on its own schedule with the values it had already
  failed on, so a successful repair looked like it had done nothing until the
  integration was reloaded by hand. It now asks for the reload.

## 0.1.28

- **Re-sync works.** It was sending the config flow's field set at the options
  flow, which answered `not a valid option at 'device_id'` and changed
  nothing: an entry that already exists knows which device it is. The repair
  now reads the form it has been handed and fills in only what that form asks
  for — and a protocol version the form will not accept falls back to "auto"
  rather than failing the whole submission.

## 0.1.27

- **The scan no longer loops.** "Rescan" left `?rescan=1` in the address bar
  and the page's own refresh re-requested it, starting another scan every six
  seconds — a counter going 16s, 0s, 16s for ever. It now starts the scan and
  drops the parameter.
- **The status page is quick again.** Checking for automations that point at a
  cloud device read every automation on the instance on every page load —
  ninety-eight HTTP calls on one real install, which is the difference between
  a page and a wait. That result is now cached.
- **Re-sync with tuya-local.** A device can be plainly reachable and its entry
  still refuse to load, because the address, key or protocol it was set up
  with has moved on. Healing only acts where it can prove something changed;
  this just re-sends what we can see now.

## 0.1.26

- **Automations that target a device can be repointed.** Moving an entity id
  carries every reference to it, because the id *is* the reference. A device
  reference is an internal id that no rename can follow, so automations built
  with the editor's device actions kept pointing at the cloud device the
  conversion disabled — running on schedule and doing nothing. The status page
  now finds them, shows which and how many references each has, and repoints
  them. Every automation is saved whole beforehand.
- **The converted device inherits the area and labels.** It arrived in "no
  area" while the disabled original kept the room, which makes it unfindable
  in exactly the places people look. Only copied where the local device has
  nothing of its own, so a deliberate choice is never overwritten.

## 0.1.25

- **The device name now follows the entity ids.** The local device takes the
  cloud device's name and the cloud one gains a `(cloud)` suffix, so two
  identically named devices no longer sit side by side in every picker.
  Devices swapped before this existed are offered a catch-up on the status
  page.
- **Learning a key is no longer reported as losing one.** A record is created
  the moment a device is heard on the network, before any account has been
  consulted, so the first key ever fetched was announced as "rotated — your
  entry is dead". Five LEDVANCE bulbs said exactly that, at the instant their
  keys were first read.

## 0.1.24

- **Says when a key can no longer be vouched for.** A Smart Life key is re-read
  on every refresh, so a rotated one is caught within minutes. A key from a
  LEDVANCE or SYLVANIA account is read once, when you typed that password, and
  nothing re-reads it — so if such a device is re-paired, its key changes and
  the only symptom is the device going quiet weeks later. The status page now
  names those devices, says which account would settle it, and links to a
  sign-in form already filled in.

## 0.1.23

- **Devices from another brand can now actually be converted.** They appeared
  on the status page and then vanished the moment you pressed a button —
  "nothing selected" for a device plainly listed and ticked. Only the status
  page folded in keys fetched from a vendor account; every page that acted
  rebuilt the picture from the Smart Life session alone, where those devices
  do not exist. One place now decides what devices there are.
- Auto-heal covers them too. A vendor key cannot be re-fetched without the
  password, but addresses and protocol versions drift like anything else.

## 0.1.22

- **Other brands can be signed in to from the add-on.** LEDVANCE, SYLVANIA and
  other white-label Tuya apps are separate accounts the Smart Life login
  cannot see, so their devices sat in the unexplained list for ever. There is
  now a form beside that list; the password is used once and never stored, and
  the keys join the reconciliation like any others.
- **Undoing an id move is a button.** Both it and the swap were command-line
  only, which is no use to anyone running the add-on — and an undo you cannot
  reach is not really an undo.
- The undo preview says the thing people will not have thought of: putting the
  ids back means anything referring to them is talking to the cloud again.

## 0.1.21

- **A choice made for one device is no longer offered to another.** Swapping
  several devices at once sent every answer to every device, so the ones it
  was not meant for refused it — reporting "failed: no longer needs a pairing"
  next to the move that had just succeeded. Nothing was actually wrong with
  the swap; the report was.

## 0.1.20

- **Where the matcher will not guess, it now asks.** A plug's cloud switches
  are "Socket 1" and "Child lock" while tuya-local calls its own nothing and
  "Overcharge protection" — nothing to match on, and guessing could put a
  switch on the wrong relay. The preview now offers a dropdown of the sensible
  local entities for each one, so the main switch can be paired in one click
  instead of being refused.
- Entities with no local counterpart at all still say so plainly rather than
  being offered a choice that does not exist.
- The add-on description no longer says conversion is unconfirmed. It has been
  confirmed on a live install since 0.1.14, and the add-on page had been
  saying otherwise ever since.

## 0.1.19

- **Finds the right device when several claim the same Tuya id.** An
  identifier is a claim rather than a title: any integration can attach itself
  to a device by reusing it, and helpers that derive energy sensors do exactly
  that. Three devices shared one id on a real install, and the bridge picked
  the helper — so it hunted for a plug's switch among generated energy sensors
  and reported "nothing pairs up to swap" for a device that had four perfectly
  good pairs. It now picks the device whose own config entry belongs to the
  integration in question.

## 0.1.18

- **Plugs can have their entity ids moved.** Tuya's cloud calls a plug's only
  switch "Socket 1" while tuya-local leaves the primary entity unnamed, so
  matching on the name reported "no entries to match with" for the most
  common device there is. Entities now also pair on the domain alone where it
  is unambiguous — exactly one on each side. Where a domain holds several of
  either, they are still reported rather than guessed at, because putting
  readings on the wrong sensor is worse than saying nothing.

## 0.1.17

- **Auto-heal**, on by default every 6 hours (`heal_interval_hours`, 0 to turn
  off). A tuya-local entry pins an address, a local key and a protocol
  version, none of which stay put; when one moves the device goes quiet with
  nothing in the log naming the cause. This re-derives all three and re-syncs
  the entry.
- **The network scan no longer blocks the page.** It ran inline, so the first
  load simply did not answer for most of a minute — indistinguishable from a
  hung request. It now runs in the background, the page says it is scanning
  and counts the seconds, and refreshes itself when there is more to show.
  "Rescan" returns immediately for the same reason.
- **The running version is shown at the bottom of every page**, so "did my
  update actually land?" is answerable without leaving it.

## 0.1.16

- **Already-converted devices can have their entity ids moved too.** The offer
  after a conversion only helped devices converted from then on; anything
  converted earlier was stuck. The "Already on tuya-local" list now has a
  checkbox per device and the same preview.
- Devices whose ids have already been moved show a tick instead of a checkbox,
  so the list says what is done rather than inviting it twice.

## 0.1.15

- **Moving entity ids across is now offered in the web UI**, right after a
  conversion. Converting mints new entities, so automations, scripts and
  dashboards still point at the old cloud ones and quietly stop working —
  which made the conversion only half the job. The local entity takes the id
  the cloud one had, so nothing referring to it needs editing at all.
- It is previewed before anything moves, and says which entities have no local
  counterpart and so stay on the cloud. Every move can still be rolled back.

## 0.1.14

- Answers tuya-local's closing step after it was renamed from `name` to
  `choose_entities` in 2026.9.0, which stopped conversion one form short of a
  device with "unhandled step 'choose_entities'".
- That step is now recognised by its shape — a form asking for nothing but a
  name — rather than by its id, so the next rename should not break it.
- **A device has now been converted end to end on a live install.**

## 0.1.13

- Drops **armv7**. Home Assistant removed support for it in 2025.12, so it
  could not be published for that architecture anyway.

- Installs and updates now **pull a prebuilt image** instead of building one on
  your machine. Building locally meant every install depended on apk, PyPI and
  a `git clone` from inside your Docker build, none of which time out — when
  one stalled, the install sat at 0% with no error and survived a Home
  Assistant restart, because add-on jobs belong to the Supervisor rather than
  Core.

## 0.1.12

- Works without VomeHome. A direct Home Assistant connection is now the
  default everywhere, and every command resolves it the same way — direct
  users previously lost the "already converted" group, which makes a
  converted device look offline.
- Answers tuya-local's closing `name` step, which is what left conversion one
  form short of a device. **Still unconfirmed on a live install** — please
  report either outcome.
- The add-on release checks no longer skip silently when PyYAML is missing,
  which is how a stale package pin reached a release.

## 0.1.11

- Say what is happening while converting. It talks to Home Assistant device by
  device and scans the subnet for any that moved, which can run past a minute
  with nothing on screen.

## 0.1.10

- Resume a config flow that is already part way through, rather than failing
  on a step that was answered in an earlier attempt.

## 0.1.9

- Read what each flow step is asking for instead of assuming its shape, and
  stop trusting an address that several devices claim — that is the gateway
  forwarding broadcasts, not the device.

## 0.1.8

- Find a device that has changed address instead of failing on the old one.

## 0.1.7

- Read `setup_mode` options from the selector, checked against a live flow.

## 0.1.6

- Read the body of a 400 rather than raising on it, so the reason reaches you.

## 0.1.5

- Answer tuya-local's `setup_mode` step before sending device fields.

## 0.1.4

- Read discovery flows over WebSocket when the REST proxy refuses.

## 0.1.3

- Pin the package to a commit. Docker caches the install layer on the text of
  the command, so tracking a branch meant a rebuild reinstalled the *old*
  package: the version went up, the code did not.

## 0.1.2

- Serve correctly behind Home Assistant ingress.

## 0.1.1

- Pick up the `build.yaml` fix.

## 0.1.0

- First release: find local keys, reconcile them against what is on the
  network, and convert to tuya-local.
