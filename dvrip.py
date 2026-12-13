#!/usr/bin/env python3
"""Minimal standard-library Dahua DVRIP (TCP port 37777) client."""

from __future__ import annotations

import hashlib
import json
import logging
import socket
import struct
import time
from typing import Any

LOG = logging.getLogger("amcrest-ptz-bridge.dvrip")

HEADER_LEN = 32
CMD_LOGIN_REQ = 0xA0
CMD_LOGIN_RESP = 0xB0
CMD_JSON_RPC = 0xF6
MAX_FRAME_LEN = 4 * 1024 * 1024
CHARSET_BASE62 = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"


def dh_superencipherment(password: str) -> str:
    """Compute Dahua's 8-character Base62 superencipherment hash."""
    digest = hashlib.md5(password.encode("utf-8")).digest()
    return "".join(
        CHARSET_BASE62[(digest[2 * i] + digest[2 * i + 1]) % 62]
        for i in range(8)
    )


def md5_hex_upper(value: str) -> str:
    """Return uppercase 32-character hexadecimal MD5 digest of `value`."""
    return hashlib.md5(value.encode("utf-8")).hexdigest().upper()


def compute_dvrip_digest(
    username: str,
    password: str,
    realm: str,
    random_challenge: str,
) -> str:
    """Compute the dual-MD5 DVRIP authentication token sent in Step 2."""
    a1 = md5_hex_upper(f"{username}:{realm}:{password}")
    h1 = md5_hex_upper(f"{username}:{random_challenge}:{a1}")
    h2 = md5_hex_upper(
        f"{username}:{random_challenge}:{dh_superencipherment(password)}"
    )
    return f"{username}&&{h1}{h2}"


def build_challenge_packet() -> bytes:
    """Construct the 32-byte Step 1 DVRIP challenge request."""
    return (
        struct.pack(">I", 0xA0010000)
        + (b"\x00" * 20)
        + struct.pack(">Q", 0x050201010000A1AA)
    )


def parse_challenge_payload(payload: bytes) -> tuple[str, str]:
    """Extract (realm, random_challenge) from a Step 1 0xB0 payload."""
    text = payload.replace(b"\x00", b"").decode("utf-8", errors="replace")
    realm = ""
    login_to_fallback = ""
    random_challenge = ""
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        lower = line.lower()
        if lower.startswith("realm:"):
            realm = line.split(":", 1)[1].strip()
        elif lower.startswith("login to") and not login_to_fallback:
            login_to_fallback = line
        elif lower.startswith("random:"):
            random_challenge = line.split(":", 1)[1].strip()
    if not realm:
        realm = login_to_fallback
    if not realm or not random_challenge:
        raise ConnectionError("DVRIP challenge missing Realm or Random")
    return realm, random_challenge


def build_login_packet(auth_payload: bytes) -> bytes:
    """Construct the Step 2 DVRIP login packet."""
    return (
        struct.pack(">I", 0xA0050000)
        + struct.pack("<I", len(auth_payload))
        + (b"\x00" * 16)
        + struct.pack(">Q", 0x050200080000A1AA)
        + auth_payload
    )


def build_rpc_packet(session_id: int, req_id: int, payload: dict[str, Any]) -> bytes:
    """Construct a 0xF6 DVRIP JSON-RPC request frame."""
    json_bytes = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    hdr = bytearray(HEADER_LEN)
    hdr[0] = CMD_JSON_RPC
    struct.pack_into("<I", hdr, 4, len(json_bytes))
    struct.pack_into("<I", hdr, 8, req_id)
    struct.pack_into("<I", hdr, 16, len(json_bytes))
    struct.pack_into("<I", hdr, 24, session_id)
    return bytes(hdr) + json_bytes


def format_login_error(hdr: bytes, payload: bytes) -> str:
    """Decode DVRIP Step 2 login error status into a readable message."""
    code = hdr[8:10]
    if code == b"\x01\x00":
        tries_left = struct.unpack(">H", hdr[28:30])[0]
        return f"authentication failed ({tries_left} tries left)"
    if code == b"\x01\x01":
        return "invalid username"
    if code == b"\x01\x04":
        detail = payload.replace(b"\x00", b"").decode("utf-8", errors="replace").strip()
        return f"account locked ({detail})" if detail else "account locked"
    if code == b"\x01\x11":
        return "device not initialized"
    if code == b"\x01\x13":
        return "not implemented"
    if code == b"\x03\x03":
        return "user already logged in"
    return f"error code 0x{code.hex()}"


