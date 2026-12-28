# What Is Read When

The order in which the integration asks a toothbrush for its values: on connect, while brushing, after a session and on the charger. For the characteristics themselves see [BLE_PROTOCOL.md](BLE_PROTOCOL.md).

- [Why the order matters](#why-the-order-matters)
- [Overview](#overview)
- [Classic handles](#classic-handles)
  - [1. On connect](#1-on-connect)
  - [2. While brushing](#2-while-brushing)
  - [3. After a session](#3-after-a-session)
  - [4. On the charger](#4-on-the-charger)
- [Condor handles](#condor-handles)
- [Which value comes from where](#which-value-comes-from-where)
- [Where this is in the code](#where-this-is-in-the-code)

## Why the order matters

- **A handle is only reachable for a short time.** It wakes up when it is picked up or switched on, and drops the link some time after the last use. In one household this was a good minute after brushing at the earliest, usually one and a half minutes or more.
- **One thing at a time.** Reads, stored sessions and the sensor stream share one link and take turns.
- **Not every value is reported.** Some are sent by the handle when they change, others have to be asked for. Those are only as fresh as the last read.

So what somebody is waiting for comes first, and what hardly ever changes comes last.

## Overview

```mermaid
flowchart TD
    A[Connected] --> B[Is it brushing?<br/>state, timer]
    B --> C[Mode, intensity, length]
    C --> D[Handle clock]
    D --> E[Battery, counters, wear,<br/>brush head serial]
    E --> F[Sessions not held yet]
    F --> G[Device details, in the gaps]
    B -. brushing .-> H[Live values and sensor stream]
    H --> I[Brushing ends]
    I --> J[Session record]
    J --> K[Brush head of the session]
    K --> L[Battery, wear, motor runtime]
    L --> M[Older sessions brushing kept waiting]
```

## Classic handles

### 1. On connect

| Step | What | How |
|---|---|---|
| 1 | Handle state, brushing state, brushing time | read, then subscribed |
| 2 | Pressure, temperature and motion | subscribed, only if the brush is already running |
| 3 | Mode, intensity, routine length, session ID | subscribed, then read |
| 4 | Handle clock | read, and set if it is off. Put off until after the session while the motor runs |
| 5 | Newest session ID, brush head serial | subscribed |
| 6 | Battery, newest session ID, session count, motor runtime, brush head limit and usage, brush head serial | read. The serial comes last, to give the handle time to scan the head |
| 7 | Rest of the brush head (type, date, NFC data) | read if the head is a new one or its details are missing |
| 8 | Newest session, if it is not held yet | stored record |
| 9 | Older sessions not held yet, newest first | stored records |
| 10 | Brush head of each session, if switched on in the options | stored records |
| 11 | Model, firmware, serial number, error registers and settings | read in the gaps, until each was read once since Home Assistant started |

If the brush head serial is empty in step 6, it is read again after 5 and after another 10 seconds.

Steps 8 to 11 stop when brushing starts, and are not even begun if the brush is already running. What is left is asked for after the session, or on the next connect.

### 2. While brushing

Nothing has to be read. The handle reports state, timer, mode, intensity and brush head changes itself, and handles with sensors send pressure, temperature and motion as a stream.

### 3. After a session

| Step | What | How |
|---|---|---|
| 1 | Wait until the motor is off, then 2 seconds more | – |
| 2 | Record of the session, with its pressure on handles with a pressure sensor | stored records |
| 3 | A further session, if one was filed meanwhile | stored records |
| 4 | Brush head of the session, if switched on in the options | stored record |
| 5 | **Battery, motor runtime, brush head limit and usage**, on HX999X / HX9996 also the selected mode | read |
| 6 | Older sessions not held yet, if brushing kept them from being fetched on connect, and their brush heads | stored records |

The handle clock is set as well, if that was put off on connect and the session has been filed. With none filed it is set on a later connect or after the next session. The exception is the Sonicare for Kids (HX63xx), which files a session stopped early only as it switches off: a clock running behind is set there as soon as the motor stops.

Step 5 is there because a session changes these values and the handle does not report them. Without it they would stay as they were before the session until the next connect. Limit and usage are only read with a brush head on the handle.

Step 6 comes last because it can take long and nothing is lost if the handle falls asleep meanwhile. It is skipped if the connect got through all of them.

**A session stopped early** is filed by the handle only about half a minute later. Its new session ID starts steps 2 to 5 again, so the values are read after that one as well.

**If brushing starts again**, nothing more is asked for, and the end of the new session starts over. **If the handle falls asleep first**, the next connect reads everything that is missing.

### 4. On the charger

Every 20 seconds the handle clock and the battery level are read, for up to 20 minutes. This keeps the link awake and lets the battery level rise. After that the handle may sleep.

## Condor handles

Condor handles (e.g. Series 7100) group their values in ports and report changes themselves, battery and brush head included.

| When | What |
|---|---|
| On connect | Subscribe to the ports, which answers with their values, and whether the brush runs comes first. Then the remaining ports are read, the clock is set if it is off, and missing sessions are fetched. The very first connect reads everything before it subscribes |
| While brushing | Reported by the handle |
| After a session | Wait 3 seconds, then fetch the session. There is no extra read of battery and brush head |

The port `sub`, the handle's own list of subscriptions, is never read: a Sonicare for Kids (HX6600) does not answer it once the integration has subscribed, and the connection drops.

## Which value comes from where

For Classic handles:

| Value | On connect | Reported on change | After a session | While charging |
|---|:-:|:-:|:-:|:-:|
| Handle state, brushing state, timer | ✓ | ✓ | | |
| Mode, intensity, routine length | ✓ | ✓ | | |
| Mode on HX999X / HX9996 | ✓ | | ✓ | |
| Pressure, temperature | | ✓ while brushing | | |
| Newest session ID | ✓ | ✓ | | |
| Session count | ✓ | read when the newest ID changes | | |
| Brush head serial | ✓ | ✓ | | |
| Brush head limit and usage, and the wear and sessions left worked out from them | ✓ | read when the head is changed | ✓ | |
| Battery | ✓ | | ✓ | ✓ |
| Motor runtime | ✓ | | ✓ | |
| Model, firmware, serial number | once per start | | | |

## Where this is in the code

| Part | In `custom_components/philips_sonicare_ble/` |
|---|---|
| Lists of characteristics | `const.py`: `STATE_CHARS`, `ROUTINE_CHARS`, `LIVE_READ_CHARS`, `AFTER_SESSION_CHARS`, `POLL_READ_CHARS`, `NOTIFICATION_CHARS` |
| On connect | `coordinator.py`: `_set_up_classic_link`, `_set_up_condor_link` |
| After a session | `coordinator.py`: `_run_session_end_and_catch_up`, `_run_after_session`, `_refresh_after_session` |
| On the charger | `coordinator.py`: `_charge_keepalive` |

A value that a session changes and the handle does not report belongs in `AFTER_SESSION_CHARS`. Please keep this page in step with the code.
