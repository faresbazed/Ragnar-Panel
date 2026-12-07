import asyncio
import importlib.util
import ipaddress
import json
from pathlib import Path
import socket
import struct
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def load_socks_module():
    spec = importlib.util.spec_from_file_location("slowdns_socks", ROOT / "core/slowdns-socks.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def rfc1929_auth(username, password):
    u = username.encode("utf-8")
    p = password.encode("utf-8")
    return b"\x01" + bytes([len(u)]) + u + bytes([len(p)]) + p


class SlowDNSSocksTests(unittest.TestCase):
    def test_is_blocked_ip(self):
        socks = load_socks_module()
        host_ips = frozenset([ipaddress.ip_address("198.51.100.10")])
        for blocked in (
            "127.0.0.1",
            "::1",
            "::ffff:127.0.0.1",
            "10.0.0.1",
            "172.16.5.4",
            "192.168.1.1",
            "100.64.0.1",
            "fc00::1",
            "169.254.169.254",
            "fe80::1",
            "0.0.0.0",
            "224.0.0.1",
            "198.51.100.10",
            "not-an-ip",
        ):
            self.assertTrue(
                socks.is_blocked_ip(blocked, allow_loopback=False, local_ips=host_ips),
                blocked,
            )
        for allowed in ("1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"):
            self.assertFalse(
                socks.is_blocked_ip(allowed, allow_loopback=False, local_ips=host_ips),
                allowed,
            )
        self.assertFalse(socks.is_blocked_ip("127.0.0.1", allow_loopback=True, local_ips=host_ips))
        self.assertTrue(socks.is_blocked_ip("10.0.0.1", allow_loopback=True, local_ips=host_ips))

    def test_verify_credentials(self):
        socks = load_socks_module()
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / "ssh.json"
            db.write_text(json.dumps({
                "users": {
                    "alice": {"password": "secret", "enabled": True, "expiry": "2099-01-01"},
                    "unicode": {"password": "كلمة-سر-123", "enabled": True, "expiry": "2099-01-01"},
                    "disabled": {"password": "secret", "enabled": False, "expiry": "2099-01-01"},
                    "expired": {"password": "secret", "enabled": True, "expiry": "2020-01-01"},
                }
            }))
            self.assertTrue(socks.verify_credentials("alice", "secret", db_path=str(db)))
            self.assertTrue(socks.verify_credentials("unicode", "كلمة-سر-123", db_path=str(db)))
            self.assertFalse(socks.verify_credentials("unicode", "wrong", db_path=str(db)))
            self.assertFalse(socks.verify_credentials("alice", "wrong", db_path=str(db)))
            self.assertFalse(socks.verify_credentials("disabled", "secret", db_path=str(db)))
            self.assertFalse(socks.verify_credentials("expired", "secret", db_path=str(db)))
            self.assertFalse(socks.verify_credentials("missing", "secret", db_path=str(db)))
            for _ in range(socks.AUTH_FAIL_MAX):
                socks._record_auth_failure("brute", now=100.0)
            self.assertTrue(socks._auth_rate_limited("brute", now=110.0))
            self.assertFalse(socks._auth_rate_limited("brute", now=170.0))

    def test_socks5_auth_relay_dns_error_capacity_and_shutdown(self):
        socks = load_socks_module()

        async def scenario():
            with tempfile.TemporaryDirectory() as directory:
                db = Path(directory) / "ssh.json"
                db.write_text(json.dumps({
                    "users": {
                        "alice": {"password": "secret", "enabled": True, "expiry": "2099-01-01"},
                    }
                }))
                db_path = str(db)

                async def echo_handler(r, w):
                    try:
                        while True:
                            data = await r.read(1024)
                            if not data:
                                break
                            w.write(b"echo:" + data)
                            await w.drain()
                    finally:
                        w.close()
                        await w.wait_closed()

                echo_srv = await asyncio.start_server(echo_handler, "127.0.0.1", 0)
                echo_port = echo_srv.sockets[0].getsockname()[1]

                sem_allow = asyncio.Semaphore(1)
                proxy_allow = await asyncio.start_server(
                    lambda r, w: socks.handle_client(
                        r, w, sem_allow, allow_loopback=True, auth_db=db_path
                    ),
                    "127.0.0.1", 0,
                )
                allow_port = proxy_allow.sockets[0].getsockname()[1]

                sem_strict = asyncio.Semaphore(16)
                proxy_strict = await asyncio.start_server(
                    lambda r, w: socks.handle_client(
                        r, w, sem_strict, allow_loopback=False, auth_db=db_path
                    ),
                    "127.0.0.1", 0,
                )
                strict_port = proxy_strict.sockets[0].getsockname()[1]

                try:
                    # 1. Unauthenticated method (0x00 only) rejected with 0xFF
                    r, w = await asyncio.open_connection("127.0.0.1", strict_port)
                    w.write(b"\x05\x01\x00")
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x05\xff")
                    w.close()
                    await w.wait_closed()

                    # 2. Bad password rejected with RFC 1929 status 0x01
                    r, w = await asyncio.open_connection("127.0.0.1", strict_port)
                    w.write(b"\x05\x01\x02")
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x05\x02")
                    w.write(rfc1929_auth("alice", "wrong"))
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x01\x01")
                    w.close()
                    await w.wait_closed()

                    # 3. Valid auth + CONNECT + relay, and excess connection rejected when full
                    r, w = await asyncio.open_connection("127.0.0.1", allow_port)
                    w.write(b"\x05\x01\x02")
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x05\x02")
                    w.write(rfc1929_auth("alice", "secret"))
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x01\x00")
                    w.write(b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", echo_port))
                    await w.drain()
                    rep = await r.readexactly(10)
                    self.assertEqual(rep[:2], b"\x05\x00")
                    w.write(b"ragnar-fast")
                    await w.drain()
                    self.assertEqual(await r.readexactly(16), b"echo:ragnar-fast")

                    # Excess connection while single slot is occupied closes immediately
                    r2, w2 = await asyncio.open_connection("127.0.0.1", allow_port)
                    try:
                        w2.write(b"\x05\x01\x02")
                        await w2.drain()
                        self.assertEqual(await asyncio.wait_for(r2.read(2), timeout=1.0), b"")
                    except ConnectionResetError:
                        pass
                    finally:
                        w2.close()
                        try:
                            await w2.wait_closed()
                        except OSError:
                            pass

                    w.close()
                    await w.wait_closed()

                    # 4. Private/loopback target blocked when allow_loopback=False
                    r, w = await asyncio.open_connection("127.0.0.1", strict_port)
                    w.write(b"\x05\x01\x02")
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x05\x02")
                    w.write(rfc1929_auth("alice", "secret"))
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x01\x00")
                    w.write(b"\x05\x01\x00\x01" + socket.inet_aton("10.0.0.1") + struct.pack("!H", 80))
                    await w.drain()
                    rep = await r.readexactly(10)
                    self.assertEqual(rep[:2], bytes([0x05, socks.REP_NOT_ALLOWED]))
                    w.close()
                    await w.wait_closed()

                    # 5. DNS resolution failure sends REP_HOST_UNREACHABLE instead of dropping
                    r, w = await asyncio.open_connection("127.0.0.1", strict_port)
                    w.write(b"\x05\x01\x02")
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x05\x02")
                    w.write(rfc1929_auth("alice", "secret"))
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x01\x00")
                    bad_host = b"nonexistent.invalid"
                    w.write(b"\x05\x01\x00\x03" + bytes([len(bad_host)]) + bad_host + struct.pack("!H", 80))
                    await w.drain()
                    rep = await r.readexactly(10)
                    self.assertEqual(rep[:2], bytes([0x05, socks.REP_HOST_UNREACHABLE]))
                    w.close()
                    await w.wait_closed()

                    # 6. Unsupported command rejected with REP_CMD_NOT_SUPPORTED
                    r, w = await asyncio.open_connection("127.0.0.1", strict_port)
                    w.write(b"\x05\x01\x02")
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x05\x02")
                    w.write(rfc1929_auth("alice", "secret"))
                    await w.drain()
                    self.assertEqual(await r.readexactly(2), b"\x01\x00")
                    w.write(b"\x05\x02\x00\x01" + socket.inet_aton("1.1.1.1") + struct.pack("!H", 80))
                    await w.drain()
                    rep = await r.readexactly(10)
                    self.assertEqual(rep[:2], bytes([0x05, socks.REP_CMD_NOT_SUPPORTED]))
                    w.close()
                    await w.wait_closed()

                    # 7. Graceful shutdown does not stall on an active tunnel
                    stop_event = asyncio.Event()
                    sock_tmp = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                    sock_tmp.bind(("127.0.0.1", 0))
                    shutdown_port = sock_tmp.getsockname()[1]
                    sock_tmp.close()

                    srv_task = asyncio.create_task(
                        socks.serve(
                            host="127.0.0.1", port=shutdown_port, max_conns=8,
                            allow_loopback=True, auth_db=db_path, stop_event=stop_event,
                        )
                    )
                    for _ in range(20):
                        try:
                            rc, wc = await asyncio.open_connection("127.0.0.1", shutdown_port)
                            break
                        except OSError:
                            await asyncio.sleep(0.05)
                    wc.write(b"\x05\x01\x02")
                    await wc.drain()
                    self.assertEqual(await rc.readexactly(2), b"\x05\x02")
                    wc.write(rfc1929_auth("alice", "secret"))
                    await wc.drain()
                    self.assertEqual(await rc.readexactly(2), b"\x01\x00")
                    wc.write(b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", echo_port))
                    await wc.drain()
                    self.assertEqual((await rc.readexactly(10))[:2], b"\x05\x00")
                    # Trigger shutdown while tunnel is still open
                    stop_event.set()
                    await asyncio.wait_for(srv_task, timeout=2.0)
                    wc.close()
                finally:
                    for srv in (proxy_allow, proxy_strict, echo_srv):
                        srv.close()
                        await srv.wait_closed()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
