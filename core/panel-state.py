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


if __name__ == "__main__":
    try:
        if sys.argv[1] == "validate":
            validate(Path(sys.argv[2]))
        else:
            save_settings(sys.argv[1], sys.argv[2:])
    except (OSError, ValueError) as exc:
        sys.exit(f"Panel state error: {exc}")
