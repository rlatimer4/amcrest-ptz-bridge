#!/usr/bin/env python3
"""Small ONVIF PT facade for Amcrest SmartHome cameras using Dahua DVRIP."""

from __future__ import annotations

import base64
import binascii
import datetime
import hashlib
import hmac
import ipaddress
import logging
import math
import os
import re
import signal
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable
from urllib.parse import urlparse
from xml.etree import ElementTree as ET

import yaml

from dvrip import DVRIPClient


LOG = logging.getLogger("amcrest-ptz-bridge")

SOAP_ENV = "http://www.w3.org/2003/05/soap-envelope"
TDS = "http://www.onvif.org/ver10/device/wsdl"
TRT = "http://www.onvif.org/ver10/media/wsdl"
TPTZ = "http://www.onvif.org/ver20/ptz/wsdl"
TT = "http://www.onvif.org/ver10/schema"
TER = "http://www.onvif.org/ver10/error"

MAX_SOAP_BODY_BYTES = 64 * 1024
VELOCITY_SPACE_URI = "http://www.onvif.org/ver10/tptz/PanTiltSpaces/VelocityGenericSpace"

_ISO_DURATION_RE = re.compile(
    r"^PT(?:(?P<hours>\d+(?:\.\d+)?)H)?(?:(?P<minutes>\d+(?:\.\d+)?)M)?(?:(?P<seconds>\d+(?:\.\d+)?)S)?$",
    re.IGNORECASE,
)
_DNS_LABEL_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")

for prefix, uri in {
    "s": SOAP_ENV,
    "tds": TDS,
    "trt": TRT,
    "tptz": TPTZ,
    "tt": TT,
    "ter": TER,
}.items():
    ET.register_namespace(prefix, uri)


class UnsupportedRPCError(Exception):
    """Raised when the camera firmware reports an unsupported DVRIP RPC method."""


class BadRequestError(ValueError):
    """Raised on malformed HTTP or SOAP/ONVIF request payloads."""


class PayloadTooLargeError(ValueError):
    """Raised when a SOAP request exceeds MAX_SOAP_BODY_BYTES."""


class UnauthorizedError(PermissionError):
    """Raised when ONVIF authentication is enabled and credentials fail."""


class ActionNotSupportedError(NotImplementedError):
    """Raised for unsupported ONVIF SOAP actions."""


def q(namespace: str, name: str) -> str:
    return f"{{{namespace}}}{name}"


def local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def find_local(element: ET.Element, name: str) -> ET.Element | None:
    for node in element.iter():
        if local_name(node.tag) == name:
            return node
    return None


def envelope(response_namespace: str, response_name: str) -> tuple[ET.Element, ET.Element]:
    root = ET.Element(q(SOAP_ENV, "Envelope"))
    body = ET.SubElement(root, q(SOAP_ENV, "Body"))
    response = ET.SubElement(body, q(response_namespace, response_name))
    return root, response


def child(
    parent: ET.Element,
    namespace: str,
    name: str,
    text: object | None = None,
    **attrs: object,
) -> ET.Element:
    element = ET.SubElement(
        parent, q(namespace, name), {key: str(value) for key, value in attrs.items()}
    )
    if text is not None:
        element.text = str(text)
    return element


def soap_bytes(root: ET.Element) -> bytes:
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)


def parse_bool(value: object, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, int) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        normalized = value.strip().lower()
        if not normalized:
            return default
        if normalized in {"1", "true", "yes", "on"}:
            return True
        if normalized in {"0", "false", "no", "off"}:
            return False
    raise ValueError(f"invalid boolean value: {value!r}")


def parse_iso_duration(value: str | None) -> float | None:
    if not value:
        return None
    match = _ISO_DURATION_RE.fullmatch(value.strip())
    if not match:
        return None
    if not any(match.group(part) is not None for part in ("hours", "minutes", "seconds")):
        return None
    hours = float(match.group("hours") or 0.0)
    minutes = float(match.group("minutes") or 0.0)
    seconds = float(match.group("seconds") or 0.0)
    total = (hours * 3600.0) + (minutes * 60.0) + seconds
    if not math.isfinite(total) or total <= 0:
        return None
    return total


def direction_from_velocity(x: float, y: float) -> str | None:
    deadzone = 0.05
    horizontal = "Right" if x > deadzone else "Left" if x < -deadzone else ""
    vertical = "Up" if y > deadzone else "Down" if y < -deadzone else ""
    return f"{horizontal}{vertical}" or None


def _valid_port_str(port_str: str) -> bool:
    if not port_str.isdigit():
        return False
    port = int(port_str)
    return 1 <= port <= 65535


def _valid_hostname(name: str) -> bool:
    if not name or len(name) > 253:
        return False
    try:
        ipaddress.IPv4Address(name)
        return True
    except ValueError:
        pass
    labels = name.rstrip(".").split(".")
    return bool(labels) and all(_DNS_LABEL_RE.fullmatch(label) for label in labels)


def external_base_url(host_header: str | None, fallback: str) -> str:
    """Validate and use the request Host header so ONVIF works behind Docker port mapping."""
    if not host_header:
        return fallback
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in host_header):
        return fallback
    host = host_header.strip()
    if not host:
        return fallback
    if any(ch.isspace() for ch in host):
        return fallback
    if any(ch in host for ch in ("/", "\\", "@", "?", "#")):
        return fallback

    if host.startswith("["):
        closing = host.find("]")
        if closing <= 1:
            return fallback
        ipv6_part = host[1:closing]
        try:
            ipaddress.IPv6Address(ipv6_part)
        except ValueError:
            return fallback
        rest = host[closing + 1 :]
        if rest:
            if not rest.startswith(":") or not _valid_port_str(rest[1:]):
                return fallback
        return f"http://{host}"

    if ":" in host:
        if host.count(":") != 1:
            return fallback
        name_part, port_part = host.split(":", 1)
        if not _valid_port_str(port_part) or not _valid_hostname(name_part):
            return fallback
        return f"http://{host}"

    if _valid_hostname(host):
        return f"http://{host}"
    return fallback


def resolve_secret(
    mapping: dict[str, Any],
    *,
    value_key: str,
    file_key: str,
    env_key: str,
    required: bool,
    label: str,
    environ: dict[str, str] | None = None,
) -> str | None:
    """Resolve a secret from file -> direct value -> env var reference."""
    env = os.environ if environ is None else environ

    raw_file = mapping.get(file_key)
    file_path = str(raw_file).strip() if raw_file is not None else ""
    if file_path:
        try:
            with open(file_path, encoding="utf-8") as handle:
                secret = handle.read().rstrip("\r\n")
        except OSError as exc:
            raise ValueError(f"{label}: unable to read {file_key} ({file_path}): {exc}") from exc
        if not secret:
            raise ValueError(f"{label}: {file_key} ({file_path}) is empty")
        return secret

    direct = mapping.get(value_key)
    if direct is not None:
        secret = str(direct)
        if secret != "":
            return secret

    raw_env = mapping.get(env_key) if env_key else None
    env_name = str(raw_env).strip() if raw_env is not None else ""
    if env_name:
        secret = env.get(env_name)
        if secret is None or secret == "":
            raise ValueError(f"{label}: environment variable {env_name} is not set")
        return secret

    if required:
        raise ValueError(f"{label} is not configured")
    return None


