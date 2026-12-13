import base64
import datetime
import hashlib
import http.client
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock
from xml.etree import ElementTree as ET

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bridge import (  # noqa: E402
    SOAP_ENV,
    TPTZ,
    CameraServer,
    DVRIPController,
    config_from_env,
    direction_from_velocity,
    external_base_url,
    load_yaml_config,
    parse_bool,
    parse_iso_duration,
    validate_config,
)


class DirectionTests(unittest.TestCase):
    def test_cardinal_directions(self):
        self.assertEqual(direction_from_velocity(1, 0), "Right")
        self.assertEqual(direction_from_velocity(-1, 0), "Left")
        self.assertEqual(direction_from_velocity(0, 1), "Up")
        self.assertEqual(direction_from_velocity(0, -1), "Down")

    def test_diagonal_and_deadzone(self):
        self.assertEqual(direction_from_velocity(0.5, 0.5), "RightUp")
        self.assertEqual(direction_from_velocity(-0.5, -0.5), "LeftDown")
        self.assertIsNone(direction_from_velocity(0.01, -0.01))


class DVRIPParameterTests(unittest.TestCase):
    def test_pan_speed_uses_arg1(self):
        self.assertEqual(
            DVRIPController._params("Left", 4, 0),
            {"channel": 0, "code": "Left", "arg1": 4, "arg2": 0, "arg3": 0},
        )

    def test_tilt_speed_uses_arg2(self):
        self.assertEqual(
            DVRIPController._params("Up", 4, 0),
            {"channel": 0, "code": "Up", "arg1": 0, "arg2": 4, "arg3": 0},
        )

    def test_diagonal_speed_uses_both_axes(self):
        self.assertEqual(
            DVRIPController._params("RightDown", 4, 0),
            {"channel": 0, "code": "RightDown", "arg1": 4, "arg2": 4, "arg3": 0},
        )

    def test_independent_diagonal_and_standard_mode(self):
        self.assertEqual(
            DVRIPController._params("RightUp", 8, 0, tilt_speed=2, speed_mode="axis"),
            {"channel": 0, "code": "RightUp", "arg1": 8, "arg2": 2, "arg3": 0},
        )
        self.assertEqual(
            DVRIPController._params("Left", 5, 0, speed_mode="standard"),
            {"channel": 0, "code": "Left", "arg1": 0, "arg2": 5, "arg3": 0},
        )
        self.assertEqual(
            DVRIPController._params("RightUp", 6, 0, tilt_speed=3, speed_mode="standard"),
            {"channel": 0, "code": "RightUp", "arg1": 3, "arg2": 6, "arg3": 0},
        )


class EnvironmentConfigTests(unittest.TestCase):
    def base_env(self):
        return {
            "CAMERA_HOST": "192.0.2.25",
            "CAMERA_PASSWORD": "secret",
        }

    def test_defaults_and_overrides(self):
        environ = self.base_env() | {
            "CAMERA_NAME": "living-room",
            "CAMERA_USERNAME": "viewer",
            "CAMERA_PORT": "37778",
            "MAX_MOVE_SECONDS": "0.8",
            "ALLOWED_CLIENTS": "192.0.2.10/32, 172.16.0.0/12",
            "INVERT_PAN": "true",
            "INVERT_TILT": "1",
            "SPEED_MODE": "standard",
            "VIDEO_ENCODING": "H264",
            "KEEPALIVE_SECONDS": "15",
            "RPC_TIMEOUT": "3.5",
        }
        config = config_from_env(environ)
        camera = config["cameras"][0]
        self.assertEqual(camera["name"], "living-room")
        self.assertEqual(camera["listen_port"], 18880)
        self.assertEqual(camera["username"], "viewer")
        self.assertEqual(camera["dvrip_port"], 37778)
        self.assertEqual(camera["password"], "secret")
        self.assertEqual(camera["max_move_seconds"], 0.8)
        self.assertTrue(camera["invert_pan"])
        self.assertTrue(camera["invert_tilt"])
        self.assertEqual(camera["speed_mode"], "standard")
        self.assertEqual(camera["encoding"], "H264")
        self.assertEqual(camera["keepalive_seconds"], 15.0)
        self.assertEqual(camera["rpc_timeout"], 3.5)
        self.assertEqual(
            config["allowed_clients"],
            ["192.0.2.10/32", "172.16.0.0/12"],
        )

    def test_password_file_takes_precedence(self):
        with tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as handle:
            handle.write("file-secret\n")
            password_path = handle.name
        try:
            config = config_from_env(
                self.base_env()
                | {
                    "CAMERA_PASSWORD": "environment-secret",
                    "CAMERA_PASSWORD_FILE": password_path,
                }
            )
            self.assertEqual(config["cameras"][0]["password"], "file-secret")
        finally:
            os.unlink(password_path)

    def test_required_camera_host(self):
        with self.assertRaisesRegex(ValueError, "CAMERA_HOST"):
            config_from_env({"CAMERA_PASSWORD": "secret"})

    def test_required_camera_password(self):
        with self.assertRaisesRegex(ValueError, "CAMERA_PASSWORD"):
            config_from_env({"CAMERA_HOST": "192.0.2.25"})


