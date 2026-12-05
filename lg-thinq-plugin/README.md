# LG ThinQ Domoticz Plugin

Domoticz plugin for LG ThinQ appliances: air conditioners, air purifiers, washers, dryers, refrigerators, water heaters, robot cleaners, and other devices supported by the LG ThinQ cloud.

It uses the `thinqconnect` Python library, the same underlying stack used by the Home Assistant `lg_thinq` integration. The plugin talks directly to:

- LG ThinQ cloud REST API for device discovery, status polling, and control.
- AWS IoT MQTT when MQTT support is usable in the Domoticz Python interpreter.

## Installation

Copy this plugin into the Domoticz plugins directory:

```text
<domoticz>/plugins/lg-thinq-plugin/plugin.py
```

Install the required Python package on the Domoticz host:

```bash
pip3 install thinqconnect==1.0.14
```

This pulls in the required dependencies such as `aiohttp`, `awscrt`, `awsiot`, and `cryptography`.

## Credentials

Create a Personal Access Token at:

```text
https://connect-pat.lgthinq.com
```

Then add the hardware in Domoticz using the `LG ThinQ` plugin.

## Parameters

| Parameter | Domoticz field | Description | Default |
|---|---|---|---|
| Personal Access Token | `mPassword` | PAT created at `connect-pat.lgthinq.com` | required |
| Country code | `mCountry` | LG account country code | `FR` |
| Poll interval | `mPoll` | Polling interval in seconds. `0` means MQTT push only when MQTT is available. | `300` |

## MQTT and Domoticz sub-interpreter limitation

Domoticz loads Python plugins in sub-interpreters. Some PyO3-based modules, especially parts of `cryptography`, may not load correctly there.

The plugin handles this by:

1. Installing harmless module stubs if the native MQTT dependencies cannot be imported.
2. Probing the exact attributes required by `thinqconnect` MQTT support.
3. Using MQTT push updates when the probe succeeds.
4. Falling back to REST polling when the probe fails.

If MQTT is unavailable, the plugin logs:

```text
LG ThinQ: MQTT support unavailable in this interpreter ... polling only
```

This is expected in some Domoticz builds and still allows the plugin to work with REST polling.

## Device mapping

The plugin creates Domoticz devices from readable LG ThinQ properties.

| ThinQ property kind | Domoticz device |
|---|---|
| Power and supported operation modes | Switch, `Type=244`, `Subtype=73`, `Switchtype=0` |
| Door/open-close states | Contact switch, `Type=244`, `Subtype=73`, `Switchtype=11` |
| Temperature properties | Temperature sensor, `Type=80`, `Subtype=5` |
| Humidity properties | Humidity sensor, `Type=81`, `Subtype=1` |
| Temperature unit and notification | Text sensor, `Type=243`, `Subtype=19` |
| Other readable values | Custom text sensor, `Type=243`, `Subtype=0` |

Energy properties are skipped in v1. HVAC setpoint controls and many device-specific writable settings are not exposed in v1.

## Control

Domoticz On/Off commands are forwarded to LG ThinQ writable switch properties. After a command, the plugin refreshes the device state so the Domoticz UI converges even when MQTT push updates are delayed or unavailable.

## Notes

- The plugin uses a generated client id shaped like `domoticz-<uuid>`.
- Temperature units are forced to Celsius.
- MQTT subscriptions are refreshed periodically.
- Devices are created on first start and updated in place when values change.
