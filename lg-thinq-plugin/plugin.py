#
# Domoticz Plugin for LG ThinQ appliances (air conditioners, air purifiers,
# washers, dryers, refrigerators, water heaters, robot cleaners, ...)
#
# Uses the thinqconnect python library, the same stack as Home Assistant's
# lg_thinq integration (see core/homeassistant/components/lg_thinq).
# The library is independent from Home Assistant, so the plugin talks
# directly to the LG ThinQ cloud (REST) and AWS IoT (MQTT push).
#
# Requirements on the Domoticz host:
#   pip3 install thinqconnect==1.0.14
# (pulls in aiohttp, awscrt, awsiot, cryptography)
#
# Credentials: create a Personal Access Token (PAT) at
#   https://connect-pat.lgthinq.com
# and enter it in the plugin parameters (with your country code).
#
# Mapping (v1):
#   - power / *_operation_mode properties  -> Domoticz on/off switch
#   - temperature properties               -> Domoticz temperature sensor
#   - humidity properties                  -> Domoticz humidity sensor
#   - everything else readable             -> Domoticz custom text sensor
#   - energy usage and HVAC setpoint control are not exposed yet
#
"""
<plugin key="lg-thinq" name="LG ThinQ" author="obedouet" version="0.1" wikilink="https://www.home-assistant.io/integrations/lg_thinq/">
    <params>
        <param field="mPassword" label="Personal Access Token (connect-pat.lgthinq.com)" width="300px" required="true"/>
        <param field="mCountry" label="Country code" width="30px" required="true" default="FR"/>
        <param field="mPoll" label="Poll interval (seconds, 0 = MQTT push only)" width="30px" required="false" default="300"/>
    </params>
</plugin>
"""

import asyncio
import json
import sys
import threading
import time as time_mod
import types
import uuid
from datetime import time

import Domoticz

from aiohttp import ClientSession

_STUB_MODULES = (
    "cryptography",
    "cryptography.x509",
    "cryptography.x509.oid",
    "cryptography.hazmat",
    "cryptography.hazmat.primitives",
    "cryptography.hazmat.primitives.serialization",
    "cryptography.hazmat.primitives.hashes",
    "cryptography.hazmat.primitives.asymmetric",
    "cryptography.hazmat.primitives.asymmetric.rsa",
    "awscrt",
    "awscrt.io",
    "awscrt.mqtt",
    "awsiot",
    "awsiot.mqtt_connection_builder",
)

_STUB_ATTRS = (
    ("cryptography", "x509", "cryptography.x509"),
    ("cryptography.x509", "oid", "cryptography.x509.oid"),
    ("cryptography", "hazmat", "cryptography.hazmat"),
    ("cryptography.hazmat", "primitives", "cryptography.hazmat.primitives"),
    ("cryptography.hazmat.primitives", "serialization", "cryptography.hazmat.primitives.serialization"),
    ("cryptography.hazmat.primitives", "hashes", "cryptography.hazmat.primitives.hashes"),
    ("cryptography.hazmat.primitives", "asymmetric", "cryptography.hazmat.primitives.asymmetric"),
    ("cryptography.hazmat.primitives.asymmetric", "rsa", "cryptography.hazmat.primitives.asymmetric.rsa"),
    ("awscrt", "io", "awscrt.io"),
    ("awscrt", "mqtt", "awscrt.mqtt"),
    ("awsiot", "mqtt_connection_builder", "awsiot.mqtt_connection_builder"),
)

def _install_native_stubs():
    stubbed = set()
    for name in _STUB_MODULES:
        if sys.modules.get(name) is not None:
            continue
        sys.modules[name] = types.ModuleType(name)
        stubbed.add(name)
    for parent, attr, child in _STUB_ATTRS:
        if parent in sys.modules:
            setattr(sys.modules[parent], attr, sys.modules[child])
    sys.modules["cryptography.x509"].NameOID = types.SimpleNamespace(COMMON_NAME="CN")
    sys.modules["cryptography.x509.oid"].NameOID = types.SimpleNamespace(COMMON_NAME="CN")
    return stubbed

