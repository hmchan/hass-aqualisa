# Aqualisa Smart Shower for Home Assistant

[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![GitHub Release](https://img.shields.io/github/v/release/hmchan/hass-aqualisa)](https://github.com/hmchan/hass-aqualisa/releases)
[![Validate](https://github.com/hmchan/hass-aqualisa/actions/workflows/validate.yml/badge.svg)](https://github.com/hmchan/hass-aqualisa/actions/workflows/validate.yml)

A Home Assistant custom integration for [Aqualisa](https://www.aqualisa.co.uk/) digital smart showers. Control your shower and receive real-time status updates via Firebase Cloud Messaging push notifications, with a slow REST poll as a safety net.

## Requirements

Home Assistant **2026.11** or newer.

## Supported Devices

Any Aqualisa smart shower that works with the official Aqualisa app, including:

- Aqualisa Quartz
- Aqualisa Q
- Aqualisa Optic Q

## Features

### Entities

| Platform | Entity | Description |
|----------|--------|-------------|
| **Switch** | Shower | Simple on/off control |
| **Water Heater** | Shower | Full control with target temperature and operation mode |
| **Sensor** | Live Temperature | Current water temperature (°C) |
| **Sensor** | Target Temperature | Temperature the shower was last asked for (°C) |
| **Sensor** | Flow Rate | Current flow rate (Min/Med/Max) |
| **Sensor** | Running Time | Elapsed running time (seconds) |
| **Sensor** | Temperature State | Idle / Warming / Cooling / At Temperature |
| **Sensor** | Last Shower Duration | Duration of the last completed shower (seconds) |
| **Sensor** | Last Shower Temperature | Average temperature of the last completed shower (°C) |
| **Sensor** | Cloud Water Usage Today | Server-measured water consumption today (L) |
| **Sensor** | Cloud Shower Duration Today | Server-measured shower duration today (min) |
| **Sensor** | Cloud Showers Today | Server-measured number of showers today |
| **Binary Sensor** | Online | Shower connectivity status |
| **Binary Sensor** | Running | Whether the shower is currently running |
| **Select** | Flow Rate | Flow rate for the next start: Min, Med, or Max |
| **Select** | Outlet | Outlet for the next start (if multiple outlets are configured) |
| **Number** | Max Duration | Maximum duration of a shower started from Home Assistant (60–3600 seconds) |

### Cloud Usage & Long-Term Statistics

The integration queries Aqualisa's v2 usage API (`/api/v2/appuserrole/applianceusagemodule/usage`) on startup, every hour, and 90 seconds after a shower turns off. It imports server-measured usage directly into Home Assistant Long-Term Statistics via external statistics:

- `aqualisa:water_usage` (`L`, compatible with the **Energy / Water Dashboard**)
- `aqualisa:shower_duration` (`min`)
- `aqualisa:shower_count` (`showers`)

*(Multi-shower accounts automatically namespace these as `aqualisa:shower_<id>_*`.)* On first setup, the integration automatically backfills up to 24 months of history and continues incrementally without double-counting.

### Real-Time Updates

This integration connects directly to **Aqualisa's Azure IoT Hub** (via the v2 virtual controller registration endpoint `/api/v2/appuserrole/controllersmodule/register` over MQTT/TLS, matching the official app) with **Firebase Cloud Messaging (FCM)** kept active as a secondary fallback. Entity states update immediately when the shower is operated from any source — the physical controls, the Aqualisa app, or Home Assistant itself.

While a shower is actively running, the integration also polls `/api/v2/appuserrole/appliancesmodule/view` (with `Cache-Control: no-cache`) every 5 seconds and locally ticks the **Running Time** sensor every 5 seconds from the last server-reported value. While idle, it falls back to a 5-minute REST refresh so entities never freeze at stale values, and seeds from the API on startup so sensors show real values immediately instead of `unknown`.

### Start Settings

The water heater's target temperature, the two selects and the max duration number together describe what the **next start** will ask for. The switch and the water heater entity both start the shower with exactly those values, so it makes no difference which one you use.

- On startup they take the values the shower was last used with. Max duration is remembered across restarts.
- While the shower is running they follow it, so a change made at the shower's own controls or in the Aqualisa app shows up here.
- While it is off they are yours: nothing overwrites a value you have chosen for next time.

Changing the target temperature while the shower is running applies immediately. Changing the flow rate or outlet while it is running only takes effect at the next start.

### Multi-Factor Authentication

The config flow supports Aqualisa accounts with MFA enabled (SMS or Email verification).

## Installation

### HACS (Recommended)

1. Open HACS in Home Assistant
2. Click the three dots in the top right and select **Custom repositories**
3. Add `https://github.com/hmchan/hass-aqualisa` with category **Integration**
4. Search for "Aqualisa" and install
5. Restart Home Assistant

### Manual

1. Copy the `custom_components/aqualisa` folder to your Home Assistant `config/custom_components/` directory
2. Restart Home Assistant

## Configuration

1. Go to **Settings** > **Devices & Services** > **Add Integration**
2. Search for **Aqualisa Smart Shower**
3. Enter your Aqualisa account email and password
4. Select your region (UK or EU)
5. If MFA is enabled, choose your verification method and enter the code

## Automation Examples

### Turn on the shower at a scheduled time

```yaml
automation:
  - alias: "Morning shower"
    trigger:
      - platform: time
        at: "06:30:00"
    action:
      - service: switch.turn_on
        target:
          entity_id: switch.aqualisa_shower_shower
```

### Notify when the shower reaches target temperature

```yaml
automation:
  - alias: "Shower ready notification"
    trigger:
      - platform: state
        entity_id: sensor.aqualisa_shower_temperature_state
        to: "At Temperature"
    action:
      - service: notify.mobile_app
        data:
          message: "Your shower is ready!"
```

### Auto-off safety timer

```yaml
automation:
  - alias: "Shower auto-off after 15 minutes"
    trigger:
      - platform: state
        entity_id: binary_sensor.aqualisa_shower_running
        to: "on"
        for:
          minutes: 15
    action:
      - service: switch.turn_off
        target:
          entity_id: switch.aqualisa_shower_shower
```

## Translations

The integration UI is available in:
English, Traditional Chinese (繁體中文), Japanese (日本語), French, German, Spanish, Italian, and Portuguese.

## Troubleshooting

### Live status not updating
The integration registers as an FCM receiver with the Aqualisa cloud. If live updates stop working, try reloading the integration from **Settings** > **Devices & Services** > **Aqualisa** > **Reload**. Entities keep updating on the 5 minute REST poll in the meantime, so a push outage slows updates down rather than stopping them.

To see what the push path is doing, enable debug logging:

```yaml
logger:
  logs:
    custom_components.aqualisa: debug
    firebase_messaging: debug
```

`FCM update for shower` means a push arrived and was applied. `Skipping undecryptable push message` means a message could not be decrypted; it is acked and dropped rather than being allowed to take the connection down with it.

### Network errors at startup
If Aqualisa cannot be reached while Home Assistant is starting, the integration reports "not ready" and Home Assistant retries it automatically, backing off between attempts. Individual requests are kept short: three attempts within a few seconds, each with a 10 second timeout.

### A command fails
Turning the shower on or off, or changing its temperature, is attempted exactly once and gives up after 20 seconds. It is deliberately never retried, because a retried command could start the shower long after you asked for it. If one fails you get an error message and can simply try again.

### Token expiry
Sessions are renewed automatically using the stored credentials. If Aqualisa rejects those credentials, or the account needs an MFA code, Home Assistant shows a re-authentication prompt. A temporary Aqualisa outage does not.

## License

MIT

## Disclaimer

This integration is not affiliated with or endorsed by Aqualisa. Use at your own risk.