class HelperParsingTests(unittest.TestCase):
    def test_parse_bool_and_iso_duration(self):
        self.assertTrue(parse_bool("yes"))
        self.assertFalse(parse_bool("off"))
        with self.assertRaises(ValueError):
            parse_bool("maybe")
        self.assertEqual(parse_iso_duration("PT1.5S"), 1.5)
        self.assertEqual(parse_iso_duration("PT1M30S"), 90.0)
        self.assertIsNone(parse_iso_duration("invalid"))
        self.assertIsNone(parse_iso_duration("PT0S"))


class ExternalAddressTests(unittest.TestCase):
    def test_request_host_supports_docker_port_mapping(self):
        self.assertEqual(
            external_base_url("192.0.2.10:18881", "http://127.0.0.1:18880"),
            "http://192.0.2.10:18881",
        )
        self.assertEqual(
            external_base_url("[::1]:18880", "http://127.0.0.1:18880"),
            "http://[::1]:18880",
        )

    def test_invalid_host_falls_back(self):
        fallback = "http://127.0.0.1:18880"
        for bad in (
            "bad/host",
            "user@192.0.2.10",
            "192.0.2.10?x=1",
            "192.0.2.10#frag",
            "192.0.2.10:99999",
            "192.0.2.10:abc",
            "host with spaces",
            "host\r\n",
        ):
            with self.subTest(host=bad):
                self.assertEqual(external_base_url(bad, fallback), fallback)


