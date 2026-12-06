#
# Domoticz Plugin exposing Audi Connect vehicle sensors.
#
# The data layer (OAuth auth, CARIAD + legacy fs-car endpoints, vehicle models)
# is vendored from the Home Assistant integration audiconnect/audi_connect_ha
# (audi_api.py, audi_services.py, audi_models.py, audi_connect_account.py,
# util.py). Those files are Home Assistant-free; only const.py was slimmed down
# to the constants they actually use, so this plugin needs just aiohttp and
# beautifulsoup4.
#
# Authentication uses the interactive myAudi Auth0/PKCE login (the legacy
# device-code and password flows are blocked in EU regions, see upstream
# issue #903). On first start the plugin logs an authorization URL; sign in in
# a browser, then paste the callback URL from the browser address bar into
# audi_pair.txt next to plugin.py. The refresh token is stored next to
# plugin.py and reused afterwards. A refresh token from the Home Assistant
# integration can also be pasted into the hardware parameters.
#
# Note: with an Auth0 session the Audi API does not serve trip statistics
# (upstream support_trip_data = not uses_auth0), so trip sensors are not
# created; odometer, ranges, service counters and door/window states are.
#
# Read-only sensors only: no locking, no climate/climatisation commands.
#
# Mapping (devices are created on demand, when the vehicle reports the field;
# devices found with an outdated Type/Subtype are deleted and recreated once):
#   - mileage/ranges/distances   -> General Distance (Type=243, Subtype=27)
#   - state of charge, levels    -> General Percentage (Type=243, Subtype=6)
#   - service/oil time counters, -> Counter Incremental Time
#     trip durations               (Type=113, Subtype=0, SwitchType=5), value in seconds
#   - trip electric consumption  -> General Custom (Type=243, Subtype=31,
#                                    Options {"Custom": "1;kwh/100"})
#   - speed, fuel consumption    -> General Custom (Type=243, Subtype=0)
#   - outdoor temperature        -> Temperature device (Type=80, Subtype=5)
#   - doors/windows/trunk/hood   -> Contact devices (Type=244, Subtype=73, Switchtype=11)
#   - charging state, last update-> Text sensors (Type=243, Subtype=19)
#
"""
<plugin key="audi" name="Audi Connect" author="obedouet" version="0.2" wikilink="https://github.com/audiconnect/audi_connect_ha">
    <params>
        <param field="mCountry" label="Country code" width="30px" required="true" default="FR"/>
        <param field="mToken" label="Refresh token (empty = browser Auth0 login)" width="300px" required="false"/>
        <param field="mVINs" label="VIN filter (comma separated, empty = all)" width="200px" required="false"/>
        <param field="mPoll" label="Poll interval (seconds)" width="30px" required="false" default="900"/>
        <param field="mApiLevel" label="API level (0 or 1)" width="20px" required="false" default="0"/>
        <param field="mTrips" label="CARIAD trip probe (0=off, 1=on)" width="20px" required="false" default="1"/>
    </params>
</plugin>
"""

import asyncio
import base64
import json
import os
import re
import secrets
import sys
import threading
import time as time_mod
from datetime import datetime
from hashlib import sha256
from urllib.parse import parse_qs, urlparse

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import Domoticz
from aiohttp import ClientResponseError, ClientSession, ClientTimeout

from audi_connect import AudiConnectAccount
from audi_connect.audi_services import AudiAuthError
from audi_connect.const import AUTH0_REDIRECT_URI

DEFAULT_POLL_SECONDS = 900
PAIR_RETRY_SECONDS = 300
REQUEST_TIMEOUT = 60

TRIP_BUCKETS = (
    ("shortterm_current", "Short trip now"),
    ("shortterm_reset", "Short trip reset"),
    ("longterm_current", "Long trip now"),
    ("longterm_reset", "Long trip reset"),
)

# (api key, label, sensor kind, unit); counter_time values are converted min -> s
TRIP_METRICS = (
    ("mileage", "distance", "distance", "km"),
    ("averageSpeed", "avg speed", "numeric", "km/h"),
    ("averageFuelConsumption", "fuel", "numeric", "l/100km"),
    ("averageElectricEngineConsumption", "electric", "kwh100", None),
    ("traveltime", "time", "counter_time", None),
    ("zeroEmissionDistance", "zero-emission", "distance", "km"),
)