def _parse_int_field(value: object, name: str, *, minimum: int, maximum: int | None = None) -> int:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be an integer")
    try:
        parsed = int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if parsed < minimum or (maximum is not None and parsed > maximum):
        bounds = f">= {minimum}" if maximum is None else f"between {minimum} and {maximum}"
        raise ValueError(f"{name} must be {bounds}")
    return parsed


def _parse_float_field(
    value: object, name: str, *, minimum: float, inclusive: bool = False
) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{name} must be a number")
    try:
        parsed = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be a number") from exc
    if not math.isfinite(parsed):
        raise ValueError(f"{name} must be finite")
    if inclusive:
        if parsed < minimum:
            raise ValueError(f"{name} must be >= {minimum}")
    elif parsed <= minimum:
        raise ValueError(f"{name} must be > {minimum}")
    return parsed


class DVRIPController:
    """Thread-safe persistent DVRIP connection with keepalive, reconnect, and stop fail-safe."""

    def __init__(
        self,
        camera: dict[str, Any],
        *,
        client_factory: Callable[..., Any] = DVRIPClient,
    ):
        self.name = str(camera["name"])
        self.host = str(camera["host"])
        self.port = int(camera.get("dvrip_port", 37777))
        self.username = str(camera["username"])
        password = resolve_secret(
            camera,
            value_key="password",
            file_key="password_file",
            env_key="password_env",
            required=True,
            label=f"{self.name}: camera password",
        )
        assert password is not None
        self.password = password
        self.channel = int(camera.get("channel", 0))
        self.max_move_seconds = float(camera.get("max_move_seconds", 1.25))
        self.rpc_timeout = float(camera.get("rpc_timeout", 5.0))
        self.keepalive_seconds = float(camera.get("keepalive_seconds", 25.0))
        self.invert_pan = parse_bool(camera.get("invert_pan", False))
        self.invert_tilt = parse_bool(camera.get("invert_tilt", False))
        self.speed_mode = (str(camera.get("speed_mode", "axis")).strip().lower() or "axis")
        self._client_factory = client_factory

        self._lock = threading.RLock()
        self._client: Any | None = None
        self._object_id: int | None = None
        self._active_code: str | None = None
        self._last_code: str | None = None
        self._move_seq: int = 0
        self._timer: threading.Timer | None = None
        self._last_activity: float = 0.0
        self._stop_keepalive = threading.Event()
        self._keepalive_thread: threading.Thread | None = None
        self._presets_supported: bool | None = None
        self._status_supported: bool | None = None

    def _disconnect(self, graceful: bool = False) -> None:
        client, self._client = self._client, None
        object_id, self._object_id = self._object_id, None
        if client is None:
            return
        if graceful:
            if object_id is not None:
                try:
                    client.send_call("ptz.destroy", None, object_id=object_id, timeout=1.5)
                except Exception:
                    pass
            try:
                client.logout(timeout=2.0)
            except Exception:
                client.close()
        else:
            try:
                client.close()
            except Exception:
                pass

    def _ensure_keepalive_thread(self) -> None:
        if self.keepalive_seconds <= 0 or self._stop_keepalive.is_set():
            return
        if self._keepalive_thread is None or not self._keepalive_thread.is_alive():
            self._keepalive_thread = threading.Thread(
                target=self._keepalive_loop,
                daemon=True,
                name=f"{self.name}-keepalive",
            )
            self._keepalive_thread.start()

    def _keepalive_loop(self) -> None:
        while not self._stop_keepalive.wait(self.keepalive_seconds):
            with self._lock:
                if self._stop_keepalive.is_set():
                    break
                client = self._client
                if client is None or not getattr(client, "connected", True):
                    continue
                if (time.monotonic() - self._last_activity) < (self.keepalive_seconds * 0.8):
                    continue
                try:
                    ok = client.keep_alive(
                        timeout_seconds=max(60, int(self.keepalive_seconds * 2.5)),
                        timeout=self.rpc_timeout,
                    )
                    if not ok:
                        raise ConnectionError("global.keepAlive returned false")
                    self._last_activity = time.monotonic()
                except Exception as exc:
                    LOG.warning(
                        "%s DVRIP keepalive failed (%s); closing stale session",
                        self.name,
                        exc,
                    )
                    self._disconnect(graceful=False)

    def _connect(self) -> None:
        if (
            self._client is not None
            and self._object_id is not None
            and getattr(self._client, "connected", True)
        ):
            return
        client = self._client_factory(self.host, self.port, timeout=self.rpc_timeout)
        try:
            client.connect(self.username, self.password)
            factory = client.send_call(
                "ptz.factory.instance",
                {"channel": self.channel},
            )
            result = factory.get("result") if isinstance(factory, dict) else None
            if not isinstance(result, int) or isinstance(result, bool):
                try:
                    client.logout(timeout=1.5)
                finally:
                    raise ConnectionError(f"{self.name}: PTZ factory unavailable: {factory!r}")
            self._client = client
            self._object_id = result
            self._last_activity = time.monotonic()
            self._ensure_keepalive_thread()
            LOG.info("%s connected locally over DVRIP to %s:%s", self.name, self.host, self.port)
        except Exception:
            try:
                client.close()
            except Exception:
                pass
            raise

    @staticmethod
    def _is_unsupported_error(response: dict[str, Any]) -> bool:
        error = response.get("error")
        if not isinstance(error, dict):
            return False
        code = error.get("code")
        message = str(error.get("message", "")).lower()
        return (
            code == 268894209
            or "not found" in message
            or "not exist" in message
            or "not support" in message
            or "unknown method" in message
        )

    def _rpc_raw(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        require_result_true: bool = True,
    ) -> dict[str, Any]:
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                self._connect()
                assert self._client is not None
                response = self._client.send_call(
                    method,
                    params,
                    object_id=self._object_id,
                )
                self._last_activity = time.monotonic()
                if not isinstance(response, dict):
                    raise ConnectionError(f"RPC {method} failed: {response!r}")
                if self._is_unsupported_error(response):
                    raise UnsupportedRPCError(f"RPC {method} unsupported: {response!r}")
                if require_result_true:
                    if response.get("result") is not True:
                        raise ConnectionError(f"RPC {method} failed: {response!r}")
                else:
                    if response.get("result") is False or response.get("error"):
                        raise ConnectionError(f"RPC {method} failed: {response!r}")
                return response
            except UnsupportedRPCError:
                raise
            except Exception as exc:
                last_error = exc
                self._disconnect(graceful=False)
                if attempt == 0:
                    LOG.warning("%s reconnecting after %s", self.name, exc)
        raise ConnectionError(str(last_error))

    def _rpc(self, method: str, params: dict[str, Any] | None = None) -> None:
        self._rpc_raw(method, params, require_result_true=True)

    @staticmethod
    def _params(
        code: str,
        speed: int,
        channel: int,
        *,
        tilt_speed: int | None = None,
        speed_mode: str = "axis",
    ) -> dict[str, Any]:
        pan_spd = speed
        tilt_spd = speed if tilt_speed is None else tilt_speed
        has_pan = "Left" in code or "Right" in code
        has_tilt = "Up" in code or "Down" in code
        if speed_mode == "standard":
            if has_pan and has_tilt:
                arg1, arg2 = tilt_spd, pan_spd
            elif has_pan:
                arg1, arg2 = 0, pan_spd
            elif has_tilt:
                arg1, arg2 = 0, tilt_spd
            else:
                arg1, arg2 = 0, 0
        else:
            arg1 = pan_spd if has_pan else 0
            arg2 = tilt_spd if has_tilt else 0
        return {
            "channel": channel,
            "code": code,
            "arg1": arg1,
            "arg2": arg2,
            "arg3": 0,
        }

    def move(self, x: float, y: float, timeout_seconds: float | None = None) -> None:
        if self.invert_pan:
            x = -x
        if self.invert_tilt:
            y = -y
        code = direction_from_velocity(x, y)
        if code is None:
            self.stop(force=True)
            return
        pan_speed = max(1, min(8, round(abs(x) * 8)))
        tilt_speed = max(1, min(8, round(abs(y) * 8)))
        effective_timeout = self.max_move_seconds
        if timeout_seconds is not None and math.isfinite(timeout_seconds):
            effective_timeout = max(0.1, min(self.max_move_seconds, timeout_seconds))

        with self._lock:
            if self._active_code:
                self._stop_locked()
            self._move_seq += 1
            seq = self._move_seq
            self._last_code = code
            self._rpc(
                "ptz.start",
                self._params(
                    code,
                    pan_speed,
                    self.channel,
                    tilt_speed=tilt_speed,
                    speed_mode=self.speed_mode,
                ),
            )
            self._active_code = code
            self._timer = threading.Timer(
                effective_timeout,
                self._stop_if_current,
                args=(seq,),
            )
            self._timer.daemon = True
            self._timer.start()
            LOG.info(
                "%s move %s speed=(%s,%s) timeout=%.2fs",
                self.name,
                code,
                pan_speed,
                tilt_speed,
                effective_timeout,
            )

    def _stop_if_current(self, seq: int) -> None:
        with self._lock:
            if self._move_seq != seq:
                return
            try:
                self._stop_locked()
            except Exception as exc:
                LOG.warning("%s fail-safe stop failed: %s", self.name, exc)

    def _stop_locked(self, force: bool = False) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        code = self._active_code if not force else (self._active_code or self._last_code)
        if code is None:
            return
        try:
            self._rpc(
                "ptz.stop",
                self._params(
                    code,
                    1,
                    self.channel,
                    tilt_speed=1,
                    speed_mode=self.speed_mode,
                ),
            )
            LOG.info("%s stopped", self.name)
        finally:
            self._active_code = None
            self._last_code = None

    def stop(self, force: bool = False) -> None:
        with self._lock:
            self._stop_locked(force=force)

    def get_presets(self) -> list[dict[str, str]]:
        with self._lock:
            if self._presets_supported is False:
                return []
            try:
                response = self._rpc_raw("ptz.getPresets", None, require_result_true=True)
            except UnsupportedRPCError:
                self._presets_supported = False
                return []
            except ConnectionError as exc:
                LOG.warning("%s failed to fetch presets: %s", self.name, exc)
                return []
            self._presets_supported = True
            raw_list = (response.get("params") or {}).get("presets") or []
            presets: list[dict[str, str]] = []
            for item in raw_list:
                if not isinstance(item, dict):
                    continue
                index = item.get("Index")
                if index is None:
                    continue
                try:
                    idx = int(index)
                except (TypeError, ValueError):
                    continue
                if idx < 1:
                    continue
                name = str(item.get("Name") or f"Preset {idx}").strip() or f"Preset {idx}"
                presets.append({"token": str(idx), "name": name})
            return presets

    def goto_preset(self, token: str) -> None:
        idx = _parse_int_field(token.strip(), "PresetToken", minimum=1)
        with self._lock:
            self._move_seq += 1
            if self._active_code:
                self._stop_locked()
            elif self._timer is not None:
                self._timer.cancel()
                self._timer = None
            try:
                self._rpc("ptz.gotoPreset", {"index": idx})
            except (UnsupportedRPCError, ConnectionError):
                self._rpc(
                    "ptz.start",
                    {
                        "channel": self.channel,
                        "code": "GotoPreset",
                        "arg1": idx,
                        "arg2": 0,
                        "arg3": 0,
                    },
                )
            LOG.info("%s goto preset %s", self.name, idx)

    def set_preset(self, token: str | None, name: str | None) -> str:
        with self._lock:
            cleaned = token.strip() if token else ""
            if cleaned:
                idx = _parse_int_field(cleaned, "PresetToken", minimum=1)
            else:
                existing = {int(item["token"]) for item in self.get_presets()}
                idx = 1
                while idx in existing:
                    idx += 1
            preset_name = (name or "").strip() or f"Preset {idx}"
            try:
                self._rpc("ptz.setPreset", {"index": idx, "name": preset_name})
            except UnsupportedRPCError:
                self._rpc(
                    "ptz.start",
                    {
                        "channel": self.channel,
                        "code": "SetPreset",
                        "arg1": idx,
                        "arg2": 0,
                        "arg3": 0,
                    },
                )
            LOG.info("%s set preset %s (%s)", self.name, idx, preset_name)
            return str(idx)

    def remove_preset(self, token: str) -> None:
        idx = _parse_int_field(token.strip(), "PresetToken", minimum=1)
        with self._lock:
            try:
                self._rpc("ptz.removePreset", {"index": idx})
            except UnsupportedRPCError:
                self._rpc(
                    "ptz.start",
                    {
                        "channel": self.channel,
                        "code": "ClearPreset",
                        "arg1": idx,
                        "arg2": 0,
                        "arg3": 0,
                    },
                )
            LOG.info("%s removed preset %s", self.name, idx)

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            fallback: dict[str, Any] = {
                "x": 0.0,
                "y": 0.0,
                "move_status": "MOVING" if self._active_code else "IDLE",
            }
            if self._status_supported is False or self._client is None:
                return fallback
            try:
                response = self._rpc_raw("ptz.getStatus", None, require_result_true=True)
            except UnsupportedRPCError:
                self._status_supported = False
                return fallback
            except ConnectionError as exc:
                LOG.debug("%s failed to query ptz.getStatus: %s", self.name, exc)
                return fallback
            self._status_supported = True
            status = (response.get("params") or {}).get("status") or {}
            if not isinstance(status, dict):
                return fallback

            x = 0.0
            y = 0.0
            pos = status.get("Postion") or status.get("Position")
            if isinstance(pos, list):
                if len(pos) > 0:
                    x = float(pos[0])
                if len(pos) > 1:
                    y = float(pos[1])
            elif isinstance(status.get("PTZStatus"), dict):
                ptz_st = status["PTZStatus"]
                x = float(ptz_st.get("Pan", 0.0))
                y = float(ptz_st.get("Tilt", 0.0))
                moving = bool(ptz_st.get("Moving", self._active_code is not None))
                return {"x": x, "y": y, "move_status": "MOVING" if moving else "IDLE"}

            raw_move = str(
                status.get("MoveStatus") or status.get("PanTiltStatus") or ""
            ).strip().upper()
            if raw_move == "MOVING" or self._active_code is not None:
                move_status = "MOVING"
            else:
                move_status = "IDLE"
            return {"x": x, "y": y, "move_status": move_status}

    def close(self) -> None:
        self._stop_keepalive.set()
        with self._lock:
            try:
                self._stop_locked()
            except Exception as exc:
                LOG.warning("%s error stopping during close: %s", self.name, exc)
            finally:
                self._disconnect(graceful=True)
        thread = self._keepalive_thread
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=1.0)


class CameraServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address: tuple[str, int],
        camera: dict[str, Any],
        global_config: dict[str, Any],
        *,
        controller: DVRIPController | None = None,
    ):
        self.address_family = self._resolve_address_family(address[0])
        self.camera = camera
        self.controller = controller if controller is not None else DVRIPController(camera)
        self.advertise_host = str(camera.get("advertise_host", global_config["advertise_host"]))
        self.encoding = str(camera.get("encoding", "H265")).strip().upper() or "H265"
        self.onvif_username = (
            str(camera.get("onvif_username")).strip()
            if camera.get("onvif_username") is not None
            else ""
        )
        self.onvif_password = resolve_secret(
            camera,
            value_key="onvif_password",
            file_key="onvif_password_file",
            env_key="onvif_password_env",
            required=False,
            label=f"{camera['name']}: onvif_password",
        )
        self.allowed_clients = [
            ipaddress.ip_network(value, strict=False)
            for value in camera.get("allowed_clients", global_config.get("allowed_clients", []))
        ]
        super().__init__(address, ONVIFHandler)

    @staticmethod
    def _resolve_address_family(bind_host: str) -> socket.AddressFamily:
        if not bind_host:
            return socket.AF_INET
        try:
            addr = ipaddress.ip_address(bind_host)
            return socket.AF_INET6 if addr.version == 6 else socket.AF_INET
        except ValueError:
            return socket.AF_INET6 if ":" in bind_host else socket.AF_INET

    def client_allowed(self, value: str) -> bool:
        address = ipaddress.ip_address(value)
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        if address.is_loopback or not self.allowed_clients:
            return True
        return any(address in network for network in self.allowed_clients)

    @property
    def base_url(self) -> str:
        host = self.advertise_host
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"http://{host}:{self.server_port}"


