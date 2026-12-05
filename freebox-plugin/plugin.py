#
# Domoticz Plugin exposing the Freebox (Pop/Ultra/Delta...) internal
# temperature sensors.
#
# Talks to the Freebox OS API (same endpoints and auth scheme as the
# Home Assistant freebox integration, see
# core/homeassistant/components/freebox/router.py, but using only aiohttp:
# the app-token pairing flow (login/authorize, button press on the Freebox)
# and the HMAC-SHA1 session login from freebox_api/access.py are implemented
# inline, so no third-party freebox library is required and there is no
# cryptography/PyO3 dependency (sub-interpreter safe).
#
# First start: pairing requires LAN access and the local API must be enabled
# on the Freebox (Freebox Connect app: General -> Freebox OS settings ->
# "Enable API" / authorize apps). The plugin then asks you to confirm the
# request on the Freebox front panel. The app token is stored next to
# plugin.py and reused on every start.
#
# Mapping:
#   - system/ "sensors" entries -> Domoticz Temperature device
#     (Type=80, Subtype=5). Fans/connection/etc. are not exposed.
#
"""
<plugin key="freebox" name="Freebox" author="obedouet" version="0.1" wikilink="https://www.home-assistant.io/integrations/freebox/">
    <params>
        <param field="Address" label="Freebox host" width="250px" required="true" default="mafreebox.freebox.fr"/>
        <param field="Port" label="API port" width="30px" required="true" default="443"/>
        <param field="Mode1" label="Poll interval (seconds)" width="30px" required="false" default="300"/>
    </params>
</plugin>
"""

import asyncio
import hashlib
import hmac
import json
import os
import re
import threading
import time as time_mod

import Domoticz
from aiohttp import ClientSession, ClientTimeout, TCPConnector

API_VERSION = "v8"
DEFAULT_POLL_SECONDS = 300
PAIR_POLL_SECONDS = 1
PAIR_TIMEOUT_SECONDS = 90
REQUEST_TIMEOUT = 10
FREEBOX_CERT_ERROR = "SSL certificate verify failed"

APP_DESC = {
    "app_id": "domoticz",
    "app_name": "Domoticz",
    "app_version": "1.0",
    "device_name": "domoticz",
}


