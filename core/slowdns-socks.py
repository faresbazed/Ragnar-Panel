#!/usr/bin/env python3
"""Lightweight stdlib-only local SOCKS5 (RFC 1928 + RFC 1929) backend for Ragnar SlowDNS.

Listens strictly on 127.0.0.1:1080 by default so only dnstt-server streams
can reach it, avoiding double encryption with SSH. Authenticates callers
against active panel SSH accounts in $RAGNAR_DIR/db/ssh.json (RFC 1929
username/password) and blocks non-global and host-local destinations.
"""
import asyncio
import datetime as _dt
import hmac
import ipaddress
import json
import os
import signal
import socket
import struct
import subprocess
import sys
import time


HOST = os.environ.get("RAGNAR_SOCKS_HOST", "127.0.0.1")
PORT = int(os.environ.get("RAGNAR_SOCKS_PORT", "1080"))
MAX_CONNS = int(os.environ.get("RAGNAR_SOCKS_MAX_CONNS", "512"))
HANDSHAKE_TIMEOUT = float(os.environ.get("RAGNAR_SOCKS_HANDSHAKE_TIMEOUT", "10"))
DIAL_TIMEOUT = float(os.environ.get("RAGNAR_SOCKS_DIAL_TIMEOUT", "10"))
ALLOW_LOOPBACK = os.environ.get("RAGNAR_SOCKS_ALLOW_LOOPBACK", "") == "1"
RAGNAR_DIR = os.environ.get("RAGNAR_DIR", "/etc/ragnar")
AUTH_DB = os.environ.get("RAGNAR_SOCKS_AUTH_DB", os.path.join(RAGNAR_DIR, "db", "ssh.json"))
CHUNK_SIZE = 65536

REP_SUCCEEDED = 0x00
REP_GENERAL_FAILURE = 0x01
REP_NOT_ALLOWED = 0x02
REP_HOST_UNREACHABLE = 0x04
REP_CONNECTION_REFUSED = 0x05
REP_CMD_NOT_SUPPORTED = 0x07
REP_ATYP_NOT_SUPPORTED = 0x08

_AUTH_CACHE = {"path": None, "mtime": None, "users": {}}
_AUTH_FAILURES = {}
AUTH_FAIL_WINDOW = 60.0
AUTH_FAIL_MAX = 5
AUTH_FAIL_DELAY = float(os.environ.get("RAGNAR_SOCKS_AUTH_FAIL_DELAY", "0.5"))


def _discover_local_ips():
    ips = set()
    try:
        out = subprocess.check_output(["ip", "-o", "addr", "show"], text=True, timeout=2)
        for line in out.splitlines():
            parts = line.split()
            for idx, tok in enumerate(parts):
                if tok in ("inet", "inet6") and idx + 1 < len(parts):
                    raw = parts[idx + 1].split("/", 1)[0].split("%", 1)[0]
                    try:
                        ips.add(ipaddress.ip_address(raw))
                    except ValueError:
                        pass
    except (OSError, subprocess.SubprocessError):
        pass
    for probe in (("8.8.8.8", 53, socket.AF_INET), ("2001:4860:4860::8888", 53, socket.AF_INET6)):
        try:
            with socket.socket(probe[2], socket.SOCK_DGRAM) as s:
                s.connect((probe[0], probe[1]))
                ips.add(ipaddress.ip_address(s.getsockname()[0]))
        except OSError:
            pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None):
            try:
                ips.add(ipaddress.ip_address(info[4][0]))
            except ValueError:
                pass
    except OSError:
        pass
    return frozenset(ips)


LOCAL_HOST_IPS = _discover_local_ips()


def _set_nodelay(writer):
    sock = writer.get_extra_info("socket")
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass


def _load_auth_users(db_path=AUTH_DB):
    try:
        st = os.stat(db_path)
    except OSError:
        return {}
    if _AUTH_CACHE["path"] == db_path and _AUTH_CACHE["mtime"] == st.st_mtime_ns:
        return _AUTH_CACHE["users"]
    try:
        with open(db_path, encoding="utf-8") as fh:
            data = json.load(fh)
        users = data.get("users", {}) if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}
    _AUTH_CACHE.update({"path": db_path, "mtime": st.st_mtime_ns, "users": users})
    return users


def _auth_rate_limited(username, now=None):
    now = time.monotonic() if now is None else now
    cutoff = now - AUTH_FAIL_WINDOW
    stamps = [t for t in _AUTH_FAILURES.get(username, ()) if t > cutoff]
    if stamps:
        _AUTH_FAILURES[username] = stamps
    else:
        _AUTH_FAILURES.pop(username, None)
    return len(stamps) >= AUTH_FAIL_MAX


def _record_auth_failure(username, now=None):
    now = time.monotonic() if now is None else now
    cutoff = now - AUTH_FAIL_WINDOW
    if username not in _AUTH_FAILURES and len(_AUTH_FAILURES) >= 1024:
        oldest = next(iter(_AUTH_FAILURES))
        _AUTH_FAILURES.pop(oldest, None)
    stamps = [t for t in _AUTH_FAILURES.get(username, ()) if t > cutoff]
    stamps.append(now)
    _AUTH_FAILURES[username] = stamps