class DVRIPClient:
    """Synchronous socket client for Dahua DVRIP authentication and JSON-RPC."""

    def __init__(self, host: str, port: int = 37777, timeout: float = 5.0):
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self._sock: socket.socket | None = None
        self.session_id: int = 0
        self._req_id: int = 0

    @property
    def connected(self) -> bool:
        return self._sock is not None and self.session_id != 0

    @staticmethod
    def _recv_exact(sock: socket.socket, size: int, deadline: float) -> bytes:
        chunks: list[bytes] = []
        remaining_bytes = size
        while remaining_bytes > 0:
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                raise TimeoutError("DVRIP read timed out")
            sock.settimeout(remaining_time)
            try:
                chunk = sock.recv(remaining_bytes)
            except socket.timeout as exc:
                raise TimeoutError("DVRIP read timed out") from exc
            if not chunk:
                raise ConnectionError("DVRIP connection closed by peer")
            chunks.append(chunk)
            remaining_bytes -= len(chunk)
        return b"".join(chunks)

    def connect(self, username: str, password: str) -> int:
        """Open TCP connection and authenticate via 2-step DVRIP challenge/response."""
        self.close()
        sock = socket.create_connection((self.host, self.port), timeout=self.timeout)
        try:
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            deadline = time.monotonic() + self.timeout

            # Step 1: Request challenge realm and random salt.
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                raise TimeoutError("DVRIP challenge timed out")
            sock.settimeout(remaining_time)
            sock.sendall(build_challenge_packet())

            hdr1 = self._recv_exact(sock, HEADER_LEN, deadline)
            if hdr1[0] != CMD_LOGIN_RESP:
                raise ConnectionError(
                    f"Unexpected DVRIP challenge response command: 0x{hdr1[0]:02x}"
                )
            ext1_len = struct.unpack("<I", hdr1[4:8])[0]
            if ext1_len > MAX_FRAME_LEN:
                raise ConnectionError(f"DVRIP challenge payload too large: {ext1_len}")
            ext1 = self._recv_exact(sock, ext1_len, deadline) if ext1_len > 0 else b""
            realm, random_challenge = parse_challenge_payload(ext1)

            # Step 2: Submit dual-MD5 challenge response.
            auth_payload = compute_dvrip_digest(
                username, password, realm, random_challenge
            ).encode("utf-8")
            remaining_time = deadline - time.monotonic()
            if remaining_time <= 0:
                raise TimeoutError("DVRIP login timed out")
            sock.settimeout(remaining_time)
            sock.sendall(build_login_packet(auth_payload))

            hdr2 = self._recv_exact(sock, HEADER_LEN, deadline)
            if hdr2[0] != CMD_LOGIN_RESP:
                raise ConnectionError(
                    f"Unexpected DVRIP login response command: 0x{hdr2[0]:02x}"
                )
            ext2_len = struct.unpack("<I", hdr2[4:8])[0]
            if ext2_len > MAX_FRAME_LEN:
                raise ConnectionError(f"DVRIP login payload too large: {ext2_len}")
            ext2 = self._recv_exact(sock, ext2_len, deadline) if ext2_len > 0 else b""
            if hdr2[8] != 0:
                raise ConnectionError(
                    f"DVRIP login failed: {format_login_error(hdr2, ext2)}"
                )

            session_id = struct.unpack("<I", hdr2[16:20])[0]
            if session_id == 0:
                raise ConnectionError("DVRIP login returned session_id=0")

            self._sock = sock
            self.session_id = session_id
            self._req_id = 0
            return session_id
        except Exception:
            try:
                sock.close()
            except OSError:
                pass
            raise

    def send_call(
        self,
        method: str,
        params: dict[str, Any] | None = None,
        object_id: int | None = None,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        """Send a DVRIP 0xF6 JSON-RPC call and wait for the matching response."""
        sock = self._sock
        if sock is None or self.session_id == 0:
            raise ConnectionError("DVRIP not connected")

        self._req_id = 1 if self._req_id >= 0xFFFFFFFF else self._req_id + 1
        req_id = self._req_id

        normalized_params = None if (params is not None and len(params) == 0) else params
        payload: dict[str, Any] = {
            "method": method,
            "params": normalized_params,
            "id": req_id,
            "session": self.session_id,
        }
        if object_id is not None:
            payload["object"] = object_id

        effective_timeout = self.timeout if timeout is None else float(timeout)
        deadline = time.monotonic() + effective_timeout

        remaining_time = deadline - time.monotonic()
        if remaining_time <= 0:
            raise TimeoutError(f"DVRIP RPC {method} timed out before send")
        sock.settimeout(remaining_time)
        try:
            sock.sendall(build_rpc_packet(self.session_id, req_id, payload))
        except socket.timeout as exc:
            raise TimeoutError(f"DVRIP RPC {method} send timed out") from exc

        buffers: dict[int, bytearray] = {}
        expected_lengths: dict[int, int] = {}

        while True:
            hdr = self._recv_exact(sock, HEADER_LEN, deadline)
            cmd = hdr[0]
            chunk_len = struct.unpack("<I", hdr[4:8])[0]
            resp_id = struct.unpack("<I", hdr[8:12])[0]
            total_len = struct.unpack("<I", hdr[16:20])[0]

            if chunk_len > MAX_FRAME_LEN or total_len > MAX_FRAME_LEN:
                raise ConnectionError(
                    f"DVRIP frame size exceeds limit (chunk={chunk_len}, total={total_len})"
                )

            chunk = self._recv_exact(sock, chunk_len, deadline) if chunk_len > 0 else b""
            if cmd != CMD_JSON_RPC:
                LOG.debug("Ignoring non-0xF6 frame cmd=0x%02x len=%d", cmd, chunk_len)
                continue

            buf = buffers.setdefault(resp_id, bytearray())
            if resp_id not in expected_lengths:
                expected_lengths[resp_id] = max(total_len, chunk_len)
            elif total_len > expected_lengths[resp_id]:
                expected_lengths[resp_id] = total_len
            buf.extend(chunk)

            if len(buf) < expected_lengths[resp_id]:
                continue

            raw_message = bytes(buffers.pop(resp_id))
            expected_lengths.pop(resp_id, None)

            text = raw_message.rstrip(b"\x00\r\n\t ").decode("utf-8", errors="replace")
            if not text:
                continue
            try:
                data = json.loads(text)
            except json.JSONDecodeError:
                if "\n" in text:
                    head = text.split("\n", 1)[0].strip()
                    try:
                        data = json.loads(head)
                    except json.JSONDecodeError as exc:
                        raise ConnectionError(
                            f"Invalid DVRIP JSON response: {exc}"
                        ) from exc
                else:
                    raise ConnectionError(f"Invalid DVRIP JSON response: {text[:120]!r}")

            if not isinstance(data, dict):
                continue

            if data.get("callback"):
                LOG.debug("Ignoring unsolicited DVRIP callback frame")
                continue

            msg_id = data.get("id")
            if msg_id is not None and msg_id != req_id and resp_id != req_id:
                LOG.debug(
                    "Ignoring mismatched DVRIP frame (expected id=%s, got id=%s/hdr=%s)",
                    req_id,
                    msg_id,
                    resp_id,
                )
                continue

            return data

    def keep_alive(self, timeout_seconds: int = 60, timeout: float | None = None) -> bool:
        """Send a global.keepAlive heartbeat."""
        response = self.send_call(
            "global.keepAlive",
            {"timeout": int(timeout_seconds), "active": False},
            timeout=timeout,
        )
        return bool(response.get("result"))

    def logout(self, timeout: float = 2.0) -> None:
        """Send best-effort global.logout and close the underlying socket."""
        try:
            if self.connected:
                try:
                    self.send_call("global.logout", None, timeout=timeout)
                except Exception:
                    pass
        finally:
            self.close()

    def close(self) -> None:
        """Close the socket immediately without sending network traffic."""
        sock, self._sock = self._sock, None
        self.session_id = 0
        self._req_id = 0
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
