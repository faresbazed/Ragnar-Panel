#!/usr/bin/env python3
"""Lightweight stdlib-only local SOCKS5 (RFC 1928) backend for Ragnar SlowDNS.

Listens strictly on 127.0.0.1:1080 by default so only Noise-authenticated
dnstt-server streams can reach it, avoiding double encryption with SSH.
Blocks loopback, link-local, unspecified, and multicast destinations so
tunnel clients cannot reach host-local admin services or cloud metadata.
"""
import asyncio
import ipaddress
import os
import signal
import socket
import struct
import sys


HOST = os.environ.get("RAGNAR_SOCKS_HOST", "127.0.0.1")
PORT = int(os.environ.get("RAGNAR_SOCKS_PORT", "1080"))
MAX_CONNS = int(os.environ.get("RAGNAR_SOCKS_MAX_CONNS", "512"))
HANDSHAKE_TIMEOUT = float(os.environ.get("RAGNAR_SOCKS_HANDSHAKE_TIMEOUT", "10"))
DIAL_TIMEOUT = float(os.environ.get("RAGNAR_SOCKS_DIAL_TIMEOUT", "10"))
ALLOW_LOOPBACK = os.environ.get("RAGNAR_SOCKS_ALLOW_LOOPBACK", "") == "1"
CHUNK_SIZE = 65536

REP_SUCCEEDED = 0x00
REP_GENERAL_FAILURE = 0x01
REP_NOT_ALLOWED = 0x02
REP_HOST_UNREACHABLE = 0x04
REP_CONNECTION_REFUSED = 0x05
REP_CMD_NOT_SUPPORTED = 0x07
REP_ATYP_NOT_SUPPORTED = 0x08


def _set_nodelay(writer):
    sock = writer.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass


def is_blocked_ip(ip_str, allow_loopback=ALLOW_LOOPBACK):
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return not allow_loopback
    return addr.is_link_local or addr.is_unspecified or addr.is_multicast


def _build_reply(rep, bind_host="0.0.0.0", bind_port=0):
    try:
        addr = ipaddress.ip_address(bind_host)
    except ValueError:
        addr = ipaddress.IPv4Address("0.0.0.0")
    if isinstance(addr, ipaddress.IPv4Address):
        return b"\x05" + bytes([rep, 0x00, 0x01]) + addr.packed + struct.pack("!H", bind_port)
    return b"\x05" + bytes([rep, 0x00, 0x04]) + addr.packed + struct.pack("!H", bind_port)


async def _relay(reader, writer):
    try:
        while True:
            data = await reader.read(CHUNK_SIZE)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (OSError, asyncio.CancelledError):
        pass
    finally:
        try:
            if writer.can_write_eof():
                writer.write_eof()
        except OSError:
            pass


async def _connect_upstream(host, port, allow_loopback=ALLOW_LOOPBACK):
    loop = asyncio.get_running_loop()
    try:
        ipaddress.ip_address(host)
    except ValueError:
        infos = await asyncio.wait_for(
            loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
            timeout=DIAL_TIMEOUT,
        )
        candidates = []
        seen = set()
        for family, _, _, _, sockaddr in infos:
            ip = sockaddr[0]
            if ip in seen:
                continue
            seen.add(ip)
            if not is_blocked_ip(ip, allow_loopback=allow_loopback):
                candidates.append((family, ip))
        if not candidates:
            return None, None, REP_NOT_ALLOWED
        last_err = None
        for family, ip in candidates:
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(ip, port, family=family),
                    timeout=DIAL_TIMEOUT,
                )
                return reader, writer, REP_SUCCEEDED
            except OSError as exc:
                last_err = exc
        if isinstance(last_err, ConnectionRefusedError):
            return None, None, REP_CONNECTION_REFUSED
        return None, None, REP_HOST_UNREACHABLE

    if is_blocked_ip(host, allow_loopback=allow_loopback):
        return None, None, REP_NOT_ALLOWED
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=DIAL_TIMEOUT,
        )
        return reader, writer, REP_SUCCEEDED
    except ConnectionRefusedError:
        return None, None, REP_CONNECTION_REFUSED
    except (OSError, asyncio.TimeoutError):
        return None, None, REP_HOST_UNREACHABLE