def verify_credentials(username, password, db_path=AUTH_DB):
    if not username or not password:
        return False
    users = _load_auth_users(db_path)
    user = users.get(username)
    if not isinstance(user, dict):
        return False
    if not user.get("enabled", True):
        return False
    expiry = user.get("expiry")
    if expiry:
        try:
            today_utc = _dt.datetime.now(_dt.timezone.utc).date()
            if _dt.date.fromisoformat(str(expiry)) < today_utc:
                return False
        except ValueError:
            return False
    stored = user.get("password")
    if not isinstance(stored, str) or not stored:
        return False
    return hmac.compare_digest(stored.encode("utf-8"), password.encode("utf-8"))


def is_blocked_ip(ip_str, allow_loopback=ALLOW_LOOPBACK, local_ips=LOCAL_HOST_IPS):
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return True
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    if addr.is_loopback:
        return not allow_loopback
    if addr in local_ips:
        return True
    return addr.is_multicast or not addr.is_global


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
        try:
            infos = await asyncio.wait_for(
                loop.getaddrinfo(host, port, type=socket.SOCK_STREAM),
                timeout=DIAL_TIMEOUT,
            )
        except (OSError, asyncio.TimeoutError):
            return None, None, REP_HOST_UNREACHABLE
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
            except (OSError, asyncio.TimeoutError) as exc:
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


async def handle_client(reader, writer, sem, allow_loopback=ALLOW_LOOPBACK,
                        auth_db=AUTH_DB, active_writers=None):
    upstream_writer = None
    acquired = False
    if active_writers is not None:
        active_writers.add(writer)
    try:
        if sem.locked():
            return
        await sem.acquire()
        acquired = True
        _set_nodelay(writer)
        header = await asyncio.wait_for(reader.readexactly(2), timeout=HANDSHAKE_TIMEOUT)
        ver, nmethods = header[0], header[1]
        if ver != 0x05 or nmethods == 0:
            return
        methods = await asyncio.wait_for(reader.readexactly(nmethods), timeout=HANDSHAKE_TIMEOUT)
        if 0x02 not in methods:
            writer.write(b"\x05\xff")
            await writer.drain()
            return
        writer.write(b"\x05\x02")
        await writer.drain()

        # RFC 1929 username/password authentication against panel SSH accounts.
        auth_ver = (await asyncio.wait_for(reader.readexactly(1), timeout=HANDSHAKE_TIMEOUT))[0]
        if auth_ver != 0x01:
            return
        ulen = (await asyncio.wait_for(reader.readexactly(1), timeout=HANDSHAKE_TIMEOUT))[0]
        uname = (await asyncio.wait_for(reader.readexactly(ulen), timeout=HANDSHAKE_TIMEOUT)).decode("utf-8", "strict")
        plen = (await asyncio.wait_for(reader.readexactly(1), timeout=HANDSHAKE_TIMEOUT))[0]
        passwd = (await asyncio.wait_for(reader.readexactly(plen), timeout=HANDSHAKE_TIMEOUT)).decode("utf-8", "strict")
        if _auth_rate_limited(uname) or not verify_credentials(uname, passwd, db_path=auth_db):
            _record_auth_failure(uname)
            if AUTH_FAIL_DELAY > 0:
                await asyncio.sleep(AUTH_FAIL_DELAY)
            writer.write(b"\x01\x01")
            await writer.drain()
            return
        _AUTH_FAILURES.pop(uname, None)
        writer.write(b"\x01\x00")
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

        if active_writers is not None:
            active_writers.add(upstream_writer)
        _set_nodelay(upstream_writer)
        sockname = upstream_writer.get_extra_info("sockname") or ("0.0.0.0", 0)
        writer.write(_build_reply(REP_SUCCEEDED, sockname[0], sockname[1]))
        await writer.drain()

        t1 = asyncio.create_task(_relay(reader, upstream_writer))
        t2 = asyncio.create_task(_relay(upstream_reader, writer))
        await asyncio.gather(t1, t2, return_exceptions=True)
    except (asyncio.IncompleteReadError, asyncio.TimeoutError, OSError, UnicodeError, asyncio.CancelledError):
        pass
    finally:
        for w in (upstream_writer, writer):
            if w is not None:
                if active_writers is not None:
                    active_writers.discard(w)
                try:
                    w.close()
                    await w.wait_closed()
                except OSError:
                    pass
        if acquired:
            sem.release()


async def serve(host=HOST, port=PORT, max_conns=MAX_CONNS,
                allow_loopback=ALLOW_LOOPBACK, auth_db=AUTH_DB, stop_event=None):
    sem = asyncio.Semaphore(max_conns)
    active_writers = set()
    server = await asyncio.start_server(
        lambda r, w: handle_client(
            r, w, sem, allow_loopback=allow_loopback,
            auth_db=auth_db, active_writers=active_writers,
        ),
        host,
        port,
        reuse_address=True,
    )
    if stop_event is None:
        stop_event = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, stop_event.set)
            except NotImplementedError:
                pass
    try:
        await stop_event.wait()
    finally:
        server.close()
        for w in list(active_writers):
            try:
                w.close()
            except OSError:
                pass
        try:
            await asyncio.wait_for(server.wait_closed(), timeout=2.0)
        except asyncio.TimeoutError:
            pass


if __name__ == "__main__":
    try:
        asyncio.run(serve())
    except KeyboardInterrupt:
        sys.exit(0)