class YAMLValidationTests(unittest.TestCase):
    def test_yaml_password_file_and_onvif_password_file(self):
        with (
            tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as cam_pw,
            tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as onvif_pw,
            tempfile.NamedTemporaryFile("w", delete=False, encoding="utf-8") as yml,
        ):
            cam_pw.write("cam-secret\r\n")
            onvif_pw.write("onvif-secret\n")
            yml.write(
                f"""
advertise_host: 192.0.2.10
cameras:
  - name: cam1
    listen_port: 18880
    host: 192.0.2.25
    username: admin
    password_file: {cam_pw.name}
    onvif_username: frigate
    onvif_password_file: {onvif_pw.name}
"""
            )
            cam_path, onvif_path, yml_path = cam_pw.name, onvif_pw.name, yml.name
        try:
            cfg = load_yaml_config(yml_path)
            self.assertEqual(cfg["cameras"][0]["name"], "cam1")
        finally:
            os.unlink(cam_path)
            os.unlink(onvif_path)
            os.unlink(yml_path)

    def test_validation_rejects_bad_configs(self):
        base = {
            "advertise_host": "192.0.2.10",
            "cameras": [
                {
                    "name": "cam1",
                    "listen_port": 18880,
                    "host": "192.0.2.25",
                    "username": "admin",
                    "password": "secret",
                }
            ],
        }
        dup = {
            "advertise_host": "192.0.2.10",
            "cameras": [
                dict(base["cameras"][0]),
                dict(base["cameras"][0], name="cam2"),
            ],
        }
        with self.assertRaisesRegex(ValueError, "duplicate listen_port"):
            validate_config(dup)

        bad_move = {
            "advertise_host": "192.0.2.10",
            "cameras": [dict(base["cameras"][0], max_move_seconds=0)],
        }
        with self.assertRaisesRegex(ValueError, "max_move_seconds"):
            validate_config(bad_move)

        bad_mode = {
            "advertise_host": "192.0.2.10",
            "cameras": [dict(base["cameras"][0], speed_mode="bogus")],
        }
        with self.assertRaisesRegex(ValueError, "speed_mode"):
            validate_config(bad_mode)

        bad_encoding = {
            "advertise_host": "192.0.2.10",
            "cameras": [dict(base["cameras"][0], encoding="VP9")],
        }
        with self.assertRaisesRegex(ValueError, "encoding"):
            validate_config(bad_encoding)

        missing_onvif_user = {
            "advertise_host": "192.0.2.10",
            "cameras": [dict(base["cameras"][0], onvif_password="secret")],
        }
        with self.assertRaisesRegex(ValueError, "onvif_username"):
            validate_config(missing_onvif_user)

        empty_pwd = {
            "advertise_host": "192.0.2.10",
            "cameras": [dict(base["cameras"][0], password="")],
        }
        with self.assertRaisesRegex(ValueError, "password"):
            validate_config(empty_pwd)


class FakeDVRIPClient:
    def __init__(self, host: str, port: int, timeout: float = 5.0):
        self.host = host
        self.port = port
        self.timeout = timeout
        self.connected = False
        self.calls: list[tuple[str, dict | None, int | None]] = []
        self.logouts = 0
        self.closes = 0
        self.keepalives = 0
        self.responses: dict[str, list[object]] = {}

    def queue_response(self, method: str, item: object) -> None:
        self.responses.setdefault(method, []).append(item)

    def connect(self, username: str, password: str) -> int:
        self.connected = True
        return 1001

    def send_call(
        self,
        method: str,
        params: dict | None = None,
        object_id: int | None = None,
        timeout: float | None = None,
    ) -> dict:
        self.calls.append((method, params, object_id))
        if method in self.responses and self.responses[method]:
            item = self.responses[method].pop(0)
            if isinstance(item, Exception):
                raise item
            return item  # type: ignore[return-value]
        if method == "ptz.factory.instance":
            return {"result": 77}
        return {"result": True}

    def keep_alive(self, timeout_seconds: int = 60, timeout: float | None = None) -> bool:
        self.keepalives += 1
        return True

    def logout(self, timeout: float = 2.0) -> None:
        self.logouts += 1
        self.connected = False

    def close(self) -> None:
        self.closes += 1
        self.connected = False


