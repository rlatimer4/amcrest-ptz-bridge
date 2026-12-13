import json
import socket
import struct
import sys
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from dvrip import (  # noqa: E402
    CMD_JSON_RPC,
    CMD_LOGIN_RESP,
    HEADER_LEN,
    DVRIPClient,
    build_challenge_packet,
    build_login_packet,
    build_rpc_packet,
    compute_dvrip_digest,
    dh_superencipherment,
    parse_challenge_payload,
)


def _pack_f6_frame(
    payload_bytes: bytes,
    *,
    req_id: int,
    session_id: int,
    total_len: int | None = None,
) -> bytes:
    hdr = bytearray(HEADER_LEN)
    hdr[0] = CMD_JSON_RPC
    struct.pack_into("<I", hdr, 4, len(payload_bytes))
    struct.pack_into("<I", hdr, 8, req_id)
    struct.pack_into(
        "<I", hdr, 16, len(payload_bytes) if total_len is None else total_len
    )
    struct.pack_into("<I", hdr, 24, session_id)
    return bytes(hdr) + payload_bytes


def _pack_login_resp(
    *,
    status_bytes: bytes = b"\x00\x00",
    session_id: int = 0,
    payload: bytes = b"",
    tries_left: int = 0,
) -> bytes:
    hdr = bytearray(HEADER_LEN)
    hdr[0] = CMD_LOGIN_RESP
    struct.pack_into("<I", hdr, 4, len(payload))
    hdr[8:10] = status_bytes
    struct.pack_into("<I", hdr, 16, session_id)
    struct.pack_into(">H", hdr, 28, tries_left)
    return bytes(hdr) + payload


class _MockDVRIPServer:
    def __init__(self, handler):
        self._handler = handler
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(4)
        self.port = self._sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop:
            try:
                self._sock.settimeout(0.2)
                conn, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(
                target=self._handle_conn, args=(conn,), daemon=True
            ).start()

    def _handle_conn(self, conn: socket.socket):
        with conn:
            conn.settimeout(2.0)
            self._handler(conn)

    def close(self):
        self._stop = True
        try:
            self._sock.close()
        except OSError:
            pass
        self._thread.join(timeout=1.0)


