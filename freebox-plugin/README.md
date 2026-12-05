# Freebox Domoticz Plugin

Domoticz plugin exposing the internal temperature sensors reported by a Freebox, such as Freebox Pop, Freebox Ultra, and Freebox Delta.

It talks directly to the Freebox OS API using only `aiohttp`. The app-token pairing flow and HMAC-SHA1 session login are implemented inline, so the plugin does not require `freebox_api` or other third-party Freebox libraries.

This avoids `cryptography`/PyO3 dependencies and is safe in Domoticz Python sub-interpreters.

## Installation

Copy this plugin into the Domoticz plugins directory:

```text
<domoticz>/plugins/freebox-plugin/plugin.py
```

The plugin requires `aiohttp`, which is usually already available in Domoticz Python plugin environments.

## Enable the Freebox API

The local Freebox OS API must be enabled on the Freebox.

From the Freebox Connect app:

```text
General -> Freebox OS settings -> Enable API / authorize apps
```

Then add the hardware in Domoticz using the `Freebox` plugin.

## Parameters

| Parameter | Domoticz field | Description | Default |
|---|---|---|---|
| Freebox host | `Address` | Freebox local hostname | `mafreebox.freebox.fr` |
| API port | `Port` | Freebox OS API HTTPS port | `443` |
| Poll interval | `Mode1` | Polling interval in seconds | `300` |

## Pairing

On first start, the plugin requests authorization from the Freebox. Confirm the request by pressing the physical Connect button on the Freebox when prompted in the Domoticz log:

```text
Freebox: authorization requested, press the Connect button on the Freebox to confirm
```

After approval, the app token is stored next to `plugin.py`:

```text
freebox_<host-slug>.token
```

The token file is created with mode `0600`. Delete it manually if you want to force a new pairing. If the Freebox revokes the token, the plugin detects the API `invalid_token` error, deletes the stored token, and starts a new pairing request.

## Device mapping

The plugin reads `system/` and creates Domoticz temperature devices for numeric entries in its `sensors` list.

| Freebox sensor field | Domoticz device |
|---|---|
| `sensors[]` entry with an `id` and a numeric `value` | Temperature sensor, `Type=80`, `Subtype=5` |

Fan/RPM sensors, connection information, and sensors with missing values are ignored.

## Device matching

Each created device is tagged with:

```text
freebox:<sensor_id>
```

in the Domoticz description field. On plugin reload, existing devices are matched from this description and reused instead of creating duplicates.

If two sensors have the same display name, the plugin appends the sensor id to the device name.

## TLS

The plugin disables HTTPS certificate verification because Freebox devices usually use self-signed LAN certificates.

## Notes

- The plugin uses Freebox OS API version `v8`.
- It exposes only Freebox temperature sensors in this version.
- Values are updated only when they change.