# Domoticz loads Python plugins in sub-interpreters, and cryptography's PyO3
# bindings cannot load there ("PyO3 modules do not yet support subinterpreters").
# cryptography/awscrt are only needed for thinqconnect's MQTT support, so stub
# them out and fall back to REST polling; the REST stack (aiohttp) is pure
# Python/Cython and loads fine.
try:
    from thinqconnect import (
        PROPERTY_READABLE,
        PROPERTY_WRITABLE,
        DeviceType,
        ThinQApi,
        ThinQAPIErrorCodes,
        ThinQAPIException,
        ThinQMQTTClient,
    )
    from thinqconnect.integration import (
        NotConnectedDeviceError,
        async_get_ha_bridge_list,
    )
except ImportError as _exc:
    stubbed = _install_native_stubs()
    try:
        from thinqconnect import (
            PROPERTY_READABLE,
            PROPERTY_WRITABLE,
            DeviceType,
            ThinQApi,
            ThinQAPIErrorCodes,
            ThinQAPIException,
            ThinQMQTTClient,
        )
        from thinqconnect.integration import (
            NotConnectedDeviceError,
            async_get_ha_bridge_list,
        )
    except ImportError:
        raise _exc


def _mqtt_dependencies_usable():
    # A stubbed or partial cryptography/awscrt (e.g. stubs left from a previous
    # load in a reused interpreter) still imports cleanly, so detect MQTT
    # support by probing the exact attributes thinqconnect.mqtt_client uses.
    try:
        from awscrt import mqtt
        from awsiot import mqtt_connection_builder
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except Exception:
        return False
    return (
        hasattr(rsa, "generate_private_key")
        and hasattr(x509, "CertificateSigningRequestBuilder")
        and hasattr(NameOID, "COMMON_NAME")
        and hasattr(hashes, "SHA512")
        and hasattr(serialization, "NoEncryption")
        and hasattr(mqtt_connection_builder, "mtls_from_bytes")
        and hasattr(mqtt, "Client")
    )


MQTT_AVAILABLE = _mqtt_dependencies_usable()

# Same message types as homeassistant/components/lg_thinq/const.py
DEVICE_PUSH_MESSAGE = "DEVICE_PUSH"
DEVICE_STATUS_MESSAGE = "DEVICE_STATUS"

# HA refreshes MQTT event subscriptions daily (MQTT_SUBSCRIPTION_INTERVAL)
SUB_REFRESH_SECONDS = 20 * 3600
DEFAULT_POLL_SECONDS = 300

def get_humidity_status(humidity_pct):
    if humidity_pct < 40:
        return "Dry"
    if 45 <= humidity_pct <= 55:
        return "Comfortable"
    if 40 <= humidity_pct <= 60:
        return "Normal"
    return "Wet"