class DVRIPControllerTests(unittest.TestCase):
    def _base_camera(self, **overrides):
        cam = {
            "name": "ash21",
            "host": "192.0.2.25",
            "dvrip_port": 37777,
            "username": "admin",
            "password": "secret",
            "channel": 0,
            "max_move_seconds": 0.5,
            "keepalive_seconds": 0,
        }
        cam.update(overrides)
        return cam

    def test_reconnect_uses_fast_close_not_logout(self):
        clients: list[FakeDVRIPClient] = []

        def factory(host, port, timeout=5.0):
            client = FakeDVRIPClient(host, port, timeout)
            if len(clients) == 0:
                client.queue_response("ptz.start", TimeoutError("stalled"))
            clients.append(client)
            return client

        ctrl = DVRIPController(self._base_camera(), client_factory=factory)
        try:
            ctrl.move(1.0, 0.0)
            self.assertEqual(len(clients), 2)
            self.assertEqual(clients[0].closes, 1)
            self.assertEqual(clients[0].logouts, 0)
            self.assertEqual(clients[1].calls[-1][0], "ptz.start")
        finally:
            ctrl.close()

    def test_failsafe_timer_and_sequence_race_guard(self):
        clients: list[FakeDVRIPClient] = []

        def factory(host, port, timeout=5.0):
            client = FakeDVRIPClient(host, port, timeout)
            clients.append(client)
            return client

        ctrl = DVRIPController(
            self._base_camera(max_move_seconds=0.12), client_factory=factory
        )
        try:
            ctrl.move(0.5, 0.0)
            time.sleep(0.05)
            # Supersede first move before its timer expires; old timer must not stop move 2.
            ctrl.move(-0.5, 0.0)
            time.sleep(0.09)
            self.assertEqual(ctrl._active_code, "Left")
            # Wait for second move's fail-safe timer to fire.
            time.sleep(0.1)
            self.assertIsNone(ctrl._active_code)
            stop_calls = [c for c in clients[0].calls if c[0] == "ptz.stop"]
            self.assertEqual(len(stop_calls), 2)
        finally:
            ctrl.close()

    def test_stop_clears_active_code_on_error_and_force_stop_after_start_timeout(self):
        clients: list[FakeDVRIPClient] = []

        def factory(host, port, timeout=5.0):
            client = FakeDVRIPClient(host, port, timeout)
            if len(clients) == 0:
                client.queue_response("ptz.stop", ConnectionError("drop1"))
                client.queue_response("ptz.stop", ConnectionError("drop2"))
            elif len(clients) == 1:
                client.queue_response("ptz.stop", ConnectionError("drop3"))
            elif len(clients) == 2:
                # Simulate both start attempts timing out after sending to camera
                client.queue_response("ptz.start", TimeoutError("lost reply 1"))
            elif len(clients) == 3:
                client.queue_response("ptz.start", TimeoutError("lost reply 2"))
            clients.append(client)
            return client

        ctrl = DVRIPController(self._base_camera(), client_factory=factory)
        try:
            ctrl.move(1.0, 0.0)
            with self.assertRaises(ConnectionError):
                ctrl.stop()
            # _active_code must not stay stuck even when stop failed.
            self.assertIsNone(ctrl._active_code)

            # Now simulate ptz.start timing out on both attempts:
            with self.assertRaises(ConnectionError):
                ctrl.move(0.0, 1.0)
            # Explicit force stop must still dispatch ptz.stop using _last_code!
            ctrl.stop(force=True)
            self.assertIn("ptz.stop", [c[0] for c in clients[-1].calls])
        finally:
            ctrl.close()

    def test_invert_pan_tilt_diagonal_speeds_and_timeout_clamp(self):
        client = FakeDVRIPClient("192.0.2.25", 37777)
        ctrl = DVRIPController(
            self._base_camera(invert_pan=True, invert_tilt=True, max_move_seconds=0.5),
            client_factory=lambda h, p, timeout=5.0: client,
        )
        try:
            ctrl.move(1.0, -0.25, timeout_seconds=10.0)
            start_calls = [c for c in client.calls if c[0] == "ptz.start"]
            self.assertEqual(start_calls[0][1]["code"], "LeftUp")
            self.assertEqual(start_calls[0][1]["arg1"], 8)
            self.assertEqual(start_calls[0][1]["arg2"], 2)
        finally:
            ctrl.close()

    def test_presets_and_status_with_fallbacks(self):
        client = FakeDVRIPClient("192.0.2.25", 37777)
        client.queue_response(
            "ptz.getPresets",
            {"result": True, "params": {"presets": [{"Index": 1, "Name": "Door"}]}},
        )
        client.queue_response(
            "ptz.getPresets",
            {"result": True, "params": {"presets": [{"Index": 1, "Name": "Door"}]}},
        )
        client.queue_response(
            "ptz.gotoPreset",
            {"result": False, "error": {"code": 268894209, "message": "not found"}},
        )
        client.queue_response(
            "ptz.getStatus",
            {"result": True, "params": {"status": {"Postion": [0.25, -0.5, 1.0], "MoveStatus": "Idle"}}},
        )
        client.queue_response(
            "ptz.getStatus",
            {"result": False, "error": {"code": 268894209, "message": "method not found"}},
        )

        ctrl = DVRIPController(self._base_camera(), client_factory=lambda h, p, timeout=5.0: client)
        try:
            self.assertEqual(ctrl.get_presets(), [{"token": "1", "name": "Door"}])
            ctrl.goto_preset("1")
            self.assertEqual(client.calls[-1][0], "ptz.start")
            self.assertEqual(client.calls[-1][1]["code"], "GotoPreset")

            self.assertEqual(ctrl.set_preset(None, "Window"), "2")
            ctrl.remove_preset("2")
            status = ctrl.get_status()
            self.assertEqual(status, {"x": 0.25, "y": -0.5, "move_status": "IDLE"})
            # Second status call triggers unsupported caching without crashing
            fallback = ctrl.get_status()
            self.assertEqual(fallback, {"x": 0.0, "y": 0.0, "move_status": "IDLE"})
            self.assertIs(ctrl._status_supported, False)
        finally:
            ctrl.close()
            self.assertEqual(client.logouts, 1)
            self.assertIn("ptz.destroy", [c[0] for c in client.calls])

    def test_keepalive_thread_sends_heartbeat(self):
        client = FakeDVRIPClient("192.0.2.25", 37777)
        ctrl = DVRIPController(
            self._base_camera(keepalive_seconds=0.05),
            client_factory=lambda h, p, timeout=5.0: client,
        )
        try:
            ctrl._connect()
            ctrl._last_activity -= 1.0
            deadline = time.monotonic() + 1.0
            while client.keepalives == 0 and time.monotonic() < deadline:
                time.sleep(0.02)
            self.assertGreaterEqual(client.keepalives, 1)
        finally:
            ctrl.close()