def _recv_exact_sock(conn: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = conn.recv(size - len(data))
        if not chunk:
            raise EOFError("peer closed")
        data.extend(chunk)
    return bytes(data)


class ProtocolEncodingTests(unittest.TestCase):
    def test_superencipherment_and_digest(self):
        enc = dh_superencipherment("admin")
        self.assertEqual(len(enc), 8)
        self.assertTrue(all(ch.isalnum() for ch in enc))
        # Verify deterministic digest structure "user&&<64 upper hex>"
        digest = compute_dvrip_digest("admin", "admin", "Login to cam", "12345")
        user_part, token_part = digest.split("&&", 1)
        self.assertEqual(user_part, "admin")
        self.assertEqual(len(token_part), 64)
        self.assertEqual(token_part, token_part.upper())

    def test_challenge_and_login_packets(self):
        challenge = build_challenge_packet()
        self.assertEqual(len(challenge), 32)
        self.assertEqual(challenge[:4], b"\xa0\x01\x00\x00")
        self.assertEqual(challenge[24:32], b"\x05\x02\x01\x01\x00\x00\xa1\xaa")

        login_pkt = build_login_packet(b"admin&&TOKEN")
        self.assertEqual(login_pkt[:4], b"\xa0\x05\x00\x00")
        self.assertEqual(struct.unpack("<I", login_pkt[4:8])[0], len(b"admin&&TOKEN"))
        self.assertEqual(login_pkt[32:], b"admin&&TOKEN")

    def test_parse_challenge_payload_variants(self):
        self.assertEqual(
            parse_challenge_payload(b"Realm:Login to ABC\r\nRandom:98765\r\n\r\n\x00"),
            ("Login to ABC", "98765"),
        )
        self.assertEqual(
            parse_challenge_payload(b"Realm:Login to XYZ\r\nRandom:111\r\n"),
            ("Login to XYZ", "111"),
        )
        self.assertEqual(
            parse_challenge_payload(b"Login to Cam01\r\nRandom:222\r\n"),
            ("Login to Cam01", "222"),
        )
        with self.assertRaises(ConnectionError):
            parse_challenge_payload(b"Realm:Login to Cam01\r\n")
        with self.assertRaises(ConnectionError):
            parse_challenge_payload(b"Random:222\r\n")

    def test_build_rpc_packet_layout(self):
        pkt = build_rpc_packet(0x11223344, 7, {"method": "ptz.start", "id": 7})
        self.assertEqual(pkt[0], CMD_JSON_RPC)
        body = pkt[32:]
        self.assertEqual(struct.unpack("<I", pkt[4:8])[0], len(body))
        self.assertEqual(struct.unpack("<I", pkt[8:12])[0], 7)
        self.assertEqual(struct.unpack("<I", pkt[16:20])[0], len(body))
        self.assertEqual(struct.unpack("<I", pkt[24:28])[0], 0x11223344)
        self.assertEqual(json.loads(body.decode("utf-8"))["method"], "ptz.start")


class DVRIPClientSocketTests(unittest.TestCase):
    def test_login_fragmented_rpc_callbacks_keepalive_and_logout(self):
        seen_methods: list[str] = []
        session_id = 0x10203040
        expected_digest = compute_dvrip_digest(
            "admin", "secret", "Login to ASH21", "RAND42"
        ).encode("utf-8")

        def handle(conn: socket.socket):
            hdr1 = _recv_exact_sock(conn, HEADER_LEN)
            self.assertEqual(hdr1[:4], b"\xa0\x01\x00\x00")
            conn.sendall(
                _pack_login_resp(
                    payload=b"Realm:Login to ASH21\r\nRandom:RAND42\r\n\r\n"
                )
            )
            hdr2 = _recv_exact_sock(conn, HEADER_LEN)
            ext2_len = struct.unpack("<I", hdr2[4:8])[0]
            ext2 = _recv_exact_sock(conn, ext2_len)
            self.assertEqual(ext2, expected_digest)
            conn.sendall(_pack_login_resp(status_bytes=b"\x00\x08", session_id=session_id))

            while True:
                try:
                    hdr = _recv_exact_sock(conn, HEADER_LEN)
                except EOFError:
                    break
                length = struct.unpack("<I", hdr[4:8])[0]
                req = json.loads(_recv_exact_sock(conn, length).decode("utf-8"))
                req_id = req["id"]
                method = req["method"]
                seen_methods.append(method)

                if method == "ptz.factory.instance":
                    resp_bytes = json.dumps(
                        {"id": req_id, "result": 42, "session": session_id}
                    ).encode("utf-8")
                    # Send unsolicited callback + mismatched frame first, then fragmented real reply.
                    cb = json.dumps({"callback": True, "id": 999}).encode("utf-8")
                    conn.sendall(_pack_f6_frame(cb, req_id=999, session_id=session_id))
                    mismatch = json.dumps({"id": 888, "result": False}).encode("utf-8")
                    conn.sendall(_pack_f6_frame(mismatch, req_id=888, session_id=session_id))

                    half = len(resp_bytes) // 2
                    conn.sendall(
                        _pack_f6_frame(
                            resp_bytes[:half],
                            req_id=req_id,
                            session_id=session_id,
                            total_len=len(resp_bytes),
                        )
                    )
                    conn.sendall(
                        _pack_f6_frame(
                            resp_bytes[half:],
                            req_id=req_id,
                            session_id=session_id,
                            total_len=len(resp_bytes),
                        )
                    )
                else:
                    resp_bytes = json.dumps(
                        {"id": req_id, "result": True, "session": session_id}
                    ).encode("utf-8")
                    conn.sendall(_pack_f6_frame(resp_bytes, req_id=req_id, session_id=session_id))
                    if method == "global.logout":
                        break

        server = _MockDVRIPServer(handle)
        client = DVRIPClient("127.0.0.1", server.port, timeout=2.0)
        try:
            sid = client.connect("admin", "secret")
            self.assertEqual(sid, session_id)
            self.assertTrue(client.connected)
            factory = client.send_call("ptz.factory.instance", {"channel": 0})
            self.assertEqual(factory["result"], 42)
            self.assertTrue(client.keep_alive())
            client.logout()
            self.assertFalse(client.connected)
            self.assertEqual(
                seen_methods,
                ["ptz.factory.instance", "global.keepAlive", "global.logout"],
            )
        finally:
            client.close()
            server.close()

    def test_login_rejection_codes_close_socket(self):
        cases = [
            (b"\x01\x00", 3, b"", "authentication failed (3 tries left)"),
            (b"\x01\x04", 0, b"too many attempts", "account locked (too many attempts)"),
            (b"\x03\x03", 0, b"", "user already logged in"),
        ]
        for status_bytes, tries_left, payload, expected_msg in cases:
            with self.subTest(status=status_bytes.hex()):
                def handle(conn: socket.socket):
                    _recv_exact_sock(conn, HEADER_LEN)
                    conn.sendall(
                        _pack_login_resp(payload=b"Realm:Login to CAM\r\nRandom:99\r\n")
                    )
                    hdr2 = _recv_exact_sock(conn, HEADER_LEN)
                    _recv_exact_sock(conn, struct.unpack("<I", hdr2[4:8])[0])
                    conn.sendall(
                        _pack_login_resp(
                            status_bytes=status_bytes,
                            tries_left=tries_left,
                            payload=payload,
                        )
                    )

                server = _MockDVRIPServer(handle)
                client = DVRIPClient("127.0.0.1", server.port, timeout=2.0)
                try:
                    with self.assertRaisesRegex(ConnectionError, expected_msg.replace("(", r"\(").replace(")", r"\)")):
                        client.connect("admin", "badpass")
                    self.assertFalse(client.connected)
                    self.assertIsNone(client._sock)
                finally:
                    client.close()
                    server.close()

    def test_stalled_rpc_enforces_short_timeout(self):
        release = threading.Event()

        def handle(conn: socket.socket):
            _recv_exact_sock(conn, HEADER_LEN)
            conn.sendall(_pack_login_resp(payload=b"Realm:Login to CAM\r\nRandom:77\r\n"))
            hdr2 = _recv_exact_sock(conn, HEADER_LEN)
            _recv_exact_sock(conn, struct.unpack("<I", hdr2[4:8])[0])
            conn.sendall(_pack_login_resp(status_bytes=b"\x00\x08", session_id=123))
            # Read RPC request then stall without replying.
            hdr3 = _recv_exact_sock(conn, HEADER_LEN)
            _recv_exact_sock(conn, struct.unpack("<I", hdr3[4:8])[0])
            release.wait(2.0)

        server = _MockDVRIPServer(handle)
        client = DVRIPClient("127.0.0.1", server.port, timeout=0.2)
        try:
            client.connect("admin", "secret")
            start = time.monotonic()
            with self.assertRaises(TimeoutError):
                client.send_call("ptz.start", {"code": "Left"}, timeout=0.2)
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 1.0)
        finally:
            release.set()
            client.close()
            server.close()


if __name__ == "__main__":
    unittest.main()
