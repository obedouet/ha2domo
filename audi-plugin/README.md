# Audi Connect Domoticz Plugin

Domoticz plugin exposing read-only Audi vehicle sensors: odometer (total
mileage), ranges, service and oil counters, fluid levels, door/window/trunk/hood
status, outdoor temperature and short/long/cyclic trip data via the modern
CARIAD BFF (experimental, see "Trip data").

No locking, climate/climatisation or other vehicle commands: this plugin is
sensors only.

The data layer (auth + API clients + models) is vendored from the Home
Assistant integration [audiconnect/audi_connect_ha](https://github.com/audiconnect/audi_connect_ha).
The vendored modules (`audi_api.py`, `audi_services.py`, `audi_models.py`,
`audi_connect_account.py`, `util.py`) are Home Assistant-free upstream; only
`const.py` was slimmed down to the constants the data layer actually uses.

## Installation

Copy this plugin into the Domoticz plugins directory:

```text
<domoticz>/plugins/audi-plugin/plugin.py
<domoticz>/plugins/audi-plugin/audi_connect/...
```

The plugin requires `aiohttp` and `beautifulsoup4` in the Python environment
used by Domoticz plugins (see `requirements.txt`):

```text
pip install -r requirements.txt
```

Then add the hardware in Domoticz using the `Audi Connect` plugin.

## Parameters

| Parameter | Domoticz field | Description | Default |
|---|---|---|---|
| Country code | `mCountry` | myAudi account country | `FR` |
| Refresh token | `mToken` | Optional stored token; leave empty for browser Auth0 login | empty |
| VIN filter | `mVINs` | Only expose these VINs (comma separated) | all |
| Poll interval | `mPoll` | Polling interval in seconds | `900` |
| API level | `mApiLevel` | Audi API level (same meaning as in the HA integration) | `0` |
| CARIAD trip probe | `mTrips` | Read trip data from the modern CARIAD BFF (`1`) or disable (`0`) | `1` |

## Sign-in (browser Auth0 login)

Audi has blocked the legacy device-code and password flows in EU regions
(upstream issue #903), so the plugin uses the same interactive Auth0/PKCE
login as the HA integration. On first start, with no stored token, the plugin
logs an authorization URL in the Domoticz log:

```text
Audi: open this URL in a browser and sign in to myAudi:
https://auth.vwgroup.io/realms/...&code_challenge=...
```

Open the URL and sign in to myAudi. The browser is then redirected to
`http://localhost:8080/myaudi-callback?...` which fails to load — that is
expected. Copy the **full URL from the browser address bar** and save it as a
single line in:

```text
audi_pair.txt        (next to plugin.py)
```

The plugin reads it, exchanges the authorization code, then deletes
`audi_pair.txt` and stores the (rotating) refresh token next to `plugin.py`
with mode `0600`:

```text
audi_<country>_<vins>.token
```

Subsequent starts re-authenticate silently with the stored token; the plugin
re-saves it whenever Audi rotates it. If the token is rejected (password
changed, authorization revoked), the plugin deletes it and starts a new
browser login. Delete the token file manually to force a new sign-in.

### Reusing a Home Assistant token

If the HA integration is already configured, its refresh token can be pasted
into the `Refresh token` parameter instead of re-pairing. It is stored in the
HA config entry (`config/.storage/core.config_entries`, `audiconnect` entry,
`data.refresh_token`). Tokens with an `auth0:` prefix are also accepted. The
stored token parameter is ignored once saved to the token file after a
successful login.

## Trip data (CARIAD BFF, experimental)

The legacy `tripstatistics` endpoint needs legacy Audi session tokens, which
the Auth0 login (currently the only working EU flow) does not provide — that
is why upstream gates it with `support_trip_data = not uses_auth0` and why EU
HA users lost trip sensors. Following the upstream research docs
(`audi_connect_ha/docs/research/cariad/`, docs 06/08), this plugin instead
reads trips from the modern CARIAD BFF:

```text
GET https://emea.bff.cariad.digital/vehicle/v1/trips/{VIN}/shortterm/last
GET https://emea.bff.cariad.digital/vehicle/v1/trips/{VIN}/longterm/last
GET https://emea.bff.cariad.digital/vehicle/v1/trips/{VIN}/cyclic/last
```

Status: **experimental, unverified for Audi** (documented by other VW Group
clients, HTTP 200 reported on VW; no Audi success yet). The probe follows the
playbook discipline: one read-only GET per kind per vehicle per poll cycle,
HTTP 404 → 24 h cooldown (no hammering), HTTP 401/403 → treated as not
authorized and retried once a day, HTTP 429 → 1 h backoff. Set `mTrips=0` to
disable the probe entirely.

On the first successful response the plugin logs the **top-level response
keys only** (no values, no VIN), so the exact schema can be confirmed and the
parser hardened. Sensors are named `… Trip short/long/cyclic <metric>` and are
separate from the legacy `Short trip …` sensors. Odometer, ranges and service
counters are unaffected by the trip path.

## Device mapping

Devices are created on demand, only when the vehicle reports the field, and
only when the value is present. Names are prefixed with the vehicle name
(myAudi vehicle title, falling back to the VIN tail).

| Audi data | Domoticz device |
| --- | --- |
| Odometer, range, hybrid/primary/secondary ranges, AdBlue range, service/oil-change distances | General Distance, `Type=243`, `Subtype=27` |
| Battery (state of charge), engine/fuel range %, tank/oil level % | General Percentage, `Type=243`, `Subtype=6` |
| Service/Oil-change time, trip durations (`… duration`, `… time`) | Counter Incremental Time, `Type=113`, `Subtype=0`, `SwitchType=5` (value in seconds) |
| Trip electric consumption (`… electric`) | General Custom, `Type=243`, `Subtype=31`, `Options {"Custom": "1;kwh/100"}` |
| Trip avg speed, fuel consumption | General Custom, `Type=243`, `Subtype=0`, unit label via `Options Custom` |
| Outdoor temperature | Temperature device, `Type=80`, `Subtype=5` |
| Doors/windows/trunk/hood open, plug connected | Contact device, `Type=244`, `Subtype=73`, `Switchtype=11` |
| Charging state, last data time | Text sensor, `Type=243`, `Subtype=19` |

Devices created by an older version with a different `Type`/`Subtype` are
detected by their `audi:<vin>:<key>` description, logged as "recreating …
with corrected type", deleted and recreated once (their chart history for the
old devices is lost; delete the old ones manually to avoid duplicates).

Trip buckets and metrics (per bucket: current trip and last trip since reset):

| Bucket | Label |
|---|---|
| `shortterm_current` / `shortterm_reset` | `Short trip now` / `Short trip reset` |
| `longterm_current` / `longterm_reset` | `Long trip now` / `Long trip reset` |

| Metric | Unit |
|---|---|
| distance (`mileage`) | km |
| avg speed (`averageSpeed`) | km/h |
| fuel consumption (`averageFuelConsumption`) | l/100 km |
| electric consumption (`averageElectricEngineConsumption`) | kWh/100 km |
| travel time (`traveltime`) | min |
| zero-emission distance (`zeroEmissionDistance`) | km |

## Device matching

Each created device is tagged with:

```text
audi:<vin>:<key>
```

in the Domoticz description field. On plugin reload, existing devices are
matched from this description and reused instead of creating duplicates.

## Notes

- Polling defaults to 900 s (15 min, same as the HA integration). The Audi/CARIAD
  APIs are rate limited; do not poll aggressively.
- Full `account.update()` polling is used (same as HA): endpoints not supported
  by the vehicle (position, climater, preheater) are disabled after the first
  404 and are not retried until a new session.
- Trip data is served by the legacy `tripstatistics` endpoint; if Audi
  disables it, the trip sensors simply stop updating.
- Values are updated only when they change.