class ONVIFServerIntegrationTests(unittest.TestCase):
    def _soap_envelope(self, body_xml: str, header_xml: str = "") -> bytes:
        hdr = f"<s:Header>{header_xml}</s:Header>" if header_xml else ""
        return (
            f'<?xml version="1.0" encoding="utf-8"?>'
            f'<s:Envelope xmlns:s="{SOAP_ENV}" '
            f'xmlns:tds="http://www.onvif.org/ver10/device/wsdl" '
            f'xmlns:trt="http://www.onvif.org/ver10/media/wsdl" '
            f'xmlns:tptz="http://www.onvif.org/ver20/ptz/wsdl" '
            f'xmlns:tt="http://www.onvif.org/ver10/schema">'
            f"{hdr}<s:Body>{body_xml}</s:Body></s:Envelope>"
        ).encode("utf-8")

    def _start_server(self, **cam_overrides):
        controller = MagicMock(spec=DVRIPController)
        controller.max_move_seconds = 1.25
        controller.get_presets.return_value = [{"token": "1", "name": "Entry"}]
        controller.set_preset.return_value = "2"
        controller.get_status.return_value = {"x": 0.1, "y": -0.2, "move_status": "IDLE"}
        cam = {
            "name": "ash21",
            "model": "ASH21-B",
            "listen_port": 0,
            "host": "192.0.2.25",
            "dvrip_port": 37777,
            "username": "admin",
            "password": "secret",
            "encoding": "H264",
        }
        cam.update(cam_overrides)
        global_cfg = {"advertise_host": "127.0.0.1", "allowed_clients": []}
        server = CameraServer(("127.0.0.1", 0), cam, global_cfg, controller=controller)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, controller

    def _post_soap(
        self,
        port: int,
        path: str,
        payload: bytes,
        headers: dict[str, str] | None = None,
    ) -> tuple[int, dict[str, str], bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            req_headers = {"Content-Type": "application/soap+xml"}
            if headers:
                req_headers.update(headers)
            conn.request("POST", path, body=payload, headers=req_headers)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read()
        finally:
            conn.close()

    def test_health_get_and_allowlist(self):
        server, _t, _ctrl = self._start_server(allowed_clients=["192.0.2.0/24"])
        try:
            conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            conn.request("GET", "/health")
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.read(), b"ok\n")
            conn.request("GET", "/missing")
            resp2 = conn.getresponse()
            self.assertEqual(resp2.status, 404)
            conn.close()

            self.assertTrue(server.client_allowed("127.0.0.1"))
            self.assertTrue(server.client_allowed("::ffff:192.0.2.50"))
            self.assertFalse(server.client_allowed("::ffff:198.51.100.5"))
        finally:
            server.shutdown()
            server.server_close()

    def test_onvif_actions_presets_and_moves(self):
        server, _t, ctrl = self._start_server()
        port = server.server_port
        try:
            actions = [
                ("/onvif/device_service", "<tds:GetCapabilities/>", "GetCapabilitiesResponse"),
                ("/onvif/device_service", "<tds:GetServices/>", "GetServicesResponse"),
                ("/onvif/device_service", "<tds:GetDeviceInformation/>", "GetDeviceInformationResponse"),
                ("/onvif/device_service", "<tds:GetSystemDateAndTime/>", "GetSystemDateAndTimeResponse"),
                ("/onvif/device_service", "<tds:GetScopes/>", "GetScopesResponse"),
                ("/onvif/device_service", "<tds:GetServiceCapabilities/>", "GetServiceCapabilitiesResponse"),
                ("/onvif/media_service", "<trt:GetProfiles/>", "H264"),
                ("/onvif/media_service", "<trt:GetVideoSources/>", "GetVideoSourcesResponse"),
                ("/onvif/media_service", "<trt:GetStreamUri/>", "rtsp://192.0.2.25:554"),
                ("/onvif/media_service", "<trt:GetServiceCapabilities/>", "GetServiceCapabilitiesResponse"),
                ("/onvif/ptz_service", "<tptz:GetServiceCapabilities/>", "GetServiceCapabilitiesResponse"),
                ("/onvif/ptz_service", "<tptz:GetNodes/>", "GetNodesResponse"),
                ("/onvif/ptz_service", "<tptz:GetNode><tptz:NodeToken>ptz_node_1</tptz:NodeToken></tptz:GetNode>", "GetNodeResponse"),
                ("/onvif/ptz_service", "<tptz:GetConfigurations/>", "GetConfigurationsResponse"),
                ("/onvif/ptz_service", "<tptz:GetConfigurationOptions/>", "GetConfigurationOptionsResponse"),
                ("/onvif/ptz_service", "<tptz:GetPresets/>", "Entry"),
                ("/onvif/ptz_service", "<tptz:GetStatus/>", "GetStatusResponse"),
            ]
            for path, body, expected_text in actions:
                status, _hdrs, raw = self._post_soap(port, path, self._soap_envelope(body))
                self.assertEqual(status, 200, f"{body} failed: {raw!r}")
                self.assertIn(expected_text, raw.decode("utf-8"))

            # ContinuousMove with custom namespace and Timeout
            move_body = (
                "<tptz:ContinuousMove>"
                "<tptz:ProfileToken>profile_1</tptz:ProfileToken>"
                '<tptz:Velocity><PanTilt x="0.7" y="-0.3"/></tptz:Velocity>'
                "<tptz:Timeout>PT0.6S</tptz:Timeout>"
                "</tptz:ContinuousMove>"
            )
            status, _h, _r = self._post_soap(port, "/onvif/ptz_service", self._soap_envelope(move_body))
            self.assertEqual(status, 200)
            ctrl.move.assert_called_once_with(0.7, -0.3, timeout_seconds=0.6)

            # Stop with PanTilt=false should NOT call stop
            stop_zoom = "<tptz:Stop><tptz:PanTilt>false</tptz:PanTilt></tptz:Stop>"
            status, _h, _r = self._post_soap(port, "/onvif/ptz_service", self._soap_envelope(stop_zoom))
            self.assertEqual(status, 200)
            ctrl.stop.assert_not_called()

            # Normal Stop should call stop(force=True)
            status, _h, _r = self._post_soap(port, "/onvif/ptz_service", self._soap_envelope("<tptz:Stop/>"))
            self.assertEqual(status, 200)
            ctrl.stop.assert_called_once_with(force=True)

            # Presets mutations
            status, _h, _r = self._post_soap(
                port,
                "/onvif/ptz_service",
                self._soap_envelope("<tptz:GotoPreset><tptz:PresetToken>1</tptz:PresetToken></tptz:GotoPreset>"),
            )
            self.assertEqual(status, 200)
            ctrl.goto_preset.assert_called_once_with("1")

            status, _h, raw = self._post_soap(
                port,
                "/onvif/ptz_service",
                self._soap_envelope("<tptz:SetPreset><tptz:PresetName>Yard</tptz:PresetName></tptz:SetPreset>"),
            )
            self.assertEqual(status, 200)
            self.assertIn(">2<", raw.decode("utf-8"))
            ctrl.set_preset.assert_called_once_with(None, "Yard")

            status, _h, _r = self._post_soap(
                port,
                "/onvif/ptz_service",
                self._soap_envelope("<tptz:RemovePreset><tptz:PresetToken>2</tptz:PresetToken></tptz:RemovePreset>"),
            )
            self.assertEqual(status, 200)
            ctrl.remove_preset.assert_called_once_with("2")
        finally:
            server.shutdown()
            server.server_close()

    def test_onvif_authentication_modes(self):
        server, _t, _ctrl = self._start_server(
            onvif_username="frigate", onvif_password="bridge-secret"
        )
        port = server.server_port
        try:
            # GetSystemDateAndTime works unauthenticated per ONVIF spec.
            status, _h, _r = self._post_soap(
                port, "/onvif/device_service", self._soap_envelope("<tds:GetSystemDateAndTime/>")
            )
            self.assertEqual(status, 200)

            # Unauthenticated GetProfiles fails with 401 + NotAuthorized.
            status, hdrs, raw = self._post_soap(
                port, "/onvif/media_service", self._soap_envelope("<trt:GetProfiles/>")
            )
            self.assertEqual(status, 401)
            self.assertIn("Basic", hdrs.get("WWW-Authenticate", ""))
            self.assertIn("NotAuthorized", raw.decode("utf-8"))

            # HTTP Basic auth valid vs invalid
            good_basic = base64.b64encode(b"frigate:bridge-secret").decode("ascii")
            status, _h, _r = self._post_soap(
                port,
                "/onvif/media_service",
                self._soap_envelope("<trt:GetProfiles/>"),
                headers={"Authorization": f"Basic {good_basic}"},
            )
            self.assertEqual(status, 200)

            bad_basic = base64.b64encode(b"frigate:wrong").decode("ascii")
            status, _h, _r = self._post_soap(
                port,
                "/onvif/media_service",
                self._soap_envelope("<trt:GetProfiles/>"),
                headers={"Authorization": f"Basic {bad_basic}"},
            )
            self.assertEqual(status, 401)

            # WS-Security PasswordText
            wsse_text = (
                '<Security xmlns="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd">'
                "<UsernameToken><Username>frigate</Username>"
                '<Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordText">'
                "bridge-secret</Password></UsernameToken></Security>"
            )
            status, _h, _r = self._post_soap(
                port,
                "/onvif/media_service",
                self._soap_envelope("<trt:GetProfiles/>", header_xml=wsse_text),
            )
            self.assertEqual(status, 200)

            # WS-Security PasswordDigest (valid and expired)
            nonce_raw = b"1234567890abcdef"
            nonce_b64 = base64.b64encode(nonce_raw).decode("ascii")
            created_now = datetime.datetime.now(datetime.timezone.utc).strftime(
                "%Y-%m-%dT%H:%M:%SZ"
            )
            digest_b64 = base64.b64encode(
                hashlib.sha1(
                    nonce_raw + created_now.encode("utf-8") + b"bridge-secret"
                ).digest()
            ).decode("ascii")
            wsse_digest = (
                '<wsse:Security xmlns:wsse="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-secext-1.0.xsd" '
                'xmlns:wsu="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-wssecurity-utility-1.0.xsd">'
                "<wsse:UsernameToken><wsse:Username>frigate</wsse:Username>"
                '<wsse:Password Type="http://docs.oasis-open.org/wss/2004/01/oasis-200401-wss-username-token-profile-1.0#PasswordDigest">'
                f"{digest_b64}</wsse:Password>"
                f"<wsse:Nonce>{nonce_b64}</wsse:Nonce>"
                f"<wsu:Created>{created_now}</wsu:Created>"
                "</wsse:UsernameToken></wsse:Security>"
            )
            status, _h, _r = self._post_soap(
                port,
                "/onvif/media_service",
                self._soap_envelope("<trt:GetProfiles/>", header_xml=wsse_digest),
            )
            self.assertEqual(status, 200)

            # Expired timestamp (> 300s) rejected
            created_old = (
                datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(minutes=10)
            ).strftime("%Y-%m-%dT%H:%M:%SZ")
            old_digest = base64.b64encode(
                hashlib.sha1(
                    nonce_raw + created_old.encode("utf-8") + b"bridge-secret"
                ).digest()
            ).decode("ascii")
            wsse_expired = wsse_digest.replace(digest_b64, old_digest).replace(created_now, created_old)
            status, _h, _r = self._post_soap(
                port,
                "/onvif/media_service",
                self._soap_envelope("<trt:GetProfiles/>", header_xml=wsse_expired),
            )
            self.assertEqual(status, 401)
        finally:
            server.shutdown()
            server.server_close()

    def test_http_hardening_chunked_limits_dtd_and_faults(self):
        server, _t, ctrl = self._start_server()
        port = server.server_port
        try:
            # DTD/ENTITY rejected -> 400
            dtd_payload = (
                b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "bar">]>'
                + self._soap_envelope("<tds:GetCapabilities/>")
            )
            status, _h, _r = self._post_soap(port, "/onvif/device_service", dtd_payload)
            self.assertEqual(status, 400)

            # Unsupported action -> 400 ter:ActionNotSupported
            status, _h, raw = self._post_soap(
                port, "/onvif/device_service", self._soap_envelope("<tds:UnknownMethod/>")
            )
            self.assertEqual(status, 400)
            self.assertIn("ActionNotSupported", raw.decode("utf-8"))

            # Camera ConnectionError -> 500 s:Receiver
            ctrl.move.side_effect = ConnectionError("camera offline")
            status, _h, raw = self._post_soap(
                port, "/onvif/ptz_service", self._soap_envelope("<tptz:ContinuousMove/>")
            )
            self.assertEqual(status, 500)
            ET.fromstring(raw)

            # Oversized Content-Length -> 413 and negative Content-Length -> 400
            for cl_val, expected_status in (("9999999", 413), ("-5", 400)):
                with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
                    req = (
                        f"POST /onvif/device_service HTTP/1.1\r\n"
                        f"Host: 127.0.0.1:{port}\r\n"
                        f"Content-Length: {cl_val}\r\n"
                        f"Connection: close\r\n\r\n"
                    ).encode("ascii")
                    s.sendall(req)
                    resp_head = s.recv(4096).decode("latin-1")
                    self.assertIn(f" {expected_status} ", resp_head)

            # Transfer-Encoding: chunked -> 200
            body = self._soap_envelope("<tds:GetCapabilities/>")
            chunk = f"{len(body):x}\r\n".encode("ascii") + body + b"\r\n0\r\n\r\n"
            with socket.create_connection(("127.0.0.1", port), timeout=3) as s:
                req = (
                    f"POST /onvif/device_service HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{port}\r\n"
                    f"Transfer-Encoding: chunked\r\n"
                    f"Connection: close\r\n\r\n"
                ).encode("ascii") + chunk
                s.sendall(req)
                resp = b""
                while True:
                    data = s.recv(4096)
                    if not data:
                        break
                    resp += data
                self.assertIn(b"200 OK", resp)
                self.assertIn(b"GetCapabilitiesResponse", resp)
        finally:
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
