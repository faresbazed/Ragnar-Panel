"""Render the terminal UI against synthetic panel data, never a running VPS."""
import json
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
ANSI = re.compile(r"\x1b\[[\d;]*m")
PAGES = {
    "dashboard": ("print_header; main_menu", "Server overview"),
    "ssh": ("ssh_menu", "SSH & SSL"),
    "xray": ("xray_menu", "Xray accounts"),
    "zivpn": ("zivpn_menu", "UDP ZIVPN"),
    "udp": ("udpcustom_menu", "UDP Custom"),
    "slowdns": ("slowdns_menu", "SlowDNS / DNSTT"),
    "slipstream": ("slipstream_menu", "Slipstream"),
    "cloudflare": ("cloudflared_menu", "Cloudflare"),
    "web": ("webpanel_menu", "Web panel"),
    "tools": ("tools_menu", "Tools & diagnostics"),
    "health": ("status_page", "Status & health"),
    "update": ("update_panel", "Update panel"),
    "appearance": ("theme_menu", "Appearance"),
}
FIXTURE = """
source "$MENU"
clear_screen() { :; }
read_host_stats() {
    ip=192.0.2.10; isp='Example Networks'; os='Debian 12'; up='4 days';
    now='12:40 UTC'; cpu=24.8%; ram='1.5 / 4 GiB (38%)'; disk='18 / 80 GiB (23%)';
}
systemctl() {
    [[ $1 == is-enabled ]] && { [[ ! -e $RAGNAR_DIR/disabled ]]; return; }
    [[ $1 == is-active ]] || return 1; shift
    [[ $1 == --quiet ]] && { [[ $2 != cloudflared && $2 != zivpn ]]; return; }
    local unit
    for unit; do
        case $unit in cloudflared|zivpn) echo inactive ;; *) echo active ;; esac
    done
}
ss() { :; }
dnstm() { :; }
slowdns_build() { kv Build "Turbo patch active ($2 MTU)" "$G"; }
"""
SETTINGS = {"ns": "ns.example.test", "slowdns_target": 109, "slowdns_mtu": 1232,
            "slowdns_pubkey": "0123456789abcdef" * 4, "slowdns_resolver": "192.0.2.53"}


class MenuTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="ragnar-menu-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.bin = self.base / "bin"
        self.bin.mkdir()
        for cmd in ("awk", "bash", "cat", "dirname", "grep", "mkdir", "mktemp", "mv",
                    "python3", "readlink", "rm", "stty", "tput"):
            (self.bin / cmd).symlink_to(shutil.which(cmd))
        self.core = self.base / "core"
        self.core.mkdir()
        (self.core / "update.sh").write_text("echo 'Test release'\n")
        (self.core / "ragnar.py").write_text("""
def dashboard_summary():
    return dict(bandwidth=dict(today=dict(total_f='1.2 GiB'), month=dict(total_f='8.4 GiB'),
                               source='vnstat'),
                stats=dict(vmess=4, vless=4, trojan=4, ssws=4, ssh=8, zivpn=2, total=14),
                online=dict(online=3))
if __name__ == '__main__':
    import json, sys
    if sys.argv[1] == 'stats':
        print(json.dumps(dashboard_summary()['stats']))
    elif sys.argv[1] == 'bandwidth-summary':
        print('Today: 1.2 GiB')
""")
        (self.base / "host").write_text("192.0.2.10\n")
        (self.base / "settings.json").write_text(json.dumps(SETTINGS))
        self.config = self.base / "config"
        self.preference = self.config / "ragnar/terminal-theme"

    def render(self, page, width, tty=False, no_color=False, keys="0\n", **overrides):
        env = {"TERM": "xterm-256color", "LC_ALL": "C.UTF-8", "PATH": str(self.bin),
               "MENU": str(ROOT / "menu.sh"), "RAGNAR_DIR": str(self.base), "COLUMNS": str(width),
               "XDG_CONFIG_HOME": str(self.config), **overrides}
        if no_color:
            env["NO_COLOR"] = "1"
        command = FIXTURE + PAGES[page][0]
        args = ["/bin/bash", "-c", command]
        if tty:
            env["SHELL"] = "/bin/bash"
            # Width comes from a real pty in this variant, not $COLUMNS.
            command = f"stty cols {width}; unset COLUMNS; " + command
            args = [shutil.which("script"), "-qec", command, "/dev/null"]
        p = subprocess.run(args, input=keys, env=env, capture_output=True, text=True, timeout=5)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertFalse(p.stderr, p.stderr)
        return p.stdout

    def test_pages_fit_phone_and_desktop(self):
        for width in (32, 40, 80, 96):
            for page, (_, title) in PAGES.items():
                with self.subTest(page=page, width=width):
                    output = self.render(page, width)
                    self.assertIn(title, output)
                    self.assertNotIn("\x1b", output)
                    self.assertNotIn("...", output)
                    for line in output.splitlines():
                        if SETTINGS["slowdns_pubkey"] in line:
                            continue  # Keep the key intact for terminal soft wrap / copy.
                        self.assertLessEqual(len(line), width, line)

    def test_busy_ssh_delete_requires_explicit_retry(self):
        db = self.base / "db" / "ssh.json"
        db.parent.mkdir()
        calls = self.base / "calls"
        userdel = self.bin / "userdel"
        userdel.write_text("""#!/bin/bash
first=0
[[ -e $RAGNAR_DIR/calls ]] || first=1
echo "$*" >> "$RAGNAR_DIR/calls"
if (( first )); then
    echo 'userdel: user sample is currently used by process 4242' >&2
    exit 8
fi
""")
        userdel.chmod(0o755)
        systemctl = self.bin / "systemctl"
        systemctl.write_text("#!/bin/bash\nexit 0\n")
        systemctl.chmod(0o755)
        for reply, attempts in (("", 1), ("y", 2)):
            with self.subTest(reply=reply):
                calls.unlink(missing_ok=True)
                db.write_text(json.dumps({"users": {"sample": {}}}))
                output = self.render("ssh", 40, keys=f"4\nsample\ny\n{reply}\n\n0\n",
                                     RAGNAR_CORE=str(ROOT / "core/ragnar.py"))
                text = " ".join(output.split())
                self.assertIn("log out", text)
                self.assertIn("process 4242", text)
                self.assertNotIn('"ok": false', text)
                self.assertEqual(calls.read_text().splitlines(), ["-r -- sample"] * attempts)
                self.assertEqual("sample" in json.loads(db.read_text())["users"], attempts == 1)
                self.assertEqual("SSH user 'sample' deleted." in text, attempts == 2)

    def test_slowdns_diagnostics_and_blank_edits_do_not_run_setup(self):
        (self.core / "slowdns-setup.sh").write_text('echo "SETUP CALLED"\n')
        (self.base / "settings.json").write_text("{}")
        text = self.render("slowdns", 80, keys="2\n\n5\n\n\n3\n\n\n0\n")
        self.assertIn("NOT listening", text)
        self.assertNotIn("SETUP CALLED", text)

    def test_slowdns_rebuild_keeps_settings_and_reports_failure(self):
        (self.core / "slowdns-setup.sh").write_text(
            'echo "REBUILD=$RAGNAR_SLOWDNS_REBUILD ARGS=$#"\nexit 1\n')
        (self.bin / "rm").unlink()
        (self.bin / "rm").write_text('#!/bin/bash\necho "DELETE CALLED"\n')
        (self.bin / "rm").chmod(0o755)
        text = self.render("slowdns", 80, keys="7\n\n0\n")
        self.assertNotIn("DELETE CALLED", text)
        self.assertIn("REBUILD=1 ARGS=0", text)
        self.assertIn("SlowDNS rebuild or setup failed", text)

    def test_mtu_mode_menu_passes_mode_and_size(self):
        (self.core / "slowdns-setup.sh").write_text('printf "ARGS=%s|" "$@"; echo\n')
        (self.base / "settings.json").write_text('{"slowdns_mtu":1400,"slowdns_mtu_mode":"adaptive"}')
        text = self.render("slowdns", 80, keys="5\n3\n900\n\n0\n")
        self.assertRegex(text, r"MTU\s+Adaptive · 512 up to 1400")
        self.assertIn("ARGS=|ARGS=|ARGS=900|ARGS=|ARGS=|ARGS=fixed|", text)
        text = self.render("slowdns", 80, keys="5\n1\n\n0\n")
        self.assertIn("ARGS=|ARGS=|ARGS=|ARGS=|ARGS=|ARGS=stable|", text)
        self.assertIn("4) Auto      per-client, sized from the client's own EDNS budget, fixed for the session", text)
        text = self.render("slowdns", 80, keys="5\n4\n\n\n0\n")
        self.assertIn("ARGS=|ARGS=|ARGS=|ARGS=|ARGS=|ARGS=auto|", text)
        # The menu shows the stored mode; an unset one is auto, as the server gets.
        for stored, shown in (('"auto"', "Auto · per client, 512 up to 1400"), ('""', "Auto · per client, 512 up to 1400"),
                              ('"stable"', "Stable · 512-byte packets"), ('"fixed"', "Fixed · 1400"),
                              ('"bogus"', "Unknown mode: bogus")):
            (self.base / "settings.json").write_text('{"slowdns_mtu":1400,"slowdns_mtu_mode":%s}' % stored)
            text = self.render("slowdns", 80, keys="c\n0\n0\n")
            self.assertRegex(text, r"MTU\s+" + shown)
            # The build line, the mode entry and the core settings name it too.
            name = shown.split()[0]
            self.assertRegex(text, r"Build\s+Turbo patch active \(%s MTU\)" % name)
            self.assertIn("Set MTU mode (now %s)" % name, text)
            # Phone-width screens drop option descriptions, so the label carries it.
            self.assertIn("Set MTU mode (now %s)" % name, self.render("slowdns", 45, keys="0\n"))
            self.assertRegex(text, r"MTU mode\s+" + shown)
        (self.base / "settings.json").write_text('{"slowdns_mtu":1400}')
        self.assertRegex(self.render("slowdns", 80, keys="0\n"), r"MTU\s+Auto · per client, 512 up to 1400")

    def test_core_settings_submenu_edits_and_resets(self):
        for name in ("panel-state.py", "ragnar.py"):
            (self.core / name).unlink(missing_ok=True)
            (self.core / name).symlink_to(ROOT / "core" / name)
        (self.core / "slowdns-setup.sh").write_text('echo "APPLIED ARGS=$#"\n')
        saved = lambda: json.loads((self.base / "settings.json").read_text()).get("slowdns_core")

        text = self.render("slowdns", 96, keys="c\n0\n0\n")
        self.assertRegex(text, r"SlowDNS core settings\s+Kernel, BBR, offload, queues, KCP, probing")
        for row in (r"rmem_max / wmem_max\s+unknown \(default\)", r"udp_mem\s+unknown \(default\)",
                    r"netdev_max_backlog\s+unknown \(default\)", r"udp_rmem_min / wmem_min\s+unknown \(default\)",
                    r"QueueSize\s+2048 packets", r"sendLoop workers\s+16",
                    r"SMUX buffers\s+4 MB per stream, 16 MB per session", r"KCP window\s+2048 packets",
                    r"Probe logic\s+Timeout 1000 ms, retry 1000 ms \+ backoff, step 32 bytes",
                    r"TCP fallback\s+512 connections, 100 ms write wait",
                    r"TCP congestion control\s+unknown \(default\)",
                    r"GRO / GSO / TSO\s+unknown \(default\)",
                    r"Every setting is at its default\.", r"Reset to defaults"):
            self.assertRegex(text, row)
        self.assertNotIn("APPLIED", text)
        self.assertIsNone(saved())

        keys = ("c\n1\n134217728\n\n2\n100000  200000 400000\n\n3\n65536\n\n4\n131072\n\n"
                "5\n4096\n\n6\n32\n\n7\n8\n\n\n8\n4096\n\n9\n\n2000\n\n\nt\n1024\n\n\nc\n1\n\ng\n1\n\n0\n0\n")
        text = self.render("slowdns", 96, keys=keys)
        self.assertEqual(text.count("APPLIED ARGS=0"), 12)
        self.assertEqual(saved(), {
            "buffer_max": 134217728, "udp_mem": "100000 200000 400000", "backlog": 65536,
            "udp_buffer_min": 131072, "queue_size": 4096, "workers": 32, "smux_stream": 8,
            "kcp_window": 4096, "probe_retry": 2000, "tcp_conns": 1024, "congestion": "bbr",
            "offload": "on"})
        for row in (r"rmem_max / wmem_max\s+134217728\n", r"udp_mem\s+100000 200000 400000\n",
                    r"SMUX buffers\s+8 MB per stream, 16 MB per session",
                    r"Probe logic\s+Timeout 1000 ms, retry 2000 ms \+ backoff, step 32 bytes",
                    r"TCP fallback\s+1024 connections, 100 ms write wait",
                    r"TCP congestion control\s+bbr\n", r"GRO / GSO / TSO\s+On\n",
                    r"Changed from the defaults: 12\."):
            self.assertRegex(text, row)

        # Blank answers and refused values change nothing and do not restart SlowDNS.
        before = saved()
        text = self.render("slowdns", 96, keys="c\n5\n\n7\n\n\n9\n\n\n\nt\n\n\nc\n\ng\n\nr\n\n"
                                                  "5\n12\n\n7\n64\n\n\n2\n3 2 1\n\n0\n0\n")
        self.assertNotIn("APPLIED", text)
        self.assertIn("SlowDNS queue_size must be between 128 and 8192", text)
        self.assertIn("SlowDNS smux_stream cannot be larger than smux_session", text)
        self.assertIn("three rising page counts", text)
        self.assertEqual(saved(), before)

        # "default" restores one value; reset restores them all.
        text = self.render("slowdns", 96, keys="c\n5\ndefault\n\n0\n0\n")
        self.assertNotIn("queue_size", saved())
        text = self.render("slowdns", 96, keys="c\nc\n3\n\n0\n0\n")
        self.assertNotIn("congestion", saved())
        self.assertRegex(text, r"TCP congestion control\s+unknown \(default\)")
        text = self.render("slowdns", 96, keys="c\ng\n3\n\n1\ndefault\n\n0\n0\n")
        self.assertNotIn("Panel state error", text)
        self.assertEqual(text.count("APPLIED ARGS=0"), 2)
        self.assertFalse({"offload", "buffer_max"} & set(saved()))
        text = self.render("slowdns", 96, keys="c\nr\ny\n\n0\n0\n")
        self.assertEqual(text.count("APPLIED ARGS=0"), 1)
        self.assertIsNone(saved())
        self.assertRegex(text, r"Every setting is at its default\.")

        # A stopped and disabled SlowDNS is not started by a change.
        (self.base / "disabled").touch()
        text = self.render("slowdns", 96, keys="c\n6\n4\n\n0\n0\n")
        self.assertNotIn("APPLIED", text)
        self.assertIn("It takes effect when SlowDNS is started.", text)
        self.assertEqual(saved(), {"workers": 4})
        (self.base / "disabled").unlink()

        # Without a nameserver there is nothing to restart yet.
        (self.base / "settings.json").write_text("{}")
        text = self.render("slowdns", 96, keys="c\n6\n8\n\n0\n0\n")
        self.assertNotIn("APPLIED", text)
        self.assertIn("It takes effect when SlowDNS is started.", text)
        self.assertEqual(saved(), {"workers": 8})

    def test_empty_fields_keep_their_positions(self):
        (self.base / "settings.json").write_text('{"slowdns_target":109,"slowdns_mtu":1400}')
        text = self.render("slowdns", 80)
        for pattern in (r"Nameserver\s+Not set", r"Public key\s+Not generated",
                        r"Resolver\s+1\.1\.1\.1:53", r"SSH\s+127\.0\.0\.1:109", r"MTU\s+Auto"):
            self.assertRegex(text, pattern)
        dashboard = self.render("dashboard", 80)
        self.assertRegex(dashboard, r"│ 14\s+│ 3\s+│ 1.2 GiB\s+│ 8.4 GiB")
        self.assertRegex(dashboard, r"│ Accounts\s+│ Online\s+│ Today\s+│ Month")

    def test_terminal_width_and_color(self):
        phone = self.render("slowdns", 40, tty=True)
        wide = self.render("slowdns", 96, tty=True)
        self.assertIn("\x1b[38;5;116m", phone)
        self.assertIn(SETTINGS["slowdns_pubkey"], phone)
        for width, output in ((40, phone), (96, wide)):
            rule = next(s for s in ANSI.sub("", output).splitlines() if "TUNNEL PROFILE" in s)
            self.assertEqual(len(rule), width)
        self.assertIn("Optional Cloudflare DNS records", wide)
        self.assertNotIn("Optional Cloudflare DNS records", phone)
        self.assertNotIn("\x1b", self.render("slowdns", 40, tty=True, no_color=True))

    def test_select_persist_and_restore_theme(self):
        self.assertIn("Night [current]", self.render("appearance", 40))
        self.assertFalse(self.preference.exists())
        for key, theme, background in [(2, "light", "244;241;230"), (1, "night", "17;26;32")]:
            with self.subTest(theme=theme):
                picker = self.render("appearance", 40, tty=True, keys=f"{key}\nb\n", COLORTERM="truecolor")
                self.assertIn(f"{theme.title()} [current]", ANSI.sub("", picker))
                self.assertEqual(self.preference.read_text(), theme + "\n")
                page = self.render("slowdns", 40, tty=True, COLORTERM="truecolor")
                self.assertIn(f"\x1b[48;2;{background}m", page)
                self.assertIn("PACKET PATH", page)
        restored = self.render("dashboard", 80, tty=True)
        self.assertIn("\x1b[48;5;234m", restored)

    def test_only_night_and_light_are_offered(self):
        picker = self.render("appearance", 80, keys="3\n\n0\n")
        self.assertIn("Choose one of the listed keys.", picker)
        for retired in ("Orchid", "Evergreen", "Cobalt", "Parchment", "Default", "Classic",
                        "Boxed", "Compact", "Ledger", "LAYOUT"):
            self.assertNotIn(retired, picker)
        self.assertFalse(self.preference.exists())

    def test_earlier_preferences_open_as_night_or_light(self):
        for saved, mode in [("parchment", "Light"), ("light", "Light"), ("orchid", "Night"),
                            ("evergreen", "Night"), ("cobalt", "Night"), ("default", "Night"),
                            ("not a theme", "Night")]:
            with self.subTest(saved=saved):
                self.preference.parent.mkdir(parents=True, exist_ok=True)
                self.preference.write_text(saved + "\n")
                self.assertIn(f"{mode} [current]", self.render("appearance", 40))
        layout = self.config / "ragnar/terminal-layout"
        for saved in ("classic", "boxed", "compact", "ledger"):
            with self.subTest(layout=saved):
                layout.write_text(saved + "\n")
                page = self.render("dashboard", 80)
                self.assertIn("01 / SIGNAL READOUT", page)
                self.assertNotIn("VPS CONSOLE", page)

    def test_theme_capabilities_and_plain_output(self):
        self.assertIn("\x1b[48;5;234m", self.render("slowdns", 40, tty=True))
        basic = self.render("slowdns", 40, tty=True, TERM="xterm")
        self.assertIn("\x1b[40m", basic)
        self.assertNotIn("\x1b[48;", basic)
        self.render("appearance", 80, keys="2\n0\n")
        self.assertIn("\x1b[48;5;255m", self.render("slowdns", 40, tty=True))
        light_basic = self.render("slowdns", 40, tty=True, TERM="xterm")
        self.assertIn("\x1b[47m", light_basic)
        self.assertIn("\x1b[34m", light_basic)
        self.assertNotIn("\x1b[36m", light_basic)
        self.assertNotIn("\x1b[33m", light_basic)
        self.assertNotIn("\x1b", self.render("slowdns", 40))
        self.assertNotIn("\x1b", self.render("slowdns", 40, tty=True, no_color=True))
        self.assertNotIn("\x1b", self.render("slowdns", 40, tty=True, TERM="dumb"))

    def test_unwritable_preference_is_session_only(self):
        self.config.touch()
        picker = self.render("appearance", 80, keys="2\n0\n")
        self.assertIn("Light [current]", picker)
        self.assertIn("Applied for this session only", picker)
        self.assertIn("Night [current]", self.render("appearance", 80))

    def test_symlink_finds_theme_code_next_to_menu(self):
        link = self.bin / "menu"
        link.symlink_to(ROOT / "menu.sh")
        self.assertIn("Light [current]", self.render("appearance", 40, keys="2\n0\n", MENU=str(link)))

    def test_atlas_directory_and_section_index(self):
        labels = ("SSH / SSL accounts", "Xray accounts", "UDP ZIVPN", "UDP Custom", "SlowDNS",
                  "Cloudflare", "Web panel", "Status", "Tools", "Update panel", "Clear RAM cache",
                  "Reboot VPS", "Uninstall panel", "Slipstream", "Appearance", "Exit")
        for width in (32, 40, 60, 72, 80, 96):
            page = self.render("dashboard", width)
            for key, label in zip([*range(1, 15), "t", "x"], labels):
                self.assertRegex(page, rf"\b{key} [›!‹]  {re.escape(label)}\b")
            services = page.split("03 / SERVICES", 1)[1].split("04 /", 1)[0]
            self.assertRegex(services, r"ZIVPN +○ Inactive")
            self.assertRegex(services, r"cloudflared +◌ No tunnel")
            for name in ("Xray", "HAProxy", "Dropbear", "sing-box", "UDP Custom", "SSH WS",
                         "WSS / SSL", "SlowDNS", "BadVPN", "Web panel", "DNS Router", "Slipstream"):
                self.assertRegex(services, rf"{re.escape(name)} +● Active")
            self.assertLess(services.index("ZIVPN"), services.index("Xray"))
            self.assertRegex(page, r"01 / SIGNAL READOUT")
            self.assertTrue(page.startswith("  Ragner VPS Panel"), page[:80])
            self.assertNotIn("Layout", page)
            self.assertNotIn("RAGNAR / SIGNAL ATLAS", page)
        self.assertIn("\x1b[48;2;17;26;32m", self.render("ssh", 40, tty=True, COLORTERM="truecolor"))


if __name__ == "__main__":
    unittest.main()
