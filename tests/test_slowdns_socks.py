import asyncio
import importlib.util
from pathlib import Path
import socket
import struct
import unittest


ROOT = Path(__file__).resolve().parents[1]


def load_socks_module():
    spec = importlib.util.spec_from_file_location("slowdns_socks", ROOT / "core/slowdns-socks.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SlowDNSSocksTests(unittest.TestCase):
    def test_is_blocked_ip(self):
        socks = load_socks_module()
        for blocked in (
            "127.0.0.1",
            "::1",
            "::ffff:127.0.0.1",
            "169.254.169.254",
            "fe80::1",
            "0.0.0.0",
            "224.0.0.1",
            "not-an-ip",
        ):
            self.assertTrue(socks.is_blocked_ip(blocked, allow_loopback=False), blocked)
        for allowed in ("1.1.1.1", "8.8.8.8", "2606:4700:4700::1111"):
            self.assertFalse(socks.is_blocked_ip(allowed, allow_loopback=False), allowed)
        self.assertFalse(socks.is_blocked_ip("127.0.0.1", allow_loopback=True))
        self.assertTrue(socks.is_blocked_ip("169.254.169.254", allow_loopback=True))

    def test_socks5_connect_relay_and_restrictions(self):
        socks = load_socks_module()

        async def scenario():
            async def echo_handler(r, w):
                try:
                    data = await r.read(1024)
                    w.write(b"echo:" + data)
                    await w.drain()
                finally:
                    w.close()
                    await w.wait_closed()

            echo_srv = await asyncio.start_server(echo_handler, "127.0.0.1", 0)
            echo_port = echo_srv.sockets[0].getsockname()[1]

            sem_allow = asyncio.Semaphore(16)
            proxy_allow = await asyncio.start_server(
                lambda r, w: socks.handle_client(r, w, sem_allow, allow_loopback=True),
                "127.0.0.1", 0,
            )
            allow_port = proxy_allow.sockets[0].getsockname()[1]

            sem_strict = asyncio.Semaphore(16)
            proxy_strict = await asyncio.start_server(
                lambda r, w: socks.handle_client(r, w, sem_strict, allow_loopback=False),
                "127.0.0.1", 0,
            )
            strict_port = proxy_strict.sockets[0].getsockname()[1]

            try:
                # 1. Valid CONNECT + bidirectional relay
                r, w = await asyncio.open_connection("127.0.0.1", allow_port)
                w.write(b"\x05\x01\x00")
                await w.drain()
                self.assertEqual(await r.readexactly(2), b"\x05\x00")
                w.write(b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", echo_port))
                await w.drain()
                rep = await r.readexactly(10)
                self.assertEqual(rep[:2], b"\x05\x00")
                w.write(b"ragnar-fast")
                await w.drain()
                self.assertEqual(await r.readexactly(16), b"echo:ragnar-fast")
                w.close()
                await w.wait_closed()

                # 2. Loopback target blocked when allow_loopback=False
                r, w = await asyncio.open_connection("127.0.0.1", strict_port)
                w.write(b"\x05\x01\x00")
                await w.drain()
                self.assertEqual(await r.readexactly(2), b"\x05\x00")
                w.write(b"\x05\x01\x00\x01" + socket.inet_aton("127.0.0.1") + struct.pack("!H", echo_port))
                await w.drain()
                rep = await r.readexactly(10)
                self.assertEqual(rep[:2], bytes([0x05, socks.REP_NOT_ALLOWED]))
                w.close()
                await w.wait_closed()

                # 3. Unsupported auth method rejected with 0xFF
                r, w = await asyncio.open_connection("127.0.0.1", strict_port)
                w.write(b"\x05\x01\x02")
                await w.drain()
                self.assertEqual(await r.readexactly(2), b"\x05\xff")
                w.close()
                await w.wait_closed()

                # 4. Unsupported command (BIND=0x02) rejected with REP_CMD_NOT_SUPPORTED
                r, w = await asyncio.open_connection("127.0.0.1", strict_port)
                w.write(b"\x05\x01\x00")
                await w.drain()
                self.assertEqual(await r.readexactly(2), b"\x05\x00")
                w.write(b"\x05\x02\x00\x01" + socket.inet_aton("1.1.1.1") + struct.pack("!H", 80))
                await w.drain()
                rep = await r.readexactly(10)
                self.assertEqual(rep[:2], bytes([0x05, socks.REP_CMD_NOT_SUPPORTED]))
                w.close()
                await w.wait_closed()
            finally:
                for srv in (proxy_allow, proxy_strict, echo_srv):
                    srv.close()
                    await srv.wait_closed()

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