async def handle_client(reader, writer, sem, allow_loopback=ALLOW_LOOPBACK):
    upstream_writer = None
    try:
        async with sem:
            _set_nodelay(writer)
            header = await asyncio.wait_for(reader.readexactly(2), timeout=HANDSHAKE_TIMEOUT)
            ver, nmethods = header[0], header[1]
            if ver != 0x05 or nmethods == 0:
                return
            methods = await asyncio.wait_for(reader.readexactly(nmethods), timeout=HANDSHAKE_TIMEOUT)
            if 0x00 not in methods:
                writer.write(b"\x05\xff")
                await writer.drain()
                return
            writer.write(b"\x05\x00")
            await writer.drain()

            req = await asyncio.wait_for(reader.readexactly(4), timeout=HANDSHAKE_TIMEOUT)
            ver, cmd, _, atyp = req[0], req[1], req[2], req[3]
            if ver != 0x05:
                return
            if cmd != 0x01:
                writer.write(_build_reply(REP_CMD_NOT_SUPPORTED))
                await writer.drain()
                return

            if atyp == 0x01:
                raw_addr = await asyncio.wait_for(reader.readexactly(4), timeout=HANDSHAKE_TIMEOUT)
                host = socket.inet_ntop(socket.AF_INET, raw_addr)
            elif atyp == 0x03:
                dlen = (await asyncio.wait_for(reader.readexactly(1), timeout=HANDSHAKE_TIMEOUT))[0]
                if dlen == 0:
                    writer.write(_build_reply(REP_GENERAL_FAILURE))
                    await writer.drain()
                    return
                host = (await asyncio.wait_for(reader.readexactly(dlen), timeout=HANDSHAKE_TIMEOUT)).decode("idna")
            elif atyp == 0x04:
                raw_addr = await asyncio.wait_for(reader.readexactly(16), timeout=HANDSHAKE_TIMEOUT)
                host = socket.inet_ntop(socket.AF_INET6, raw_addr)
            else:
                writer.write(_build_reply(REP_ATYP_NOT_SUPPORTED))
                await writer.drain()
                return

            raw_port = await asyncio.wait_for(reader.readexactly(2), timeout=HANDSHAKE_TIMEOUT)
            port = struct.unpack("!H", raw_port)[0]
            if port == 0:
                writer.write(_build_reply(REP_GENERAL_FAILURE))
                await writer.drain()
                return

            upstream_reader, upstream_writer, rep = await _connect_upstream(
                host, port, allow_loopback=allow_loopback
            )
            if rep != REP_SUCCEEDED or upstream_writer is None:
                writer.write(_build_reply(rep))
                await writer.drain()
                return

            _set_nodelay(upstream_writer)
            sockname = upstream_writer.get_extra_info("sockname") or ("0.0.0.0", 0)
            writer.write(_build_reply(REP_SUCCEEDED, sockname[0], sockname[1]))
            await writer.drain()

            t1 = asyncio.create_task(_relay(reader, upstream_writer))
            t2 = asyncio.create_task(_relay(upstream_reader, writer))
            await asyncio.gather(t1, t2, return_exceptions=True)
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError, UnicodeError):
        pass
    finally:
        for w in (upstream_writer, writer):
            if w is not None:
                try:
                    w.close()
                    await w.wait_closed()
                except OSError:
                    pass


async def serve(host=HOST, port=PORT, max_conns=MAX_CONNS, allow_loopback=ALLOW_LOOPBACK):
    sem = asyncio.Semaphore(max_conns)
    server = await asyncio.start_server(
        lambda r, w: handle_client(r, w, sem, allow_loopback=allow_loopback),
        host,
        port,
        reuse_address=True,
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass
    async with server:
        await stop_event.wait()


if __name__ == "__main__":
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        sys.exit(0)