# CARIAD BFF trip probe (research doc 06 phase 1: read-only, bounded, with
# cooldowns; 401/403 stops for a day, 404 cools down 24 h, 429 backs off 1 h).
TRIP_KINDS_BFF = (
    ("shortterm", "Trip short"),
    ("longterm", "Trip long"),
    ("cyclic", "Trip cyclic"),
)

# (field, label, sensor kind, unit); duration (minutes) -> counter seconds
TRIP_BFF_METRICS = (
    ("distance", "distance", "distance", "km"),
    ("duration", "duration", "counter_time", None),
    ("avg_speed", "avg speed", "numeric", "km/h"),
    ("fuel", "fuel", "numeric", "l/100km"),
    ("electric", "electric", "kwh100", None),
    ("zero_emission", "zero-emission", "distance", "km"),
)

SENSOR_SPECS = {
    "numeric": (243, 0),
    "distance": (243, 27),
    "percent": (243, 6),
    "kwh100": (243, 31),
    "counter_time": (113, 0),
    "temp": (80, 5),
    "text": (243, 19),
    "contact": (244, 73),
}

TRIP_404_COOLDOWN = 86400
TRIP_DENIED_COOLDOWN = 86400
TRIP_RATELIMIT_COOLDOWN = 3600


class BasePlugin:
    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None
        self.loop = None
        self.wake = None
        self.country = "FR"
        self.poll_sec = DEFAULT_POLL_SECONDS
        self.api_level = 0
        self.token_param = None
        self.vin_filter = None
        self.units = {}
        self.last_values = {}
        self.trips_on = True
        self.trip_cooldown = {}
        self.trip_keys_logged = set()

    def onStart(self):
        Domoticz.Log("Starting Audi Connect plugin")
        self.country = Parameters["mCountry"].strip() or "FR"
        self.token_param = Parameters["mToken"].strip() or None
        self.trips_on = Parameters["mTrips"].strip() != "0"
        vins = [v.strip().lower() for v in Parameters["mVINs"].split(",") if v.strip()]
        self.vin_filter = set(vins) if vins else None
        try:
            self.poll_sec = int(Parameters["mPoll"])
        except ValueError:
            self.poll_sec = DEFAULT_POLL_SECONDS
        if self.poll_sec <= 0:
            self.poll_sec = DEFAULT_POLL_SECONDS
        try:
            self.api_level = int(Parameters["mApiLevel"])
        except ValueError:
            self.api_level = 0

        self.stop_event.clear()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._thread_main, daemon=True)
        self.thread.start()

    def onStop(self):
        Domoticz.Log("Stopping Audi Connect plugin")
        self.stop_event.set()
        if self.loop and self.loop.is_running():
            try:
                self.loop.call_soon_threadsafe(lambda: self.wake and self.wake.set())
            except RuntimeError:
                pass
        if self.thread is not None:
            self.thread.join(timeout=30)
        Domoticz.Log("Audi Connect plugin stopped")

    def onHeartbeat(self):
        if (
            self.thread is not None
            and not self.thread.is_alive()
            and not self.stop_event.is_set()
        ):
            Domoticz.Error("Audi: background thread is no longer running")

    def onConnect(self, Status, Description):
        pass

    def onMessage(self, Data):
        pass

    def onDisconnect(self):
        pass

    def _thread_main(self):
        try:
            self.loop.run_until_complete(self._async_run())
        except Exception as exc:
            Domoticz.Error(f"Audi: thread error: {exc}")
        finally:
            try:
                self.loop.close()
            except RuntimeError:
                pass

    def _token_file(self):
        slug = re.sub(
            r"[^A-Za-z0-9_.-]+", "_", f"{self.country}_{','.join(sorted(self.vin_filter)) if self.vin_filter else 'all'}"
        )
        return os.path.join(
            os.path.dirname(os.path.abspath(__file__)), f"audi_{slug}.token"
        )

    def _load_token(self):
        try:
            with open(self._token_file()) as f:
                data = json.load(f)
            if data.get("refresh_token"):
                return data["refresh_token"]
        except FileNotFoundError:
            pass
        except (ValueError, KeyError) as exc:
            Domoticz.Error(f"Audi: unreadable token file {self._token_file()}: {exc}")
        return None

    def _store_token(self, refresh_token):
        path = self._token_file()
        try:
            with open(path, "w") as f:
                json.dump({"refresh_token": refresh_token}, f)
            os.chmod(path, 0o600)
            Domoticz.Debug("Audi: refresh token stored")
        except OSError as exc:
            Domoticz.Error(f"Audi: cannot store refresh token: {exc}")

    def _delete_token(self):
        try:
            os.unlink(self._token_file())
        except FileNotFoundError:
            pass

    async def _sleep(self, seconds):
        try:
            await asyncio.wait_for(self.wake.wait(), timeout=seconds)
        except asyncio.TimeoutError:
            pass
        self.wake.clear()

    def _pair_file(self):
        return os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "audi_pair.txt"
        )

    @staticmethod
    def _generate_pkce():
        verifier = secrets.token_urlsafe(48)
        digest = sha256(verifier.encode()).digest()
        challenge = base64.urlsafe_b64encode(digest).decode().rstrip("=")
        return verifier, challenge, secrets.token_urlsafe(24)

    def _read_pair_code(self, expected_state):
        path = self._pair_file()
        try:
            with open(path) as f:
                callback = f.read().strip()
        except FileNotFoundError:
            return None
        except OSError as exc:
            Domoticz.Error(f"Audi: cannot read {path}: {exc}")
            return None
        if not callback:
            return None
        parsed = urlparse(callback)
        expected = urlparse(AUTH0_REDIRECT_URI)
        params = parse_qs(parsed.query)
        code = None
        error = None
        if (parsed.scheme, parsed.hostname, parsed.port, parsed.path) != (
            expected.scheme,
            expected.hostname,
            expected.port,
            expected.path,
        ):
            error = "the URL in audi_pair.txt is not the callback URL"
        elif params.get("error"):
            error = f"login rejected in browser ({params['error'][0]})"
        else:
            state = (params.get("state") or [None])[0]
            code = (params.get("code") or [None])[0]
            if not state or not secrets.compare_digest(state, expected_state):
                error = "the state in audi_pair.txt does not match this login"
            elif not code:
                error = "no authorization code found in the callback URL"
        if error:
            Domoticz.Error(f"Audi: {error}; delete audi_pair.txt and retry")
            try:
                os.unlink(path)
            except OSError:
                pass
            return None
        return code

    async def _pair(self, account):
        Domoticz.Log("Audi: no stored refresh token, starting Auth0 login")
        verifier, challenge, state = self._generate_pkce()
        url = await account.get_auth0_authorization_url(challenge, state)
        Domoticz.Log(f"Audi: open this URL in a browser and sign in to myAudi:\n{url}")
        Domoticz.Log(
            "Audi: after login the browser shows a connection-error page; copy the "
            "full URL from the address bar (it starts with "
            f"{AUTH0_REDIRECT_URI}) and save it in {self._pair_file()}"
        )
        while not self.stop_event.is_set():
            await self._sleep(5)
            code = self._read_pair_code(state)
            if not code:
                continue
            try:
                await account.login_with_auth0_code(code, verifier)
            except Exception as exc:
                Domoticz.Error(f"Audi: Auth0 code exchange failed: {exc}")
                return False
            try:
                os.unlink(self._pair_file())
            except OSError:
                pass
            token = getattr(account, "_refresh_token", None)
            if token:
                self._store_token(token)
            Domoticz.Log("Audi: Auth0 login confirmed, refresh token stored")
            return True
        return False

    async def _async_run(self):
        self.wake = asyncio.Event()
        session = ClientSession(timeout=ClientTimeout(total=REQUEST_TIMEOUT))
        try:
            while not self.stop_event.is_set():
                token = self.token_param or self._load_token()
                account = AudiConnectAccount(
                    session, self.country, None, self.api_level, refresh_token=token
                )
                account.set_refresh_token_listener(self._store_token)

                if token:
                    try:
                        await account.login()
                    except AudiAuthError as exc:
                        Domoticz.Error(
                            f"Audi: stored refresh token rejected ({exc}); "
                            "deleting it and starting a new pairing"
                        )
                        self._delete_token()
                        self.token_param = None
                        await self._sleep(PAIR_RETRY_SECONDS)
                        continue
                    self.token_param = None
                else:
                    paired = await self._pair(account)
                    if not paired:
                        if self.stop_event.is_set():
                            break
                        await self._sleep(PAIR_RETRY_SECONDS)
                        continue

                while not self.stop_event.is_set():
                    try:
                        if await account.update(None):
                            self._update_devices(account)
                            if self.trips_on:
                                await self._update_cariad_trips(account)
                    except AudiAuthError as exc:
                        Domoticz.Error(
                            f"Audi: session rejected ({exc}); re-pairing required"
                        )
                        self._delete_token()
                        break
                    except Exception as exc:
                        Domoticz.Error(f"Audi: update failed: {exc}")
                    await self._sleep(self.poll_sec)
        finally:
            await session.close()

    def _vehicle_prefixes(self, vehicles):
        titles = {}
        for vehicle in vehicles:
            titles[vehicle.vin] = (vehicle.title or "").strip() or f"Audi {vehicle.vin[-6:]}"
        counts = {}
        for title in titles.values():
            counts[title] = counts.get(title, 0) + 1
        return {
            vin: f"{title} {vin[-6:]}" if counts[title] > 1 else title
            for vin, title in titles.items()
        }

    def _update_devices(self, account):
        vehicles = [
            v
            for v in account.vehicles
            if self.vin_filter is None or v.vin.lower() in self.vin_filter
        ]
        prefixes = self._vehicle_prefixes(vehicles)

        for vehicle in vehicles:
            vin = vehicle.vin
            prefix = prefixes[vin]

            self._sensor(vin, prefix, "mileage", "Odometer", "distance", "km", vehicle.mileage)
            self._sensor(vin, prefix, "range", "Range", "distance", "km", vehicle.range)
            self._sensor(vin, prefix, "hybrid_range", "Hybrid range", "distance", "km", vehicle.hybrid_range)
            self._sensor(vin, prefix, "primary_engine_range", "Range engine 1", "distance", "km", vehicle.primary_engine_range)
            self._sensor(vin, prefix, "primary_engine_range_percent", "Engine 1 range", "percent", "%", vehicle.primary_engine_range_percent)
            self._sensor(vin, prefix, "secondary_engine_range", "Range engine 2", "distance", "km", vehicle.secondary_engine_range)
            self._sensor(vin, prefix, "secondary_engine_range_percent", "Engine 2 range", "percent", "%", vehicle.secondary_engine_range_percent)
            self._sensor(vin, prefix, "tank_level", "Tank level", "percent", "%", vehicle.tank_level)
            self._sensor(vin, prefix, "oil_level", "Oil level", "percent", "%", vehicle.oil_level)
            self._sensor(vin, prefix, "service_adblue_distance", "AdBlue range", "distance", "km", vehicle.service_adblue_distance)
            self._sensor(vin, prefix, "service_inspection_distance", "Service distance", "distance", "km", vehicle.service_inspection_distance)
            self._sensor(vin, prefix, "oil_change_distance", "Oil change distance", "distance", "km", vehicle.oil_change_distance)
            self._sensor_days(vin, prefix, "service_inspection_time", "Service time", vehicle.service_inspection_time)
            self._sensor_days(vin, prefix, "oil_change_time", "Oil change time", vehicle.oil_change_time)
            self._sensor(vin, prefix, "state_of_charge", "Battery", "percent", "%", vehicle.state_of_charge)
            self._sensor(vin, prefix, "outdoor_temperature", "Outdoor temperature", "temp", "°C", vehicle.outdoor_temperature)
            self._sensor(vin, prefix, "charging_state", "Charging", "text", None, vehicle.charging_state)

            last_update = vehicle.last_update_time
            if isinstance(last_update, datetime):
                last_update = last_update.strftime("%Y-%m-%d %H:%M")
            self._sensor(vin, prefix, "last_update_time", "Data time", "text", None, last_update)

            for key, label in (
                ("any_door_open", "Doors"),
                ("any_window_open", "Windows"),
                ("trunk_open", "Trunk"),
                ("hood_open", "Hood"),
                ("plug_state", "Plug"),
            ):
                self._sensor(vin, prefix, key, label, "contact", None, getattr(vehicle, key, None))

            for prop, bucket_label in TRIP_BUCKETS:
                trip = getattr(vehicle, prop, None)
                if not isinstance(trip, dict):
                    continue
                for metric, metric_label, metric_kind, metric_unit in TRIP_METRICS:
                    value = trip.get(metric)
                    if metric_kind == "counter_time" and value is not None:
                        try:
                            value = float(value) * 60
                        except (TypeError, ValueError):
                            continue
                    self._sensor(
                        vin,
                        prefix,
                        f"{prop}_{metric}",
                        f"{bucket_label} {metric_label}",
                        metric_kind,
                        metric_unit,
                        value,
                    )

    async def _update_cariad_trips(self, account):
        now = time_mod.time()
        prefixes = self._vehicle_prefixes(account.vehicles)
        for vehicle in account.vehicles:
            if self.vin_filter is not None and vehicle.vin.lower() not in self.vin_filter:
                continue
            vin = vehicle.vin
            prefix = prefixes[vin]
            for kind, label in TRIP_KINDS_BFF:
                cooldown_key = f"{vin}:{kind}"
                if now < self.trip_cooldown.get(cooldown_key, 0):
                    continue
                try:
                    payload = await account.get_cariad_tripdata(vin, kind)
                except ClientResponseError as exc:
                    if exc.status == 404:
                        self.trip_cooldown[cooldown_key] = now + TRIP_404_COOLDOWN
                        Domoticz.Log(
                            f"Audi: CARIAD trip {kind} not available for {prefix} "
                            "(HTTP 404); retrying in 24 h"
                        )
                    elif exc.status in (401, 403):
                        self.trip_cooldown[cooldown_key] = now + TRIP_DENIED_COOLDOWN
                        Domoticz.Log(
                            f"Audi: CARIAD trip {kind} not authorized for {prefix} "
                            f"(HTTP {exc.status}); retrying in 24 h"
                        )
                    elif exc.status == 429:
                        self.trip_cooldown[cooldown_key] = now + TRIP_RATELIMIT_COOLDOWN
                        Domoticz.Log(
                            f"Audi: CARIAD trip {kind} rate limited; backing off 1 h"
                        )
                    else:
                        self.trip_cooldown[cooldown_key] = now + self.poll_sec
                    continue
                except Exception as exc:
                    self.trip_cooldown[cooldown_key] = now + self.poll_sec
                    Domoticz.Debug(f"Audi: CARIAD trip {kind} probe failed: {exc}")
                    continue
                if not isinstance(payload, dict):
                    continue
                if cooldown_key not in self.trip_keys_logged:
                    body = payload.get("data", payload)
                    keys = sorted(body) if isinstance(body, dict) else []
                    Domoticz.Log(f"Audi: CARIAD trip {kind} response keys: {keys}")
                    self.trip_keys_logged.add(cooldown_key)
                fields = self._bff_trip_fields(payload)
                for metric, metric_label, metric_kind, metric_unit in TRIP_BFF_METRICS:
                    value = fields.get(metric)
                    if value is None:
                        continue
                    if metric_kind == "counter_time":
                        value *= 60
                    self._sensor(
                        vin,
                        prefix,
                        f"bfftrip_{kind}_{metric}",
                        f"{label} {metric_label}",
                        metric_kind,
                        metric_unit,
                        value,
                    )

    @staticmethod
    def _bff_trip_fields(payload):
        body = payload.get("data")
        if not isinstance(body, dict):
            body = payload

        def first_number(*names):
            for name in names:
                value = body.get(name)
                if isinstance(value, bool):
                    continue
                if isinstance(value, (int, float)):
                    return float(value)
            return None

        return {
            "distance": first_number("mileage", "distance", "totalDistance"),
            "duration": first_number("duration", "travelTime", "traveltime"),
            "avg_speed": first_number("averageSpeed", "avgSpeed"),
            "fuel": first_number("averageFuelConsumption", "fuelConsumption"),
            "electric": first_number(
                "averageElectricConsumption",
                "averageElectricEngineConsumption",
                "electricConsumption",
            ),
            "zero_emission": first_number("zeroEmissionDistance", "zeroEmission"),
        }

    def _sensor_days(self, vin, prefix, key, label, days):
        if days is None:
            return
        try:
            seconds = float(days) * 86400
        except (TypeError, ValueError):
            return
        self._sensor(vin, prefix, key, label, "counter_time", None, seconds)

    def _sensor(self, vin, prefix, key, label, kind, unit, value):
        if value is None or value == "":
            return
        if kind in ("numeric", "temp", "distance", "percent", "kwh100", "counter_time"):
            try:
                value = float(value)
            except (TypeError, ValueError):
                return

        dev_key = f"{vin}:{key}"
        unit_num = self.units.get(dev_key)
        if unit_num is None:
            unit_num = self._match_existing(dev_key)
            if unit_num is not None:
                expected = SENSOR_SPECS[kind]
                dev = Devices[unit_num]
                found = (getattr(dev, "Type", None), getattr(dev, "SubType", None))
                if found != expected:
                    Domoticz.Log(
                        f"Audi: recreating '{prefix} {label}' with corrected type "
                        f"({found[0]}/{found[1]} -> {expected[0]}/{expected[1]})"
                    )
                    try:
                        dev.Delete()
                    except Exception as exc:
                        Domoticz.Error(f"Audi: cannot delete stale device for {dev_key}: {exc}")
                        return
                    self.last_values.pop(unit_num, None)
                    unit_num = None
                else:
                    self.units[dev_key] = unit_num
        if unit_num is None:
            unit_num = self._free_unit()
            name = f"{prefix} {label}"[:100]
            try:
                if kind == "numeric":
                    Domoticz.Device(
                        Name=name,
                        Unit=unit_num,
                        Type=243,
                        Subtype=0,
                        Options={"Custom": f"0;{unit}"},
                        Used=1,
                    ).Create()
                elif kind == "distance":
                    Domoticz.Device(Name=name, Unit=unit_num, Type=243, Subtype=27, Used=1).Create()
                elif kind == "percent":
                    Domoticz.Device(Name=name, Unit=unit_num, Type=243, Subtype=6, Used=1).Create()
                elif kind == "kwh100":
                    Domoticz.Device(
                        Name=name,
                        Unit=unit_num,
                        Type=243,
                        Subtype=31,
                        Options={"Custom": "1;kwh/100"},
                        Used=1,
                    ).Create()
                elif kind == "counter_time":
                    Domoticz.Device(
                        Name=name, Unit=unit_num, Type=113, Subtype=0, SwitchType=5, Used=1
                    ).Create()
                elif kind == "temp":
                    Domoticz.Device(Name=name, Unit=unit_num, Type=80, Subtype=5, Used=1).Create()
                elif kind == "text":
                    Domoticz.Device(Name=name, Unit=unit_num, Type=243, Subtype=19, Used=1).Create()
                else:
                    Domoticz.Device(
                        Name=name, Unit=unit_num, Type=244, Subtype=73, Switchtype=11, Used=1
                    ).Create()
                Devices[unit_num].Update(nValue=0, sValue="0", Description=f"audi:{dev_key}")
            except Exception as exc:
                Domoticz.Error(f"Audi: cannot create device {name}: {exc}")
                return
            self.units[dev_key] = unit_num

        if kind == "contact":
            nvalue, svalue = (1, "Open") if value else (0, "Closed")
        elif kind == "percent":
            nvalue, svalue = 0, str(int(value))
        elif kind == "counter_time":
            nvalue, svalue = int(value), str(int(value))
        elif kind == "text":
            nvalue, svalue = 0, str(value)
        else:
            nvalue, svalue = 0, f"{value:g}"

        if self.last_values.get(unit_num) == (nvalue, svalue):
            return
        try:
            Devices[unit_num].Update(nValue=nvalue, sValue=svalue)
            self.last_values[unit_num] = (nvalue, svalue)
        except Exception as exc:
            Domoticz.Error(f"Audi: update failed for unit {unit_num}: {exc}")

    def _match_existing(self, dev_key):
        description = f"audi:{dev_key}"
        for dev in Devices.values():
            if (getattr(dev, "Description", None) or "") == description:
                return dev.Unit
        return None

    def _free_unit(self):
        used = {dev.Unit for dev in Devices.values()} | set(self.units.values())
        unit = 1
        while unit in used:
            unit += 1
        return unit


plugin = BasePlugin()


def onStart():
    plugin.onStart()


def onStop():
    plugin.onStop()


def onHeartbeat():
    plugin.onHeartbeat()


def onConnect(Status, Description):
    plugin.onConnect(Status, Description)


def onMessage(Data):
    plugin.onMessage(Data)


def onDisconnect():
    plugin.onDisconnect()