class FreeboxApi:
    """Minimal Freebox OS API client: pairing, session login, GET."""

    def __init__(self, host, port, token_file, stop_event):
        self.host = host
        self.port = port
        self.token_file = token_file
        self.stop_event = stop_event
        self.base_url = f"https://{host}:{port}/api/{API_VERSION}/"
        self.session = ClientSession(
            connector=TCPConnector(ssl=False),
            timeout=ClientTimeout(total=REQUEST_TIMEOUT),
        )
        self.app_token = None
        self.session_token = None
        self._pending_logged = False

    async def close(self):
        await self.session.close()

    def _load_app_token(self):
        try:
            with open(self.token_file) as f:
                data = json.load(f)
            if data.get("app_id") == APP_DESC["app_id"] and data.get("app_token"):
                return data["app_token"]
        except FileNotFoundError:
            pass
        except (ValueError, KeyError) as exc:
            Domoticz.Error(f"Freebox: unreadable token file {self.token_file}: {exc}")
        return None

    def _store_app_token(self, app_token):
        with open(self.token_file, "w") as f:
            json.dump({**APP_DESC, "app_token": app_token}, f)
        os.chmod(self.token_file, 0o600)

    def _delete_app_token(self):
        try:
            os.unlink(self.token_file)
        except FileNotFoundError:
            pass

    async def _authorization_status(self, track_id):
        resp = await self.session.get(self.base_url + f"login/authorize/{track_id}")
        text = await resp.text()
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise RuntimeError(
                f"authorization status response is not JSON (HTTP {resp.status}): {text[:200]}"
            ) from exc

        status = None
        if isinstance(data, dict):
            result = data.get("result")
            if isinstance(result, dict):
                status = result.get("status")
        return status, data

    async def _pair(self):
        resp = await self.session.post(self.base_url + "login/authorize/", json=APP_DESC)
        text = await resp.text()
        try:
            data = json.loads(text)
        except ValueError as exc:
            raise RuntimeError(
                f"authorization request response is not JSON (HTTP {resp.status}): {text[:200]}"
            ) from exc

        result = data.get("result") if isinstance(data, dict) else None
        if not isinstance(data, dict) or not data.get("success") or not isinstance(result, dict):
            raise RuntimeError(
                f"authorization request rejected (HTTP {resp.status}, APIResponse: {json.dumps(data)})"
            )

        app_token = result.get("app_token")
        track_id = result.get("track_id")
        if not app_token or track_id is None:
            raise RuntimeError(
                f"authorization response missing app_token or track_id (APIResponse: {json.dumps(data)})"
            )

        Domoticz.Log("Freebox: authorization requested, press the Connect button on the Freebox to confirm")

        missing_status_count = 0
        started = time_mod.monotonic()

        while not self.stop_event.is_set():
            status, data = await self._authorization_status(track_id)

            if status == "granted":
                self._store_app_token(app_token)
                Domoticz.Log("Freebox: application token granted and stored")
                return app_token

            if status == "pending":
                missing_status_count = 0
            elif status in ("denied", "timeout", "unknown"):
                raise RuntimeError(
                    f"authorization failed by the Freebox (status={status}, APIResponse: {json.dumps(data)})"
                )
            else:
                Domoticz.Debug(
                    f"Freebox: unexpected authorization status response (APIResponse: {json.dumps(data)})"
                )
                missing_status_count += 1
                if missing_status_count >= 5:
                    raise RuntimeError(
                        f"authorization status missing or unexpected (APIResponse: {json.dumps(data)})"
                    )

            if time_mod.monotonic() - started > PAIR_TIMEOUT_SECONDS:
                raise RuntimeError("authorization timed out waiting for button press")

            await asyncio.sleep(PAIR_POLL_SECONDS)

        return None

    async def ensure_app_token(self):
        if self.app_token is None:
            self.app_token = self._load_app_token()
        if self.app_token is None:
            self.app_token = await self._pair()
        return self.app_token

    async def login(self):
        resp = await self.session.get(self.base_url + "login/")
        data = await resp.json()
        if not data.get("success"):
            raise RuntimeError(f"getting challenge failed (APIResponse: {json.dumps(data)})")
        challenge = data["result"]["challenge"]
        password = hmac.new(
            self.app_token.encode(), challenge.encode(), hashlib.sha1
        ).hexdigest()
        resp = await self.session.post(
            self.base_url + "login/session/",
            json={"app_id": APP_DESC["app_id"], "password": password},
        )
        data = await resp.json()
        if not data.get("success"):
            raise RuntimeError(f"starting session failed (APIResponse: {json.dumps(data)})")
        self.session_token = data["result"]["session_token"]

    async def get(self, end_url):
        resp = await self.session.get(
            self.base_url + end_url, headers={"X-Fbx-App-Auth": self.session_token}
        )
        data = await resp.json()
        if not data.get("success"):
            error_code = data.get("error_code")
            raise FreeboxAPIError(error_code, f"{end_url}: {json.dumps(data)}")
        return data["result"]


class FreeboxAPIError(RuntimeError):
    def __init__(self, error_code, message):
        super().__init__(message)
        self.error_code = error_code


