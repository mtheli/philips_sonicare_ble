# Philips Sonicare BLE Integration for Home Assistant

[![Home Assistant Marketplace](https://img.shields.io/badge/Marketplace-listed-41BDF5.svg)](https://www.home-assistant.io/integrations/marketplace/)
[![GitHub Release](https://img.shields.io/github/v/release/mtheli/philips_sonicare_ble)](https://github.com/mtheli/philips_sonicare_ble/releases)
[![License: MIT](https://img.shields.io/github/license/mtheli/philips_sonicare_ble)](LICENSE)
[![nixpkgs](https://img.shields.io/badge/nixpkgs-packaged-5277C3?logo=nixos&logoColor=white)](https://search.nixos.org/packages?channel=unstable&query=philips-sonicare-ble)

This is a custom component for Home Assistant to integrate **Philips Sonicare BLE toothbrushes**.

The integration connects to your toothbrush via **Bluetooth Low Energy (BLE)** to provide battery status, brushing session data, brush head wear tracking, and more. All communication is fully local -- no cloud, no app required.

<a href="screenshots/ToothBrush1.png"><img src="screenshots/ToothBrush1.png" alt="Device overview in Home Assistant" width="880"></a>

Four connection methods are supported:

1.  **Direct Bluetooth** ⭐ -- connects from the HA host's Bluetooth adapter (built-in or USB). Uses a persistent live connection with a poll fallback.
2.  **ESP32 BLE Bridge** ⭐ -- an ESP32 running a custom ESPHome component acts as a wireless BLE relay. Recommended for out-of-range setups; supports multiple devices and notification throttling.
3.  **Bluetooth Proxy** -- uses an existing ESPHome `bluetooth_proxy`. Works for a single Sonicare per proxy; not recommended due to stability issues.
4.  **MQTT Gateway** -- another device near the brush, e.g. a phone running the [Sonicare Android gateway](https://github.com/Marthinek/sonicare-android-gateway), holds the Bluetooth connection and publishes the brush via MQTT. Only for Series 6500 / 7100 / For Kids brushes.

⭐ = recommended path -- Direct Bluetooth if the HA host is in range of the brush, otherwise the ESP32 BLE Bridge.

See [Configuration](#configuration) for setup instructions.

---

## Table of Contents

- [Tested Models](#tested-models)
- [Dashboard Card](#dashboard-card)
- [Community](#community)
- [Supported Languages](#supported-languages)
- [Features](#features)
  - [On the charger](#on-the-charger)
  - [Session history](#session-history)
  - [Charting the history](#charting-the-history)
  - [Actions](#actions)
- [Prerequisites](#prerequisites)<!-- ha-marketplace:exclude-start -->
- [Installation](#installation)<!-- ha-marketplace:exclude-end -->
- [Configuration](#configuration)
  - [Option A: Direct Bluetooth](#option-a-direct-bluetooth)
  - [Option B: ESP32 BLE Bridge](#option-b-esp32-ble-bridge)
  - [Option C: Bluetooth Proxy](#option-c-bluetooth-proxy)
  - [Option D: MQTT Gateway](#option-d-mqtt-gateway)
  - [Bluetooth adapter](#bluetooth-adapter)
- [How It Works](#how-it-works)
- [Troubleshooting & Caveats](#troubleshooting--caveats)
- [Sending a capture](#sending-a-capture)
- [BLE Protocol](#ble-protocol)
- [Screenshots](#screenshots)

---

## Tested Models

| Model | Direct BLE | ESP32 Bridge | Tested by |
| :--- | :---: | :---: | :--- |
| **Sonicare For Kids** | | | |
| [HX6340](https://www.usa.philips.com/c-p/HX6351_41/sonicare-for-kids-sonic-electric-toothbrush) | :white_check_mark: | :white_check_mark: | Maintainer |
| HX6322, HX6352 | :white_check_mark: | — | Community ([GrumpyMeow#14](https://github.com/GrumpyMeow/sonicare-ble-hacs/issues/14#issuecomment-4258415247)) |
| HX6600 | *not yet tested* | :white_check_mark: | Community ([#33](https://github.com/mtheli/philips_sonicare_ble/issues/33)) |
| **FlexCare Platinum Connected** | | | |
| HX9120 | *not yet tested* | *not yet tested* | — |
| **ExpertClean** | | | |
| [HX962V](https://www.usa.philips.com/c-m-pe/dental-professionals/products/tooth-brushes/expertclean) (ExpertClean 7500) | — | :white_check_mark: | Community ([#1](https://github.com/mtheli/philips_sonicare_ble/issues/1)) |
| HX960V (ExpertClean 7300) | :white_check_mark: | :white_check_mark: | Maintainer |
| **DiamondClean Smart** | | | |
| [HX992X](https://www.usa.philips.com/c-p/HX9903_11/sonicare-diamondclean-smart-9300-sonic-electric-toothbrush-with-app) | :white_check_mark: | :white_check_mark: | Maintainer |
| [HX993X](https://community.home-assistant.io/t/philips-sonicare-integration-for-bluetooth-toothbrushes/178229/75) (DiamondClean Smart 9300) | :white_check_mark: | :white_check_mark: | Community ([forum](https://community.home-assistant.io/t/philips-sonicare-integration-for-bluetooth-toothbrushes/178229/75), [#40](https://github.com/mtheli/philips_sonicare_ble/issues/40)) |
| **DiamondClean 9000** | | | |
| [HX960X](https://www.philips.de/c-p/HX9601_03/sonicare-diamondclean-9000-elektrische-zahnbuerste-mit-app) | :white_check_mark: | — | Community ([#9](https://github.com/mtheli/philips_sonicare_ble/issues/9)) |
| HX991A | — | :white_check_mark: | Community ([#15](https://github.com/mtheli/philips_sonicare_ble/issues/15)) |
| HX991B | :white_check_mark: | :white_check_mark: | Community ([#9](https://github.com/mtheli/philips_sonicare_ble/issues/9#issuecomment-4321642114), [#15](https://github.com/mtheli/philips_sonicare_ble/issues/15)) |
| HX991K | — | :white_check_mark: | Community ([#20](https://github.com/mtheli/philips_sonicare_ble/issues/20)) |
| [HX991M](https://www.usa.philips.com/c-p/HX9911_91/9000-series-sonic-electric-toothbrush) | :white_check_mark: | :white_check_mark: | Community ([forum](http://community-smarthome.com/t/philips-sonicare-ble-zahnbuerste-in-home-assistant-mit-echtzeit-sensoren/10555/17), [#7](https://github.com/mtheli/philips_sonicare_ble/issues/7)) |
| HX991X | :white_check_mark: | :white_check_mark: | Community ([#25](https://github.com/mtheli/philips_sonicare_ble/issues/25), [#32](https://github.com/mtheli/philips_sonicare_ble/issues/32), [#35](https://github.com/mtheli/philips_sonicare_ble/issues/35), [#39](https://github.com/mtheli/philips_sonicare_ble/issues/39)) |
| **DiamondClean Prestige** | | | |
| [HX999X](https://www.usa.philips.com/c-p/HX9990_11/sonicare-9900-prestige-power-toothbrush-with-senseiq) | :white_check_mark: | :white_check_mark: | Maintainer, Community ([forum](https://community.home-assistant.io/t/philips-sonicare-ble-toothbrush-integration-with-30-sensors/999515/5)) |
| **Series 6500** | | | |
| [HX741B](https://www.philips.de/c-p/HX7411_02/6500-wiederaufladbare-schallzahnbuerste) (advertises as HX741X) | *not yet tested* | :white_check_mark: | Community ([#48](https://github.com/mtheli/philips_sonicare_ble/pull/48)) |
| HX7410 | *not yet tested* | *not yet tested* | Community, through the [MQTT gateway](#option-d-mqtt-gateway) ([#57](https://github.com/mtheli/philips_sonicare_ble/issues/57)) |
| **Series 7100** | | | |
| [HX742X](https://www.usa.philips.com/c-p/HX7423_43/sonicare-7100) | :white_check_mark: | :white_check_mark: | Maintainer, Community ([#4](https://github.com/mtheli/philips_sonicare_ble/issues/4), [#13](https://github.com/mtheli/philips_sonicare_ble/issues/13), [#27](https://github.com/mtheli/philips_sonicare_ble/issues/27), [#38](https://github.com/mtheli/philips_sonicare_ble/issues/38)) |

Any BLE-enabled Philips Sonicare toothbrush using either the standard protocol or the newer Condor protocol (Series 7100 HX742X, Sonicare For Kids HX6600) should work (Sonicare For Kids, ExpertClean, DiamondClean Smart, DiamondClean 9000, DiamondClean Prestige, Series 6500, Series 7100, and more). The integration auto-discovers compatible devices via BLE and selects the right protocol automatically. If you have a different model — happy to hear your test results! If your model is listed but an entity shows a wrong value or is missing, a [capture](#sending-a-capture) helps to find out why.

> [!IMPORTANT]
> The brush needs Bluetooth. Some series sell handles with and without it under almost identical model numbers, e.g. HX742X (Bluetooth) vs. HX743A (none), or HX741B (Bluetooth) vs. HX740B (none). If the box doesn't mention Bluetooth or the Sonicare app, the brush can't be connected.

> [!NOTE]
> Some models (ExpertClean, HX991M, DiamondClean Prestige, Series 7100, Sonicare For Kids HX6600) require **BLE bonding**. The integration detects this automatically and pairs the device during setup. Models like DiamondClean Smart and the earlier Sonicare For Kids (HX63xx) use open GATT and connect without pairing. Series 7100 brushes additionally use a **rolling private address (RPA)** that can change as often as every ~15–20 seconds — bonding is what allows the host to follow the brush across address rotations. Bonding also needs a host adapter with a working SMP implementation; some cheap USB dongles can't complete it (see [Known Issues](docs/KNOWN_ISSUES.md#some-usb-dongles-cannot-complete-smp-bonding)).

---

## Dashboard Card

For a visual brushing dashboard, use the [**Toothbrush Card**](https://github.com/mtheli/toothbrush-card) -- a custom Lovelace card with live sector tracking, pressure display, and brush head wear indicator. Works with Philips Sonicare, Oral-B and Laifen toothbrushes.

The card is a **separate project and not bundled with this integration** -- install it in addition from the Marketplace (search for "Toothbrush Card"). The button below opens the **Toothbrush Card** repository in the Marketplace -- it does not install this integration:

[![Open Toothbrush Card in the Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=mtheli&repository=toothbrush-card&category=plugin)

<a href="screenshots/CardBrushing.png"><img src="screenshots/CardBrushing.png" alt="Toothbrush Card with Sonicare while brushing" width="400"></a>

For small displays and wall panels there is also a compact view (`tooth_style: none`) with a large standalone timer -- shown here with the header and chips still enabled. With the header hidden as well (`show_header: false`), two of these fit side by side on a 480x480 wall panel:

<a href="screenshots/CardCompact.png"><img src="screenshots/CardCompact.png" alt="Toothbrush Card compact view" width="400"></a>

---

## Community

### Displays on the ESP bridge

The ESP32 bridge can drive a small screen next to the brush, without Home Assistant dashboards. Two example configs, with photos in the [ESPHome README](esphome/README.md#atoms3r-display):

| <img src="screenshots/AtomS3R-display.jpg" alt="AtomS3R status screen while brushing" width="200"> | <img src="screenshots/ES3C35P.jpg" alt="ES3C35P dashboard while brushing" width="267"> |
| :---: | :---: |
| [`atom-s3r-display.yaml`](esphome/examples/atom-s3r-display.yaml): M5Stack AtomS3R, progress ring while brushing, battery, duration and a smiley at the end. [`atom-s3r-display-combo.yaml`](esphome/examples/atom-s3r-display-combo.yaml) adds two Philips shavers on the same device | [`es3c35p-display.yaml`](esphome/examples/es3c35p-display.yaml): 3.5" ES3C35P dashboard by [@bvalat](https://github.com/bvalat) |

### Blueprints

[**Toothbrushing Notification System (Morning/Evening)**](https://community.home-assistant.io/t/adhd-friendly-toothbrushing-notification-system-morning-evening/1017326) — a blueprint by [@CoatsyJnr](https://github.com/CoatsyJnr) that reminds you to brush morning and evening, at deliberately unpredictable times so the reminder does not fade into background noise. It triggers on this integration's live brushing state — **Handle State**, **Activity**, **Brushing State** or the **Brushing** binary sensor all work.

Like the card above, this is a **separate project and not bundled with this integration**.

### Maintenance reminders

[Maintenance Supporter](https://github.com/iluebbe/maintenance_supporter) by [@iluebbe](https://github.com/iluebbe) and [Home Keeper](https://github.com/prestomation/ha-home-keeper) by [@prestomation](https://github.com/prestomation) detect this integration and offer a task to replace the brush head, based on the brush head's **Wear** sensor.

<img src="screenshots/MaintenanceSupporterCard.png" alt="Maintenance Supporter card with the brush head replacement due" width="500">

*The Maintenance Supporter card once a brush head is used up.*

[Maintenance](https://github.com/juju35/ha-maintenance) by [@juju35](https://github.com/juju35) picks up the same **Wear** sensor (from v0.5.4) and shows the brush head with what is left of it.

<img src="screenshots/MaintenanceCard.png" alt="Maintenance card with a Sonicare brush head that is used up" width="500">

*The Maintenance card once a brush head is used up.*

---

## Supported Languages

| Language | Code | Comment |
|----------|------|---------|
| English  | en | |
| Deutsch  | de | |
| Français | fr | AI-generated, community review pending |
| Español  | es | |
| Українська | uk | |
| Български | bg | |
| Ελληνικά | el | AI-generated, not yet checked by a native speaker. Corrections are welcome in an [issue](https://github.com/mtheli/philips_sonicare_ble/issues) |
| Italiano | it | AI-generated, not yet checked by a native speaker. Corrections are welcome in an [issue](https://github.com/mtheli/philips_sonicare_ble/issues) |

Setup dialogs, entity names and entity states all follow the language configured in your Home Assistant instance (per-user profile setting). This includes binary sensor states, which otherwise fall back to English. If your language is not yet supported, it falls back to English. Contributions for additional languages are welcome — copy `custom_components/philips_sonicare_ble/translations/en.json`, translate the values and open a pull request.

---

## Features

This integration creates a new device for your toothbrush and provides the following entities based on your device's hardware:

### Main Status
| Entity | Type | Description |
| :--- | :--- | :--- |
| **Handle State** | Sensor | Current state (`Off`, `Standby`, `Running`, `Charging`, `Shutdown`). |
| **Activity** | Sensor | Composite state derived from handle + brushing state (`Off`, `Standby`, `Brushing`, `Paused`, `Charging`), plus `Syncing` while the sessions the brush stored are read (see [Session history](#session-history)). |
| **Brushing State** | Sensor | Detailed brushing status (`Off`, `On`, `Pause`, `Session Complete`, `Session Aborted`). |
| **Brushing Mode** | Sensor | Active cleaning mode (`Clean`, `White+`, `Gum Health`, `Deep Clean+`, `Sensitive`, `Tongue Care`; on the Sonicare For Kids HX6600 `Gentle` and `Extra Gentle`). |
| **Intensity** | Sensor | Current intensity level (`Low`, `Medium`, `High`). |
| **Battery Level** | Sensor | Battery charge level (`%`). |
| **Brushing** | Binary Sensor | Indicates if actively brushing. |
| **Charging** | Binary Sensor | Indicates if currently charging. |
| **Pressure Alert** | Binary Sensor | Indicates if too much pressure is applied (during brushing). |

### Controls
| Entity | Type | Description |
| :--- | :--- | :--- |
| **Brushing Mode** | Select | Set the brushing mode for the next session. Only on the DiamondClean Prestige (HX999X, HX9996), see [Known issues](docs/KNOWN_ISSUES.md#brushing-mode-and-intensity-can-only-be-set-on-the-diamondclean-prestige). Unavailable while brushing. |
| **Intensity** | Select | Set the intensity (`Low`, `Medium`, `High`). Same models as the Brushing Mode select, also unavailable while brushing. |

### Sensor Data (live during brushing)

These sensors are only available while actively brushing and stream live data from the toothbrush's built-in sensors.

| Entity | Type | Description |
| :--- | :--- | :--- |
| **Pressure** | Sensor | Brushing pressure force (`g`). |
| **Pressure State** | Sensor | Pressure classification (`No Contact`, `Optimal`, `Too High`). |
| **Temperature** | Sensor | Handle temperature (`°C`). |

### Brushing Session
| Entity | Type | Description |
| :--- | :--- | :--- |
| **Brushing Time** | Sensor | Current session brushing time (seconds). |
| **Routine Length** | Sensor | Target brushing duration (typically 120s). |
| **Session ID** | Sensor | Current brushing session identifier. |
| **Latest Session ID** | Sensor | Most recently completed session identifier. |
| **Session Count** | Sensor | Total number of stored sessions. |
| **Last Session** | Sensor | When the most recent session started. Its attributes describe it: `session_id`, `duration_seconds`, `target_duration_seconds`, `mode`, `intensity`, `pressure_seconds` (where the brush recorded it), `source` (`retained_session` = read from the brush's own record, `observed` = written when the session end was seen), `time_source` (how the start was worked out) and, where the brush's clock was off during the session, `clock_off_seconds` (by how much, above zero if it ran ahead; the start is already corrected by it). |
| **Last Session Duration** | Sensor | How long the most recent session ran (seconds). |
| **Last Session High Pressure Time** | Sensor | How long the most recent session was brushed too hard (seconds), from what the brush stored with the session, so it is there whether or not Home Assistant was connected while brushing. |
| **Session History** | Sensor | How many stored sessions the integration holds. The `sessions` attribute lists the newest 30 with a known start, `undated` counts those without one; while sessions are being read, `syncing`, `sync_done`, `sync_total` and `sync_started` show the progress. `fetching` is on while only the session that just ended is read. See [Session history](#session-history). |

### Brush Head
| Entity | Type | Description |
| :--- | :--- | :--- |
| **Brush Head Wear** | Sensor | Brush head wear level (`%`, computed from usage/lifetime limit). |
| **Brush Head Usage** | Sensor | Accumulated brush head usage counter. |
| **Brush Head Limit** | Sensor | Maximum brush head lifetime. |
| **Brush Head Type** | Sensor | Brush head family (`Clean (C)`, `White (W)`, `Gum Care (G)`, `All-in-One (A)`, `Sensitive (S)`, `TongueCare+`, `Non-RFID`). The head only reports its family, not the series, so a C1, C2 and C3 head all show as `Clean (C)`. |
| **Brush Head Serial** | Sensor | Brush head serial number (from NFC tag). |
| **Brush Head Date** | Sensor | Brush head manufacturing date. |
| **Brush Head Ring ID** | Sensor | Color ring identifier (for family brush head tracking). |
| **Brush Head NFC Version** | Sensor | NFC chip version on the brush head. |
| **Brush Head Payload** | Sensor | Raw NFC payload data (hex). |
| **Brush Head Belongs To** | Select | The Home Assistant person the brush head on the handle belongs to, or *Unassigned*. Only with [the brush head of each session](#one-brush-several-people) switched on. |
| **Counterfeit Brush Head** | Binary | On when no valid NFC serial could be read after 30 s of brushing — usually a counterfeit head without NFC chip, or no head attached. Also raises a dismissable repair warning (configurable in the options). |
| **New Brush Head** | Button | Starts the wear over from now. Sonicare for Kids only, see [below](#brush-head-of-a-sonicare-for-kids). |
| **Brush Head Changed On** | Date | The day the wear is counted from, can be changed. Sonicare for Kids only. |

#### Brush head of a Sonicare for Kids

A Sonicare for Kids (HX63xx, HX6600) cannot read its brush head, so you say when it was changed: press **New Brush Head**, or enter the day under **Changed On**. The setup asks for that day as well; it can be left empty. From then on the integration adds up the sessions it holds, and **Wear**, **Sessions Left** and **Usage** follow, measured against the six hours of brushing other Sonicare heads are made for (three months of twice two minutes a day). Until a change is entered they stay unknown.

- The count is per brush: children sharing one handle with a head each are counted together.
- For a change before the first session held, the days in between count as twice two minutes each.
- Not through an MQTT gateway, where the sessions are not collected.

### Diagnostics
| Entity | Type | Description |
| :--- | :--- | :--- |
| **Motor Runtime** | Sensor | Cumulative motor runtime (seconds). Not available on the 7100 series (HX742X) — the Condor protocol has no equivalent counter. |
| **Handle Clock** | Sensor | The time on the brush's clock. The integration sets the clock to the date on connect while the motor is off, so this mostly shows the last connect; a clock still counting from zero (never set, or reset by a flat battery) reads as unknown. Not shown for the 7100 series (HX742X), whose clock is set the same way where the session history is kept. |
| **Model Number** | Sensor | Device model number (e.g., HX992B). |
| **Firmware** | Sensor | Installed firmware version. |
| **Last Seen** | Sensor | Timestamp of last successful data read. |
| **BLE RSSI** | Sensor | BLE signal strength in dBm (Direct BLE only). |
| **Adapter** | Sensor | Name/path of the BLE adapter currently carrying the link (e.g. `hci0`, ESP device name + bridge slot, MQTT gateway name + version). |
| **Adapter Selection** | Sensor | *Chosen by Home Assistant* or *Fixed* (Direct Bluetooth only), see [Bluetooth adapter](#bluetooth-adapter). |
| **Adapter Type** | Sensor | Transport classification: *Direct Bluetooth* / *ESP Bridge* / *Bluetooth Proxy* / *MQTT Gateway*. |
| **Bridge Version** | Sensor | ESP bridge firmware version (ESP Bridge only). |
| **Bridge Firmware** | Update | Passive notification when newer ESP bridge firmware is available, with cumulative release notes. Informational only — there's no install button; reflash via ESPHome (ESP Bridge only). |
| **ESP Last Boot** | Sensor | Timestamp the ESP bridge last booted — useful for detecting unattended reboots (ESP Bridge only). |
| **ESP Connected** | Binary | Whether the ESP bridge is reachable and sending heartbeats (ESP Bridge only). |
| **ESP Build** | Sensor | ESPHome and ESP-IDF version the bridge firmware was built with (ESP Bridge only). |
| **ESP Chip** | Sensor | Chip of the ESP bridge (e.g. *ESP32-S3*); the `address_resolution` attribute shows whether the bridge can follow brushes with a rotating address — `host` can, `controller` cannot, see [known issue](esphome/KNOWN_ISSUES.md#brushes-with-a-rotating-address-stop-reconnecting-on-newer-esp32-chips) (ESP Bridge only, bridge firmware 1.14.2 or later). |
| **BLE Pairing** | Sensor | State of the pairing between the ESP bridge and the brush: *Paired*, *Encryption failed*, *Not paired* or *Not required* (models without pairing). The `failed_connections` attribute counts the connections in a row whose encryption failed. A repair issue appears when the brush has to be [paired again](#pairing-a-toothbrush-again) (ESP Bridge only, bridge firmware 1.17.0 or later). |
| **Gateway Connected** | Binary | Whether the MQTT gateway is online, independent of the brush being connected to it (MQTT Gateway only). |
| **BLE Connected** | Binary | Whether the GATT link to the toothbrush is currently up (with an MQTT gateway: the gateway's link to the brush). |


### On the charger

A brush put back on its charger while connected would sleep after about a minute. While it reports charging, the integration keeps it awake by reading its clock every 20 seconds and setting it again, so **Battery** and **Charging** follow the charge; on brushes that do not report their battery by themselves, the level is read again each time. The brush usually ends the link itself after about 20 minutes on the charger; the integration stops keeping it awake after 20 minutes either way. Direct Bluetooth and the ESP32 BLE Bridge; not through an MQTT gateway. The [Toothbrush Card](https://github.com/mtheli/toothbrush-card) shows a charging battery meanwhile.

### Session history

The brush keeps a record of every session it ran, also the ones brushed out of Bluetooth range. On connect the integration reads the records it does not have yet, all of them in one connection, and keeps them in Home Assistant; while that runs, **Activity** shows `Syncing`. The first connection reads everything the brush holds, which can be several hundred sessions and take a while.

A record carries the brush's own time stamp. Where the brush's clock was set to the date, the start is taken from it; where the clock still counted from zero, the start is worked out from that counter and lands within about a minute. Sessions that cannot be dated either way are kept, but left out of the list and the `get_sessions` action until they can be.

Available on brushes with the storage service, on the Kids models (HX63xx), which hand out their newest 32 sessions, and on the 7100 series (HX742X), which keeps them on its session storage port; not through the MQTT gateway. A Kids brush is sometimes found with its clock set an hour behind in Central European time (behind by the UTC offset); the integration recognises that, dates the sessions stamped on it correctly and sets the clock right.

### One brush, several people

Several people can share one handle, each with a brush head of their own. The brush files with every session which head was on, by the serial of its NFC tag. **Record the brush head of each session** in the options fetches it too (off by default). Sessions already collected are completed on the next connection, as far back as the brush still keeps them. Tested on HX742X, HX991X ([#37](https://github.com/mtheli/toothbrush-card/issues/37#issuecomment-8001969291)) and HX999X.

Whose head it is, you say once: put the head on, wake the brush, and pick the person under **Brush Head Belongs To** on the brush head device. The `assign_brushhead` action does the same for any head by its serial. Sessions already brushed with that head count for the person too, and the assignment holds for all your Sonicare brushes.

- The select is about the head read last. While the brush sleeps, a head put on since is not known yet; its `brushhead_serial` attribute names the one meant.
- Stopped early, a session is filed about 30 seconds later, and without its head if that was taken off meanwhile. The integration then takes the head it read while brushing; `brushhead_source` is `live` on such a session, and its `brushhead_usage` can be missing or not include that session yet.
- A session whose head neither the brush nor the integration read has `brushhead_serial: null` and no person. Heads without an NFC tag always end up like that.
- How worn each head is, and its type, come with its sessions, also for one that is not on the brush.
- Sonicare for Kids brushes do not offer the option.

A single session can be given to a person by hand with the `assign_session` action, on every brush with a [session history](#session-history), also without a brush head to go by. That goes before the brush head, stays with the session and can be taken back:

```yaml
action: philips_sonicare_ble.assign_session
data:
  entity_id: sensor.sonicare_session_history  # any entity of the brush
  session_uid: "c15ca7b4316f493fb28beb0a33920273"  # from get_sessions
  person: person.alex  # leave out to take it back
```

### Charting the history

The `sessions` attribute of **Session History** holds the newest 30 sessions with a known start, so a chart card can draw them directly. Duration and the time brushed too hard, in minutes per session, with [plotly-graph-card](https://github.com/dbuezas/lovelace-plotly-graph-card) (`width` is the bar width in milliseconds, 4 hours here):

```yaml
type: custom:plotly-graph
title: Brushing sessions
hours_to_show: 7d
layout:
  barmode: overlay
entities:
  - entity: ""
    name: Duration
    type: bar
    width: 14400000
    x: $ex hass.states["sensor.sonicare_session_history"].attributes.sessions.map(s => new Date(s.started_at))
    y: $ex hass.states["sensor.sonicare_session_history"].attributes.sessions.map(s => s.duration / 60)
  - entity: ""
    name: Pressure
    type: bar
    width: 14400000
    x: $ex hass.states["sensor.sonicare_session_history"].attributes.sessions.map(s => new Date(s.started_at))
    y: $ex hass.states["sensor.sonicare_session_history"].attributes.sessions.map(s => (s.pressure_seconds ?? 0) / 60)
```

With [apexcharts-card](https://github.com/RomRider/apexcharts-card) the sessions are added up per morning (before 14:00) and evening: apexcharts sizes its columns by the closest two points, and a touch-up seconds after a session would make them hairlines.

```yaml
type: custom:apexcharts-card
graph_span: 7d
header:
  show: true
  title: Brushing sessions
series:
  - entity: sensor.sonicare_session_history
    name: Duration
    type: column
    data_generator: |
      const b = {};
      for (const s of entity.attributes.sessions) {
        const d = new Date(s.started_at);
        d.setHours(d.getHours() < 14 ? 8 : 20, 0, 0, 0);
        b[d.getTime()] = (b[d.getTime()] || 0) + s.duration / 60;
      }
      return Object.entries(b).map(([t, v]) => [Number(t), v]);
  - entity: sensor.sonicare_session_history
    name: Pressure
    type: column
    data_generator: |
      const b = {};
      for (const s of entity.attributes.sessions) {
        const d = new Date(s.started_at);
        d.setHours(d.getHours() < 14 ? 8 : 20, 0, 0, 0);
        b[d.getTime()] = (b[d.getTime()] || 0) + (s.pressure_seconds ?? 0) / 60;
      }
      return Object.entries(b).map(([t, v]) => [Number(t), v]);
```

| plotly-graph-card | apexcharts-card |
| :---: | :---: |
| <a href="screenshots/ChartPlotly.png"><img src="screenshots/ChartPlotly.png" alt="Sessions of the last days in plotly-graph-card" width="414"></a> | <a href="screenshots/ChartApex.png"><img src="screenshots/ChartApex.png" alt="Mornings and evenings of the last days in apexcharts-card" width="414"></a> |

`pressure_seconds` is only there where the brush recorded it. For more than the newest 30 sessions, use the `get_sessions` action below.

### Actions

| Action | Description |
| :--- | :--- |
| `philips_sonicare_ble.get_sessions` | Returns the stored sessions with a known start, oldest first: `session_uid` (the name `assign_session` takes), `session_id`, `started_at`, `time_source`, `duration`, `routine_length`, `brushing_mode`, `intensity`, `pressure_seconds` where the brush recorded it, and `clock_off_seconds` where the start was corrected by it. Optional `start` and `end` limit the time range. With more than one brush, name it by `entity_id` (any entity of the brush) or `entry_id`; otherwise the answer is `ambiguous` and empty. With [the brush head of each session](#one-brush-several-people) switched on, also `brushhead_serial`, `brushhead_usage` (seconds that head had been used by then), `brushhead_type`, `brushhead_source` (`live` where the serial was read while brushing) and `person`, and in `brushheads` every head seen, with its `type`, `usage` and `wear` in percent. A session given to somebody by hand has that `person`; `person_source` says whether the person was named by hand (`manual`) or by the brush head (`brushhead`). The [Toothbrush Card](https://github.com/mtheli/toothbrush-card) uses it for its week view. |
| `philips_sonicare_ble.retry_sessions` | Asks the brush again for stored sessions that were skipped: a session that goes unanswered on three connects in a row is given up on, so the ones before it can still be fetched, and some numbers the brush reports as not kept. Fetched right away if the brush is connected, otherwise on its next connect. Returns the session numbers asked for again. Name the brush as for `get_sessions`. |
| `philips_sonicare_ble.assign_session` | Says which `person` a single session belongs to, by its `session_uid`; without a person that is taken back. Name the brush as for `get_sessions`. See [One brush, several people](#one-brush-several-people). |
| `philips_sonicare_ble.assign_brushhead` | Says which `person` the brush head `serial` belongs to, for all Sonicare brushes; `not_person` instead says whose it is not, and with neither the head is unassigned again. See [One brush, several people](#one-brush-several-people). |
| `philips_sonicare_ble.set_clock_basis` | Dates stored sessions kept without a start because the brush's clock was set to the date before this integration read it. Give one reading of the brush's clock from before it was set, when it was read, and the newest session filed by then. Starts already known are not changed. |
| `philips_sonicare_ble.estimate_run` | Dates one run of stored sessions that no clock reading can place (stamped on a clock that restarted from zero after a flat battery). Give the run's first and last session and when the first one began; the sessions are marked as estimated. Refused where they are not one run or would overlap dated sessions. |
| `philips_sonicare_ble.capture_gatt` | Saves the brush's GATT table and readable values to a file, see [Sending a capture](#sending-a-capture). |
| `philips_sonicare_ble.force_wake` | Triggers the wake / reconnect path (debug), for Bluetooth proxy setups without a local adapter. |
| `philips_sonicare_ble.read_characteristic` / `write_characteristic` | Read or write a single characteristic (debug). |

Example: the sessions of the last seven days for a chart or a template.

```yaml
action: philips_sonicare_ble.get_sessions
data:
  entity_id: sensor.sonicare_session_history  # any entity of the brush
  start: "{{ now() - timedelta(days=7) }}"
response_variable: result
```

---

## Prerequisites

* A compatible Philips Sonicare toothbrush (see [Tested Models](#tested-models) above).
* **Either** a Home Assistant instance with the **Bluetooth integration** enabled and a working Bluetooth adapter, **or** an ESP32 running the [BLE Bridge component](esphome/SETUP.md), **or** (Series 6500 / 7100 / For Kids) an [MQTT gateway](#option-d-mqtt-gateway) with Home Assistant's MQTT integration.
* **Pairing depends on the model** -- some models require BLE bonding, the integration detects and handles this automatically (see the note under [Tested Models](#tested-models)). Simply close any Sonicare phone app to free the BLE connection.

> [!NOTE]
> The toothbrush only advertises via BLE for a short time after being picked up from the charger or turned on/off. It enters deep sleep after approximately 20 seconds of inactivity. While on the charging stand, it is **not reachable** via BLE, unless it was put back while connected (see [On the charger](#on-the-charger)).

---

<!-- ha-marketplace:exclude-start -->
## Installation

### Marketplace (recommended)

This integration is listed in the Home Assistant **Marketplace**. Click the button below, or go to **Settings → Marketplace** and search for "Philips Sonicare". Select **Install** and the setup starts right away, no restart needed.

[![Open in the Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=mtheli&repository=philips_sonicare_ble&category=integration)

Requires Home Assistant 2025.2 or newer. On Home Assistant before 2026.11, the button opens the repository in [HACS](https://hacs.xyz/docs/use/) instead. Download it there and restart Home Assistant.

<details>
<summary>Manual installation</summary>

1.  Copy the `custom_components/philips_sonicare_ble` directory from this repository into your Home Assistant `config/custom_components/` folder.
2.  Restart Home Assistant.

</details>

<details>
<summary>NixOS</summary>

The integration is packaged in nixpkgs as `home-assistant-custom-components.philips-sonicare-ble` (maintained by the nixpkgs community, so the version there can lag behind the latest release):

```nix
services.home-assistant.customComponents = [
  pkgs.home-assistant-custom-components.philips-sonicare-ble
];
```

</details>

---
<!-- ha-marketplace:exclude-end -->

## Configuration

The integration supports four connection methods:

| | Method | Best for |
| :--- | :--- | :--- |
| **[Option A](#option-a-direct-bluetooth)** ⭐ | **Direct Bluetooth** | HA host within Bluetooth range of the toothbrush (typically 5–10 m / 15–30 ft) |
| **[Option B](#option-b-esp32-ble-bridge)** ⭐ | **ESP32 BLE Bridge** | **Recommended for out-of-range setups.** Multiple devices, live data streaming, full notification throttling |
| **[Option C](#option-c-bluetooth-proxy)** | **Bluetooth Proxy** | Single Sonicare, existing `bluetooth_proxy` — **not recommended, see warning below** |
| **[Option D](#option-d-mqtt-gateway)** | **MQTT Gateway** | Series 6500 / 7100 / For Kids brushes where another device, e.g. a phone, holds the Bluetooth connection |

⭐ = recommended path

> [!TIP]
> Want to see the setup dialogs before you start? The **[interactive config-flow walkthrough](https://mtheli.github.io/philips_sonicare_ble/config_flow_walkthrough.html)** lets you click through every screen of the setup — normal path, conditional branches, errors and aborts — with example data ([HTML source](docs/config_flow_walkthrough.html)).

> [!NOTE]
> The [ESP-IDF bug](https://github.com/esphome/esphome/issues/15783) that crashed GATT service discovery on the ESP32 proxy/bridge paths is **fixed as of ESPHome 2026.7.1** (bundles ESP-IDF 5.5.5) — no workaround needed anymore. Building with an older ESPHome still requires the [compile-time workaround](esphome/KNOWN_ISSUES.md#bluedroid-crash-with-bluetooth_proxy-fixed-in-esphome-202671); since bridge firmware v1.10.0 the component refuses to build the affected combination and points you to it.

### Option A: Direct Bluetooth

1.  Wake up your toothbrush (pick it up from the charger or briefly turn it on).
2.  Navigate to **Settings > Devices & Services**.
3.  The toothbrush should appear under **Discovered** -- click **Configure**.
    - If not discovered automatically, click **+ Add Integration**, search for "**Philips Sonicare**", and enter the MAC address manually.
4.  The confirmation dialog shows the current brush status and detected services, and a **Name** field pre-filled with a model + MAC-suffix default (e.g. `Sonicare HX9352 (3456)`). Edit it now if you have several brushes of the same model — you can also rename later via Settings → Devices. Make sure the toothbrush is **turned on** (status shows "Active") before clicking **Submit**.

> [!TIP]
> Some models (ExpertClean, HX991M, DiamondClean Prestige, Series 7100) require BLE bonding -- the integration detects this automatically and pairs the device during setup via D-Bus. If auto-pairing is not available (e.g. HAOS without D-Bus), manual pairing instructions are shown. Series 7100 brushes also rotate their advertised BLE address (RPA) — on some units as often as every ~15–20 seconds — so an unbonded brush appears under different MACs on each scan; bonding pins it to a stable identity. If pairing times out repeatedly on a cheap USB dongle, see [Known Issues](docs/KNOWN_ISSUES.md#some-usb-dongles-cannot-complete-smp-bonding). Simply close the Sonicare phone app to free the BLE connection.

<details>
<summary>Manual Pairing (fallback when auto-pairing fails)</summary>

If the config flow reports that auto-pairing was not successful, you have two options. Run them via the **Terminal & SSH** addon on HAOS, or any shell on the machine running Home Assistant.

#### Automated Pairing Script

```bash
bash /config/custom_components/philips_sonicare_ble/scripts/pair.sh
```

The script scans for nearby Sonicare toothbrushes, lets you choose which one to pair, and handles the `bluetoothctl` agent setup required for bonding. You can also pair a specific address directly:

```bash
bash /config/custom_components/philips_sonicare_ble/scripts/pair.sh AA:BB:CC:11:22:33
```

Keep the toothbrush awake (press the power button) while the script runs -- it is not reachable while sitting on the charger.

#### Manual Pairing with `bluetoothctl`

Start an interactive session and register a pairing agent first -- a plain `bluetoothctl pair` registers no agent, and some models reject the pairing without one:

```
bluetoothctl
agent NoInputNoOutput
default-agent
pair AA:BB:CC:11:22:33
trust AA:BB:CC:11:22:33
exit
```

Then click **Retry** in the config flow.

</details>

### Option B: ESP32 BLE Bridge

If your Home Assistant host is too far from the toothbrush for a direct Bluetooth connection, you can use an [ESP32](https://esphome.io/components/esp32.html) as a wireless BLE bridge. The ESP32 connects to the toothbrush and relays data to HA over WiFi.

This is **not** a standard ESPHome Bluetooth Proxy -- it is a dedicated component that manages the BLE connection directly on the ESP32 and provides full read/write/subscribe access to all GATT characteristics.

> [!NOTE]
> This option requires basic [ESPHome](https://esphome.io/) knowledge (flashing firmware, editing YAML configs). If you're new to ESPHome, check out [Getting Started with ESPHome](https://esphome.io/guides/getting_started_hassio) first.

For the complete setup guide, see **[ESP32 Bridge Setup Guide](esphome/SETUP.md)**.

> [!TIP]
> Each ESP bridge slot accepts optional `friendly_name:` and `area:` fields that pre-fill the HA setup form and auto-assign the brush to an HA area on first install — convenient for multi-brush setups. See [Per-slot defaults](esphome/README.md#per-slot-defaults-friendly_name-and-area).

> [!NOTE]
> From integration 0.31.0 with bridge firmware 1.15.0, entries of brushes with a rotating address (Series 7100) are keyed by the brush's identity, so pairing the brush again keeps its entry. Existing entries switch after the brush has sent one event and Home Assistant restarts or the entry reloads.

#### Pairing a toothbrush again

If the ESP bridge lost the pairing or it no longer works, open the toothbrush's entry under **Settings > Devices & services > Philips Sonicare** and choose **Reconfigure** in its menu. The bridge removes the old pairing and pairs the brush again on the same slot; entry, entities and history stay. This needs bridge firmware 1.17.0 or later and a slot without a fixed address in the bridge's YAML.

### Option C: Bluetooth Proxy

> [!WARNING]
> **Due to stability issues, it is strongly recommended to use [Option B: ESP32 BLE Bridge](#option-b-esp32-ble-bridge) instead of a Bluetooth Proxy.** Proxy setups have shown silent-connection issues — after a brushing session a device can stop delivering notifications while the proxy itself stays reachable, requiring a Home Assistant integration reload to recover. The proxy also has no notification throttling, which overloads the WiFi socket queue when more than one Sonicare is connected to the same proxy.
>
> This option is documented for users who already operate a proxy for other devices and only have a single Sonicare.

If you already operate an [ESPHome Bluetooth Proxy](https://esphome.io/components/bluetooth_proxy.html), the integration can use it as a relay — no dedicated bridge firmware needed. Confirmed working on ESPHome 2026.2+ with `io_capability: none`.

**Known caveats:**
- **Proxy firmware built with ESPHome < 2026.7.1 needs the [Bluedroid workaround](esphome/KNOWN_ISSUES.md#bluedroid-crash-with-bluetooth_proxy-fixed-in-esphome-202671)** — from 2026.7.1 on (bundles ESP-IDF 5.5.5) no patch is needed.
- **First connect after reboot takes ~5 s longer** than Direct BLE. Bond keys live on the proxy's NVS, so service discovery and re-encryption race briefly; the integration retries reads automatically during this window.
- **Notify Throttle option has no effect on Proxy** — throttling is only implemented in the ESP32 BLE Bridge firmware.
- **RSSI shown in the Connection device reflects the scanner actually carrying the link** (since v0.9.x), not the strongest advertisement.

Setup is the same as Option A — Home Assistant's Bluetooth stack picks the proxy automatically when it has a better or equal connection score to the host adapter.

### Option D: MQTT Gateway

> [!NOTE]
> Available from integration v0.37.0. Only for brushes with the newer protocol (Series 6500 HX741X, Series 7100 HX742X, Sonicare For Kids HX6600).

Here Home Assistant does not talk to the toothbrush at all. Another device near the brush — a **gateway** — holds the Bluetooth connection and publishes the brush on your MQTT broker; the integration reads it from there. Useful when the bathroom is out of reach of every Bluetooth adapter and ESP32 you have.

The first gateway is the **[Sonicare Android gateway](https://github.com/Marthinek/sonicare-android-gateway)** by @Marthinek, an app for a phone or tablet that stays in the bathroom (MQTT gateway support since app version 0.1.36). Any other gateway that follows the [MQTT gateway contract](docs/MQTT_GATEWAY.md) works the same way.

**What you need**

- An MQTT broker, e.g. the Mosquitto add-on, and Home Assistant's **MQTT integration** connected to it.
- The gateway device within Bluetooth range of the brush, with the gateway running permanently (on Android: the app keeps a foreground service; exclude it from battery optimization).
- The brush **not** connected to the Sonicare app at the same time — it accepts only one connection.

**Setup**

1. In the gateway, enter the same MQTT broker as Home Assistant (host, port, user, password) and enable MQTT.
2. Let the gateway connect to the brush. Wake the brush up (pick it up or switch it on) so the gateway can find it.
3. In the Android gateway, switch off **"Own HA discovery + old topics (base topic)"** in the MQTT settings — otherwise every value shows up twice, once from the app's own sensors and once from this integration.
4. In Home Assistant, the brush appears under **Settings > Devices & Services > Discovered** as *Philips Sonicare · MQTT gateway*. Click **Configure**, check the name and **Submit**.

Nothing else is configured by hand: there are no topics to enter. The integration listens to `sonicare_gateway/+/info`; a gateway announces each brush there, and all other topics of that brush follow from its Bluetooth address (`sonicare_gateway/<address>/…`). For that reason the gateway must always use the same address for a brush — if it changes, Home Assistant offers the brush as a new device.

**What is different**

- **Connection entities:** *Adapter* shows the gateway's name and version, *Adapter Type* shows *MQTT Gateway*, and *Gateway Connected* says whether the gateway is online. *BLE Connected* is the link between brush and gateway, so "gateway online, brush asleep" is a normal state.
- **After a Home Assistant restart** the current values are back right away, without waking the brush: the gateway keeps them on the broker.
- **No BLE RSSI and no pairing from Home Assistant** — both are the gateway's job.
- **Removing the entry** only removes it from Home Assistant; the gateway keeps its own connection to the brush.

For gateway authors, [docs/MQTT_GATEWAY.md](docs/MQTT_GATEWAY.md) describes the topics and payloads, and the repository's `scripts` folder has a checker that plays the Home Assistant side and a reference gateway for a PC.

### Options

| Option | Default | Description |
| :--- | :--- | :--- |
| Pressure Sensor | Enabled | Stream live pressure data during brushing. |
| Temperature Sensor | Enabled | Stream live temperature data during brushing. |
| Gyroscope Sensor | Disabled | Stream live 6-axis IMU data during brushing (experimental). |
| Notify Throttle | 500ms | Minimum interval between BLE notification updates (ESP Bridge only, 100-5000ms). |
| Pipelined GATT reads | Enabled | Send poll reads to the ESP bridge as one concurrent batch (ESP Bridge only, needs bridge firmware ≥ 1.7.0 — older bridges always read sequentially). Takes effect immediately, no reload. |
| Bluetooth adapter | Chosen by Home Assistant | The adapter or Bluetooth proxy the brush connects through (Direct Bluetooth only). Changed via **Change Bluetooth adapter**, see [below](#bluetooth-adapter). |
| Warn about counterfeit brush heads | Enabled | Raise a repair warning if no valid brush head NFC serial is read after 30 seconds of brushing. |

### Bluetooth adapter

For Direct Bluetooth entries only. When Home Assistant has more than one Bluetooth adapter or proxy that can connect, the setup dialog and the options let you choose which one the brush uses:

- **Chosen by Home Assistant** (default): Home Assistant picks the adapter by its own rules, usually the strongest signal. The choice can change from one connection to the next.
- **A fixed adapter**: the brush connects only through this adapter. If it does not receive the brush, there is no connection, and the log names the adapters that do. Useful when the brush is paired on one adapter only, or when a stronger proxy in another room keeps taking over.

To move a brush to another adapter, open the entry's options and choose **Change Bluetooth adapter**. If the new adapter needs a pairing first, that follows in the next step; pairings on the other local adapters are removed afterwards. With a single adapter and automatic choice there is nothing to choose, and the options open the settings directly.

The diagnostic sensors **Adapter selection** and **Adapter** show the current setting and the adapter carrying the link.

---

## How It Works

### Connection Behavior

The Sonicare toothbrush has unique BLE behavior compared to other Philips devices:

* **Slow advertising** -- the toothbrush sends BLE advertisements only every 10-30 seconds (most BLE devices: every 100-500ms).
* **Short wake window** -- after turning off, the toothbrush stays connectable for only ~20 seconds before entering deep sleep.
* **Pairing varies by model** -- open GATT on some families, BLE bonding on others; Series 7100 additionally rotates its BLE address (RPA). Details in the note under [Tested Models](#tested-models) — the integration picks the right path automatically.

The integration handles this with:

1. **Advertisement-triggered reconnect** -- a BLE advertisement callback immediately wakes the connection thread, eliminating unnecessary backoff delays.
2. **Subscribe-first pattern** -- after connecting, BLE notification subscriptions are established immediately (before reading data). This keeps the connection alive because the toothbrush stays awake as long as active subscriptions exist.
3. **Smart lock management** -- the polling fallback yields to the live monitoring thread when an advertisement is detected, preventing connection contention.

### Data Flow

```
Toothbrush wakes up
    --> BLE Advertisement detected by HA
    --> Integration connects (~6s BLE stack overhead)
    --> Subscribe to 13 notification characteristics (~1s)
    --> Read all characteristics (~3s)
    --> Live updates flow until toothbrush sleeps
    --> Disconnect detected --> wait for next advertisement
```

---

## Troubleshooting & Caveats

* **Toothbrush not discovered**: Wake it up by picking it up from the charger or briefly turning it on. The toothbrush is not reachable via BLE while on the charging stand.
* **Slow connection**: The toothbrush advertises every 10-30 seconds. The integration connects as soon as the first advertisement is received, but the BLE stack adds ~6 seconds overhead.
* **Connection drops quickly**: This is normal when the toothbrush is idle. It sleeps after ~20 seconds. The integration will reconnect automatically on the next wake.
* **Phone app conflict**: The toothbrush supports only one BLE connection. Close or uninstall the Sonicare phone app if you experience connection issues.
* **Pairing issues**: If a model that requires bonding won't connect, remove the toothbrush from your phone's Bluetooth settings first (Settings → Bluetooth → Philips Sonicare → Forget/Unpair). The integration handles stale bonds automatically, but the phone's bond may block the connection. With an ESP bridge, you can [pair the toothbrush again](#pairing-a-toothbrush-again) without removing its entry.
* **Brush stops sending live updates or is no longer found**: Resetting the handle has helped, see the [step-by-step instructions](docs/KNOWN_ISSUES.md#brush-stops-sending-live-updates-or-is-no-longer-found). The reset erases the sessions stored on the handle.
* **ESPHome Bluetooth Proxy**: Works out of the box from ESPHome 2026.7.1 (older builders need the [Bluedroid NULL-check patch](esphome/KNOWN_ISSUES.md#bluedroid-crash-with-bluetooth_proxy-fixed-in-esphome-202671)). See [Option C](#option-c-bluetooth-proxy) for scope and the dedicated [ESP32 BLE Bridge](esphome/SETUP.md) as the recommended alternative for multi-device setups.
* **Unsure if your model is compatible?** Run the [GATT scan script](scripts/sonicare_scan.py) to check which BLE protocol your toothbrush uses. It only needs Python 3 and `bleak` (`pip install bleak`).
* **Wrong or missing values**: See [Sending a capture](#sending-a-capture).

### Known Issues

* **Direct BLE reconnect may be delayed**: Home Assistant's Bluetooth stack filters duplicate advertisements. Since the Sonicare sends identical advertisement data on every broadcast, wake-ups can be missed. On HA 2026.5+ the integration clears the advertisement de-dup history before each wait so the next broadcast gets through; on older HA versions it falls back to a D-Bus RSSI listener. Reconnects may still take a little longer than expected. See [habluetooth#397](https://github.com/Bluetooth-Devices/habluetooth/discussions/397) for the upstream discussion.

---

## Sending a capture

If your model is missing from [Tested Models](#tested-models), or an entity shows a wrong value or is missing, a capture of what the brush reports helps more than a screenshot. Attach it to a new [issue](https://github.com/mtheli/philips_sonicare_ble/issues).

Run the action `philips_sonicare_ble.capture_gatt` (**Developer Tools → Actions**) while the brush is connected; pick it up from the charger or switch it on briefly first. The action works over Direct Bluetooth, a Bluetooth proxy and the ESP32 BLE Bridge, not through an MQTT gateway. It saves the brush's GATT table and every readable value as `philips_sonicare_capture_<model>.json` in your Home Assistant config folder. On brushes with the newer protocol, such as the 7100 series and the Sonicare for Kids HX6600, it also contains the values of every Condor port. MAC address, serial number, system ID and brush head serial are replaced; stored session data stays in. Through the bridge, firmware 1.16.0 or newer adds the attribute handles.

```yaml
action: philips_sonicare_ble.capture_gatt
```

If the integration cannot set up your brush at all, the [GATT scan script](scripts/sonicare_scan.py) shows which protocol it uses (see [Troubleshooting](#troubleshooting--caveats)).

---

## BLE Protocol

The integration communicates directly via BLE -- no cloud, no app required. All communication is fully local.

The toothbrush exposes multiple GATT services with individual characteristics for each data point (battery, brushing state, pressure, brush head, etc.). Data is read directly from these characteristics and live updates are received via GATT notifications.

For a detailed technical description of the BLE protocol including service UUIDs, characteristic reference, data formats, and enum values, see [BLE_PROTOCOL.md](docs/BLE_PROTOCOL.md).

In which order the integration asks for the values, on connect, while brushing and after a session, is described in [READ_ORDER.md](docs/READ_ORDER.md).

---

## Screenshots

| Sensors & Controls | Diagnostics | Dashboard Card |
| :---: | :---: | :---: |
| <a href="screenshots/ToothBrush1.png"><img src="screenshots/ToothBrush1.png" alt="Sensors" width="270"></a> | <a href="screenshots/ToothBrush2.png"><img src="screenshots/ToothBrush2.png" alt="Diagnostics" width="270"></a> | <a href="screenshots/Card.png"><img src="screenshots/Card.png" alt="Toothbrush Card with the last seven days" width="270"></a> |

| Device Overview | Brush Head |
| :---: | :---: |
| <a href="screenshots/DeviceOverview.png"><img src="screenshots/DeviceOverview.png" alt="Overview" width="414"></a> | <a href="screenshots/BrushHead.png"><img src="screenshots/BrushHead.png" alt="Brush Head" width="414"></a> |

| While Brushing | Condor Models (e.g. HX742X) | Condor Brush Head |
| :---: | :---: | :---: |
| <a href="screenshots/DeviceBrushing.png"><img src="screenshots/DeviceBrushing.png" alt="Device page while brushing" width="270"></a> | <a href="screenshots/DeviceCondor.png"><img src="screenshots/DeviceCondor.png" alt="Condor device page" width="270"></a> | <a href="screenshots/BrushHeadCondor.png"><img src="screenshots/BrushHeadCondor.png" alt="Condor brush head" width="270"></a> |

| Card: Too Much Pressure | Card: Dark Theme | Card: Condor Model |
| :---: | :---: | :---: |
| <a href="screenshots/CardPressureHigh.png"><img src="screenshots/CardPressureHigh.png" alt="Pressure high" width="270"></a> | <a href="screenshots/CardDark.png"><img src="screenshots/CardDark.png" alt="Dark theme" width="270"></a> | <a href="screenshots/CardCondor.png"><img src="screenshots/CardCondor.png" alt="Condor card" width="270"></a> |

| Setup: Detected Ports (Condor Models) | Setup: Name and Area | Setup: Sonicare for Kids |
| :---: | :---: | :---: |
| <a href="screenshots/SetupDetectedPorts.png"><img src="screenshots/SetupDetectedPorts.png" alt="Setup dialog listing the ports a Condor handle serves" width="270"></a> | <a href="screenshots/SetupSettings.png"><img src="screenshots/SetupSettings.png" alt="Second setup page with name and area" width="270"></a> | <a href="screenshots/SetupSettingsKids.png"><img src="screenshots/SetupSettingsKids.png" alt="Second setup page asking when the brush head was changed" width="270"></a> |

---

## Disclaimer

This is an independent community project and is not affiliated with, endorsed by, or sponsored by Philips. All product names, trademarks, and registered trademarks are property of their respective owners.

## License

[MIT](LICENSE)