class ONVIFHandler(BaseHTTPRequestHandler):
    server: CameraServer
    protocol_version = "HTTP/1.1"
    timeout = 10

    def log_message(self, fmt: str, *args: object) -> None:
        LOG.debug("%s %s", self.client_address[0], fmt % args)

    def _send(
        self,
        status: int,
        payload: bytes,
        content_type: str = "application/soap+xml; charset=utf-8",
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        if extra_headers:
            for key, value in extra_headers.items():
                self.send_header(key, value)
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def _send_fault(
        self,
        status: int,
        code_value: str,
        reason_text: str,
        *,
        subcode: str | None = None,
        extra_headers: dict[str, str] | None = None,
    ) -> None:
        fault, body = envelope(SOAP_ENV, "Fault")
        code = child(body, SOAP_ENV, "Code")
        child(code, SOAP_ENV, "Value", code_value)
        if subcode is not None:
            sub = child(code, SOAP_ENV, "Subcode")
            child(sub, SOAP_ENV, "Value", subcode)
        reason = child(body, SOAP_ENV, "Reason")
        child(reason, SOAP_ENV, "Text", reason_text, **{"xml:lang": "en"})
        self._send(status, soap_bytes(fault), extra_headers=extra_headers)

    def _read_exact(self, size: int) -> bytes:
        chunks: list[bytes] = []
        remaining = size
        while remaining > 0:
            chunk = self.rfile.read(remaining)
            if not chunk:
                raise BadRequestError("incomplete request body")
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def _read_chunked_body(self) -> bytes:
        chunks: list[bytes] = []
        total = 0
        while True:
            line = self.rfile.readline(128)
            if not line or not line.endswith(b"\n"):
                raise BadRequestError("invalid chunked header")
            size_part = line.split(b";", 1)[0].strip()
            try:
                chunk_size = int(size_part, 16)
            except ValueError as exc:
                raise BadRequestError("invalid chunk size") from exc
            if chunk_size < 0:
                raise BadRequestError("negative chunk size")
            if chunk_size == 0:
                while True:
                    trailer = self.rfile.readline(256)
                    if trailer in (b"\r\n", b"\n", b""):
                        break
                break
            total += chunk_size
            if total > MAX_SOAP_BODY_BYTES:
                raise PayloadTooLargeError("SOAP request body exceeds maximum size")
            chunks.append(self._read_exact(chunk_size))
            ending = self.rfile.readline(4)
            if ending not in (b"\r\n", b"\n"):
                raise BadRequestError("invalid chunk terminator")
        return b"".join(chunks)

    def _read_body(self) -> bytes:
        if self.headers.get("Expect", "").strip().lower() == "100-continue":
            self.send_response_only(100, "Continue")
            self.end_headers()

        transfer_encoding = self.headers.get("Transfer-Encoding", "").strip().lower()
        if "chunked" in transfer_encoding:
            return self._read_chunked_body()

        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            return b""
        try:
            length = int(raw_length.strip())
        except ValueError as exc:
            raise BadRequestError("invalid Content-Length header") from exc
        if length < 0:
            raise BadRequestError("negative Content-Length header")
        if length > MAX_SOAP_BODY_BYTES:
            raise PayloadTooLargeError("SOAP request body exceeds maximum size")
        return self._read_exact(length)

    def _verify_auth(self, root: ET.Element, action: str) -> None:
        expected_user = self.server.onvif_username
        expected_pwd = self.server.onvif_password
        if not expected_user and expected_pwd is None:
            return
        if action == "GetSystemDateAndTime":
            return
        if not expected_user or expected_pwd is None:
            raise UnauthorizedError("ONVIF authentication misconfigured")

        auth_header = self.headers.get("Authorization", "").strip()
        if auth_header.lower().startswith("basic "):
            encoded = auth_header[6:].strip()
            try:
                decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
            except (binascii.Error, UnicodeDecodeError):
                decoded = ""
            if ":" in decoded:
                user, pwd = decoded.split(":", 1)
                if hmac.compare_digest(user, expected_user) and hmac.compare_digest(
                    pwd, expected_pwd
                ):
                    return

        header = find_local(root, "Header")
        token = find_local(header, "UsernameToken") if header is not None else None
        if token is not None:
            user_node = find_local(token, "Username")
            pwd_node = find_local(token, "Password")
            if user_node is not None and pwd_node is not None:
                user_text = (user_node.text or "").strip()
                pwd_text = pwd_node.text or ""
                if hmac.compare_digest(user_text, expected_user):
                    pwd_type = pwd_node.get("Type", "")
                    if "PasswordDigest" in pwd_type:
                        nonce_node = find_local(token, "Nonce")
                        created_node = find_local(token, "Created")
                        nonce_text = (nonce_node.text or "").strip() if nonce_node is not None else ""
                        created_text = (
                            (created_node.text or "").strip() if created_node is not None else ""
                        )
                        if nonce_text and created_text:
                            try:
                                created_dt = datetime.datetime.fromisoformat(
                                    created_text.replace("Z", "+00:00")
                                )
                                if created_dt.tzinfo is None:
                                    created_dt = created_dt.replace(tzinfo=datetime.timezone.utc)
                                skew = abs(
                                    (
                                        datetime.datetime.now(datetime.timezone.utc) - created_dt
                                    ).total_seconds()
                                )
                                nonce_bytes = base64.b64decode(nonce_text, validate=True)
                            except (ValueError, binascii.Error):
                                skew = 9999.0
                                nonce_bytes = b""
                            if skew <= 300.0 and nonce_bytes:
                                expected_digest = base64.b64encode(
                                    hashlib.sha1(
                                        nonce_bytes
                                        + created_text.encode("utf-8")
                                        + expected_pwd.encode("utf-8")
                                    ).digest()
                                ).decode("ascii")
                                if hmac.compare_digest(pwd_text.strip(), expected_digest):
                                    return
                    else:
                        if hmac.compare_digest(pwd_text, expected_pwd):
                            return

        raise UnauthorizedError("ONVIF authentication required")

    def do_GET(self) -> None:
        if not self.server.client_allowed(self.client_address[0]):
            self._send(403, b"forbidden", "text/plain")
            return
        if urlparse(self.path).path == "/health":
            self._send(200, b"ok\n", "text/plain")
        else:
            self._send(404, b"not found\n", "text/plain")

    def do_POST(self) -> None:
        if not self.server.client_allowed(self.client_address[0]):
            self._send(403, b"forbidden", "text/plain")
            return
        try:
            raw_body = self._read_body()
            lower_body = raw_body.lower()
            if b"<!doctype" in lower_body or b"<!entity" in lower_body:
                raise BadRequestError("XML DTD and entity declarations are not allowed")
            root = ET.fromstring(raw_body)
            body = root.find(q(SOAP_ENV, "Body"))
            if body is None or len(body) == 0:
                raise BadRequestError("missing SOAP body")
            request = body[0]
            action = local_name(request.tag)
            self._verify_auth(root, action)
            payload = self.dispatch(action, request)
            self._send(200, payload)
        except UnauthorizedError as exc:
            LOG.warning("%s unauthorized ONVIF request from %s", self.server.camera["name"], self.client_address[0])
            self._send_fault(
                401,
                "s:Sender",
                str(exc),
                subcode="ter:NotAuthorized",
                extra_headers={"WWW-Authenticate": 'Basic realm="ONVIF"'},
            )
        except PayloadTooLargeError as exc:
            LOG.warning("%s payload too large: %s", self.server.camera["name"], exc)
            self._send_fault(413, "s:Sender", str(exc))
        except ActionNotSupportedError as exc:
            LOG.debug("%s unsupported ONVIF action: %s", self.server.camera["name"], exc)
            self._send_fault(
                400,
                "s:Sender",
                f"Unsupported ONVIF action: {exc}",
                subcode="ter:ActionNotSupported",
            )
        except (BadRequestError, ET.ParseError, ValueError) as exc:
            LOG.warning("%s invalid ONVIF request: %s", self.server.camera["name"], exc)
            self._send_fault(400, "s:Sender", str(exc))
        except (ConnectionError, TimeoutError) as exc:
            LOG.error("%s camera communication error: %s", self.server.camera["name"], exc)
            self._send_fault(500, "s:Receiver", f"camera communication failed: {exc}")
        except Exception:
            LOG.exception("%s unexpected error handling ONVIF request", self.server.camera["name"])
            self._send_fault(500, "s:Receiver", "internal bridge error")

    def dispatch(self, action: str, request: ET.Element) -> bytes:
        handler = getattr(self, f"on_{action}", None)
        if handler is None:
            raise ActionNotSupportedError(action)
        return handler(request)

    @property
    def request_base_url(self) -> str:
        return external_base_url(self.headers.get("Host"), self.server.base_url)

    def on_GetCapabilities(self, _request: ET.Element) -> bytes:
        root, response = envelope(TDS, "GetCapabilitiesResponse")
        capabilities = child(response, TDS, "Capabilities")
        device = child(capabilities, TT, "Device")
        child(device, TT, "XAddr", f"{self.request_base_url}/onvif/device_service")
        media = child(capabilities, TT, "Media")
        child(media, TT, "XAddr", f"{self.request_base_url}/onvif/media_service")
        ptz = child(capabilities, TT, "PTZ")
        child(ptz, TT, "XAddr", f"{self.request_base_url}/onvif/ptz_service")
        return soap_bytes(root)

    def on_GetServices(self, _request: ET.Element) -> bytes:
        root, response = envelope(TDS, "GetServicesResponse")
        for namespace, path in ((TDS, "device_service"), (TRT, "media_service"), (TPTZ, "ptz_service")):
            service = child(response, TDS, "Service")
            child(service, TDS, "Namespace", namespace)
            child(service, TDS, "XAddr", f"{self.request_base_url}/onvif/{path}")
            version = child(service, TDS, "Version")
            child(version, TT, "Major", 2)
            child(version, TT, "Minor", 0)
        return soap_bytes(root)

    def on_GetDeviceInformation(self, _request: ET.Element) -> bytes:
        root, response = envelope(TDS, "GetDeviceInformationResponse")
        child(response, TDS, "Manufacturer", "Local Amcrest bridge")
        child(response, TDS, "Model", self.server.camera.get("model", "Amcrest SmartHome PTZ"))
        child(response, TDS, "FirmwareVersion", "DVRIP local control")
        child(response, TDS, "SerialNumber", self.server.camera["name"])
        child(response, TDS, "HardwareId", "amcrest-ptz-bridge")
        return soap_bytes(root)

    def on_GetSystemDateAndTime(self, _request: ET.Element) -> bytes:
        now = time.gmtime()
        root, response = envelope(TDS, "GetSystemDateAndTimeResponse")
        system = child(response, TDS, "SystemDateAndTime")
        child(system, TT, "DateTimeType", "NTP")
        child(system, TT, "DaylightSavings", "false")
        utc = child(system, TT, "UTCDateTime")
        tm = child(utc, TT, "Time")
        child(tm, TT, "Hour", now.tm_hour)
        child(tm, TT, "Minute", now.tm_min)
        child(tm, TT, "Second", now.tm_sec)
        date = child(utc, TT, "Date")
        child(date, TT, "Year", now.tm_year)
        child(date, TT, "Month", now.tm_mon)
        child(date, TT, "Day", now.tm_mday)
        return soap_bytes(root)

    def on_GetScopes(self, _request: ET.Element) -> bytes:
        root, response = envelope(TDS, "GetScopesResponse")
        for scope_item in (
            "onvif://www.onvif.org/type/ptz",
            "onvif://www.onvif.org/type/video_encoder",
            f"onvif://www.onvif.org/name/{self.server.camera['name']}",
        ):
            scope = child(response, TDS, "Scopes")
            child(scope, TT, "ScopeDef", "Fixed")
            child(scope, TT, "ScopeItem", scope_item)
        return soap_bytes(root)

    def on_GetProfiles(self, _request: ET.Element) -> bytes:
        encoding = self.server.encoding
        root, response = envelope(TRT, "GetProfilesResponse")
        profile = child(response, TRT, "Profiles", token="profile_1", fixed="true")
        child(profile, TT, "Name", self.server.camera["name"])
        source = child(profile, TT, "VideoSourceConfiguration", token="video_source_config_1")
        child(source, TT, "Name", "VideoSource")
        child(source, TT, "UseCount", 1)
        child(source, TT, "SourceToken", "video_source_1")
        child(source, TT, "Bounds", x=0, y=0, width=1920, height=1080)
        encoder = child(profile, TT, "VideoEncoderConfiguration", token="video_encoder_1")
        child(encoder, TT, "Name", f"{encoding} main")
        child(encoder, TT, "UseCount", 1)
        child(encoder, TT, "Encoding", encoding)
        resolution = child(encoder, TT, "Resolution")
        child(resolution, TT, "Width", 1920)
        child(resolution, TT, "Height", 1080)
        child(encoder, TT, "Quality", 5)
        rate = child(encoder, TT, "RateControl")
        child(rate, TT, "FrameRateLimit", 30)
        child(rate, TT, "EncodingInterval", 1)
        child(rate, TT, "BitrateLimit", 1024)
        ptz = child(profile, TT, "PTZConfiguration", token="ptz_config_1")
        child(ptz, TT, "Name", "PanTilt")
        child(ptz, TT, "UseCount", 1)
        child(ptz, TT, "NodeToken", "ptz_node_1")
        child(ptz, TT, "DefaultContinuousPanTiltVelocitySpace", VELOCITY_SPACE_URI)
        speed = child(ptz, TT, "DefaultPTZSpeed")
        child(speed, TT, "PanTilt", x=0.5, y=0.5, space=VELOCITY_SPACE_URI)
        child(ptz, TT, "DefaultPTZTimeout", "PT1S")
        return soap_bytes(root)

    def on_GetVideoSources(self, _request: ET.Element) -> bytes:
        root, response = envelope(TRT, "GetVideoSourcesResponse")
        source = child(response, TRT, "VideoSources", token="video_source_1")
        child(source, TT, "Framerate", 30)
        resolution = child(source, TT, "Resolution")
        child(resolution, TT, "Width", 1920)
        child(resolution, TT, "Height", 1080)
        return soap_bytes(root)

    def on_GetStreamUri(self, _request: ET.Element) -> bytes:
        root, response = envelope(TRT, "GetStreamUriResponse")
        uri = child(response, TRT, "MediaUri")
        rtsp = self.server.camera.get(
            "rtsp_uri",
            f"rtsp://{self.server.camera['host']}:554/cam/realmonitor?channel=1&subtype=0",
        )
        child(uri, TT, "Uri", rtsp)
        child(uri, TT, "InvalidAfterConnect", "false")
        child(uri, TT, "InvalidAfterReboot", "false")
        child(uri, TT, "Timeout", "PT60S")
        return soap_bytes(root)

    def on_GetServiceCapabilities(self, request: ET.Element) -> bytes:
        if TDS in request.tag:
            root, response = envelope(TDS, "GetServiceCapabilitiesResponse")
            child(response, TDS, "Capabilities")
            return soap_bytes(root)
        if TRT in request.tag:
            root, response = envelope(TRT, "GetServiceCapabilitiesResponse")
            child(response, TRT, "Capabilities")
            return soap_bytes(root)
        root, response = envelope(TPTZ, "GetServiceCapabilitiesResponse")
        child(
            response,
            TPTZ,
            "Capabilities",
            EFlip="false",
            Reverse="false",
            GetCompatibleConfigurations="true",
        )
        return soap_bytes(root)

    def _populate_ptz_node(self, node: ET.Element) -> None:
        child(node, TT, "Name", "PanTiltNode")
        spaces = child(node, TT, "SupportedPTZSpaces")
        velocity = child(spaces, TT, "ContinuousPanTiltVelocitySpace")
        child(velocity, TT, "URI", VELOCITY_SPACE_URI)
        xr = child(velocity, TT, "XRange")
        child(xr, TT, "Min", -1)
        child(xr, TT, "Max", 1)
        yr = child(velocity, TT, "YRange")
        child(yr, TT, "Min", -1)
        child(yr, TT, "Max", 1)
        child(node, TT, "MaximumNumberOfPresets", 255)
        child(node, TT, "HomeSupported", "false")

    def on_GetNodes(self, _request: ET.Element) -> bytes:
        root, response = envelope(TPTZ, "GetNodesResponse")
        node = child(response, TPTZ, "PTZNode", token="ptz_node_1")
        self._populate_ptz_node(node)
        return soap_bytes(root)

    def on_GetNode(self, _request: ET.Element) -> bytes:
        root, response = envelope(TPTZ, "GetNodeResponse")
        node = child(response, TPTZ, "PTZNode", token="ptz_node_1")
        self._populate_ptz_node(node)
        return soap_bytes(root)

    def on_GetConfigurations(self, _request: ET.Element) -> bytes:
        root, response = envelope(TPTZ, "GetConfigurationsResponse")
        config = child(response, TPTZ, "PTZConfiguration", token="ptz_config_1")
        child(config, TT, "Name", "PanTilt")
        child(config, TT, "UseCount", 1)
        child(config, TT, "NodeToken", "ptz_node_1")
        child(config, TT, "DefaultContinuousPanTiltVelocitySpace", VELOCITY_SPACE_URI)
        return soap_bytes(root)

    def on_GetConfigurationOptions(self, _request: ET.Element) -> bytes:
        root, response = envelope(TPTZ, "GetConfigurationOptionsResponse")
        spaces = child(response, TPTZ, "PTZConfigurationOptions")
        supported = child(spaces, TT, "Spaces")
        velocity = child(supported, TT, "ContinuousPanTiltVelocitySpace")
        child(velocity, TT, "URI", VELOCITY_SPACE_URI)
        xr = child(velocity, TT, "XRange")
        child(xr, TT, "Min", -1)
        child(xr, TT, "Max", 1)
        yr = child(velocity, TT, "YRange")
        child(yr, TT, "Min", -1)
        child(yr, TT, "Max", 1)
        max_timeout = max(0.1, self.server.controller.max_move_seconds)
        child(spaces, TT, "PTZTimeout", Min="PT0.1S", Max=f"PT{max_timeout:g}S")
        return soap_bytes(root)

    def on_GetPresets(self, _request: ET.Element) -> bytes:
        presets = self.server.controller.get_presets()
        root, response = envelope(TPTZ, "GetPresetsResponse")
        for preset in presets:
            item = child(response, TPTZ, "Preset", token=preset["token"])
            child(item, TT, "Name", preset["name"])
        return soap_bytes(root)

    def on_GotoPreset(self, request: ET.Element) -> bytes:
        token_node = find_local(request, "PresetToken")
        token = (token_node.text or "").strip() if token_node is not None else ""
        if not token:
            raise BadRequestError("missing PresetToken")
        self.server.controller.goto_preset(token)
        root, _response = envelope(TPTZ, "GotoPresetResponse")
        return soap_bytes(root)

    def on_SetPreset(self, request: ET.Element) -> bytes:
        token_node = find_local(request, "PresetToken")
        name_node = find_local(request, "PresetName")
        token_text = (token_node.text or "").strip() if token_node is not None else None
        name_text = (name_node.text or "").strip() if name_node is not None else None
        saved_token = self.server.controller.set_preset(token_text, name_text)
        root, response = envelope(TPTZ, "SetPresetResponse")
        child(response, TPTZ, "PresetToken", saved_token)
        return soap_bytes(root)

    def on_RemovePreset(self, request: ET.Element) -> bytes:
        token_node = find_local(request, "PresetToken")
        token = (token_node.text or "").strip() if token_node is not None else ""
        if not token:
            raise BadRequestError("missing PresetToken")
        self.server.controller.remove_preset(token)
        root, _response = envelope(TPTZ, "RemovePresetResponse")
        return soap_bytes(root)

    def on_GetStatus(self, _request: ET.Element) -> bytes:
        status_info = self.server.controller.get_status()
        root, response = envelope(TPTZ, "GetStatusResponse")
        status = child(response, TPTZ, "PTZStatus")
        position = child(status, TT, "Position")
        child(position, TT, "PanTilt", x=status_info["x"], y=status_info["y"])
        move = child(status, TT, "MoveStatus")
        child(move, TT, "PanTilt", status_info["move_status"])
        child(status, TT, "UtcTime", time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
        return soap_bytes(root)

    def on_ContinuousMove(self, request: ET.Element) -> bytes:
        pan_tilt = find_local(request, "PanTilt")
        try:
            x = float(pan_tilt.get("x", "0")) if pan_tilt is not None else 0.0
            y = float(pan_tilt.get("y", "0")) if pan_tilt is not None else 0.0
        except ValueError as exc:
            raise BadRequestError(f"invalid PanTilt velocity: {exc}") from exc
        if not math.isfinite(x) or not math.isfinite(y):
            raise BadRequestError("PanTilt velocity must be finite")
        timeout_node = find_local(request, "Timeout")
        timeout_seconds = parse_iso_duration(
            timeout_node.text if timeout_node is not None else None
        )
        self.server.controller.move(x, y, timeout_seconds=timeout_seconds)
        root, _response = envelope(TPTZ, "ContinuousMoveResponse")
        return soap_bytes(root)

    def on_Stop(self, request: ET.Element) -> bytes:
        pan_tilt = find_local(request, "PanTilt")
        if pan_tilt is not None and (pan_tilt.text or "").strip().lower() in {"false", "0"}:
            root, _response = envelope(TPTZ, "StopResponse")
            return soap_bytes(root)
        self.server.controller.stop(force=True)
        root, _response = envelope(TPTZ, "StopResponse")
        return soap_bytes(root)


def _validate_allowed_clients(raw: object, context: str) -> None:
    if raw is None:
        return
    if not isinstance(raw, list):
        raise ValueError(f"{context}.allowed_clients must be a list")
    for entry in raw:
        try:
            ipaddress.ip_network(str(entry), strict=False)
        except ValueError as exc:
            raise ValueError(f"{context}.allowed_clients contains invalid entry {entry!r}") from exc


def validate_config(config: object) -> dict[str, Any]:
    if not isinstance(config, dict) or not isinstance(config.get("cameras"), list) or not config["cameras"]:
        raise ValueError("config must contain at least one camera")
    advertise_host = config.get("advertise_host")
    if not isinstance(advertise_host, str) or not advertise_host.strip():
        raise ValueError("config.advertise_host is required")
    _validate_allowed_clients(config.get("allowed_clients"), "config")

    seen_ports: set[int] = set()
    for idx, camera in enumerate(config["cameras"]):
        if not isinstance(camera, dict):
            raise ValueError(f"camera[{idx}] must be a mapping")
        for required_str in ("name", "host", "username"):
            val = camera.get(required_str)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"camera[{idx}].{required_str} is required")
        cam_name = camera["name"].strip()

        listen_port = _parse_int_field(
            camera.get("listen_port"), f"{cam_name}.listen_port", minimum=1, maximum=65535
        )
        if listen_port in seen_ports:
            raise ValueError(f"duplicate listen_port {listen_port} for {cam_name}")
        seen_ports.add(listen_port)

        _parse_int_field(
            camera.get("dvrip_port", 37777), f"{cam_name}.dvrip_port", minimum=1, maximum=65535
        )
        _parse_int_field(camera.get("channel", 0), f"{cam_name}.channel", minimum=0)
        _parse_float_field(
            camera.get("max_move_seconds", 1.25), f"{cam_name}.max_move_seconds", minimum=0.0
        )
        _parse_float_field(
            camera.get("rpc_timeout", 5.0), f"{cam_name}.rpc_timeout", minimum=0.0
        )
        _parse_float_field(
            camera.get("keepalive_seconds", 25.0),
            f"{cam_name}.keepalive_seconds",
            minimum=0.0,
            inclusive=True,
        )
        parse_bool(camera.get("invert_pan", False))
        parse_bool(camera.get("invert_tilt", False))

        speed_mode = str(camera.get("speed_mode", "axis")).strip().lower() or "axis"
        if speed_mode not in {"axis", "standard"}:
            raise ValueError(f"{cam_name}.speed_mode must be 'axis' or 'standard'")

        encoding = str(camera.get("encoding", "H265")).strip().upper() or "H265"
        if encoding not in {"H264", "H265"}:
            raise ValueError(f"{cam_name}.encoding must be 'H264' or 'H265'")

        _validate_allowed_clients(camera.get("allowed_clients"), cam_name)

        resolve_secret(
            camera,
            value_key="password",
            file_key="password_file",
            env_key="password_env",
            required=True,
            label=f"{cam_name}: camera password",
        )

        onvif_user = str(camera.get("onvif_username") or "").strip()
        has_onvif_secret_cfg = any(
            camera.get(k) not in (None, "")
            for k in ("onvif_password", "onvif_password_file", "onvif_password_env")
        )
        if onvif_user or has_onvif_secret_cfg:
            if not onvif_user:
                raise ValueError(f"{cam_name}: onvif_username is required when ONVIF password is set")
            resolve_secret(
                camera,
                value_key="onvif_password",
                file_key="onvif_password_file",
                env_key="onvif_password_env",
                required=True,
                label=f"{cam_name}: ONVIF password",
            )

    return config


def load_yaml_config(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as handle:
        config = yaml.safe_load(handle)
    return validate_config(config)


def _required_env(environ: dict[str, str], name: str) -> str:
    value = environ.get(name, "").strip()
    if not value:
        raise ValueError(f"environment variable {name} is required")
    return value


def _password_from_env(environ: dict[str, str]) -> str:
    password_file = environ.get("CAMERA_PASSWORD_FILE", "").strip()
    if password_file:
        resolved = resolve_secret(
            {"password_file": password_file},
            value_key="password",
            file_key="password_file",
            env_key="",
            required=True,
            label="CAMERA_PASSWORD_FILE",
            environ=environ,
        )
        assert resolved is not None
        return resolved
    return _required_env(environ, "CAMERA_PASSWORD")


def config_from_env(environ: dict[str, str] | None = None) -> dict[str, Any]:
    environ = dict(os.environ if environ is None else environ)
    allowed = [
        item.strip()
        for item in environ.get("ALLOWED_CLIENTS", "").split(",")
        if item.strip()
    ]
    onvif_username = environ.get("ONVIF_USERNAME", "").strip()
    onvif_password_file = environ.get("ONVIF_PASSWORD_FILE", "").strip()
    onvif_password_raw = environ.get("ONVIF_PASSWORD", "")
    camera: dict[str, Any] = {
        "name": environ.get("CAMERA_NAME", "amcrest-camera").strip() or "amcrest-camera",
        "model": environ.get("CAMERA_MODEL", "Amcrest SmartHome PTZ").strip(),
        "listen_port": _parse_int_field(
            environ.get("LISTEN_PORT", "18880"), "LISTEN_PORT", minimum=1, maximum=65535
        ),
        "host": _required_env(environ, "CAMERA_HOST"),
        "dvrip_port": _parse_int_field(
            environ.get("CAMERA_PORT", "37777"), "CAMERA_PORT", minimum=1, maximum=65535
        ),
        "username": environ.get("CAMERA_USERNAME", "admin").strip() or "admin",
        "password": _password_from_env(environ),
        "channel": _parse_int_field(
            environ.get("CAMERA_CHANNEL", "0"), "CAMERA_CHANNEL", minimum=0
        ),
        "max_move_seconds": _parse_float_field(
            environ.get("MAX_MOVE_SECONDS", "1.25"), "MAX_MOVE_SECONDS", minimum=0.0
        ),
        "rpc_timeout": _parse_float_field(
            environ.get("RPC_TIMEOUT", "5.0"), "RPC_TIMEOUT", minimum=0.0
        ),
        "keepalive_seconds": _parse_float_field(
            environ.get("KEEPALIVE_SECONDS", "25.0"),
            "KEEPALIVE_SECONDS",
            minimum=0.0,
            inclusive=True,
        ),
        "invert_pan": parse_bool(environ.get("INVERT_PAN", "false")),
        "invert_tilt": parse_bool(environ.get("INVERT_TILT", "false")),
        "speed_mode": environ.get("SPEED_MODE", "axis").strip().lower() or "axis",
        "encoding": environ.get("VIDEO_ENCODING", "H265").strip().upper() or "H265",
    }
    if onvif_username:
        camera["onvif_username"] = onvif_username
    if onvif_password_file:
        camera["onvif_password_file"] = onvif_password_file
    elif onvif_password_raw:
        camera["onvif_password"] = onvif_password_raw

    config = {
        "bind": environ.get("BIND_ADDRESS", "0.0.0.0").strip() or "0.0.0.0",
        "advertise_host": environ.get("ADVERTISE_HOST", "127.0.0.1").strip() or "127.0.0.1",
        "allowed_clients": allowed,
        "cameras": [camera],
    }
    return validate_config(config)


def load_config(path: str | None = None) -> dict[str, Any]:
    return load_yaml_config(path) if path else config_from_env()


def main() -> int:
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    config = load_config(os.environ.get("BRIDGE_CONFIG"))
    bind = config.get("bind", "0.0.0.0")
    servers: list[CameraServer] = []
    threads: list[threading.Thread] = []
    stopping = threading.Event()
    exit_code = 0

    def handle_signal(_signum: int, _frame: object) -> None:
        stopping.set()

    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)

    try:
        for camera in config["cameras"]:
            server = CameraServer((bind, int(camera["listen_port"])), camera, config)
            thread = threading.Thread(target=server.serve_forever, daemon=True, name=camera["name"])
            thread.start()
            servers.append(server)
            threads.append(thread)
            LOG.info(
                "%s ONVIF facade listening on %s:%s (camera %s:%s)",
                camera["name"],
                bind,
                camera["listen_port"],
                camera["host"],
                camera.get("dvrip_port", 37777),
            )

        while not stopping.wait(1):
            if any(not thread.is_alive() for thread in threads):
                LOG.error("an ONVIF listener stopped unexpectedly")
                exit_code = 1
                break
    finally:
        for server in servers:
            try:
                server.shutdown()
            except Exception:
                LOG.exception("%s failed to shut down HTTP server", server.camera["name"])
            try:
                server.server_close()
            except Exception:
                LOG.exception("%s failed to close HTTP socket", server.camera["name"])
            try:
                server.controller.close()
            except Exception:
                LOG.exception("%s failed to close DVRIP controller", server.camera["name"])

    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