class BasePlugin:
    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None
        self.loop = None
        self.wake = None
        self.poll_sec = DEFAULT_POLL_SECONDS
        self.host = ""
        self.port = "443"
        self.api = None
        self.sensor_units = {}
        self.last_values = {}

    def onStart(self):
        Domoticz.Log("Starting Freebox plugin")
        self.host = Parameters["Address"].strip()
        self.port = Parameters["Port"].strip() or "443"
        try:
            self.poll_sec = int(Parameters["Mode1"])
        except ValueError:
            self.poll_sec = DEFAULT_POLL_SECONDS
        if self.poll_sec <= 0:
            self.poll_sec = DEFAULT_POLL_SECONDS

        self.stop_event.clear()
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._thread_main, daemon=True)
        self.thread.start()

    def onStop(self):
        Domoticz.Log("Stopping Freebox plugin")
        self.stop_event.set()
        if self.loop and self.loop.is_running():
            try:
                self.loop.call_soon_threadsafe(lambda: self.wake and self.wake.set())
            except RuntimeError:
                pass
        if self.thread is not None:
            self.thread.join(timeout=30)
        Domoticz.Log("Freebox plugin stopped")

    def onHeartbeat(self):
        if (
            self.thread is not None
            and not self.thread.is_alive()
            and not self.stop_event.is_set()
        ):
            Domoticz.Error("Freebox background thread is no longer running")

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
            Domoticz.Error(f"Freebox thread error: {exc}")
        finally:
            try:
                self.loop.close()
            except RuntimeError:
                pass

    def _token_file(self):
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "_", self.host)
        return os.path.join(
            os.path.dirname(os.path.abspath(__file__)), f"freebox_{slug}.token"
        )

    async def _async_run(self):
        self.wake = asyncio.Event()
        self.api = FreeboxApi(self.host, self.port, self._token_file(), self.stop_event)
        try:
            while not self.stop_event.is_set():
                try:
                    await self.api.ensure_app_token()
                    await self.api.login()
                    syst = await self.api.get("system/")
                    self._update_sensors(syst)
                except FreeboxAPIError as exc:
                    if exc.error_code == "invalid_token":
                        Domoticz.Error("Freebox: app token revoked, re-pairing required")
                        self.api.app_token = None
                        self.api._delete_app_token()
                    else:
                        Domoticz.Error(f"Freebox: API request failed: {exc}")
                except Exception as exc:
                    Domoticz.Error(f"Freebox: update failed: {exc}")
                try:
                    await asyncio.wait_for(self.wake.wait(), timeout=self.poll_sec)
                except asyncio.TimeoutError:
                    pass
        finally:
            await self.api.close()

    def _update_sensors(self, syst):
        sensors = {}
        for sensor in syst.get("sensors", []):
            sensor_id = sensor.get("id")
            if sensor_id is None:
                continue

            unit = sensor.get("unit")
            if unit is not None and unit not in ("°C", "C"):
                continue

            value = sensor.get("value")
            try:
                value = float(value)
            except (TypeError, ValueError):
                continue

            sensors[str(sensor_id)] = (sensor.get("name") or str(sensor_id), value)

        if not self.sensor_units:
            self._match_existing_devices(sensors)

        for sensor_id, (name, value) in sensors.items():
            unit = self.sensor_units.get(sensor_id)
            if unit is None:
                unit = self._free_unit()
                unique_name = self._unique_name(name, sensors, sensor_id)
                try:
                    Domoticz.Device(
                        Name=unique_name, Unit=unit, Type=80, Subtype=5, Used=1
                    ).Create()
                    Devices[unit].Update(
                        nValue=0,
                        sValue="0",
                        Description=f"freebox:{sensor_id}",
                    )
                except Exception as exc:
                    Domoticz.Error(f"Freebox: cannot create device for {sensor_id}: {exc}")
                    continue
                self.sensor_units[sensor_id] = unit

            svalue = f"{value:g}"
            if self.last_values.get(unit) == svalue:
                continue
            try:
                Devices[unit].Update(nValue=0, sValue=svalue)
                self.last_values[unit] = svalue
            except Exception as exc:
                Domoticz.Error(f"Freebox: update failed for unit {unit}: {exc}")

    def _match_existing_devices(self, sensors):
        for dev in Devices.values():
            desc = getattr(dev, "Description", None) or ""
            if desc.startswith("freebox:"):
                sensor_id = desc[len("freebox:"):]
                if sensor_id in sensors:
                    self.sensor_units[sensor_id] = dev.Unit

    def _unique_name(self, name, sensors, sensor_id):
        names = [n for n, _ in sensors.values()]
        return f"{name} {sensor_id}" if names.count(name) > 1 else name

    def _free_unit(self):
        used = {dev.Unit for dev in Devices.values()} | set(self.sensor_units.values())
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
