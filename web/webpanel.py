#!/usr/bin/env python3
"""
Ragnar Web Panel - modern web control plane for the Ragnar VPS panel.

Single file, Python standard library only (Python 3.8+). Two serving modes:
  * fronted (what install.sh sets up): plain HTTP on 127.0.0.1:2053
    under the /panel prefix, reached as https://<domain>/panel through
    HAProxy on 443 - providers like IONOS firewall inbound 2053 before
    it ever reaches the box, but 443 is always open.
  * direct: HTTPS on port 2053 (3x-ui's port) with the panel's own
    domain certificate (<RAGNAR_DIR>/certs/fullchain.pem + privkey.pem).
Env switches: RAGNAR_WEB_BASE, RAGNAR_WEB_BIND, RAGNAR_WEB_NO_TLS,
RAGNAR_WEB_PORT.

All user management goes through core/ragnar.py - the same functions
the terminal menu uses - so the two UIs can never drift apart.

Login credentials live in <RAGNAR_DIR>/web.json (PBKDF2-HMAC-SHA256,
never plaintext). Manage them with:
    python3 webpanel.py --init             # create admin + random password
    python3 webpanel.py --reset-password   # new random password, printed once
    python3 webpanel.py --set-password USER PASS
"""
import base64
import gzip
import hashlib
import hmac
import html
import json
import os
import secrets
import shutil
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "..", "core"))
import ragnar  # noqa: E402

BASE = ragnar.BASE
WEB_JSON = os.path.join(BASE, "web.json")
DEFAULT_PORT = 2053
BASE_PATH = os.environ.get("RAGNAR_WEB_BASE", "").rstrip("/")
SESSION_TTL = 12 * 3600
SERVICES = [
    "haproxy", "xray", "sing-box", "ragnar-wsproxy", "dropbear",
    "ssh", "zivpn", "udp-custom", "badvpn-udpgw", "slowdns",
    "cloudflared", "ragnar-web",
]

_failures = {}  # ip -> (count, locked_until)
_cfg_cache = {"path": None, "mtime": None, "cfg": None}
_cpu_lock = threading.Lock()
_cpu_prev = None  # (total_jiffies, idle_jiffies)


def U(path):
    """Public URL for an app path, honouring the HAProxy prefix."""
    return BASE_PATH + path


# ---------------------------------------------------------------------
# Credentials / sessions (mtime-cached config reads)
# ---------------------------------------------------------------------
def _hash_password(password, salt=None):
    salt = salt or secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, 200_000)
    return salt.hex(), dk.hex()


def load_web_cfg():
    mtime = None
    try:
        mtime = os.stat(WEB_JSON).st_mtime_ns
    except OSError:
        pass
    if (_cfg_cache["cfg"] is not None
            and _cfg_cache["path"] == WEB_JSON
            and _cfg_cache["mtime"] == mtime):
        return dict(_cfg_cache["cfg"])
    cfg = ragnar._read_json(WEB_JSON, {})
    cfg.setdefault("username", "admin")
    cfg.setdefault("port", DEFAULT_PORT)
    if "secret" not in cfg:
        cfg["secret"] = secrets.token_hex(32)
    _cfg_cache.update({"path": WEB_JSON, "mtime": mtime, "cfg": dict(cfg)})
    return cfg


def save_web_cfg(cfg):
    os.makedirs(BASE, exist_ok=True)
    ragnar._atomic_json(WEB_JSON, json.dumps(cfg, indent=2), mode=0o600)
    try:
        mtime = os.stat(WEB_JSON).st_mtime_ns
    except OSError:
        mtime = None
    _cfg_cache.update({"path": WEB_JSON, "mtime": mtime, "cfg": dict(cfg)})


def set_password(username, password):
    cfg = load_web_cfg()
    salt, dk = _hash_password(password)
    cfg.update({"username": username, "salt": salt, "hash": dk})
    save_web_cfg(cfg)
    return cfg


def check_password(username, password):
    cfg = load_web_cfg()
    if username != cfg.get("username") or "hash" not in cfg:
        return False
    _, dk = _hash_password(password, bytes.fromhex(cfg["salt"]))
    return hmac.compare_digest(dk, cfg["hash"])


