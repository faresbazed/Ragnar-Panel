#!/usr/bin/env python3
"""Installer-only operations on persistent panel data."""
import json
import os
from pathlib import Path
import sys

import ragnar


BASE = Path(ragnar.BASE)
SETTINGS = BASE / "settings.json"
SLOWDNS = (("ns", "nameserver"), ("slowdns_mtu", "mtu"),
           ("slowdns_resolver", "dns_resolver"), ("slowdns_target", "target_port"),
           ("slowdns_mtu_mode", "mtu_mode"))
SLOWDNS_MTU_MODES = ("stable", "adaptive", "fixed", "auto")

# SlowDNS core settings: key -> (default, lowest, highest). A default of None
# leaves the kernel value to the panel's own tuning. Only values that differ
# from the default are saved, so an untouched panel keeps today's behaviour.
SLOWDNS_CORE = {
    "buffer_max": (None, 65536, 2147483647),    # net.core.rmem_max / wmem_max
    "udp_mem": (None, 1, 2147483647),           # net.ipv4.udp_mem, three page counts
    "backlog": (None, 100, 10000000),           # net.core.netdev_max_backlog
    "udp_buffer_min": (None, 4096, 16777216),   # net.ipv4.udp_rmem_min / udp_wmem_min
    "congestion": (None, "bbr", "cubic"),       # net.ipv4.tcp_congestion_control
    "offload": (None, "on", "off"),             # GRO, GSO and TSO on the main interface
    "queue_size": (2048, 128, 8192),             # per client, for up to 1024 clients
    "workers": (16, 1, 256),
    "smux_stream": (4, 1, 64),                  # MB per stream
    "smux_session": (16, 1, 256),               # MB per session
    "kcp_window": (2048, 32, 32768),
    "probe_timeout": (1000, 100, 10000),        # ms, adaptive MTU mode
    "probe_retry": (1000, 100, 60000),          # ms
    "probe_step": (32, 8, 512),                 # bytes
    "tcp_conns": (512, 16, 4096),               # DNS-over-TCP fallback connections
    "tcp_write_wait": (100, 10, 1000),          # ms; a stalled peer holds a send worker this long
}
SLOWDNS_CORE_CHOICES = ("congestion", "offload")
SLOWDNS_CORE_SYSCTL = (("buffer_max", ("net.core.rmem_max", "net.core.wmem_max")),
                       ("udp_mem", ("net.ipv4.udp_mem",)),
                       ("backlog", ("net.core.netdev_max_backlog",)),
                       ("udp_buffer_min", ("net.ipv4.udp_rmem_min", "net.ipv4.udp_wmem_min")))
SLOWDNS_CORE_FLAGS = (("queue_size", "-queue-size", ""), ("workers", "-workers", ""),
                      ("smux_stream", "-smux-stream-mb", ""), ("smux_session", "-smux-session-mb", ""),
                      ("kcp_window", "-kcp-window", ""), ("probe_timeout", "-probe-timeout", "ms"),
                      ("probe_retry", "-probe-retry", "ms"), ("probe_step", "-probe-step", ""),
                      ("tcp_conns", "-tcp-conns", ""), ("tcp_write_wait", "-tcp-write-wait", "ms"))