class BasePlugin:
    def __init__(self):
        self.stop_event = threading.Event()
        self.thread = None
        self.loop = None
        self.token = ""
        self.country = ""
        self.wake = None  # asyncio.Event, created in the loop thread
        self.session = None
        self.api = None
        self.mqtt = None
        self.bridges = {}  # unique_id -> HABridge
        self.units = {}  # domoticz unit -> {uid, idx, kind, unit_label}
        self.switch_units = {}  # domoticz unit -> {uid, idx}
        self.last_values = {}  # domoticz unit -> (nValue, sValue)
        self.next_unit = 1
        self.torn_down = False
        self.client_id = ""
        self.poll_sec = DEFAULT_POLL_SECONDS

    # ── Plugin lifecycle ───────────────────────────────────────────────────

    def onStart(self):
        Domoticz.Log("Starting LG ThinQ plugin")

        self.token = Parameters["mPassword"].strip()
        self.country = Parameters["mCountry"].strip().upper()
        try:
            self.poll_sec = int(Parameters["mPoll"])
        except (KeyError, ValueError):
            self.poll_sec = DEFAULT_POLL_SECONDS

        if not self.token:
            Domoticz.Error("LG ThinQ: no Personal Access Token configured")
            return

        # HA generates 'home-assistant-<uuid>'; we do the same.
        self.client_id = f"domoticz-{uuid.uuid4()}"

        self.stop_event.clear()
        self.torn_down = False
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._thread_main, daemon=True)
        self.thread.start()

    def onStop(self):
        Domoticz.Log("Stopping LG ThinQ plugin")
        self.stop_event.set()

        if self.loop and self.loop.is_running():
            try:
                self.loop.call_soon_threadsafe(lambda: self.wake and self.wake.set())
            except RuntimeError:
                pass
        if self.thread is not None:
            self.thread.join(timeout=30)
        Domoticz.Log("LG ThinQ plugin stopped")

    def onHeartbeat(self):
        if (
            self.thread is not None
            and not self.thread.is_alive()
            and not self.stop_event.is_set()
        ):
            Domoticz.Error("LG ThinQ background thread is no longer running")

    def onConnect(self, Status, Description):
        pass

    def onMessage(self, Data):
        pass

    def onDisconnect(self):
        pass

    # ── asyncio worker thread ──────────────────────────────────────────────

    def _thread_main(self):
        try:
            self.loop.run_until_complete(self._async_run())
        except Exception as exc:
            Domoticz.Error(f"LG ThinQ thread error: {exc}")
        finally:
            try:
                self.loop.close()
            except Exception:
                pass

    async def _async_run(self):
        self.wake = asyncio.Event()
        ok = False
        try:
            ok = await self._async_setup()
            if ok:
                await self._async_poll_loop()
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            Domoticz.Error(f"LG ThinQ setup/loop failed: {exc}")
        finally:
            await self._async_teardown()

    async def _async_setup(self):
        if self.stop_event.is_set():
            return False

        self.session = ClientSession()
        try:
            self.api = ThinQApi(
                session=self.session,
                access_token=self.token,
                country_code=self.country,
                client_id=self.client_id,
            )
        except ValueError as exc:
            Domoticz.Error(f"LG ThinQ: invalid country code: {exc}")
            return False

        try:
            bridges = await async_get_ha_bridge_list(self.api)
        except ThinQAPIException as exc:
            Domoticz.Error(f"LG ThinQ: cannot get device list: {exc}")
            return False

        if not bridges:
            Domoticz.Log("LG ThinQ: no devices registered with a supported profile")
            return False

        for bridge in bridges:
            bridge.set_preferred_temperature_unit("C")
            uid = (
                f"{bridge.device.device_id}_{bridge.sub_id}"
                if bridge.sub_id
                else bridge.device.device_id
            )
            self.bridges[uid] = bridge
            Domoticz.Log(
                f"LG ThinQ: found '{self._device_name(bridge)}' "
                f"({bridge.device.device_type} / {bridge.device.model_name})"
            )

        fetched = set()
        for uid, bridge in self.bridges.items():
            if self.stop_event.is_set():
                return False
            did = bridge.device.device_id
            if did in fetched:
                bridge.update_status(None)
                continue
            fetched.add(did)
            try:
                await bridge.fetch_data()
            except NotConnectedDeviceError:
                Domoticz.Log(
                    f"LG ThinQ: device '{self._device_name(bridge)}' not connected"
                )
            except ThinQAPIException as exc:
                Domoticz.Error(f"LG ThinQ: fetch failed for {uid}: {exc}")

        self._create_devices()

        if self.stop_event.is_set():
            return False

        # MQTT push connection, mirrors lg_thinq/mqtt.py
        if MQTT_AVAILABLE:
            try:
                self.mqtt = await ThinQMQTTClient(
                    self.api, self.client_id, self._on_mqtt_message
                )
            except Exception as exc:
                Domoticz.Error(f"LG ThinQ: MQTT client init failed, falling back to polling: {exc}")
                self.mqtt = None
        else:
            Domoticz.Log("LG ThinQ: MQTT support unavailable in this interpreter (cryptography/PyO3 sub-interpreter limitation); polling only")
            self.mqtt = None

        if self.mqtt is not None:
            try:
                if not await self.mqtt.async_prepare_mqtt():
                    Domoticz.Error("LG ThinQ: MQTT prepare failed, polling only")
                    self.mqtt = None
            except Exception as exc:
                Domoticz.Error(f"LG ThinQ: MQTT prepare failed, polling only: {exc}")
                self.mqtt = None

        if self.mqtt is not None:
            try:
                await self._subscribe_all()
                await self.mqtt.async_connect_mqtt()
            except Exception as exc:
                Domoticz.Error(f"LG ThinQ: MQTT connect failed, polling only: {exc}")
                self.mqtt = None

        return True

    async def _async_poll_loop(self):
        last_refresh = time_mod.monotonic()

        while not self.stop_event.is_set():
            if self.mqtt is None:
                interval = self.poll_sec if self.poll_sec > 0 else DEFAULT_POLL_SECONDS
            else:
                interval = self.poll_sec if self.poll_sec > 0 else SUB_REFRESH_SECONDS

            try:
                await asyncio.wait_for(self.wake.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass
            if self.stop_event.is_set():
                break
            self.wake.clear()

            now = time_mod.monotonic()
            if self.mqtt is not None and now - last_refresh >= SUB_REFRESH_SECONDS:
                await self._subscribe_all()
                last_refresh = now

            if self.poll_sec <= 0 and self.mqtt is not None:
                continue

            fetched = set()
            for uid, bridge in self.bridges.items():
                if self.stop_event.is_set():
                    return
                did = bridge.device.device_id
                if did in fetched:
                    bridge.update_status(None)
                else:
                    fetched.add(did)
                    try:
                        await bridge.fetch_data()
                    except NotConnectedDeviceError:
                        Domoticz.Debug(
                            f"LG ThinQ: '{self._device_name(bridge)}' not connected"
                        )
                    except ThinQAPIException as exc:
                        Domoticz.Error(f"LG ThinQ: poll failed for {uid}: {exc}")
                self._push_bridge_updates(uid)

    async def _async_teardown(self):
        if self.torn_down:
            return
        self.torn_down = True

        if self.mqtt is not None:
            await self._unsubscribe_all()
            try:
                await self.mqtt.async_disconnect()
            except Exception as exc:
                Domoticz.Debug(f"LG ThinQ: mqtt disconnect error: {exc}")
            self.mqtt = None

        if self.session is not None:
            try:
                await self.session.close()
            except Exception:
                pass
            self.session = None

    # ── subscriptions (mirrors ThinQMQTT.subscribe logic) ──────────────────

    async def _subscribe_all(self):
        if self.api is None:
            return
        device_ids = sorted({b.device.device_id for b in self.bridges.values()})
        tasks = [self.api.async_post_push_subscribe(did) for did in device_ids]
        tasks += [self.api.async_post_event_subscribe(did) for did in device_ids]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        failed = sum(
            isinstance(r, (TypeError, ValueError))
            or (
                isinstance(r, ThinQAPIException)
                and r.code != ThinQAPIErrorCodes.ALREADY_SUBSCRIBED_PUSH
            )
            for r in results
        )
        if failed:
            Domoticz.Error(f"LG ThinQ: failed to subscribe on {failed} devices")

    async def _unsubscribe_all(self):
        if self.api is None:
            return
        device_ids = sorted({b.device.device_id for b in self.bridges.values()})
        tasks = [self.api.async_delete_push_subscribe(did) for did in device_ids]
        tasks += [self.api.async_delete_event_subscribe(did) for did in device_ids]
        results = await asyncio.gather(*tasks, return_exceptions=True)
        for r in results:
            if isinstance(r, Exception):
                Domoticz.Debug(f"LG ThinQ: unsubscribe error: {r}")

    # ── MQTT message handling (callback runs on an awscrt thread) ─────────

    def _on_mqtt_message(self, topic, payload, dup, qos, retain, **kwargs):
        if self.stop_event.is_set() or self.loop is None:
            return
        decoded = payload.decode()
        try:
            message = json.loads(decoded)
        except ValueError:
            Domoticz.Error(f"LG ThinQ: bad MQTT payload: {decoded}")
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self._async_handle_device_event(message), self.loop
            ).result(timeout=30)
        except Exception as exc:
            Domoticz.Error(f"LG ThinQ: MQTT event handling failed: {exc}")

    async def _async_handle_device_event(self, message):
        unique_id = (
            f"{message['deviceId']}_{list(message['report'].keys())[0]}"
            if message["deviceType"] == DeviceType.WASHTOWER
            else message["deviceId"]
        )
        bridge = self.bridges.get(unique_id)
        if bridge is None:
            Domoticz.Debug(f"LG ThinQ: event for unknown device {unique_id}")
            return

        if message.get("pushType") == DEVICE_STATUS_MESSAGE:
            bridge.update_status(message.get("report", {}))
        elif message.get("pushType") == DEVICE_PUSH_MESSAGE:
            bridge.update_notification(message.get("pushCode"))
        self._push_bridge_updates(unique_id)

    # ── Domoticz device creation and updates ───────────────────────────────

    def _device_name(self, bridge):
        return (
            f"{bridge.device.alias} {bridge.sub_id}"
            if bridge.sub_id
            else bridge.device.alias
        )

    def _property_key(self, state):
        return state.holders[0].key if state.holders else None

    def _classify(self, state):
        if not state.holders:
            return None
        holder = state.holders[0]
        key = holder.key

        # Energy properties need a separate API; skip them in v1.
        if holder.tag == "energy":
            return None

        if key == "temperature_unit":
            return "unit"
        if key == "notification":
            return "notification"
        if key == "door_state":
            return "door"

        writable = bool(holder.profile.get(PROPERTY_WRITABLE))
        if key == "power" and writable:
            return "switch"
        # Only operation modes whose enum actually supports POWER_ON/POWER_OFF
        # can act as on/off switches (HA restricts these to a device whitelist).
        if key.endswith("_operation_mode") and writable:
            opts = [str(o).lower() for o in (holder.options or [])]
            if "power_on" in opts and "power_off" in opts:
                return "switch"

        if not holder.profile.get(PROPERTY_READABLE):
            return None

        numeric = holder.data_type in ("number", "range")
        if "temperature" in key and not key.endswith("_mode") and numeric:
            return "temp"
        if key in ("humidity", "current_humidity") and numeric:
            return "humidity"
        return "text"

    def _format_value(self, kind, state):
        if kind == "switch":
            on = bool(state.is_on)
            return (1 if on else 0, "On" if on else "Off")
        if state.value is None:
            return None
        if kind == "door":
            is_open = str(state.value).lower() in ("open", "opened", "on")
            return (1 if is_open else 0, "Open" if is_open else "Closed")
        value = state.value
        if isinstance(value, time):
            value = value.strftime("%H:%M")
        if kind == "temp":
            return (0, str(value))
        if kind == "humidity":
            return (int(value), get_humidity_status(value))
        return (0, str(value))

    def _create_devices(self):
        for uid in sorted(self.bridges):
            if self.stop_event.is_set():
                break
            bridge = self.bridges[uid]
            for idx in sorted(bridge.state_map):
                state = bridge.state_map[idx]
                kind = self._classify(state)
                if kind is None:
                    continue

                unit = self.next_unit
                self.next_unit += 1
                key = self._property_key(state) or idx
                name = f"{self._device_name(bridge)} {key}"[:100]

                if kind == "switch":
                    dev = Domoticz.Device(
                        Name=name, Unit=unit, Type=244, Subtype=73, Switchtype=0, Used=1
                    )
                elif kind == "door":
                    dev = Domoticz.Device(
                        Name=name, Unit=unit, Type=244, Subtype=73, Switchtype=11, Used=1
                    )
                elif kind in ("unit", "notification"):
                    dev = Domoticz.Device(
                        Name=name, Unit=unit, Type=243, Subtype=19, Used=1
                    )
                elif kind == "temp":
                    dev = Domoticz.Device(
                        Name=name, Unit=unit, Type=80, Subtype=5, Used=1
                    )
                elif kind == "humidity":
                    dev = Domoticz.Device(
                        Name=name, Unit=unit, Type=81, Subtype=1, Used=1
                    )
                else:
                    unit_label = "%" if key.endswith("_percent") else ""
                    dev = Domoticz.Device(
                        Name=name,
                        Unit=unit,
                        Type=243,
                        Subtype=0,
                        Options={"Custom": f"0;{unit_label}"},
                        Used=1,
                    )
                dev.Create()

                self.units[unit] = {"uid": uid, "idx": idx, "kind": kind}
                if kind == "switch":
                    self.switch_units[unit] = {"uid": uid, "idx": idx}

                formatted = self._format_value(kind, state)
                if formatted is not None:
                    try:
                        Devices[unit].Update(
                            nValue=formatted[0], sValue=str(formatted[1])
                        )
                        self.last_values[unit] = formatted
                    except Exception as exc:
                        Domoticz.Debug(
                            f"LG ThinQ: initial update for unit {unit} deferred: {exc}"
                        )

        Domoticz.Log(f"LG ThinQ: created {len(self.units)} Domoticz devices")

    def _push_bridge_updates(self, uid):
        bridge = self.bridges.get(uid)
        if bridge is None:
            return
        for unit, info in self.units.items():
            if info["uid"] != uid:
                continue
            state = bridge.state_map.get(info["idx"])
            if state is None:
                continue
            formatted = self._format_value(info["kind"], state)
            if formatted is None:
                continue
            if self.last_values.get(unit) == formatted:
                continue
            try:
                Devices[unit].Update(nValue=formatted[0], sValue=str(formatted[1]))
                self.last_values[unit] = formatted
            except Exception as exc:
                Domoticz.Error(f"LG ThinQ: update failed for unit {unit}: {exc}")

    # ── User control from Domoticz UI ──────────────────────────────────────

    def onCommand(self, Device_id, Command):
        info = self.switch_units.get(Device_id)
        if info is None or self.loop is None or not self.loop.is_running():
            return
        bridge = self.bridges.get(info["uid"])
        if bridge is None:
            return
        try:
            asyncio.run_coroutine_threadsafe(
                self._async_control(bridge, info["idx"], Command), self.loop
            )
        except RuntimeError as exc:
            Domoticz.Error(f"LG ThinQ: command rejected: {exc}")

    async def _async_control(self, bridge, idx, command):
        try:
            if command == "On":
                await bridge.async_turn_on(idx)
            elif command == "Off":
                await bridge.async_turn_off(idx)
            else:
                return
            # Refresh so the switch reflects the device even if push is slow.
            try:
                await bridge.fetch_data()
            except (NotConnectedDeviceError, ThinQAPIException):
                pass
            self._push_bridge_updates(self._uid_of(bridge))
        except ThinQAPIException as exc:
            Domoticz.Error(f"LG ThinQ: control '{command}' failed: {exc}")

    def _uid_of(self, bridge):
        return (
            f"{bridge.device.device_id}_{bridge.sub_id}"
            if bridge.sub_id
            else bridge.device.device_id
        )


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


def onCommand(Device_id, Command):
    plugin.onCommand(Device_id, Command)