def make_session(username):
    cfg = load_web_cfg()
    payload = base64.urlsafe_b64encode(json.dumps(
        {"u": username, "s": cfg.get("salt"),
         "exp": int(time.time()) + SESSION_TTL}
    ).encode()).decode()
    sig = hmac.new(cfg["secret"].encode(), payload.encode(),
                   hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def check_session(token):
    try:
        cfg = load_web_cfg()
        payload, sig = token.rsplit(".", 1)
        good = hmac.new(cfg["secret"].encode(), payload.encode(),
                        hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, good):
            return None
        data = json.loads(base64.urlsafe_b64decode(payload.encode()))
        if (data.get("exp", 0) < time.time()
                or data.get("u") != cfg["username"]
                or data.get("s") != cfg.get("salt")):
            return None
        return data["u"]
    except Exception:
        return None


def csrf_token(session_token):
    cfg = load_web_cfg()
    return hmac.new(cfg["secret"].encode(),
                    ("csrf:" + session_token).encode(),
                    hashlib.sha256).hexdigest()[:32]


def login_locked(ip):
    _, until = _failures.get(ip, (0, 0))
    return time.time() < until


def note_login_failure(ip):
    count, _ = _failures.get(ip, (0, 0))
    count += 1
    if count >= 8:
        _failures[ip] = (0, time.time() + 300)
    else:
        _failures[ip] = (count, 0)


# ---------------------------------------------------------------------
# System telemetry & batched service health
# ---------------------------------------------------------------------
def esc(x):
    return html.escape(str(x), quote=True)


def fmt_used(u):
    return ragnar.fmt_gb(int(u.get("used_bytes", 0)))


def fmt_quota(u):
    q = u.get("quota_gb") or 0
    return "Unlimited" if not q else ragnar.fmt_gb(int(q * 1024 ** 3))


def svc_states(units=SERVICES):
    """Check all systemd units in ONE subprocess / D-Bus round-trip."""
    if not units:
        return []
    try:
        out = subprocess.run(
            ["systemctl", "is-active", *units],
            capture_output=True, text=True
        ).stdout.splitlines()
    except OSError:
        out = []
    return [
        (unit, (out[i].strip() == "active") if i < len(out) else False)
        for i, unit in enumerate(units)
    ]


def svc_active(unit):
    res = svc_states([unit])
    return res[0][1] if res else False


def _read_proc_stat():
    try:
        with open("/proc/stat", encoding="utf-8") as fh:
            parts = [int(x) for x in fh.readline().split()[1:9]]
        if len(parts) >= 4:
            idle = parts[3] + (parts[4] if len(parts) > 4 else 0)
            return sum(parts), idle
    except (OSError, ValueError):
        pass
    return None


def _cpu_percent():
    global _cpu_prev
    with _cpu_lock:
        cur = _read_proc_stat()
        if cur is None:
            return None
        if _cpu_prev is None:
            _cpu_prev = cur
            time.sleep(0.02)
            cur2 = _read_proc_stat()
            if cur2 is None:
                return 0.0
            dt = cur2[0] - cur[0]
            di = cur2[1] - cur[1]
            _cpu_prev = cur2
            return round(max(0.0, min(100.0, (dt - di) * 100.0 / dt)), 1) if dt > 0 else 0.0
        dt = cur[0] - _cpu_prev[0]
        di = cur[1] - _cpu_prev[1]
        if dt > 0:
            _cpu_prev = cur
            return round(max(0.0, min(100.0, (dt - di) * 100.0 / dt)), 1)
        return 0.0


def server_info():
    info = {
        "ip": "-", "os": "Linux", "uptime": "-",
        "cpu": "n/a", "cpu_pct": 0,
        "ram": "-", "ram_pct": 0,
        "disk": "-", "disk_pct": 0,
    }
    try:
        with open(os.path.join(BASE, "host"), encoding="utf-8") as fh:
            info["ip"] = fh.read().strip() or "-"
    except OSError:
        pass
    try:
        with open("/etc/os-release", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("PRETTY_NAME="):
                    info["os"] = line.split("=", 1)[1].strip().strip('"')
                    break
    except OSError:
        pass
    try:
        with open("/proc/uptime", encoding="utf-8") as fh:
            secs = int(float(fh.read().split()[0]))
        days, rem = divmod(secs, 86400)
        hours, rem = divmod(rem, 3600)
        mins = rem // 60
        info["uptime"] = f"{days}d {hours}h" if days else f"{hours}h {mins}m"
    except OSError:
        pass
    cpu_p = _cpu_percent()
    if cpu_p is not None:
        info["cpu_pct"] = cpu_p
        info["cpu"] = f"{cpu_p:.1f}%"
    try:
        total = avail = 0
        with open("/proc/meminfo", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    total = int(line.split()[1])
                elif line.startswith("MemAvailable:"):
                    avail = int(line.split()[1])
        if total > 0:
            used = max(0, total - avail)
            info["ram"] = f"{used // 1024} MB / {total // 1024} MB"
            info["ram_pct"] = round(used * 100.0 / total, 1)
    except OSError:
        pass
    try:
        d = shutil.disk_usage("/")
        if d.total > 0:
            info["disk"] = f"{d.used / 2**30:.1f}G / {d.total / 2**30:.1f}G"
            info["disk_pct"] = round(d.used * 100.0 / d.total, 1)
    except OSError:
        pass
    return info


def api_status_payload():
    info = server_info()
    st = ragnar.stats()
    on = ragnar.online_users()
    bw = ragnar.bandwidth()
    today = bw.get("today") or {}
    month = bw.get("month") or {}
    states = svc_states()
    return {
        "info": info,
        "stats": st,
        "online": on,
        "bw_today": today.get("total_f", "n/a"),
        "bw_month": month.get("total_f", "n/a"),
        "services": dict(states),
        "online_services": sum(1 for _, up in states if up),
        "total_services": len(states),
    }


# ---------------------------------------------------------------------
# Signal Atlas web presentation
# ---------------------------------------------------------------------
ICONS = {
    "brand": '<path d="m3 20 9-17 9 17-9-5z"/><path d="M12 3v12"/>',
    "dashboard": '<rect x="3" y="3" width="8" height="8" rx="1.5"/><rect x="13" y="3" width="8" height="5" rx="1.5"/><rect x="13" y="10" width="8" height="11" rx="1.5"/><rect x="3" y="13" width="8" height="8" rx="1.5"/>',
    "ssh": '<path d="m4 17 6-6-6-6"/><path d="M12 19h8"/>',
    "xray": '<path d="M13 2 3 14h8l-1 8 10-12h-8l1-8Z"/>',
    "zivpn": '<path d="M12 22s8-4 8-11V5l-8-3-8 3v6c0 7 8 11 8 11Z"/><path d="m9 12 2 2 4-4"/>',
    "services": '<rect x="3" y="4" width="18" height="6" rx="2"/><rect x="3" y="14" width="18" height="6" rx="2"/><path d="M7 7h.01M7 17h.01M11 7h6M11 17h6"/>',
    "settings": '<path d="M4 21v-7M4 10V3M12 21v-9M12 8V3M20 21v-5M20 12V3"/><path d="M2 14h4M10 8h4M18 16h4"/>',
    "logout": '<path d="M10 17l5-5-5-5M15 12H3"/><path d="M12 3h6a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-6"/>',
    "server": '<rect x="3" y="4" width="18" height="7" rx="2"/><rect x="3" y="13" width="18" height="7" rx="2"/><path d="M7 7.5h.01M7 16.5h.01M11 8h6M11 17h6"/>',
    "ip": '<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3a15 15 0 0 1 0 18M12 3a15 15 0 0 0 0 18"/>',
    "uptime": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "cpu": '<rect x="6" y="6" width="12" height="12" rx="2"/><path d="M9 1v3M15 1v3M9 20v3M15 20v3M1 9h3M1 15h3M20 9h3M20 15h3"/>',
    "disk": '<rect x="3" y="4" width="18" height="16" rx="2"/><path d="M3 14h18M7 17h.01M11 17h.01M15 8h2"/>',
    "users": '<path d="M16 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="10" cy="7" r="4"/><path d="M20 21v-2a4 4 0 0 0-3-3.9M16 3.1a4 4 0 0 1 0 7.8"/>',
    "online": '<path d="M3 12h4l3-8 4 16 3-8h4"/>',
    "bandwidth": '<path d="M3 3v18h18"/><path d="m7 14 4-4 4 3 6-7"/><path d="M17 6h4v4"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "copy": '<rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/>',
    "search": '<circle cx="11" cy="11" r="7"/><path d="m20 20-3.5-3.5"/>',
    "refresh": '<path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/>',
    "check": '<path d="m5 12 5 5L20 7"/>',
    "alert": '<circle cx="12" cy="12" r="9"/><path d="M12 8v4M12 16h.01"/>',
    "palette": '<path d="M12 3a9 9 0 1 0 0 18h1a2 2 0 0 0 1.4-3.4 1.5 1.5 0 0 1 1.1-2.6H17a4 4 0 0 0 4-4c0-4.4-4-8-9-8Z"/><path d="M7.5 11h.01M10 7.5h.01M14.5 7.5h.01M17 11h.01" stroke-width="2.5"/>',
    "layout": '<rect x="3" y="3" width="18" height="18" rx="2"/><path d="M3 9h18M9 21V9"/>',
}

THEMES = ("dark", "light", "orchid", "evergreen", "cobalt", "parchment")
LAYOUTS = ("classic", "sidebar", "bento", "console")
LAYOUT_LABELS = {
    "classic": "Classic",
    "sidebar": "Sidebar",
    "bento": "Bento",
    "console": "Console",
}
PAGE_HEAD = (
    "<script>(function(){try{"
    "var t=localStorage.getItem('ragnar-theme');"
    f"if({json.dumps(THEMES)}.includes(t))document.documentElement.setAttribute('data-theme',t);"
    "var l=localStorage.getItem('ragnar-layout');"
    f"if({json.dumps(LAYOUTS)}.includes(l))document.documentElement.setAttribute('data-layout',l);"
    "}catch(e){}})();</script>"
)

ATLAS_MAP = (
    '<svg class="atlas-map" viewBox="0 0 460 220" preserveAspectRatio="xMidYMid slice" fill="none" stroke="currentColor" '
    'aria-hidden="true" focusable="false"><defs><path id="contour" '
    'd="M-102-24C-83-70-45-48-4-61S71-81 101-46S81 1 108 40S52 71 24 56'
    'S-8 45-43 62S-103 53-93 26S-119 3-102-24Z"/></defs>'
    '<g transform="translate(286 104) rotate(-21)" opacity=".55">'
    + "".join(f'<use href="#contour" transform="scale({s / 10})"/>'
              for s in range(2, 29, 2))
    + '</g><path d="M38 169 166 118 260 144 367 54" stroke-dasharray="3 5"/>'
    '<g fill="var(--surface)" stroke-width="2"><circle cx="38" cy="169" r="4"/>'
    '<circle cx="166" cy="118" r="4"/><circle cx="260" cy="144" r="4"/>'
    '<circle cx="367" cy="54" r="6"/></g><circle cx="367" cy="54" r="12"/></svg>'
)


def icon(name, cls="icon"):
    paths = ICONS.get(name, ICONS["server"])
    return (
        f'<svg class="{cls}" viewBox="0 0 24 24" fill="none" '
        f'stroke="currentColor" stroke-width="1.75" stroke-linecap="round" '
        f'stroke-linejoin="round" aria-hidden="true" focusable="false">'
        f'{paths}</svg>'
    )


def theme_picker():
    options = "".join(f'<option value="{t}">{t.title()}</option>' for t in THEMES)
    return (f'<span class="theme-picker">{icon("palette")}'
            '<select id="theme-select" aria-label="Color theme" title="Color theme" '
            f'onchange="setTheme(this.value)">{options}</select></span>')


def layout_picker():
    options = "".join(
        f'<option value="{lay}">{LAYOUT_LABELS[lay]}</option>' for lay in LAYOUTS
    )
    return (f'<span class="theme-picker layout-picker">{icon("layout")}'
            '<select id="layout-select" aria-label="Panel layout" title="Panel layout" '
            f'onchange="setLayout(this.value)">{options}</select></span>')


CSS = """
:root {
  color-scheme: dark;
  --font-sans: Inter, -apple-system, BlinkMacSystemFont, 'Segoe UI', system-ui, sans-serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace;

  --bg: #111a20;
  --surface: #18252b;
  --surface-2: #203138;
  --surface-3: #2c4146;
  --surface-inset: #121d23;
  --border: #32454c;
  --border-strong: #526b72;

  --text: #f3f1df;
  --text-muted: #c0ced0;
  --text-dim: #9aaeb5;

  --accent: #94e2c8;
  --accent-hover: #b3f2dd;
  --accent-ink: #112a25;
  --accent-soft: rgba(148, 226, 200, 0.12);
  --accent-text: #a4ebd4;

  --ok: #22c55e;
  --ok-bg: rgba(34, 197, 94, 0.13);
  --ok-text: #86efac;

  --warn: #f59e0b;
  --warn-bg: rgba(245, 158, 11, 0.15);
  --warn-text: #fcd34d;

  --danger: #ef4444;
  --danger-bg: rgba(239, 68, 68, 0.14);
  --danger-text: #fca5a5;


}

html[data-theme="light"], html[data-theme="parchment"] {
  color-scheme: light;
  --bg: #f5f2ec;
  --surface: #ffffff;
  --surface-2: #f8f5ef;
  --surface-3: #ede8df;
  --surface-inset: #f3efe8;
  --border: rgba(30, 24, 16, 0.09);
  --border-strong: rgba(30, 24, 16, 0.17);

  --text: #181512;
  --text-muted: #5e574e;
  --text-dim: #696056;

  --accent: #995909;
  --accent-hover: #834a05;
  --accent-ink: #ffffff;
  --accent-soft: rgba(196, 118, 21, 0.11);
  --accent-text: #9e5b08;

  --ok: #16a34a;
  --ok-bg: rgba(22, 163, 74, 0.11);
  --ok-text: #15803d;

  --warn: #d97706;
  --warn-bg: rgba(217, 119, 6, 0.12);
  --warn-text: #b45309;

  --danger: #dc2626;
  --danger-bg: rgba(220, 38, 38, 0.10);
  --danger-text: #b91c1c;


}

html[data-theme="orchid"] {
  --bg: #1b1022;
  --surface: #2b1d34;
  --surface-2: #35243f;
  --surface-3: #463050;
  --surface-inset: #211628;
  --border: #48334f;
  --border-strong: #70567d;
  --text: #f6eafa;
  --text-muted: #d4bfdc;
  --text-dim: #b49fbf;
  --accent: #d7a6ef;
  --accent-hover: #e9c4fb;
  --accent-ink: #28132f;
  --accent-soft: rgba(215, 166, 239, 0.15);
  --accent-text: #e8bcff;
}

html[data-theme="evergreen"] {
  --bg: #0d1c17;
  --surface: #172b23;
  --surface-2: #20372d;
  --surface-3: #2c483a;
  --surface-inset: #10221c;
  --border: #334c3e;
  --border-strong: #597664;
  --text: #e5f3e8;
  --text-muted: #c0d8c5;
  --text-dim: #9cb5a3;
  --accent: #a6d6ab;
  --accent-hover: #c2e9be;
  --accent-ink: #10291b;
  --accent-soft: rgba(166, 214, 171, 0.14);
  --accent-text: #b9e9be;
}

html[data-theme="cobalt"] {
  --bg: #0b1730;
  --surface: #13264a;
  --surface-2: #1a3159;
  --surface-3: #25426f;
  --surface-inset: #0e1e3d;
  --border: #304972;
  --border-strong: #53729e;
  --text: #ecf3ff;
  --text-muted: #c1d1ef;
  --text-dim: #9fb5d8;
  --accent: #73a9ff;
  --accent-hover: #9cc3ff;
  --accent-ink: #0b1a36;
  --accent-soft: rgba(115, 169, 255, 0.17);
  --accent-text: #a3c8ff;
}

html[data-theme="parchment"] {
  --bg: #e8dcc3;
  --surface: #fff5df;
  --surface-2: #f4e8cc;
  --surface-3: #e7d8b9;
  --surface-inset: #f9efd9;
  --border: #d4c3a3;
  --border-strong: #ab9473;
  --text: #30281f;
  --text-muted: #5c4d3a;
  --text-dim: #6e5b40;
  --accent: #65402e;
  --accent-hover: #4a3024;
  --accent-ink: #fff5df;
  --accent-soft: rgba(101, 64, 46, 0.11);
  --accent-text: #643923;
  --ok-text: #245c32;
  --warn-text: #824405;
  --danger-text: #9b2821;
}

* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--text); font: 15px/1.5 var(--font-sans); }
h1, h2, h3, p { margin: 0; }
h1, .showcase-title { font-family: Georgia, 'Times New Roman', serif; font-weight: 400; letter-spacing: -.045em; line-height: 1.02; }
h1 { margin: .17em 0; font-size: clamp(2.6rem, 5vw, 4.8rem); overflow-wrap: anywhere; }
h2, h3 { font-weight: 600; letter-spacing: -.025em; }
h2 { font-size: 1.25rem; }
h3 { font-size: 1.05rem; }
a { color: var(--accent-text); }
button, input, select { font: inherit; }
svg { display: block; width: 18px; height: 18px; }
:focus-visible { outline: 3px solid var(--accent); outline-offset: 3px; }
[hidden] { display: none !important; }
.skip-link { position: absolute; left: 12px; top: -60px; z-index: 10; background: var(--surface); padding: 8px 14px; }
.skip-link:focus { top: 8px; }
.atlas-label, .eyebrow, .node-kv > span, th, .kv-item .k {
  color: var(--text-muted); font: 600 11px/1.5 var(--font-mono); letter-spacing: .09em; text-transform: uppercase;
}
.atlas-label { color: var(--accent-text); }
.atlas-label span { margin: 0 .35em; color: var(--text-dim); }
.mono, .mono-cell, .v, .val, .link-box, .log-viewer, .pill, .health-summary, .sync-label { font-family: var(--font-mono); font-variant-numeric: tabular-nums; }
.topbar { background: var(--surface); border-bottom: 1px solid var(--border); }
.main, .topbar-inner { width: min(1440px, 100%); margin-inline: auto; padding-inline: clamp(16px, 4vw, 64px); }
.topbar-inner { display: grid; grid-template-columns: 1fr auto; align-items: center; padding-top: 16px; }
.brand, .showcase-head { display: inline-flex; align-items: center; gap: 11px; color: var(--text); text-decoration: none; width: fit-content; }
.logo-badge { display: grid; place-items: center; width: 38px; height: 38px; color: var(--accent-ink); background: var(--accent); border-radius: 50%; }
.logo-icon { width: 24px; height: 24px; }
.brand-text { display: grid; line-height: 1.12; gap: 3px; }
.brand-name { font-weight: 760; font-size: 1.02rem; letter-spacing: .14em; }
.brand-sub { font: 11px/1.3 var(--font-mono); color: var(--text-muted); }
.nav { grid-column: 1/-1; order: 3; display: flex; gap: 6px; min-width: 0; margin-top: 12px; overflow-x: auto; }
.nav a { display: flex; align-items: center; gap: 8px; padding: 12px 14px; border-bottom: 2px solid transparent; color: var(--text-muted); font-weight: 550; font-size: 14px; text-decoration: none; white-space: nowrap; }
.nav a small { color: var(--text-dim); font: 10px var(--font-mono); }
.nav a:hover, .logout-link:hover { color: var(--text); background: var(--surface-2); }
.nav a.on { color: var(--accent-text); border-color: var(--accent); background: var(--accent-soft); }
.nav a:focus-visible { outline-offset: -3px; }
.topbar-utils, .login-pickers, .quick-links, .filter-group, .row-actions, .inline, .pw-group, .form-actions { display: flex; align-items: center; gap: 8px; }
.theme-picker { display: inline-flex; position: relative; min-width: 0; }
.theme-picker svg { position: absolute; left: 10px; align-self: center; width: 15px; color: var(--accent-text); pointer-events: none; }
.theme-picker select { width: auto; cursor: pointer; font-size: 13px; padding: 6px 4px 6px 31px; }
.logout-link { display: inline-flex; align-items: center; gap: 6px; text-decoration: none; font-size: 13px; padding: 6px 8px; }
.main { padding-block: 26px 64px; min-width: 0; }
.page-heading { display: grid; grid-template-columns: minmax(0, 1fr) minmax(170px, 30%); overflow: hidden; border: 1px solid var(--border); background: var(--surface); }
.heading-copy { align-self: center; min-width: 0; padding: clamp(20px, 3vw, 42px); }
.page-sub, .login-sub, .showcase-copy, .meta-line, .card .s { color: var(--text-muted); }
.page-sub, .showcase-copy { max-width: 60ch; }
.atlas-plate { position: relative; overflow: hidden; min-height: 130px; background-color: var(--accent-soft); color: var(--accent-text); background-image: linear-gradient(var(--border) 1px, transparent 1px), linear-gradient(90deg, var(--border) 1px, transparent 1px); background-size: 26px 26px; }
.atlas-map { position: absolute; inset: 0; width: 100%; height: 100%; }
.sync-label { display: inline-flex; align-items: center; gap: 7px; font-size: 11px; margin-top: 14px; color: var(--text-muted); }
.sync-label::before, .dot { content: ''; display: inline-block; width: 7px; height: 7px; border-radius: 50%; background: var(--accent); }
.node-strip, .node-meta, .section-heading, .toolbar, .metric-head, .link-head { display: flex; align-items: center; justify-content: space-between; flex-wrap: wrap; gap: 12px; }
.node-strip { border: 1px solid var(--border); border-top: none; padding: 13px clamp(14px, 2.5vw, 38px); }
.node-meta { justify-content: flex-start; column-gap: 24px; }
.node-kv { display: grid; min-width: 0; }
.node-kv strong { font: 550 13px/1.5 var(--font-mono); overflow-wrap: anywhere; }
.node-sep { height: 22px; width: 1px; background: var(--border); }
.quick-links, .filter-group, .form-actions { flex-wrap: wrap; }
.section-heading, .main > h3, .link-group > h3 { margin: 24px 0 12px; }
.dash-grid { display: grid; grid-template-columns: minmax(0, 3fr) minmax(330px, 2fr); gap: clamp(18px, 2.4vw, 36px); }
.dash-grid > *, .settings-grid > *, .kv-item > div, .addform > div, .edit-sheet > * { min-width: 0; }
.cards, .kv-grid { display: grid; gap: 1px; background: var(--border); border: 1px solid var(--border); }
.cards { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.card, .kv-item, .link-item { background: var(--surface); }
.metric-card { padding: clamp(14px, 1.5vw, 24px); display: flex; flex-direction: column; justify-content: space-between; }
.metric-head { flex-wrap: nowrap; color: var(--text-muted); font-size: 13px; }
.metric-icon { color: var(--accent-text); width: 17px; }
.v { margin-top: 12px; font-size: clamp(1.15rem, 1.8vw, 1.7rem); line-height: 1.25; letter-spacing: -.05em; overflow-wrap: anywhere; }
.card .s { font-size: 12px; margin-top: 4px; overflow-wrap: anywhere; }
.meter, .quota-bar { overflow: hidden; background: var(--surface-3); height: 4px; margin-top: 12px; }
.meter > span, .quota-bar > span { display: block; height: 100%; background: var(--accent); }
.meter.warn > span, .quota-bar.warn > span { background: var(--warn); }
.meter.crit > span, .quota-bar.crit > span { background: var(--danger); }
.tblwrap { overflow-x: auto; min-width: 0; border: 1px solid var(--border); background: var(--surface); }
table { width: 100%; border-collapse: collapse; text-align: left; font-size: 13px; }
td, th { padding: 11px 13px; border-bottom: 1px solid var(--border); }
th { background: var(--surface-2); color: var(--text-muted); white-space: nowrap; }
tbody tr:last-child td { border-bottom: 0; }
tbody tr:hover { background: var(--surface-2); }
.mono-cell, td .mono { font-size: 12px; }
.row-actions, .inline { gap: 4px; }
.inline { display: inline-flex; }
.main > .card { padding: 18px; margin-block: 18px; border-left: 3px solid var(--warn); }
.empty-cell { padding: 22px; color: var(--text-muted); }
.dot { margin-inline-end: 6px; }
.on-dot { background: var(--ok); }
.off-dot { background: var(--danger); }
.health-summary, .pill { display: inline-flex; align-items: center; border-radius: 3px; padding: 3px 7px; font-size: 11px; white-space: nowrap; }
.health-summary, .pill.b { color: var(--accent-text); background: var(--accent-soft); }
.pill.g { color: var(--ok-text); background: var(--ok-bg); }
.pill.w { color: var(--warn-text); background: var(--warn-bg); }
.pill.r { color: var(--danger-text); background: var(--danger-bg); }
.btn, .filter-chip { display: inline-flex; justify-content: center; align-items: center; gap: 7px; min-height: 38px; font-weight: 650; font-size: 13px; color: var(--accent-ink); background: var(--accent); border: 1px solid transparent; border-radius: 4px; padding: 8px 13px; text-decoration: none; cursor: pointer; white-space: nowrap; }
.btn:hover { background: var(--accent-hover); }
.btn.sm, .filter-chip { font-size: 12px; padding: 5px 9px; min-height: 30px; }
.btn.grey, .filter-chip { background: var(--surface); border-color: var(--border-strong); color: var(--text-muted); }
.btn.grey:hover, .filter-chip:hover { color: var(--text); background: var(--surface-2); }
.btn.red { background: var(--danger-bg); color: var(--danger-text); }
.btn.red:hover { border-color: var(--danger); }
.btn.copied { background: var(--ok-bg); border-color: var(--ok); color: var(--ok-text); }
.filter-chip.on { border-color: var(--accent); color: var(--accent-text); background: var(--accent-soft); }
.button-icon { width: 14px; height: 14px; flex-shrink: 0; }
input, select { min-width: 0; width: 100%; padding: 9px 10px; border: 1px solid var(--border-strong); border-radius: 4px; background: var(--surface-inset); color: var(--text); }
input::placeholder { color: var(--text-dim); }
label { display: block; color: var(--text-muted); font-size: 13px; margin: 12px 0 5px; }
.pw-group input { flex: 1 1 0; }
.pw-group .btn { flex: none; align-self: stretch; }
.composer-card, .edit-sheet, .settings-grid > .card { margin-top: 20px; background: var(--surface); border: 1px solid var(--border); }
.composer-card, .edit-sheet { display: grid; grid-template-columns: minmax(160px, 1fr) minmax(0, 3fr); }
.sheet-heading { padding: clamp(16px, 2vw, 28px); background: var(--surface-2); border-inline-start: 3px solid var(--accent); overflow-wrap: anywhere; }
.sheet-heading h2, .sheet-heading .v { margin-top: 8px; }
.addform { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(100%, 160px), 1fr)); gap: 12px; align-items: end; }
.addform label { margin-top: 0; }
.addform, .edit-sheet form, .settings-grid > .card { padding: clamp(16px, 2vw, 28px); }
.toolbar { justify-content: flex-start; margin: 16px 0 12px; }
.search-box { position: relative; max-width: 100%; }
.search-box svg { position: absolute; left: 10px; top: 50%; transform: translateY(-50%); color: var(--text-dim); width: 16px; }
.search-box input { padding-left: 34px; font-size: 14px; }
.edit-sheet { max-width: 900px; grid-template-columns: minmax(180px, 2fr) minmax(0, 3fr); }
.form-actions { margin-top: 20px; }
.settings-grid, .kv-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); }
.settings-grid { gap: 16px; align-items: start; }
.settings-grid h2 { margin-top: 4px; }
.meta-line { font-size: 14px; margin: 10px 0; overflow-wrap: anywhere; }
.log-viewer, .link-box { background: var(--surface-inset); padding: 12px; overflow-wrap: anywhere; font-size: 12px; }
.log-viewer { white-space: pre-wrap; max-height: 240px; overflow: auto; margin-top: 12px; }
.kv-grid { margin-bottom: 24px; }
.kv-item { display: flex; align-items: center; justify-content: space-between; gap: 10px; padding: 16px; }
.val { overflow-wrap: anywhere; font-size: 14px; margin-top: 3px; }
.link-item { border: 1px solid var(--border); border-left: 3px solid var(--accent); padding: 12px; margin-bottom: 8px; }
.link-head { margin-bottom: 8px; }
.msg, .msg-inner { display: flex; align-items: center; gap: 9px; }
.msg { justify-content: space-between; margin: 14px 0; padding: 10px 14px; background: var(--ok-bg); color: var(--ok-text); border-left: 3px solid var(--ok); overflow-wrap: anywhere; }
.msg.err { background: var(--danger-bg); color: var(--danger-text); border-color: var(--danger); }
.msg svg { flex: none; }
.msg-close { background: transparent; color: inherit; font-size: 22px; border: 0; cursor: pointer; }

.login-body { display: grid; place-items: center; min-height: 100vh; }
.login-shell { width: min(940px, 100%); padding: clamp(14px, 3vw, 40px); }
.login-split { display: grid; grid-template-columns: 1fr 1fr; border: 1px solid var(--border-strong); background: var(--surface); }
.login-showcase { display: flex; flex-direction: column; background: var(--surface-2); min-width: 0; }
.showcase-head, .cover-type { margin: 28px clamp(20px, 3vw, 44px); }
.showcase-title { margin: 10px 0; font-size: clamp(3.5rem, 7vw, 6.5rem); }
.showcase-title span { color: var(--accent-text); }
.login-showcase .atlas-plate { flex: 1; }
.login-card { padding: clamp(22px, 4vw, 54px); align-self: center; min-width: 0; }
.login-card h1 { font-size: clamp(2.5rem, 4.5vw, 4.3rem); }
.login-sub { margin-block: 12px 20px; }
.login-card .btn[type=submit] { margin-top: 20px; width: 100%; justify-content: space-between; }
.login-pickers { flex-wrap: wrap; margin-top: 26px; padding-top: 16px; border-top: 1px solid var(--border); }

html[data-layout="bento"] .dash-grid { grid-template-columns: minmax(0, 1fr); }
html[data-layout="bento"] .cards { grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; background: none; border: 0; }
html[data-layout="bento"] .metric-card { border: 1px solid var(--border); border-radius: 12px; }
html[data-layout="bento"] .page-heading, html[data-layout="bento"] .login-split { border-radius: 16px; overflow: hidden; }
html[data-layout="console"] body { font-family: var(--font-mono); font-size: 14px; }
html[data-layout="console"] h1, html[data-layout="console"] .showcase-title { font-family: inherit; font-size: clamp(2rem, 3vw, 3.3rem); }
html[data-layout="console"] .page-heading { grid-template-columns: 1fr; border-inline-start: 3px solid var(--accent); }
html[data-layout="console"] .heading-copy { padding: 16px; }
html[data-layout="console"] .atlas-plate { display: none; }
html[data-layout="console"] .metric-card, html[data-layout="console"] td { padding: 8px 10px; }
html[data-layout="console"] .dash-grid { grid-template-columns: minmax(0, 1fr); }
html[data-layout="console"] .cards { grid-template-columns: repeat(4, minmax(0, 1fr)); }
html[data-layout="sidebar"] .login-split { grid-template-columns: minmax(0, .8fr) minmax(0, 1.2fr); }
@media (min-width: 1080px) {
  html[data-layout="sidebar"] .app-body { display: grid; grid-template-columns: 208px minmax(0, 1fr); min-height: 100vh; }
  html[data-layout="sidebar"] .topbar { border-right: 1px solid var(--border); }
  html[data-layout="sidebar"] .topbar-inner { position: sticky; top: 0; max-height: 100vh; overflow-y: auto; display: flex; align-items: stretch; flex-direction: column; padding: 24px 14px; }
  html[data-layout="sidebar"] .nav { flex-direction: column; }
  html[data-layout="sidebar"] .nav small { margin-left: auto; }
  html[data-layout="sidebar"] .topbar-utils { order: 4; flex-wrap: wrap; margin-top: 20px; }
  html[data-layout="sidebar"] .main { padding-inline: clamp(18px, 2.2vw, 38px); }
}
@media (max-width: 1050px) {
  .dash-grid { grid-template-columns: minmax(0, 1fr); gap: 0; }
  .cards { grid-template-columns: repeat(4, minmax(0, 1fr)); }
}
@media (max-width: 760px) {
  .account-index, .account-index tbody { display: block; }
  .account-index thead { position: absolute; width: 1px; height: 1px; clip-path: inset(50%); overflow: hidden; }
  .account-index tr[data-user] { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px 16px; padding: 14px; border-bottom: 1px solid var(--border); }
  .account-index td { border: 0; padding: 0; overflow-wrap: anywhere; }
  .account-index td:first-child, .account-index td:last-child { grid-column: 1/-1; }
  .account-index td:first-child { font-size: 15px; }
  .account-index td[data-label]::before { content: attr(data-label); display: block; color: var(--text-muted); font: 11px/1.6 var(--font-sans); }
  .account-index .row-actions, .account-index .inline { flex-wrap: wrap; }
  .account-index .empty-cell { padding: 14px; }
  .nav a { padding: 10px; }
  .nav small, .logout-link span { display: none; }
  .cards, html[data-layout] .cards { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .page-heading { grid-template-columns: minmax(0, 1fr) 22%; }
  .composer-card, .edit-sheet, .settings-grid, .kv-grid { grid-template-columns: minmax(0, 1fr); }
  .sheet-heading { padding-block: 14px; }
  .settings-grid { gap: 0; }
  .main { padding-top: 16px; }
  .login-split, html[data-layout="sidebar"] .login-split { grid-template-columns: minmax(0, 1fr); }
  .login-showcase { position: relative; isolation: isolate; overflow: hidden; }
  .showcase-head { margin: 18px 22px 0; }
  .cover-type { margin: 16px 22px; max-width: 66%; }
  .cover-type .atlas-label, .showcase-copy { display: none; }
  .showcase-title { font-size: 2.6rem; margin: 0; }
  .showcase-title br { display: none; }
  .login-showcase .atlas-plate { position: absolute; inset: 0 0 0 auto; width: 30%; min-height: 0; z-index: -1; }
}
@media (max-width: 520px) {
  .topbar-inner { grid-template-columns: 1fr; padding-top: 12px; gap: 10px; }
  .topbar-utils { flex-wrap: wrap; }
  .logout-link { margin-left: auto; }
  .nav { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 2px; margin-top: 0; }
  .nav a { padding: 8px 4px; font-size: 12px; }
  .page-heading { grid-template-columns: 1fr; }
  .page-heading .atlas-plate { display: none; }
  .node-meta { gap: 12px; }
  .node-sep { display: none; }
  .quick-links { gap: 5px; }
  input, select { font-size: 16px; }
}
"""

CLIENT_JS = """
var themeSelect = document.getElementById('theme-select');
if (themeSelect) themeSelect.value = document.documentElement.getAttribute('data-theme') || 'dark';
function setTheme(theme) {
  document.documentElement.setAttribute('data-theme', theme);
  try { localStorage.setItem('ragnar-theme', theme); } catch (e) {}
}
var layoutSelect = document.getElementById('layout-select');
if (layoutSelect) layoutSelect.value = document.documentElement.getAttribute('data-layout') || 'classic';
function setLayout(layout) {
  document.documentElement.setAttribute('data-layout', layout);
  try { localStorage.setItem('ragnar-layout', layout); } catch (e) {}
}
function toggleLoginPw(btn) {
  var inp = document.getElementById('login-pass');
  if (!inp) return;
  var show = inp.type === 'password';
  inp.type = show ? 'text' : 'password';
  btn.textContent = show ? 'Hide' : 'Show';
}
function copyText(text, btn) {
  function done() {
    if (!btn) return;
    var orig = btn.getAttribute('data-orig') || btn.textContent;
    btn.setAttribute('data-orig', orig);
    btn.textContent = 'Copied!';
    btn.classList.add('copied');
    setTimeout(function() {
      btn.textContent = orig;
      btn.classList.remove('copied');
    }, 1500);
  }
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done).catch(function() { fallbackCopy(text, done); });
  } else {
    fallbackCopy(text, done);
  }
}
function fallbackCopy(text, cb) {
  var ta = document.createElement('textarea');
  ta.value = text;
  ta.style.position = 'fixed';
  ta.style.opacity = '0';
  document.body.appendChild(ta);
  ta.focus();
  ta.select();
  try { document.execCommand('copy'); if (cb) cb(); } catch (e) {}
  document.body.removeChild(ta);
}
function copyById(id, btn) {
  var el = document.getElementById(id);
  if (el) copyText(el.innerText || el.textContent, btn);
}
function copyAllLinks(btn) {
  var boxes = document.querySelectorAll('.link-item:not([hidden]) .link-box');
  var out = [];
  boxes.forEach(function(b) { out.push((b.innerText || b.textContent).trim()); });
  if (out.length) copyText(out.join('\\n'), btn);
}
function genPass(btn) {
  var chars = 'abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789';
  var arr = new Uint32Array(12);
  if (window.crypto && window.crypto.getRandomValues) window.crypto.getRandomValues(arr);
  var out = '';
  for (var i = 0; i < 12; i++) out += chars[(arr[i] || Math.floor(Math.random() * 999)) % chars.length];
  var inp = btn.parentElement.querySelector('input');
  if (inp) { inp.type = 'text'; inp.value = out; inp.focus(); }
}
function filterUsers() {
  var q = (document.getElementById('user-search') || {}).value || '';
  q = q.toLowerCase().trim();
  var activeChip = document.querySelector('.filter-chip.on');
  var st = activeChip ? activeChip.getAttribute('data-filter') : 'all';
  var rows = document.querySelectorAll('tr[data-user]');
  var shown = 0;
  rows.forEach(function(r) {
    var name = r.getAttribute('data-user') || '';
    var rstate = r.getAttribute('data-state') || '';
    var exp = r.getAttribute('data-expiring') === '1';
    var okQ = !q || name.indexOf(q) !== -1;
    var okS = (st === 'all') || (st === rstate) || (st === 'expiring' && exp);
    var vis = okQ && okS;
    r.hidden = !vis;
    if (vis) shown++;
  });
  var cnt = document.getElementById('visible-count');
  if (cnt) cnt.textContent = shown + ' shown';
}
function setUserFilter(chip) {
  document.querySelectorAll('.filter-chip').forEach(function(c) { c.classList.remove('on'); });
  chip.classList.add('on');
  filterUsers();
}
function filterProto(chip, proto) {
  document.querySelectorAll('.filter-chip').forEach(function(c) { c.classList.remove('on'); });
  chip.classList.add('on');
  document.querySelectorAll('.link-item').forEach(function(item) {
    item.hidden = (proto !== 'ALL' && item.getAttribute('data-proto') !== proto);
  });
}
"""

PAGE_SUBTITLES = {
    "dashboard": "Real-time node telemetry, traffic accounting, and daemon health.",
    "ssh": "Manage OpenSSH, Dropbear, WebSocket, and SlowDNS tunnel accounts.",
    "xray": "Provision multi-protocol VLESS, VMess, Trojan, Shadowsocks, and AnyTLS users.",
    "zivpn": "Manage UDP Hysteria / ZIVPN tunnel credentials and expirations.",
    "services": "Inspect systemd unit health, restart daemons, and view SlowDNS keys.",
    "settings": "Configure web administrator credentials and run in-place panel updates.",
}


def _is_error_flash(text):
    low = text.lower()
    return any(k in low for k in ("error:", "wrong", "missing", "unknown", "bad ", "failed"))


def _meter_cls(pct):
    if pct >= 88:
        return "meter crit"
    if pct >= 72:
        return "meter warn"
    return "meter"


def layout(title, active, body, flash="", page_icon="server", extra_js=""):
    nav = [
        (U("/"), "dashboard", "Dashboard", "dashboard"),
        (U("/ssh"), "ssh", "SSH & SSL", "ssh"),
        (U("/xray"), "xray", "Xray", "xray"),
        (U("/zivpn"), "zivpn", "ZIVPN", "zivpn"),
        (U("/services"), "services", "Services", "services"),
        (U("/settings"), "settings", "Settings", "settings"),
    ]
    nav_items = []
    section = "Workspace"
    for index, (href, key, label, icon_name) in enumerate(nav, 1):
        if key == active:
            section = f"{index:02} / {label}"
        on_cls = " on" if key == active else ""
        aria = ' aria-current="page"' if key == active else ""
        nav_items.append(
            f'<a href="{href}" class="nav-link{on_cls}"{aria}>'
            f'{icon(icon_name, "nav-icon")}<span>{label}</span>'
            f'<small aria-hidden="true">{index:02}</small></a>'
        )
    links = "".join(nav_items)

    msg = ""
    if flash:
        is_err = _is_error_flash(flash)
        m_cls = "msg err" if is_err else "msg"
        m_ico = icon("alert" if is_err else "check")
        msg = (
            f'<div class="{m_cls}" role="status">'
            f'<div class="msg-inner">{m_ico}<span>{esc(flash)}</span></div>'
            f'<button class="msg-close" type="button" aria-label="Dismiss" '
            f'onclick="this.parentElement.remove()">&times;</button></div>'
        )

    subtitle = PAGE_SUBTITLES.get(active, "Ragnar VPS Management Console")
    sync_indicator = (
        '<span class="sync-label" id="sync-clock">Live · 15s</span>'
        if active == "dashboard" else ""
    )

    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="Ragnar VPS Management Panel - {esc(title)}">
<title>{esc(title)} - Ragnar Panel</title>{PAGE_HEAD}<style>{CSS}</style></head>
<body class="app-body"><a class="skip-link" href="#main">Skip to content</a>
<header class="topbar"><div class="topbar-inner">
<a class="brand" href="{U('/')}"><span class="logo-badge">{icon("brand", "logo-icon")}</span>
<span class="brand-text"><span class="brand-name">RAGNAR</span><span class="brand-sub">Signal Atlas</span></span></a>
<nav class="nav" aria-label="Primary navigation">{links}</nav>
<div class="topbar-utils">
{layout_picker()}
{theme_picker()}
<a class="logout-link" href="{U('/logout')}" aria-label="Log out">{icon("logout", "nav-icon")}<span>Logout</span></a>
</div></div></header>
<main class="main" id="main"><div class="page-heading">
<div class="heading-copy"><div class="atlas-label">Workspace index <span>/</span> {esc(section)}</div>
<h1>{esc(title)}</h1><p class="page-sub">{esc(subtitle)}</p>{sync_indicator}</div>
<div class="atlas-plate" aria-hidden="true">{ATLAS_MAP}</div></div>{msg}{body}</main>
<script>{CLIENT_JS}{extra_js}</script></body></html>"""


def login_page(error=""):
    err = ""
    if error:
        err = (f'<div class="msg err" role="alert"><div class="msg-inner">'
               f'{icon("alert")}<span>{esc(error)}</span></div></div>')
    return f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="description" content="Sign in to Ragnar VPS Management Panel">
<title>Login - Ragnar Panel</title>{PAGE_HEAD}<style>{CSS}</style></head>
<body class="login-body"><main class="login-shell"><div class="login-split">
<div class="login-showcase">
<div class="showcase-head"><span class="logo-badge">{icon("brand", "logo-icon")}</span>
<span class="brand-text"><span class="brand-name">RAGNAR</span><span class="brand-sub">by @farisbazed</span></span></div>
<div class="cover-type"><div class="atlas-label">Network operations</div>
<div class="showcase-title">Signal <br>Atlas<span>.</span></div>
<p class="showcase-copy">Your node, accounts, and services in one workspace.</p></div>
<div class="atlas-plate" aria-hidden="true">{ATLAS_MAP}</div></div>
<div class="login-card">
<div class="atlas-label">Access <span>/</span> Administrator</div>
<h1>Sign in</h1>
<p class="login-sub">Use your panel credentials to open the workspace.</p>{err}
<form method="post" action="{U('/login')}">
<label for="login-user">Username</label><input id="login-user" name="username" autocomplete="username" required>
<label for="login-pass">Password</label>
<div class="pw-group"><input id="login-pass" name="password" type="password" autocomplete="current-password" required>
<button class="btn sm grey" type="button" onclick="toggleLoginPw(this)">Show</button></div>
<button class="btn" id="login-submit" type="submit">Sign in <span aria-hidden="true">→</span></button></form>
<div class="login-pickers">{layout_picker()}{theme_picker()}</div>
</div></div></main><script>{CLIENT_JS}</script></body></html>"""


def _filter_toolbar(total_count, include_online=True):
    online_btn = (
        '<button type="button" class="filter-chip" data-filter="online" '
        'onclick="setUserFilter(this)">Online</button>'
        if include_online else ""
    )
    return (
        f'<div class="toolbar">'
        f'<div class="search-box">{icon("search")}'
        f'<input id="user-search" type="search" aria-label="Filter by username" placeholder="Filter by username…" '
        f'oninput="filterUsers()" autocomplete="off"></div>'
        f'<div class="filter-group">'
        f'<button type="button" class="filter-chip on" data-filter="all" '
        f'onclick="setUserFilter(this)">All ({total_count})</button>'
        f'{online_btn}'
        f'<button type="button" class="filter-chip" data-filter="expiring" '
        f'onclick="setUserFilter(this)">Expiring &le;3d</button>'
        f'<button type="button" class="filter-chip" data-filter="disabled" '
        f'onclick="setUserFilter(this)">Disabled</button>'
        f'<span id="visible-count" class="eyebrow" style="margin-left:6px">'
        f'{total_count} shown</span></div></div>'
    )


def _days_badge(days):
    if days < 0:
        return f'<span class="pill r">expired ({days}d)</span>'
    if days <= 3:
        return f'<span class="pill w">{days}d</span>'
    return f'<span class="mono">{days}d</span>'


def _quota_cell(u):
    used_b = int(u.get("used_bytes", 0))
    quota_gb = float(u.get("quota_gb") or 0)
    used_s = esc(fmt_used(u))
    if quota_gb <= 0:
        return f'<td data-label="Used" class="mono-cell">{used_s}</td><td data-label="Quota" class="mono-cell">Unlimited</td>'
    limit_b = quota_gb * (1024 ** 3)
    pct = min(100.0, round(used_b * 100.0 / limit_b, 1)) if limit_b > 0 else 0.0
    q_cls = "quota-bar crit" if pct >= 90 else ("quota-bar warn" if pct >= 75 else "quota-bar")
    return (
        f'<td data-label="Used" class="quota-cell">{used_s}'
        f'<div class="{q_cls}"><span style="width:{pct}%"></span></div></td>'
        f'<td data-label="Quota" class="mono-cell">{esc(fmt_quota(u))}</td>'
    )


def user_table(rows, kind, csrf):
    """Shared SSH/Xray user table with search/filter attributes and row actions."""
    head = ("<thead><tr><th>User</th><th>Expires</th><th>Left</th><th>Used</th>"
            "<th>Quota</th><th>IP limit</th><th>Status</th><th>Actions</th></tr></thead>")
    out = []
    for name, u in rows.items():
        live = u.get("live")
        enabled = u.get("enabled", True)
        d_left = int(u.get("days_left", 0))
        if not enabled:
            status = '<span class="pill r">disabled</span>'
            rstate = "disabled"
        elif live not in (None, "-", 0):
            status = f'<span class="pill g">online: {esc(live)}</span>'
            rstate = "online"
        else:
            status = '<span class="pill b">active</span>'
            rstate = "active"
        exp_attr = "1" if enabled and d_left <= 3 else "0"
        toggle = "enable" if not enabled else "disable"
        extra_link = ""
        if kind == "xray":
            extra_link = f'<a class="btn sm grey" href="{U("/xray/links")}?u={esc(urllib.parse.quote(name, safe=""))}">Links</a> '
        elif kind == "ssh":
            extra_link = f'<a class="btn sm grey" href="{U("/ssh/info")}?u={esc(urllib.parse.quote(name, safe=""))}">Info</a> '
        out.append(
            f'<tr data-user="{esc(name.lower())}" data-state="{rstate}" data-expiring="{exp_attr}">'
            f'<td class="mono-cell"><b>{esc(name)}</b></td>'
            f'<td data-label="Expires" class="mono-cell">{esc(u["expiry"])}</td>'
            f'<td data-label="Left">{_days_badge(d_left)}</td>'
            f"{_quota_cell(u)}"
            f'<td data-label="IP limit" class="mono-cell">{esc(u.get("ip_limit") or "∞")}</td>'
            f'<td data-label="Status">{status}</td>'
            f'<td><div class="row-actions">{extra_link}'
            f'<a class="btn sm" href="{U("/" + kind + "/edit")}?u={esc(urllib.parse.quote(name, safe=""))}">Edit</a>'
            f'<form class="inline" method="post" action="{U("/" + kind + "/action")}">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            f'<input type="hidden" name="user" value="{esc(name)}">'
            f'<button class="btn sm grey" name="op" value="renew30" title="Extend 30 days">+30d</button>'
            f'<button class="btn sm grey" name="op" value="{toggle}">{toggle}</button>'
            f'<button class="btn sm red" name="op" value="delete" '
            f'onclick="return confirm({esc(json.dumps(f"Delete {name}?"))})">delete</button>'
            f"</form></div></td></tr>"
        )
    empty_row = '<tr><td colspan="8" class="empty-cell">No accounts provisioned yet. Use the composer above to create one.</td></tr>'
    return (
        _filter_toolbar(len(rows), include_online=True)
        + f'<div class="tblwrap"><table class="account-index">{head}<tbody>'
        + ("".join(out) or empty_row)
        + "</tbody></table></div>"
    )


def add_user_form(kind, csrf):
    pw = ""
    if kind in ("ssh", "zivpn"):
        pw = (
            '<div><label for="add-password">Password</label><div class="pw-group">'
            '<input id="add-password" name="password" required placeholder="Password">'
            '<button class="btn sm grey" type="button" onclick="genPass(this)">Generate</button>'
            "</div></div>"
        )
    uuid_field = ""
    if kind == "xray":
        uuid_field = (
            '<div><label for="add-uuid">Custom UUID (VLESS/VMess, optional)</label>'
            '<input id="add-uuid" name="uuid" placeholder="Auto-generated if blank" autocomplete="off"></div>'
        )
    quota = ""
    if kind in ("ssh", "xray"):
        quota = (
            '<div><label for="add-quota">Quota GB (0 = unlimited)</label>'
            '<input id="add-quota" name="quota" type="number" step="any" value="0" min="0"></div>'
            '<div><label for="add-limit">IP limit (0 = unlimited)</label>'
            '<input id="add-limit" name="iplimit" type="number" value="0" min="0"></div>'
        )
    return f"""<section class="composer-card"><div class="sheet-heading">
<div class="atlas-label">01 / Provision</div><h2>New {esc(kind.upper())} account</h2></div>
<form class="addform" method="post" action="{U('/' + kind + '/action')}">
<input type="hidden" name="csrf" value="{csrf}">
<div><label for="add-user">Username</label><input id="add-user" name="user" placeholder="e.g. client01" required></div>{pw}{uuid_field}
<div><label for="add-days">Days</label><input id="add-days" name="days" type="number" value="30" min="1"></div>
{quota}<button class="btn" name="op" value="create" type="submit">{icon("plus", "button-icon")}Create user</button>
</form></section>"""


def page_dashboard(csrf, flash=""):
    info = server_info()
    stats = ragnar.stats()
    online = ragnar.online_users()
    bw = ragnar.bandwidth()
    today = bw.get("today") or {}
    month = bw.get("month") or {}

    node_strip = (
        f'<section class="node-strip"><div class="node-meta">'
        f'<div class="node-kv"><span>Primary Host</span><strong>{esc(info["ip"])}</strong></div>'
        f'<div class="node-sep"></div>'
        f'<div class="node-kv"><span>Platform</span><strong>{esc(info["os"])}</strong></div>'
        f'<div class="node-sep"></div>'
        f'<div class="node-kv"><span>System Uptime</span><strong>{esc(info["uptime"])}</strong></div>'
        f'</div><div class="quick-links">'
        f'<a class="btn sm grey" href="{U("/ssh")}">{icon("plus", "button-icon")}SSH User</a>'
        f'<a class="btn sm grey" href="{U("/xray")}">{icon("plus", "button-icon")}Xray User</a>'
        f'<a class="btn sm grey" href="{U("/zivpn")}">{icon("plus", "button-icon")}ZIVPN User</a>'
        f'</div></section>'
    )

    cards = [
        ("Server IP", info["ip"], info["os"], "ip", None, "stat-ip"),
        ("CPU load", info["cpu"], f"Uptime {info['uptime']}", "cpu", info["cpu_pct"], "stat-cpu"),
        ("Memory", info["ram"], f"{info['ram_pct']}% allocated", "uptime", info["ram_pct"], "stat-ram"),
        ("Disk", info["disk"], f"{info['disk_pct']}% mounted /", "disk", info["disk_pct"], "stat-disk"),
        ("Total accounts", str(stats.get("total", 0)),
         f"SSH {stats.get('ssh', 0)} · Xray {stats.get('vless', 0)} · ZIVPN {stats.get('zivpn', 0)}",
         "users", None, "stat-users"),
        ("Active sessions", str(online.get("online", 0)),
         "Live SSH + Xray streams", "online", None, "stat-online"),
        ("Bandwidth today", today.get("total_f", "n/a"),
         "Combined daily transfer", "bandwidth", None, "stat-bwtoday"),
        ("Bandwidth month", month.get("total_f", "n/a"),
         "Combined 30-day transfer", "bandwidth", None, "stat-bwmonth"),
    ]
    card_parts = []
    for k, v, s, icon_name, pct, cid in cards:
        meter_html = ""
        if pct is not None:
            meter_html = f'<div class="{_meter_cls(pct)}"><span data-meter="{cid}" style="width:{pct}%"></span></div>'
        card_parts.append(
            f'<section class="card metric-card"><div><div class="metric-head">'
            f'<div class="k">{esc(k)}</div><span class="metric-icon-wrap">'
            f'{icon(icon_name, "metric-icon")}</span></div>'
            f'<div class="v" id="{cid}">{esc(v)}</div>'
            f'<div class="s">{esc(s)}</div></div>{meter_html}</section>'
        )
    card_html = "".join(card_parts)

    service_states = svc_states()
    online_services = sum(1 for _, is_up in service_states if is_up)
    svc_rows = []
    for s, is_up in service_states:
        dot_cls = "on-dot" if is_up else "off-dot"
        st_lbl = "ONLINE" if is_up else "OFFLINE"
        svc_rows.append(
            f'<tr data-svc="{esc(s)}"><td class="mono-cell"><b>{esc(s)}</b></td>'
            f'<td><span class="dot {dot_cls}"></span><span class="svc-txt mono">{st_lbl}</span></td>'
            f'<td style="text-align:right">'
            f'<form class="inline" method="post" action="{U("/services/restart")}">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            f'<input type="hidden" name="unit" value="{esc(s)}">'
            f'<input type="hidden" name="from" value="dashboard">'
            f'<button class="btn sm grey" type="submit">{icon("refresh", "button-icon")}Restart</button>'
            f"</form></td></tr>"
        )
    svc_html = "".join(svc_rows)

    dash_js = f"""
(function() {{
  var apiUrl = "{U('/api/status')}";
  function refreshDash() {{
    if (document.hidden) return;
    fetch(apiUrl, {{ credentials: 'same-origin' }}).then(function(r) {{
      return r.ok ? r.json() : null;
    }}).then(function(d) {{
      if (!d) return;
      var set = function(id, v) {{ var e = document.getElementById(id); if (e && v !== undefined) e.textContent = v; }};
      set('stat-cpu', d.info.cpu);
      set('stat-ram', d.info.ram);
      set('stat-disk', d.info.disk);
      set('stat-users', String(d.stats.total || 0));
      set('stat-online', String(d.online.online || 0));
      set('stat-bwtoday', d.bw_today);
      set('stat-bwmonth', d.bw_month);
      var hs = document.getElementById('health-badge');
      if (hs) hs.textContent = d.online_services + ' / ' + d.total_services + ' healthy';
      var sc = document.getElementById('sync-clock');
      if (sc) sc.textContent = 'Synced ' + new Date().toLocaleTimeString([], {{hour:'2-digit', minute:'2-digit', second:'2-digit'}});
      [['stat-cpu', d.info.cpu_pct], ['stat-ram', d.info.ram_pct], ['stat-disk', d.info.disk_pct]].forEach(function(p) {{
        var m = document.querySelector('[data-meter="' + p[0] + '"]');
        if (m) m.style.width = (p[1] || 0) + '%';
      }});
      if (d.services) {{
        Object.keys(d.services).forEach(function(u) {{
          var row = document.querySelector('tr[data-svc="' + u + '"]');
          if (!row) return;
          var up = d.services[u];
          var dot = row.querySelector('.dot');
          var txt = row.querySelector('.svc-txt');
          if (dot) dot.className = 'dot ' + (up ? 'on-dot' : 'off-dot');
          if (txt) txt.textContent = up ? 'ONLINE' : 'OFFLINE';
        }});
      }}
    }}).catch(function() {{}});
  }}
  setInterval(refreshDash, 15000);
}})();
"""
    return layout(
        "Dashboard", "dashboard",
        f'{node_strip}<div class="dash-grid">'
        f'<div class="dash-metrics"><div class="section-heading"><h2>Node telemetry</h2>'
        f'<span class="atlas-label">{len(cards):02} readings</span></div><div class="cards">{card_html}</div></div>'
        f'<div class="dash-services"><div class="section-heading"><div><h2>Service status</h2></div>'
        f'<span class="health-summary" id="health-badge">{online_services} / '
        f'{len(service_states)} healthy</span></div><div class="tblwrap">'
        f'<table class="svc-table"><thead><tr><th>Daemon Unit</th><th>State</th>'
        f'<th style="text-align:right">Control</th></tr></thead>'
        f"<tbody>{svc_html}</tbody></table></div></div></div>",
        flash, page_icon="dashboard", extra_js=dash_js,
    )


def page_users(kind, csrf, flash=""):
    titles = {"ssh": "SSH & SSL users", "xray": "Xray users",
              "zivpn": "ZIVPN users"}
    rows = ragnar._list_rows(kind)
    if kind == "zivpn":
        head = ("<thead><tr><th>User</th><th>Expires</th><th>Left</th>"
                "<th>Status</th><th>Actions</th></tr></thead>")
        body_rows = []
        for n, u in rows.items():
            enabled = u.get("enabled", True)
            d_left = int(u.get("days_left", 0))
            st_pill = ('<span class="pill b">active</span>' if enabled
                       else '<span class="pill r">disabled</span>')
            rstate = "active" if enabled else "disabled"
            exp_attr = "1" if enabled and d_left <= 3 else "0"
            toggle = "enable" if not enabled else "disable"
            body_rows.append(
                f'<tr data-user="{esc(n.lower())}" data-state="{rstate}" data-expiring="{exp_attr}">'
                f'<td class="mono-cell"><b>{esc(n)}</b></td><td data-label="Expires" class="mono-cell">{esc(u["expiry"])}</td>'
                f'<td data-label="Left">{_days_badge(d_left)}</td><td data-label="Status">{st_pill}</td>'
                f'<td><div class="row-actions">'
                f'<a class="btn sm" href="{U("/zivpn/edit")}?u={esc(urllib.parse.quote(n, safe=""))}">Edit</a>'
                f'<form class="inline" method="post" action="{U("/zivpn/action")}">'
                f'<input type="hidden" name="csrf" value="{csrf}">'
                f'<input type="hidden" name="user" value="{esc(n)}">'
                f'<button class="btn sm grey" name="op" value="renew30" title="Extend 30 days">+30d</button>'
                f'<button class="btn sm grey" name="op" value="{toggle}">{toggle}</button>'
                f'<button class="btn sm red" name="op" value="delete" '
                f'onclick="return confirm({esc(json.dumps(f"Delete {n}?"))})">delete</button>'
                f"</form></div></td></tr>"
            )
        empty_row = '<tr><td colspan="5" class="empty-cell">No accounts provisioned yet. Use the composer above to create one.</td></tr>'
        table = (
            _filter_toolbar(len(rows), include_online=False)
            + f'<div class="tblwrap"><table class="account-index">{head}<tbody>'
            + ("".join(body_rows) or empty_row)
            + "</tbody></table></div>"
        )
    else:
        table = user_table(rows, kind, csrf)
    register = '<div class="section-heading"><div><div class="atlas-label">02 / Directory</div><h2>Account register</h2></div></div>'
    return layout(titles[kind], kind, add_user_form(kind, csrf) + register + table,
                  flash, page_icon=kind)


def page_edit(kind, user, csrf, flash=""):
    loaders = {"ssh": ragnar.load_ssh, "xray": ragnar.load_xray,
               "zivpn": ragnar.load_zivpn}
    users = loaders[kind]()
    if user not in users:
        return layout("Edit user", kind,
                      f'<div class="card"><p>User \'{esc(user)}\' not found.</p></div>',
                      page_icon=kind)
    u = users[user]
    left = ragnar.days_left(u["expiry"])
    used = (f'<p class="meta-line">Used so far: <b>{esc(fmt_used(u))}</b></p>'
            if kind != "zivpn" else "")
    quota = ""
    if kind in ("ssh", "xray"):
        quota = f"""
<label for="edit-quota">Quota GB (0 = unlimited)</label>
<input id="edit-quota" name="quota" type="number" step="any" min="0" value="{esc(u.get('quota_gb', 0))}">
<label for="edit-limit">IP limit (0 = unlimited)</label>
<input id="edit-limit" name="iplimit" type="number" min="0" value="{esc(u.get('ip_limit', 0))}">"""
    password = ""
    if kind in ("ssh", "zivpn"):
        password = """
<label for="edit-password">New password (leave empty to keep the current one)</label>
<div class="pw-group"><input id="edit-password" name="password" type="text" autocomplete="off">
<button class="btn sm grey" type="button" onclick="genPass(this)">Generate</button></div>"""
    automatic = ('<option value="auto" selected>Checker locked — unlock when within limits</option>'
                 if u.get("checker_lock") else "")
    enabled = "auto" if automatic else ("yes" if u.get("enabled", True) else "no")
    sel_yes = "selected" if enabled == "yes" else ""
    sel_no = "selected" if enabled == "no" else ""
    body = f"""<div class="edit-sheet"><div class="sheet-heading">
<div class="atlas-label">{esc(kind.upper())} / Account record</div>
<h2>{esc(user)}</h2>
<p class="meta-line">Expires: <b>{esc(u['expiry'])}</b> ({esc(left)} days left)</p>{used}</div>
<form method="post" action="{U('/' + kind + '/edit')}">
<input type="hidden" name="csrf" value="{csrf}">
<input type="hidden" name="user" value="{esc(user)}">
<label for="edit-days">Add days (extends the current expiry)</label>
<input id="edit-days" name="days" type="number" min="0" value="0">
{quota}{password}
<label for="edit-enabled">Enabled</label>
<select id="edit-enabled" name="enabled">
{automatic}
<option value="yes" {sel_yes}>Yes</option>
<option value="no" {sel_no}>No</option>
</select>
<div class="form-actions">
<button class="btn" type="submit">Save changes</button>
<a class="btn grey" href="{U('/' + kind)}">Back</a>
</div></form></div>"""
    return layout(f"Edit {user}", kind, body, flash, page_icon=kind)


def page_ssh_info(user, csrf, flash=""):
    try:
        info = ragnar.ssh_info(user)
    except ValueError:
        return layout("SSH info", "ssh",
                      f'<div class="card"><p>SSH user \'{esc(user)}\' not found.</p></div>',
                      page_icon="ssh")
    pairs = [
        ("Host / Domain", info["host"]),
        ("Username", info["username"]),
        ("Password", info["password"]),
        ("Direct SSH", f"{info['host']}:{info['ssh_port']}"),
        ("Dropbear", f"{info['host']}:{info['dropbear_port']}"),
        ("SSH-WS (Payload)", f"{info['host']}:{info['ws_port']}  ({info['ws_path']})"),
        ("SSH-WS (Framed)", f"{info['host']}:{info['ws_port']}  ({info['ws_path_framed']})"),
        ("SSH-WSS / SSL", f"{info['host']}:{info['wss_port']}  (SNI: {info['sni']})"),
        ("SlowDNS NS", info["slowdns_ns"] or "not configured"),
        ("SlowDNS Public Key", info["slowdns_pubkey"] or "not generated"),
    ]
    kv_cards = []
    for idx, (label, val) in enumerate(pairs):
        vid = f"sshv{idx}"
        kv_cards.append(
            f'<div class="kv-item"><div><div class="k">{esc(label)}</div>'
            f'<div class="val" id="{vid}">{esc(val)}</div></div>'
            f'<button class="btn sm grey" type="button" '
            f'onclick="copyById(\'{vid}\', this)">Copy</button></div>'
        )
    ws_payload = (
        f"GET {info['ws_path']} HTTP/1.1[crlf]"
        f"Host: {info['host']}[crlf]"
        f"Upgrade: websocket[crlf]"
        f"Connection: Upgrade[crlf][crlf]"
    )
    body = (
        f'<div class="section-heading"><div><div class="atlas-label">SSH / Connection sheet</div>'
        f'<h2>Connection details for {esc(user)}</h2></div>'
        f'<a class="btn sm grey" href="{U("/ssh")}">Back to SSH users</a></div>'
        f'<div class="kv-grid">{"".join(kv_cards)}</div>'
        f'<div class="link-item"><div class="link-head">'
        f'<span class="pill b">HTTP Custom / NPV Payload</span>'
        f'<button class="btn sm grey" type="button" onclick="copyById(\'ssh-pl\', this)">Copy</button>'
        f'</div><div class="link-box" id="ssh-pl">{esc(ws_payload)}</div></div>'
    )
    return layout(f"SSH info · {user}", "ssh", body, flash, page_icon="ssh")


def page_xray_links(user, csrf, flash=""):
    try:
        groups = ragnar.links_for(user)
    except ValueError:
        return layout("Xray links", "xray",
                      f'<div class="card"><p>Xray user \'{esc(user)}\' not found.</p></div>',
                      page_icon="xray")
    protos = ["ALL", "VLESS", "VMESS", "TROJAN", "SSWS", "ANYTLS"]
    chips = "".join(
        f'<button type="button" class="filter-chip{" on" if p == "ALL" else ""}" '
        f'onclick="filterProto(this, \'{p}\')">{p}</button>'
        for p in protos
    )
    parts = [
        f'<div class="section-heading"><div><div class="atlas-label">Xray / Connection sheet</div>'
        f'<h2>Client links</h2></div></div><div class="toolbar"><div class="filter-group">{chips}</div>'
        f'<div class="filter-group">'
        f'<button class="btn sm" type="button" onclick="copyAllLinks(this)">'
        f'{icon("copy", "button-icon")}Copy visible links</button>'
        f'<a class="btn sm grey" href="{U("/xray")}">Back</a></div></div>'
    ]
    idx = 0
    for group, items in groups.items():
        parts.append(f'<div class="link-group"><h3>{esc(group)}</h3>')
        for proto, uri in items.items():
            idx += 1
            lid = f"l{idx}"
            parts.append(
                f'<div class="link-item" data-proto="{esc(proto)}">'
                f'<div class="link-head"><span class="pill b">{esc(proto)}</span>'
                f'<button class="btn sm grey" type="button" '
                f'onclick="copyById(\'{lid}\', this)">Copy</button></div>'
                f'<div class="link-box" id="{lid}">{esc(uri)}</div></div>'
            )
        parts.append("</div>")
    return layout(f"Xray links · {user}", "xray", "".join(parts), flash, page_icon="xray")


def page_services(csrf, flash=""):
    states = svc_states()
    online_cnt = sum(1 for _, on in states if on)
    rows = []
    for s, on in states:
        dot_cls = "on-dot" if on else "off-dot"
        st_lbl = "ONLINE" if on else "OFFLINE"
        rows.append(
            f'<tr><td class="mono-cell"><b>{esc(s)}</b></td>'
            f'<td><span class="dot {dot_cls}"></span><span class="mono">{st_lbl}</span></td>'
            f'<td style="text-align:right">'
            f'<form class="inline" method="post" action="{U("/services/restart")}">'
            f'<input type="hidden" name="csrf" value="{csrf}">'
            f'<input type="hidden" name="unit" value="{esc(s)}">'
            f'<button class="btn sm grey" type="submit">{icon("refresh", "button-icon")}Restart</button>'
            f"</form></td></tr>"
        )
    st = ragnar.load_settings()

    def sd_file(name, default="-"):
        try:
            with open(os.path.join("/etc/vps-panel/slowdns", name), encoding="utf-8") as fh:
                return fh.read().strip() or default
        except OSError:
            return default

    ns_val = sd_file("nameserver", st.get("ns") or "-")
    pub_val = sd_file("server.pub", st.get("slowdns_pubkey") or "-")
    slow = (
        f'<div class="section-heading"><div><div class="atlas-label">02 / Resolver</div>'
        f'<h2>SlowDNS / DNSTT Configuration</h2></div></div>'
        f'<div class="tblwrap"><table><tbody>'
        f'<tr><td>Nameserver</td><td id="sd-ns" class="mono-cell">{esc(ns_val)}</td>'
        f'<td style="text-align:right"><button class="btn sm grey" type="button" '
        f'onclick="copyById(\'sd-ns\', this)">Copy</button></td></tr>'
        f'<tr><td>Public key</td><td id="sd-pub" class="mono-cell" style="word-break:break-all;white-space:normal">'
        f'{esc(pub_val)}</td>'
        f'<td style="text-align:right"><button class="btn sm grey" type="button" '
        f'onclick="copyById(\'sd-pub\', this)">Copy</button></td></tr>'
        f'<tr><td>Build</td><td colspan="2" class="mono-cell">dnstt-server turbo (KCP 10ms, window 1024, smux 4MB)</td></tr>'
        f'<tr><td>MTU</td><td colspan="2" class="mono-cell">{esc(sd_file("mtu", "1232"))}</td></tr>'
        f'<tr><td>Backend</td><td colspan="2" class="mono-cell">127.0.0.1:{esc(sd_file("target_port", "22"))}</td></tr>'
        f'<tr><td>Resolver</td><td colspan="2" class="mono-cell">{esc(sd_file("dns_resolver", "1.1.1.1"))}</td></tr>'
        f"</tbody></table></div>"
    )
    return layout(
        "Services", "services",
        f'<div class="section-heading"><div><div class="atlas-label">01 / Service registry</div><h2>Managed daemons</h2></div>'
        f'<span class="health-summary">{online_cnt} / {len(states)} healthy</span></div>'
        f'<div class="tblwrap"><table><thead><tr><th>Unit</th><th>State</th>'
        f'<th style="text-align:right">Control</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>{slow}',
        flash, page_icon="services",
    )


def panel_version():
    try:
        with open(os.path.join(BASE, "version"), encoding="utf-8") as f:
            return f.read().split()[0][:7] or "unknown"
    except Exception:
        return "unknown"


def panel_update_state():
    """Last self-update status dict (or None) + tail of the update log."""
    status = None
    try:
        with open(os.path.join(BASE, "update-status.json"), encoding="utf-8") as f:
            status = json.load(f)
    except Exception:
        pass
    tail = ""
    try:
        with open(os.path.join(BASE, "update.log"), encoding="utf-8") as f:
            tail = "".join(f.readlines()[-25:])
    except Exception:
        pass
    return status, tail


def page_settings(csrf, flash=""):
    cfg = load_web_cfg()
    status, tail = panel_update_state()
    st_state = (status or {}).get("state", "-")
    st_msg = (status or {}).get("message", "No update runs recorded yet.")
    st_time = (status or {}).get("time", "")
    last = (
        f'<p class="meta-line" id="upd-status-line">Last update run: '
        f'<b id="upd-state">{esc(st_state)}</b> — '
        f'<span id="upd-msg">{esc(st_msg)}</span><br>'
        f'<span id="upd-time">{esc(st_time)}</span></p>'
    )
    log_disp = "" if tail else ' style="display:none"'
    log_html = f'<div class="log-viewer" id="upd-log"{log_disp}>{esc(tail)}</div>'
    upd_js = f"""
(function() {{
  var url = "{U('/api/update-status')}";
  var sawRunning = { 'true' if st_state == 'running' or 'Update started' in flash else 'false' };
  function poll() {{
    fetch(url, {{ credentials: 'same-origin' }}).then(function(r) {{
      return r.ok ? r.json() : null;
    }}).then(function(d) {{
      if (!d) return;
      if (d.status) {{
        var s = d.status.state || '-';
        var elS = document.getElementById('upd-state');
        var elM = document.getElementById('upd-msg');
        var elT = document.getElementById('upd-time');
        var elV = document.getElementById('upd-ver');
        if (elS) elS.textContent = s;
        if (elM) elM.textContent = d.status.message || '';
        if (elT) elT.textContent = d.status.time || '';
        if (elV && d.version) elV.textContent = d.version;
        if (s === 'running') sawRunning = true;
        if (sawRunning && s === 'done') {{
          sawRunning = false;
          setTimeout(function() {{ window.location.href = "{U('/settings')}?msg=" + encodeURIComponent("Panel updated to " + (d.version || "latest")); }}, 900);
        }}
      }}
      if (d.tail) {{
        var lg = document.getElementById('upd-log');
        if (lg) {{ lg.style.display = ''; lg.textContent = d.tail; lg.scrollTop = lg.scrollHeight; }}
      }}
    }}).catch(function() {{}});
  }}
  setInterval(poll, 2500);
}})();
"""
    body = f"""<div class="settings-grid">
<div class="card editform">
<form method="post" action="{U('/settings/password')}">
<input type="hidden" name="csrf" value="{csrf}">
<div class="atlas-label">01 / Access</div><h2>Administrator Credentials</h2>
<p class="meta-line">Username: <b>{esc(cfg['username'])}</b> · Port: <b>{esc(cfg.get('port', DEFAULT_PORT))}</b></p>
<label for="cur-pw">Current password</label>
<input id="cur-pw" name="current" type="password" required>
<label for="new-pw">New password</label>
<input id="new-pw" name="new" type="password" required>
<label for="new-user">New username (optional)</label>
<input id="new-user" name="newuser" value="{esc(cfg['username'])}">
<div class="form-actions"><button class="btn" type="submit">Save credentials</button></div>
</form></div>

<div class="card editform">
<form method="post" action="{U('/settings/update')}">
<input type="hidden" name="csrf" value="{csrf}">
<div class="atlas-label">02 / Maintenance</div><h2>Panel Self-Update</h2>
<p class="meta-line">Installed version: <b id="upd-ver">{esc(panel_version())}</b></p>
{last}
<p class="meta-line">Downloads the latest main branch from GitHub, backs up current state to <code>/root</code>, replaces all panel files in place, and restarts services while preserving users, certificates, and SlowDNS keys.</p>
<div class="form-actions"><button class="btn" type="submit">{icon("refresh", "button-icon")}Update panel now</button></div>
</form>{log_html}</div></div>"""
    return layout("Settings", "settings", body, flash, page_icon="settings", extra_js=upd_js)


# ---------------------------------------------------------------------
# Actions
# ---------------------------------------------------------------------
def do_user_action(kind, form):
    op, user = form.get("op", ""), form.get("user", "").strip()
    if not user:
        return "Error: Missing username."
    try:
        if op == "create":
            days = int(form.get("days", 30))
            if kind == "ssh":
                u = ragnar.ssh_add(user, form.get("password", ""), days,
                                   ragnar.parse_quota(form.get("quota", 0)),
                                   int(form.get("iplimit", 0)))
                ragnar.sync_linux_user(user, u["password"], u["expiry"], True)
            elif kind == "xray":
                ragnar.xray_add(user, days, ragnar.parse_quota(form.get("quota", 0)),
                                int(form.get("iplimit", 0)),
                                form.get("uuid", ""))
                ragnar.apply_configs()
            elif kind == "zivpn":
                ragnar.zivpn_add(user, form.get("password", ""), days)
                ragnar.apply_configs()
            return f"User '{user}' created."
        if op == "delete":
            message = f"User '{user}' deleted."
            if kind == "ssh":
                warning = ragnar.ssh_del(user)
                if warning:
                    return f"{message} Warning: {warning}"
            elif kind == "xray":
                ragnar.xray_del(user)
                ragnar.apply_configs()
            elif kind == "zivpn":
                ragnar.zivpn_del(user)
                ragnar.apply_configs()
            return message
        if op in ("enable", "disable"):
            enable = op == "enable"
            if kind == "ssh":
                u = ragnar.ssh_edit(user, enable=enable)
                ragnar.sync_linux_user(user, u["password"], u["expiry"], enable)
            elif kind == "xray":
                ragnar.xray_edit(user, enable=enable)
                ragnar.apply_configs()
            elif kind == "zivpn":
                ragnar.zivpn_edit(user, enable=enable)
                ragnar.apply_configs()
            return f"User '{user}' {'enabled' if enable else 'disabled'}."
        if op == "renew30":
            if kind == "ssh":
                u = ragnar.ssh_edit(user, days=30, extend=True)
                ragnar.sync_linux_user(user, u["password"], u["expiry"],
                                       u.get("enabled", True))
            elif kind == "xray":
                ragnar.xray_edit(user, days=30, extend=True)
                ragnar.apply_configs()
            elif kind == "zivpn":
                ragnar.zivpn_edit(user, days=30, extend=True)
                ragnar.apply_configs()
            return f"User '{user}' extended by 30 days."
    except Exception as exc:
        return f"Error: {exc}"
    return "Error: Unknown action."


def do_edit(kind, form):
    user = form.get("user", "").strip()
    if not user:
        return "Error: Missing username."
    try:
        days = int(form.get("days", 0))
        status = form.get("enabled", "auto")
        enable = None if status == "auto" else status == "yes"
        password = form.get("password", "")
        if kind == "ssh":
            kw = {"enable": enable}
            if days > 0:
                kw.update(days=days, extend=True)
            if "quota" in form:
                kw["quota_gb"] = ragnar.parse_quota(form["quota"])
            if "iplimit" in form:
                kw["ip_limit"] = int(form["iplimit"])
            if password:
                kw["password"] = password
            u = ragnar.ssh_edit(user, **kw)
            ragnar.sync_linux_user(user, u["password"], u["expiry"],
                                   u.get("enabled", True))
        elif kind == "xray":
            kw = {"enable": enable}
            if days > 0:
                kw.update(days=days, extend=True)
            if "quota" in form:
                kw["quota_gb"] = ragnar.parse_quota(form["quota"])
            if "iplimit" in form:
                kw["ip_limit"] = int(form["iplimit"])
            ragnar.xray_edit(user, **kw)
            ragnar.apply_configs()
        elif kind == "zivpn":
            kw = {"enable": enable}
            if days > 0:
                kw.update(days=days, extend=True)
            if password:
                kw["password"] = password
            ragnar.zivpn_edit(user, **kw)
            ragnar.apply_configs()
        return f"User '{user}' saved."
    except Exception as exc:
        return f"Error: {exc}"


# ---------------------------------------------------------------------
# HTTP handler
# ---------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="text/html; charset=utf-8", extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        headers = {
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
            "X-Frame-Options": "DENY",
        }
        if extra:
            headers.update(extra)
        accept_enc = self.headers.get("Accept-Encoding", "")
        if len(data) > 1024 and "gzip" in accept_enc:
            data = gzip.compress(data, compresslevel=5)
            headers["Content-Encoding"] = "gzip"
            headers["Vary"] = "Accept-Encoding"
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _redirect(self, to, cookie=None):
        extra = {"Location": to}
        if cookie is not None:
            extra["Set-Cookie"] = cookie
        self._send(303, "", extra=extra)

    def _session_token(self):
        for part in self.headers.get("Cookie", "").split(";"):
            part = part.strip()
            if part.startswith("ragnar_session="):
                return part.split("=", 1)[1]
        return ""

    def _session(self):
        tok = self._session_token()
        return check_session(tok) if tok else None

    def _form(self):
        n = min(65536, max(0, int(self.headers.get("Content-Length", 0))))
        raw = self.rfile.read(n).decode("utf-8", errors="replace")
        return {k: v[0] for k, v in urllib.parse.parse_qs(raw).items()}

    def _authed(self):
        if not self._session():
            self._redirect(U("/login"))
            return False
        return True

    def _route_path(self):
        p = urllib.parse.urlparse(self.path).path
        if BASE_PATH and (p == BASE_PATH or p.startswith(BASE_PATH + "/")):
            p = p[len(BASE_PATH):] or "/"
        return p

    def _csrf_ok(self, form):
        return hmac.compare_digest(form.get("csrf", ""),
                                   csrf_token(self._session_token()))

    def do_GET(self):
        path = self._route_path()
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        flash = qs.get("msg", [""])[0]
        if path == "/login":
            if self._session():
                return self._redirect(U("/"))
            return self._send(200, login_page())
        if path == "/logout":
            return self._redirect(
                U("/login"), "ragnar_session=; Max-Age=0; Path=/; HttpOnly")
        if not self._authed():
            return
        if path == "/api/status":
            return self._send(
                200, json.dumps(api_status_payload()),
                ctype="application/json; charset=utf-8")
        if path == "/api/update-status":
            st_obj, tail_txt = panel_update_state()
            return self._send(
                200, json.dumps({"version": panel_version(),
                                 "status": st_obj, "tail": tail_txt}),
                ctype="application/json; charset=utf-8")
        csrf = csrf_token(self._session_token())
        try:
            if path == "/":
                self._send(200, page_dashboard(csrf, flash))
            elif path in ("/ssh", "/xray", "/zivpn"):
                self._send(200, page_users(path[1:], csrf, flash))
            elif path in ("/ssh/edit", "/xray/edit", "/zivpn/edit"):
                self._send(200, page_edit(path.split("/")[1],
                                          qs.get("u", [""])[0], csrf, flash))
            elif path == "/ssh/info":
                self._send(200, page_ssh_info(qs.get("u", [""])[0], csrf, flash))
            elif path == "/xray/links":
                self._send(200, page_xray_links(qs.get("u", [""])[0], csrf, flash))
            elif path == "/services":
                self._send(200, page_services(csrf, flash))
            elif path == "/settings":
                self._send(200, page_settings(csrf, flash))
            else:
                self._send(404, "Not found")
        except Exception as exc:
            self._send(500, f"Error: {esc(exc)}")

    def do_POST(self):
        path = self._route_path()
        form = self._form()
        if path == "/login":
            ip = self.client_address[0]
            if login_locked(ip):
                return self._send(429, login_page("Too many attempts - wait 5 minutes."))
            if check_password(form.get("username", ""), form.get("password", "")):
                _failures.pop(ip, None)
                token = make_session(form["username"])
                secure = "; Secure" if self.server.tls else ""
                return self._redirect(
                    U("/"),
                    f"ragnar_session={token}; Path=/; HttpOnly; "
                    f"SameSite=Lax; Max-Age={SESSION_TTL}{secure}",
                )
            note_login_failure(ip)
            time.sleep(0.7)
            return self._send(401, login_page("Wrong username or password."))
        if not self._authed():
            return
        if not self._csrf_ok(form):
            return self._send(403, "Bad CSRF token - reload the page.")
        if path in ("/ssh/action", "/xray/action", "/zivpn/action"):
            kind = path.split("/")[1]
            msg = do_user_action(kind, form)
            return self._redirect(U(f"/{kind}") + "?msg=" + urllib.parse.quote(msg))
        if path in ("/ssh/edit", "/xray/edit", "/zivpn/edit"):
            kind = path.split("/")[1]
            msg = do_edit(kind, form)
            return self._redirect(U(f"/{kind}") + "?msg=" + urllib.parse.quote(msg))
        if path == "/services/restart":
            unit = form.get("unit", "")
            if unit in SERVICES:
                subprocess.run(["systemctl", "restart", unit],
                               capture_output=True)
                dest = "/" if form.get("from") == "dashboard" else "/services"
                return self._redirect(
                    U(dest) + "?msg=" + urllib.parse.quote(unit + " restarted"))
            return self._send(400, "Unknown service")
        if path == "/settings/password":
            if not check_password(load_web_cfg()["username"],
                                  form.get("current", "")):
                return self._redirect(U("/settings") + "?msg=" + urllib.parse.quote("Current password is wrong"))
            newuser = form.get("newuser", "").strip() or load_web_cfg()["username"]
            set_password(newuser, form["new"])
            return self._redirect(
                U("/login"), "ragnar_session=; Max-Age=0; Path=/; HttpOnly")
        if path == "/settings/update":
            script = os.path.join(BASE, "core", "update.sh")
            started = False
            if shutil.which("systemd-run"):
                unit_name = f"ragnar-update-{int(time.time())}"
                r = subprocess.run(["systemd-run", f"--unit={unit_name}",
                                    "--collect", "/bin/bash", script, "--force"],
                                   capture_output=True)
                started = r.returncode == 0
            if not started:
                logf = open(os.path.join(BASE, "update.log"), "ab")
                subprocess.Popen(["/bin/bash", script, "--force"], stdout=logf,
                                 stderr=logf, start_new_session=True)
            return self._redirect(
                U("/settings") + "?msg=" + urllib.parse.quote(
                    "Update started - replacing files and restarting services. "
                    "This page reloads automatically when complete."))
        self._send(404, "Not found")


def serve():
    cfg = load_web_cfg()
    port = int(os.environ.get("RAGNAR_WEB_PORT", cfg.get("port", DEFAULT_PORT)))
    bind = os.environ.get("RAGNAR_WEB_BIND", "0.0.0.0")
    ThreadingHTTPServer.allow_reuse_address = True
    httpd = ThreadingHTTPServer((bind, port), Handler)
    httpd.tls = False
    ctx = None
    if not os.environ.get("RAGNAR_WEB_NO_TLS"):
        cert = os.path.join(BASE, "certs", "fullchain.pem")
        key = os.path.join(BASE, "certs", "privkey.pem")
        combo = os.path.join(BASE, "certs", "haproxy.pem")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        try:
            if os.path.exists(cert) and os.path.exists(key):
                ctx.load_cert_chain(cert, key)
            elif os.path.exists(combo):
                ctx.load_cert_chain(combo, combo)
            else:
                ctx = None
        except ssl.SSLError:
            ctx = None
    if ctx is not None:
        httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
        httpd.tls = True
    print(f"Ragnar web panel on {bind}:{port}{BASE_PATH} "
          f"({'HTTPS' if httpd.tls else 'HTTP'})", flush=True)
    httpd.serve_forever()


def _random_password():
    return secrets.token_urlsafe(12)


if __name__ == "__main__":
    args = sys.argv[1:]
    if args[:1] == ["--init"]:
        cfg = load_web_cfg()
        if "hash" in cfg:
            print(f"Web login already set for user '{cfg['username']}'. "
                  "Use --reset-password to change it.")
        else:
            pw = _random_password()
            set_password(cfg["username"], pw)
            print(f"Web panel login created - user: {cfg['username']}  "
                  f"password: {pw}")
            print("Save it now; change it later in Settings or with "
                  "--reset-password.")
    elif args[:1] == ["--reset-password"]:
        cfg = load_web_cfg()
        pw = _random_password()
        set_password(cfg["username"], pw)
        print(f"Web panel password reset - user: {cfg['username']}  "
              f"new password: {pw}")
    elif args[:1] == ["--set-password"] and len(args) == 3:
        set_password(args[1], args[2])
        print(f"Web panel login set for user '{args[1]}'.")
    else:
        serve()