def read_object(path):
    if not os.path.lexists(path):
        return {}
    if not path.is_file():
        raise ValueError(f"not a regular file: {path}")
    try:
        value = json.loads(path.read_text())
    except ValueError as exc:
        raise ValueError(f"invalid JSON in {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"expected an object in {path}")
    return value


def check_pair(directory, first, second):
    paths = [directory / name for name in (first, second)]
    if any(os.path.lexists(p) for p in paths):
        if not all(p.is_file() and p.stat().st_size for p in paths):
            raise ValueError(f"incomplete key pair in {directory}: restore {first} and {second}")
        return True
    return False


def validate(legacy):
    settings = read_object(SETTINGS)
    for key in ("domain", "ns"):
        if settings.get(key) is not None and not isinstance(settings[key], str):
            raise ValueError(f"expected a string for {key} in {SETTINGS}")
    for name in ("ssh", "xray", "zivpn"):
        path = BASE / "db" / (name + ".json")
        if os.path.lexists(path) and not isinstance(read_object(path).get("users"), dict):
            raise ValueError(f"expected a users object in {path}")
    web = BASE / "web.json"
    if os.path.lexists(web):
        cfg = read_object(web)
        if not cfg.get("hash") or not cfg.get("salt"):
            raise ValueError(f"incomplete credentials in {web}; refusing to reset the login")
    check_pair(BASE / "certs", "privkey.pem", "fullchain.pem")
    check_pair(BASE / "certs", "zivpn.key", "zivpn.crt")
    local = BASE / "slowdns"
    have_local = check_pair(local, "server.key", "server.pub")
    have_legacy = check_pair(legacy, "server.key", "server.pub")
    if have_local and have_legacy:
        if any((local / f).read_bytes().strip() != (legacy / f).read_bytes().strip()
               for f in ("server.key", "server.pub")):
            raise ValueError("conflicting SlowDNS key pairs; reconcile them before upgrading")
    saved = settings.get("slowdns_pubkey")
    if saved:
        if not (have_local or have_legacy):
            raise ValueError("saved SlowDNS identity has no key pair; restore it before upgrading")
        if ((local if have_local else legacy) / "server.pub").read_text().strip() != saved:
            raise ValueError("saved SlowDNS public key does not match the installed identity")


def save_settings(command, args):
    with ragnar.account_lock():
        old = read_object(SETTINGS)
        new = dict(old)
        if command == "configure":
            domain, ns, legacy = args
            if domain:
                new["domain"] = domain
            if ns:
                new["ns"] = ns
            for key, filename in SLOWDNS[:4]:  # the sister panel has no MTU mode
                path = Path(legacy) / filename
                if not new.get(key) and path.is_file():
                    value = path.read_text().strip()
                    if value:
                        new[key] = int(value) if key in ("slowdns_mtu", "slowdns_target") else value
            if new.get("slowdns_target") == 1080:
                new["slowdns_target"] = 22
        elif command in ("slowdns-profile", "slowdns-settings", "slowdns-key"):
            if command == "slowdns-key":
                new["slowdns_pubkey"] = Path(args[0]).read_text().strip()
                new.pop("slowdns_kcp", None)
                args = args[1:]
            for (key, _), value in zip(SLOWDNS, args):
                if value:
                    new[key] = int(value) if key in ("slowdns_mtu", "slowdns_target") else value
            if new.get("slowdns_target") == 1080:
                new["slowdns_target"] = 22
            # Preview proposed settings without committing a rejected change.
            defaults = ("", 1232, "1.1.1.1", 22, "auto")
            # A profile saved before there were modes, or with none chosen,
            # moves to auto. That alone does not rewrite the file: an
            # upgrade leaves settings as they were, and the mode is saved
            # with the next change.
            unset = new.get("slowdns_mtu_mode") in (None, "")
            if unset:
                new["slowdns_mtu_mode"] = "auto"
            if new["slowdns_mtu_mode"] not in SLOWDNS_MTU_MODES:
                raise ValueError("SlowDNS MTU mode must be stable, adaptive, fixed or auto")
            # An MTU saved by an older version stays valid until it is
            # changed in stable mode, which ignores it, and in auto, which
            # never sizes a session below 512; the other modes start at 512.
            if ((new.get("slowdns_mtu") != old.get("slowdns_mtu")
                 or new["slowdns_mtu_mode"] in ("adaptive", "fixed"))
                    and not 512 <= new.get("slowdns_mtu", 1232) <= 4096):
                raise ValueError("SlowDNS MTU must be between 512 and 4096")
            fields = [str(default if new.get(key) in (None, "") else new[key])
                      for (key, _), default in zip(SLOWDNS, defaults)]
            if any(c in field for field in fields for c in "\r\n\x1f"):
                raise ValueError("invalid separator in SlowDNS settings")
            if command == "slowdns-profile":
                print("\x1f".join(fields))
                return
            if unset and all(new.get(k) == old.get(k)
                             for k in (new.keys() | old.keys()) - {"slowdns_mtu_mode"}):
                new = old
        else:
            raise ValueError(f"unknown operation: {command}")
        if old != new or not SETTINGS.exists():
            ragnar._atomic_json(str(SETTINGS), json.dumps(new, indent=2), mode=0o600)

def core_value(key, text):
    default, low, high = SLOWDNS_CORE[key]
    text = " ".join(text.split())
    if text.lower() in ("", "default"):
        return default
    if key in SLOWDNS_CORE_CHOICES:
        if text.lower() not in (low, high):
            raise ValueError(f"SlowDNS {key} must be {low} or {high}")
        return text.lower()
    try:
        numbers = [int(part) for part in text.split(" ")]
    except ValueError:
        raise ValueError(f"SlowDNS {key} must be a whole number") from None
    if any(not low <= n <= high for n in numbers):
        raise ValueError(f"SlowDNS {key} must be between {low} and {high}")
    if key == "udp_mem":
        if len(numbers) != 3 or numbers != sorted(numbers):
            raise ValueError("SlowDNS udp_mem needs three rising page counts: min pressure max")
        return " ".join(map(str, numbers))
    if len(numbers) != 1:
        raise ValueError(f"SlowDNS {key} must be a single number")
    return numbers[0]


def core_settings(settings):
    """The saved overrides, checked, and the effective values."""
    saved = settings.get("slowdns_core")
    saved = {} if saved is None else saved
    if not isinstance(saved, dict):
        raise ValueError(f"expected an object for slowdns_core in {SETTINGS}")
    custom = {}
    for key, value in saved.items():
        if key == "tcp_fallback":  # the on/off switch of an earlier version
            continue
        if key not in SLOWDNS_CORE:
            raise ValueError(f"unknown SlowDNS core setting: {key}")
        value = core_value(key, "" if value is None else str(value))
        if value != SLOWDNS_CORE[key][0]:
            custom[key] = value
    values = {key: custom.get(key, spec[0]) for key, spec in SLOWDNS_CORE.items()}
    if values["smux_stream"] > values["smux_session"]:
        raise ValueError("SlowDNS smux_stream cannot be larger than smux_session")
    return custom, values


def slowdns_core(args):
    action, args = (args[0], args[1:]) if args else ("show", [])
    with ragnar.account_lock():
        old = read_object(SETTINGS)
        if action in ("set", "reset"):
            new = dict(old)
            saved = {} if action == "reset" else dict(core_settings(old)[0])
            for pair in args if action == "set" else ():
                key, sep, value = pair.partition("=")
                if not sep or key not in SLOWDNS_CORE:
                    raise ValueError(f"unknown SlowDNS core setting: {pair}")
                saved[key] = core_value(key, value)
            custom, _ = core_settings({"slowdns_core": saved})
            new.pop("slowdns_core", None)
            if custom:
                new["slowdns_core"] = custom
            if new != old:
                ragnar._atomic_json(str(SETTINGS), json.dumps(new, indent=2), mode=0o600)
            return
        custom, values = core_settings(old)
    if action == "show":
        # Kernel fields are empty while the panel's own tuning applies.
        print("\x1f".join("" if values[key] is None else str(values[key])
                          for key in SLOWDNS_CORE) + "\x1f" + str(len(custom)))
    elif action == "sysctl":
        for key, names in SLOWDNS_CORE_SYSCTL:
            for name in names if key in custom else ():
                print(f"{name} = {custom[key]}")
        if custom.get("congestion") == "bbr":
            print("net.core.default_qdisc = fq")
        if "congestion" in custom:
            print(f"net.ipv4.tcp_congestion_control = {custom['congestion']}")
    elif action == "offload":
        print(custom.get("offload", ""))
    elif action == "unit":
        # TCP fallback is only useful to the modes that can outgrow a query.
        mode = args[0] if args else old.get("slowdns_mtu_mode") or "auto"
        tcp = mode in ("adaptive", "fixed")
        flags = [f"{flag} {custom[key]}{unit}" for key, flag, unit in SLOWDNS_CORE_FLAGS if key in custom]
        print(" ".join(flags) + "\x1f" + ("yes" if tcp else "no"))
    else:
        raise ValueError(f"unknown operation: slowdns-core {action}")


if __name__ == "__main__":
    try:
        if sys.argv[1] == "validate":
            validate(Path(sys.argv[2]))
        elif sys.argv[1] == "slowdns-core":
            slowdns_core(sys.argv[2:])
        else:
            save_settings(sys.argv[1], sys.argv[2:])
    except (OSError, ValueError) as exc:
        sys.exit(f"Panel state error: {exc}")
