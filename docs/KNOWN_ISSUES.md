# Known issues

> **Using an ESP32 bridge or an ESPHome Bluetooth proxy?** Issues with the bridge, ESPHome and ESP-IDF are in the [ESP bridge known issues](../esphome/KNOWN_ISSUES.md).

## Contents

| Issue | Affects | Known since | Status |
| :--- | :--- | :--- | :--- |
| [Brushes with a rotating address do not reconnect on Linux kernel 6.19 and later](#brushes-with-a-rotating-address-do-not-reconnect-on-linux-kernel-619-and-later) | Direct Bluetooth on Linux 6.19 to 7.2.7 (not Home Assistant OS) | 2026-10-30 | ✅ Fixed in Linux 7.2.8 and 7.3 |
| [Some USB dongles cannot complete SMP bonding](#some-usb-dongles-cannot-complete-smp-bonding) | Some USB Bluetooth dongles | 2026-07-20 | ❌ Adapter limitation |
| [Budget BT adapters can't scan while a GATT connection is active](#budget-bt-adapters-cant-scan-while-a-gatt-connection-is-active) | Budget USB Bluetooth adapters | 2026-04-24 | ❌ Adapter limitation |
| [BlueZ announces the services before they are all there](#bluez-announces-the-services-before-they-are-all-there) | Direct Bluetooth | 2026-12-22 | ⚠️ Worked around, [reported to BlueZ](https://github.com/bluez/bluez/issues/3100) |
| [First connect after a long sleep is slow](#first-connect-after-a-long-sleep-is-slow) | Direct Bluetooth, measured on HX993X | 2026-12-21 | ⚠️ Cause found, [fix being tried out](https://github.com/mtheli/philips_sonicare_ble/pull/66#issuecomment-8101158617) |
| [Brush stops sending live updates or is no longer found](#brush-stops-sending-live-updates-or-is-no-longer-found) | Seen on DiamondClean 9000 (HX991X, HX993X) | 2026-12-19 | ⚠️ Resetting the handle helps, cause unknown |
| [Toothbrush not reachable on charger](#toothbrush-not-reachable-on-charger) | All models | 2026-04-01 | ℹ️ By design |
| [Brushing Mode Select not available on BrushSync models](#brushing-mode-select-not-available-on-brushsync-models) | BrushSync models | 2026-03-23 | ❌ Brush firmware limitation |

---

## Brushes with a rotating address do not reconnect on Linux kernel 6.19 and later

**Known since:** 2026-10-30

**Status:** Linux kernel bug, fixed in Linux 7.2.8 and 7.3; Ubuntu ships the fix from kernel 7.0.0-44

Affects brushes that advertise under a rotating private address, such as the
Series 7100 (HX742X), connected over **direct Bluetooth** to a host running
Linux **6.19 up to 7.2.7** — for example Ubuntu with a kernel 7.0 before
7.0.0-44. Linux 6.19, 7.0 and 7.1 no longer receive upstream stable updates,
so they only get the fix if your distribution backports it. Home Assistant
OS runs kernel 6.18 and is not affected, and neither is the ESP bridge.
Brushes with a fixed address (most other models) are not affected.

### Symptoms

- Setup and pairing succeed, and the brush works until the connection ends.
- Every later reconnect fails, although the brush is awake and received
  with a good signal; the log shows repeated connection timeouts.
- A `btmon` trace shows `LE Extended Create Connection` to the brush's
  current private address with `Peer address type: Public (0x00)` instead
  of `Random (0x01)`, followed by `Unknown Connection Identifier (0x02)`.

### Root cause

Since kernel 6.19 the kernel builds the connection to a bonded device with
the device's identity address type, but sends the private address it
currently advertises under. The controller then looks for a public device
with a random address and never finds it. Reported upstream in
[bluez/bluez#2609](https://github.com/bluez/bluez/issues/2609) (first seen
with hearing aids) and fixed by the commits "Bluetooth: keep dst_type with
dst when reusing an LE connection" and "Bluetooth: put the peer's on-air
address on air when we cannot resolve".

### Mitigations

- Update the host kernel to Linux 7.2.8 or 7.3 or later, or on Ubuntu with
  kernel 7.0 to 7.0.0-44 or later.
- Run Home Assistant on Home Assistant OS, or on a host with a kernel
  before 6.19.
- Connect the brush through the [ESP32 bridge](ESP32_BRIDGE.md) instead of
  direct Bluetooth.

---

## Some USB dongles cannot complete SMP bonding

**Known since:** 2026-07-20

**Status:** Hardware limitation of the adapter's SMP implementation, no integration-side fix

The bonding-required models (ExpertClean HX962X, DiamondClean 9000
HX991X/HX991M, DiamondClean Prestige HX999X, Series 7100 HX742X) need a
successful **SMP bonding handshake** during setup. Some cheap USB Bluetooth
dongles connect fine but never complete that handshake — the pairing runs
into a timeout on every attempt, while the very same brush bonds immediately
on a different adapter on the same host.

### Symptoms

- Config flow ends with **"Pairing timed out after 30s"**, repeatably — the
  connection itself is established and held, it is the pairing step that
  never finishes.
- Manual `bluetoothctl` pairing fails with `org.bluez.Error.AuthenticationCanceled`.
- Moving the *same* setup to another adapter (e.g. the Raspberry Pi's
  built-in radio) bonds within one or two attempts.

### Confirmed affected adapter

- Generic "100 m long-range" BT 5.3 USB dongle with an **Actions**
  chipset (Bluetooth company ID `0x03E0`), sold under UGREEN and many
  other brand names — reported in
  [issue #27](https://github.com/mtheli/philips_sonicare_ble/issues/27)
  against a Series 7100 (HX742X). The Pi's built-in Cypress radio bonded
  the same brush on the second try.

Not every pairing failure is the adapter, though. If pairing fails,
update to the latest release and try the
[manual pairing script](../README.md#option-a-direct-bluetooth) first —
only when the handshake times out consistently on one adapter and
succeeds on another is the dongle the culprit.

### Mitigations

1. **Use a bonding-capable adapter** — the Raspberry Pi's built-in radio,
   Intel AX200/AX210-class M.2 combos, or a genuine CSR8510A10 dongle.
2. **Use the [ESP32 BLE Bridge](../esphome/SETUP.md)** — it performs the
   bonding on the ESP32 itself, taking the host adapter out of the
   equation entirely.

Note that the cheap dongles affected here overlap heavily with the
adapters described in
[the scanning limitation above](#budget-bt-adapters-cant-scan-while-a-gatt-connection-is-active) —
if a dongle fails at bonding, it is usually also a poor scanner.

---

## Budget BT adapters can't scan while a GATT connection is active

**Known since:** 2026-04-24

**Status:** Hardware / host-BT-stack limitation, no integration-side fix

USB Bluetooth dongles built around CSR, Realtek and similar consumer-grade
chipsets often cannot run **active BLE scanning and a GATT connection in
parallel**. On such adapters, the scanner stops delivering advertisements
to the host as soon as the first toothbrush is connected. Wake-ups for
other toothbrushes are delayed until the next scanner restart.

### Symptoms

- First toothbrush connects normally.
- Second / third toothbrush stays in `Waiting for advertisement from …`
  for up to ~2 minutes after it has actually started advertising
  (power button pressed, on/off the charger).
- HA log shows `Scanner watchdog time_since_last_detection` climbing
  steadily after the first connect, e.g. `1.6s → 25.9s → 55.9s → 85.9s`.
- Wake-ups for the idle toothbrushes only fire right after an entry
  like `Bluetooth scanner has gone quiet for 115.9s, restarting` —
  the watchdog runs every ~120 seconds and briefly frees the radio
  for scanning, which catches any queued advertisements.

### Root cause

The adapter only has one physical radio and cannot time-slice it cleanly
between an active connection interval (30-50 ms) and an active-scan
window. Once a connection is established, scanning either stalls or
falls back to passive, producing no advertisement callbacks. `habluetooth`
detects the starvation via its watchdog and force-restarts the scanner
every 120 seconds, which is the mechanism that eventually unblocks
wake-ups for the other toothbrushes.

### Confirmed affected adapter

- `00:0A:CD:46:B2:2D` (USB, IDs reported as generic CSR-class) — three
  toothbrushes: first connect succeeds immediately, second/third require
  a watchdog cycle.

### Mitigations

In rough order of effectiveness:

1. **Better host adapter.** Intel AX200 / AX210 (M.2 WLAN+BT combos, often
   already present on modern mainboards) and onboard BT5.2 on recent NUCs
   / mini-PCs reliably do 3-7 concurrent BLE connections with parallel
   scanning.
2. **[ESP32 BLE Bridge](../esphome/SETUP.md) for the toothbrushes that wake
   rarely.** Each bridge owns its GATT link end-to-end, so the host's
   hci0 never has to multiplex. Scales linearly with ESPs.
3. **Power-cycle workaround.** If you want to force a wake-up right now
   rather than wait for the 120 s watchdog, briefly disable and re-enable
   HA's Bluetooth integration — this restarts scanning immediately.

Nothing in this repository can work around this in code. The integration
sees only what `habluetooth` delivers; the starvation sits one layer down.

---

## BlueZ announces the services before they are all there

**Known since:** 2026-12-22

**Status:** Reported to BlueZ ([bluez/bluez#3100](https://github.com/bluez/bluez/issues/3100)), the integration works around it

Applies to Direct Bluetooth only, not to the ESP bridge or a Bluetooth proxy.

### Symptoms

- Brush head serial, live data or stored sessions are missing for a whole connection, and are back with a later one
- The log says `Characteristic … was not found!` for characteristics the brush does have
- A false counterfeit warning for the brush head

### Root cause

When a brush is connected that BlueZ does not know yet, or no longer knows, BlueZ can report the services as resolved before it has announced all of them. It takes another program waiting for an answer from BlueZ at that moment. Bleak reads the list right then and keeps it for the whole connection, so everything announced later is missing. In the log of [#69](https://github.com/mtheli/philips_sonicare_ble/issues/69) the last characteristics came about 15 ms late.

### Workaround in the integration

After connecting, the integration asks BlueZ for a property of the brush and then reads the list again. BlueZ sends everything it still has queued before it answers, so the list is complete by then. This takes about 50 ms. A reconnect for which bleak still has the list is not affected. If something was picked up this way, the log says `BlueZ announced the services too early`.

### Removing the workaround

It can go once BlueZ is fixed and the fixed version is in Home Assistant OS and in the distributions people run Home Assistant on. To remove: `async_complete_gatt_table()` in `transport.py`, its three calls (two in `transport.py`, one in `config_flow.py`) and `tests/test_incomplete_gatt_table.py`. `has_characteristic()` stays: a missing serial characteristic is no sign of a counterfeit head, whatever the reason.

---

## First connect after a long sleep is slow

**Known since:** 2026-12-21

**Status:** Cause found, a fix for `habluetooth` is being tried out ([#66](https://github.com/mtheli/philips_sonicare_ble/pull/66#issuecomment-8101158617))

Applies to Direct Bluetooth only, not to the ESP bridge or a Bluetooth proxy. Measured on a DiamondClean 9000 (HX993X) with Home Assistant OS. It does not happen on every connect.

### Symptoms

- On the first connect after the brush has slept for hours, it can take 30 seconds or more until all values are there
- A reconnect shortly afterwards is fast again, with all values after one or two seconds
- A `btmon` trace shows the connection interval going from 11.25 ms to 195 ms shortly after the connect

### Root cause

The connection interval decides how often the brush and the adapter talk to each other. Home Assistant asks for a short one (`habluetooth`, about 11 ms). BlueZ then reads the values the brush prefers (`0x2a04`, 7.5 to 200 ms with a latency of 5) and applies those, which can replace the short interval. In the captures of [#66](https://github.com/mtheli/philips_sonicare_ble/pull/66#issuecomment-8075687470) the link ended up at 195 ms while the integration was still reading, and a single request took up to 779 ms (median) instead of about 30 ms. A weak signal adds to this, because lost packets have to be sent again.

This is not related to [BlueZ announcing the services too early](#bluez-announces-the-services-before-they-are-all-there): here all values arrive, only late.

### Mitigations

- Connect the brush through the [ESP32 bridge](ESP32_BRIDGE.md) instead of direct Bluetooth. BlueZ is not involved there.
- Improve the signal, for example with the adapter on a USB extension cable closer to the brush. This helps against the lost packets, not against the long interval.

---

## Brush stops sending live updates or is no longer found

**Known since:** 2026-12-19

**Status:** Cause unknown; a reset of the handle has helped in both reported cases

### Symptoms

One of these:

- Brushing time, brushing state and charging stop updating, while the values
  read on connect still arrive. Other Bluetooth apps get no live values from
  the handle either. Reported for an HX991X
  ([#63](https://github.com/mtheli/philips_sonicare_ble/issues/63)).
- The handle does not advertise at all, so Home Assistant never finds it, not
  even right after switching it on. Reported for an HX993X
  ([#63](https://github.com/mtheli/philips_sonicare_ble/issues/63#issuecomment-7970398620)).

### Resetting the handle

> **The reset erases the sessions stored on the handle**, and the brush has to
> be paired again.

1. Put the handle on the plugged-in charger.
2. Hold the lower button (mode), press the power button **10 times**, then
   release both.
3. Hold the lower button again, press the power button **6 times**, then
   release both.
4. Three beeps confirm the reset. If the handle only vibrates and does not
   beep, repeat steps 2 and 3.
5. If live updates were missing, connect the handle once with the Sonicare app.
   On the HX991X, a first reset without this step had not helped. Close the app
   afterwards.
6. Pair the brush again in Home Assistant. On the ESP32 bridge, run
   `ble_unpair`, then `ble_pair_mac`.

The reset is not documented by Philips. The button sequence comes from
[this blog post](https://blog.mbirth.uk/2024/01/07/resetting-your-toothbrush.html);
whether it works on other models is not known.

---

## Toothbrush not reachable on charger

**Known since:** 2026-04-01

**Status:** By design (hardware behavior)

The Sonicare enters deep sleep while on the charging stand and does not
advertise via BLE. It only advertises for ~20 seconds after being picked up
from the charger or turned on/off.

This is not a bug — it is the toothbrush's power management behavior. The
integration reconnects automatically when the toothbrush wakes up.

---

## Brushing Mode Select not available on BrushSync models

**Known since:** 2026-03-23

**Status:** Confirmed, firmware limitation — entity model-gated

On BrushSync-enabled models (DiamondClean Smart HX992X, Sonicare For Kids
HX63xx, ExpertClean HX962X, DiamondClean 9000 HX991X), the toothbrush
accepts BLE mode writes at the GATT level but ignores them on the firmware
level — the mode is determined by the attached brush head (BrushSync) or
the physical button.

The integration therefore only creates the **Brushing Mode** and
**Intensity** Select entities for models that support BLE mode writes:
DiamondClean Prestige (HX999X), HX9996, and HX74xx. If you have a
non-BrushSync model where mode writes work, please open an issue — we
can add it to `MODE_WRITE_MODELS` in `const.py`.

---

## Moved sections

These sections now live in the [ESP bridge known issues](../esphome/KNOWN_ISSUES.md). The headings stay here so that older links keep working.

### ESP bridge loses pairings with ESP-IDF 5.5.6

Moved to the [ESP bridge known issues](../esphome/KNOWN_ISSUES.md#esp-bridge-loses-pairings-with-esp-idf-556).

### Brushes with a rotating address stop reconnecting on newer ESP32 chips

Moved to the [ESP bridge known issues](../esphome/KNOWN_ISSUES.md#brushes-with-a-rotating-address-stop-reconnecting-on-newer-esp32-chips).

### Notification subscription limit (default too low)

Moved to the [ESP bridge known issues](../esphome/KNOWN_ISSUES.md#notification-subscription-limit-default-too-low).

### Unnecessary pair() calls in other ESPHome projects

Moved to the [ESP bridge known issues](../esphome/KNOWN_ISSUES.md#unnecessary-pair-calls-in-other-esphome-projects).

### Bluedroid crash with bluetooth_proxy (fixed in ESPHome 2026.7.1)

Moved to the [ESP bridge known issues](../esphome/KNOWN_ISSUES.md#bluedroid-crash-with-bluetooth_proxy-fixed-in-esphome-202671).
