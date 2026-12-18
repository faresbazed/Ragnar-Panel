import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]


def load_patch_module():
    spec = importlib.util.spec_from_file_location("slowdns_patch", ROOT / "core/slowdns-patch.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class SlowDNSSetupTests(unittest.TestCase):
    def run_setup(self, nameserver, stored_nameserver="", restart=False,
                  existing=False, fail_insert=False, marker="turbo-v4.6\n", target="",
                  reapply=None, fail_once="", rotate=False, existing_socks_unit=None,
                  stored_mtu=None, core=None, core_after=None):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            base = tmp / "ragnar"
            slowdns = base / "slowdns"
            slowdns.mkdir(parents=True)
            if marker is not None:
                (slowdns / ".turbo_kcp_patched").write_text(marker)
            (slowdns / "server.key").write_text("private-key\n")
            (slowdns / "server.pub").write_text("public-key\n")
            stored = {"ns": stored_nameserver}
            if stored_mtu is not None:
                stored["slowdns_mtu"] = stored_mtu
            if core is not None:
                stored["slowdns_core"] = core
            (base / "settings.json").write_text(json.dumps(stored))
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            log = tmp / "commands.log"
            log.touch()
            for command in ("iptables", "ip6tables", "ufw", "systemctl", "sysctl", "ethtool"):
                shim = bin_dir / command
                shim.write_text(
                    '#!/usr/bin/env bash\n'
                    'printf "%s %s\\n" "${0##*/}" "$*" >> "$COMMAND_LOG"\n'
                    'case "${0##*/}" in\n'
                    '  systemctl) [[ "$*" != "$FAIL_COMMAND" ]] ;;\n'
                    '  iptables|ip6tables) [[ " $* " != *" -C "* && " $* " != *" -D "* ]] ;;\n'
                    '  sysctl) [[ "$*" == *udp_mem ]] && printf "1\\t2\\t3\\n" || echo 33554432 ;;\n'
                    '  ethtool) [[ "$1" != -k ]] || printf "%s\\n" "generic-receive-offload: on" '
                    '"generic-segmentation-offload: off" "tcp-segmentation-offload: on";;\n'
                    'esac\n'
                )
                shim.chmod(0o755)
            binary = bin_dir / "dnstt-server"
            binary.write_text('#!/bin/sh\n[ "$KEYGEN" = yes ] || exit 1\n'
                              'echo rotated > "$3"\necho new-public > "$5"\n')
            binary.chmod(0o755)
            ip = bin_dir / "ip"
            ip.write_text('#!/bin/sh\necho "default via 192.0.2.1 dev eth0"\n')
            ip.chmod(0o755)
            source = Path(os.environ.get("SLOWDNS_SETUP_SCRIPT", ROOT / "core/slowdns-setup.sh"))
            script = tmp / "slowdns-setup.sh"
            for helper in ("panel-state.py", "ragnar.py", "slowdns-patch.py"):
                (tmp / helper).symlink_to(ROOT / "core" / helper)
            unit = tmp / "slowdns.service"
            socks_unit = tmp / "ragnar-slowdns-socks.service"
            if existing_socks_unit is not None:
                socks_unit.write_text(existing_socks_unit)
            # Isolate absolute host paths without changing the setup logic.
            script.write_text(source.read_text().replace(
                'THEIR_DIR="/etc/vps-panel/slowdns"', f'THEIR_DIR="{tmp / "sister"}"'
            ).replace('BIN=/usr/local/bin/dnstt-server', f'BIN="{binary}"').replace(
                '/etc/systemd/system/slowdns.service', str(unit)
            ).replace(
                '/etc/systemd/system/ragnar-slowdns-socks.service', str(socks_unit)
            ))
            env = {"RAGNAR_DIR": str(base),
                   "PATH": f"{bin_dir}:{os.environ['PATH']}", "COMMAND_LOG": str(log)}
            argv = ["bash", str(script), nameserver]
            if target:
                argv += ["", "", "", str(target)]
            if fail_once:
                failed = subprocess.run(argv, capture_output=True, text=True,
                                        env={**env, "FAIL_COMMAND": fail_once})
                self.assertNotEqual(failed.returncode, 0)
                self.assertNotIn("SlowDNS running", failed.stdout)
                self.assertIn("systemctl " + fail_once, log.read_text().splitlines())
                log.write_text("")
            result = subprocess.run(argv, capture_output=True, text=True, env=env)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            if rotate:
                env["RAGNAR_SLOWDNS_ROTATE"] = "1"
                failed = subprocess.run(argv, capture_output=True, text=True, env=env)
                self.assertNotEqual(failed.returncode, 0)
                self.assertIn("key generation failed", failed.stdout)
                for folder in (slowdns, tmp / "sister"):
                    self.assertEqual((folder / "server.key").read_text(), "private-key\n")
                    self.assertEqual((folder / "server.pub").read_text(), "public-key\n")
                env["KEYGEN"] = "yes"
            if reapply is not None:
                log.write_text("")
                if core_after is not None:
                    self.first_unit = unit.read_text()
                    saved = json.loads((base / "settings.json").read_text())
                    saved.pop("slowdns_core", None)
                    if core_after:
                        saved["slowdns_core"] = core_after
                    (base / "settings.json").write_text(json.dumps(saved))
                result = subprocess.run(["bash", str(script), *reapply],
                                        capture_output=True, text=True, env=env)
                if rotate:
                    for folder in (slowdns, tmp / "sister"):
                        self.assertEqual((folder / "server.key").read_text(), "rotated\n")
                        self.assertEqual((folder / "server.pub").read_text(), "new-public\n")
            commands = log.read_text().splitlines()
            self.settings = json.loads((base / "settings.json").read_text())
            if os.environ.get("SLOWDNS_TRACE"):
                print(f"nameserver={nameserver!r}, stored={stored_nameserver!r}")
                print(result.stdout, end="")
                print("\n".join(c for c in commands if c.startswith(("iptables ", "ip6tables "))) or "(no iptables/ip6tables commands)")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            if restart:
                state = tmp / "rules.json"
                rules = {}
                for command, loopback in (("iptables", "127.0.0.0/8"), ("ip6tables", "::1/128")):
                    rules[command] = [
                        f"INPUT -p udp --dport {port} -j ACCEPT" for port in (53, 5300)
                    ] + [f"-t nat PREROUTING ! -d {loopback} -p udp --dport 53 -j REDIRECT --to-ports 5300"] if existing else []
                    (bin_dir / command).write_text(
                        '#!/usr/bin/env python3\n'
                        'import json, pathlib, sys\n'
                        f'p = pathlib.Path({str(state)!r})\n'
                        'rules = json.loads(p.read_text())\n'
                        'args = sys.argv[1:]\n'
                        'op = next(a for a in args if a in ("-C", "-I"))\n'
                        'args.remove(op)\n'
                        'rule = " ".join(args)\n'
                        'items = rules[pathlib.Path(sys.argv[0]).name]\n'
                        'if op == "-C": sys.exit(0 if rule in items else 1)\n'
                        f'if {fail_insert!r}: sys.exit(1)\n'
                        'items.append(rule)\n'
                        'p.write_text(json.dumps(rules))\n'
                    )
                state.write_text(json.dumps(rules))
                lines = [line for line in unit.read_text().splitlines()
                         if line.startswith("ExecStartPre=") and " -D " not in line]
                self.assertEqual(len(lines), 6)
                for _ in range(2):
                    for line in lines:
                        argv = shlex.split(line.removeprefix("ExecStartPre=-"))
                        self.assertEqual(argv[:2], ["/bin/sh", "-c"])
                        self.assertIn(str(bin_dir), argv[2])
                        pre = subprocess.run(argv, env=env, capture_output=True, text=True)
                        self.assertEqual(pre.returncode, 1 if fail_insert else 0, pre.stderr)
                actual = json.loads(state.read_text())
                for command in rules:
                    self.assertEqual(len(actual[command]), 0 if fail_insert else 3)
                    if existing:
                        self.assertEqual(actual[command], rules[command])
                    elif not fail_insert:
                        self.assertTrue(all("--comment ragnar-slowdns" in rule for rule in actual[command]))
            return commands, unit.read_text() if unit.exists() else None, (
                socks_unit.read_text() if socks_unit.exists() else None
            )

    def test_blank_nameserver_leaves_firewall_and_services_untouched(self):
        commands, unit, socks_unit = self.run_setup("")
        self.assertEqual([c for c in commands if c.startswith(
            ("iptables ", "ip6tables ", "ufw ", "systemctl "))], [])
        self.assertIsNone(unit)
        self.assertIsNone(socks_unit)

    def assert_service_setup(self, nameserver, stored_nameserver=""):
        commands, unit, socks_unit = self.run_setup(nameserver, stored_nameserver)
        for command in ("iptables", "ip6tables"):
            for spec in (
                "-p udp --dport 5300 -j REDIRECT --to-ports 53",
                "-p udp --dport 53 -j REDIRECT --to-ports 5300",
                "-i eth0 -p udp --dport 53 -j REDIRECT --to-ports 5300",
            ):
                self.assertIn(f"{command} -t nat -D PREROUTING {spec}", commands)
            self.assertFalse(any(c.startswith(command + " -t nat -D PREROUTING !") for c in commands))
            redirects = [c for c in commands if c.startswith(command + " ")
                         and " -I PREROUTING " in c and "-j REDIRECT --to-ports 5300" in c]
            self.assertEqual(len(redirects), 1)
        self.assertIn("ufw allow 53/udp", commands)
        self.assertIn("ufw allow 5300/udp", commands)
        self.assertIn("systemctl restart slowdns", commands)
        self.assertNotIn("Environment=GOGC=", unit)
        self.assertNotIn("Nice=-", unit)
        self.assertIn(f" {nameserver or stored_nameserver} 127.0.0.1:22", unit)
        self.assertIsNone(socks_unit)

    def test_retired_socks5_target_falls_back_to_ssh_and_removes_ragnar_socks_unit(self):
        legacy_unit = "[Service]\nExecStart=/usr/bin/python3 /etc/ragnar/core/slowdns-socks.py\n"
        commands, unit, socks_unit = self.run_setup(
            "ns.example.com", target="1080", existing_socks_unit=legacy_unit
        )
        self.assertIsNone(socks_unit)
        self.assertNotIn("ragnar-slowdns-socks", unit)
        self.assertIn(" ns.example.com 127.0.0.1:22", unit)
        self.assertIn("systemctl restart slowdns", commands)
        self.assertIn("systemctl stop ragnar-slowdns-socks", commands)
        self.assertIn("systemctl disable ragnar-slowdns-socks", commands)

    def test_unregistered_custom_socks_unit_is_preserved(self):
        custom_unit = "[Unit]\nDescription=Operator custom service\n[Service]\nExecStart=/usr/local/bin/custom\n"
        commands, _, socks_unit = self.run_setup(
            "ns.example.com", existing_socks_unit=custom_unit
        )
        self.assertEqual(socks_unit, custom_unit)
        self.assertNotIn("systemctl stop ragnar-slowdns-socks", commands)
        self.assertNotIn("systemctl disable ragnar-slowdns-socks", commands)

    def test_valid_nameserver_adds_redirects_and_creates_service(self):
        self.assert_service_setup("ns.example.com")

    def test_repeat_and_resolver_only_changes_do_not_interrupt_services(self):
        for args in ([], ["", "", "", "192.0.2.53"]):
            with self.subTest(args=args):
                commands, _, _ = self.run_setup("ns.example.com", target="109", reapply=args)
                self.assertIn("systemctl start slowdns", commands)
                self.assertFalse(any(c.startswith("systemctl restart ") for c in commands))

    def test_nameserver_change_restarts_main_service(self):
        commands, unit, _ = self.run_setup("ns.example.com", target="109",
                                           reapply=["new.example.com"])
        self.assertIn("new.example.com", unit)
        self.assertIn("systemctl restart slowdns", commands)

    def test_core_settings_reach_the_kernel_and_the_server(self):
        # Untouched core settings add nothing: the unit is what it was before.
        commands, unit, _ = self.run_setup("ns.example.com")
        self.assertIn(" -mtu 1232 -mtu-mode auto -privkey-file ", unit)
        self.assertNotIn("sysctl", unit)
        self.assertFalse([c for c in commands if c.startswith("sysctl -w net.ipv4.udp_mem")])

        core = {"buffer_max": 134217728, "udp_mem": "100000 200000 400000", "backlog": 65536,
                "udp_buffer_min": 131072, "queue_size": 4096, "workers": 32, "smux_stream": 8,
                "smux_session": 32, "kcp_window": 4096, "probe_timeout": 2000, "probe_retry": 500,
                "probe_step": 64, "tcp_conns": 1024, "tcp_write_wait": 250, "congestion": "bbr",
                "offload": "on"}
        commands, unit, _ = self.run_setup("ns.example.com", core=core, reapply=[""], core_after={})
        self.assertIn(" -mtu-mode auto -queue-size 4096 -workers 32 -smux-stream-mb 8 -smux-session-mb 32"
                      " -kcp-window 4096 -probe-timeout 2000ms -probe-retry 500ms -probe-step 64"
                      " -tcp-conns 1024 -tcp-write-wait 250ms -privkey-file ", self.first_unit)
        applied = {"net.core.rmem_max": "134217728", "net.core.wmem_max": "134217728",
                   "net.ipv4.udp_mem": "100000 200000 400000", "net.core.netdev_max_backlog": "65536",
                   "net.ipv4.udp_rmem_min": "131072", "net.ipv4.udp_wmem_min": "131072",
                   "net.core.default_qdisc": "fq", "net.ipv4.tcp_congestion_control": "bbr"}
        for name, value in applied.items():
            self.assertRegex(self.first_unit, rf'ExecStartPre=-\S*sysctl -w "{name}={value}"\n')
        self.assertRegex(self.first_unit, r"ExecStartPre=-\S*ethtool -K eth0 gro on gso on tso on\n")
        # Reset: the unit is the default one again, the kernel gets back the
        # values the settings replaced, and SlowDNS restarts.
        self.assertIn(" -mtu 1232 -mtu-mode auto -privkey-file ", unit)
        self.assertNotIn("sysctl", unit)
        self.assertNotIn("ethtool", unit)
        self.assertIn("ethtool -K eth0 gro on gso off tso on", commands)
        for name in applied:
            restored = "1 2 3" if name.endswith("udp_mem") else "33554432"
            self.assertIn(f"sysctl -w {name}={restored}", commands)
        self.assertIn("systemctl restart slowdns", commands)

        # Only the changed values are passed; a later change keeps the saved original.
        commands, unit, _ = self.run_setup("ns.example.com", core={"backlog": 65536}, reapply=[""],
                                           core_after={"backlog": 100000, "workers": 4})
        self.assertIn(" -mtu-mode auto -workers 4 -privkey-file ", unit)
        self.assertIn("sysctl -w net.core.netdev_max_backlog=100000", commands)
        self.assertEqual(commands.count("sysctl -n net.core.netdev_max_backlog"), 1)  # the floor check only

        # Adaptive and fixed always keep TCP 53; the earlier on/off switch is ignored.
        for mode in ("adaptive", "fixed"):
            _, unit, _ = self.run_setup("ns.example.com", core={"tcp_fallback": "off"},
                                        reapply=["", "", "", "", "", mode])
            self.assertIn(f" -mtu-mode {mode} -privkey-file ", unit)
            self.assertIn("INPUT -p tcp --dport 53", unit)

    def test_core_settings_are_validated(self):
        def run(*args, stored=None):
            with tempfile.TemporaryDirectory() as directory:
                settings = Path(directory) / "settings.json"
                settings.write_text(json.dumps(stored or {}))
                done = subprocess.run(
                    ["python3", str(ROOT / "core/panel-state.py"), "slowdns-core", *args],
                    env={**os.environ, "RAGNAR_DIR": directory}, capture_output=True, text=True)
                return done, json.loads(settings.read_text())
        done, saved = run("show")
        self.assertEqual(done.stdout.strip("\n").split("\x1f"),
                         ["", "", "", "", "", "", "2048", "16", "4", "16", "2048", "1000", "1000", "32",
                          "512", "100", "0"])
        self.assertEqual(saved, {})
        # Setting a value to its default stores nothing.
        done, saved = run("set", "queue_size=2048", "workers=default", stored={"slowdns_core": {"workers": 8}})
        self.assertEqual((done.returncode, saved), (0, {}))
        # A kernel value has no default of its own: "default" clears the override.
        done, saved = run("set", "congestion=default", "offload=default", "buffer_max=default",
                          stored={"slowdns_core": {"congestion": "cubic", "offload": "off", "buffer_max": 134217728, "workers": 8}})
        self.assertEqual((done.returncode, saved), (0, {"slowdns_core": {"workers": 8}}))
        for bad in ("queue_size=127", "queue_size=8193", "queue_size=abc", "workers=0", "workers=1 2",
                    "smux_stream=32", "kcp_window=31", "probe_timeout=99", "probe_step=7",
                    "tcp_fallback=off", "tcp_conns=15", "tcp_conns=4097", "tcp_write_wait=9", "tcp_write_wait=1001",
                    "congestion=reno", "offload=yes", "udp_mem=1 2", "udp_mem=3 2 1", "udp_mem=0 1 2",
                    "buffer_max=1024", "backlog=-1", "udp_buffer_min=1", "nonsense=1", "queue_size"):
            with self.subTest(bad=bad):
                done, saved = run("set", bad, stored={"ns": "ns.example.com"})
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(saved, {"ns": "ns.example.com"})
        # A hand-edited file cannot put shell or unit syntax into the service.
        for stored in ({"udp_mem": "1 2 3; reboot"}, {"workers": "4\nExecStartPre=/bin/true"}, {"other": 1}, []):
            for action in ("show", "sysctl", "unit"):
                done, _ = run(action, stored={"slowdns_core": stored})
                self.assertNotEqual(done.returncode, 0, (stored, action))
                self.assertEqual(done.stdout, "")
        done, saved = run("reset", stored={"ns": "n", "slowdns_core": {"udp_mem": "bad"}})
        self.assertEqual((done.returncode, saved), (0, {"ns": "n"}))

    def test_mtu_mode_is_saved_and_applied(self):
        # A profile with no mode moves to auto, and the move is saved.
        _, unit, _ = self.run_setup("ns.example.com")
        self.assertIn(" -mtu 1232 -mtu-mode auto ", unit)
        self.assertEqual(self.settings["slowdns_mtu_mode"], "auto")
        # A run that changes nothing else leaves the file as it was.
        for stored in ({}, {"slowdns_mtu_mode": ""}, {"slowdns_mtu_mode": None}):
            with self.subTest(stored=stored), tempfile.TemporaryDirectory() as directory:
                settings = Path(directory) / "settings.json"
                text = json.dumps({"ns": "ns.example.com", **stored})
                settings.write_text(text)
                profile = subprocess.run(
                    ["python3", str(ROOT / "core/panel-state.py"), "slowdns-settings"],
                    env={**os.environ, "RAGNAR_DIR": directory}, capture_output=True, text=True)
                self.assertEqual(profile.returncode, 0, profile.stderr)
                self.assertEqual(settings.read_text(), text)
                changed = subprocess.run(
                    ["python3", str(ROOT / "core/panel-state.py"), "slowdns-settings", "", "1300"],
                    env={**os.environ, "RAGNAR_DIR": directory}, capture_output=True, text=True)
                self.assertEqual(changed.returncode, 0, changed.stderr)
                self.assertEqual(json.loads(settings.read_text())["slowdns_mtu_mode"], "auto")
        # An MTU from before there were modes does not stop the move.
        _, unit, _ = self.run_setup("ns.example.com", stored_mtu=100)
        self.assertIn(" -mtu 100 -mtu-mode auto ", unit)
        for mode in ("auto", "stable"):
            with self.subTest(mode=mode):
                _, unit, _ = self.run_setup("ns.example.com", reapply=["", "", "", "", "", mode])
                self.assertIn(f" -mtu 1232 -mtu-mode {mode} ", unit)
                self.assertEqual(self.settings["slowdns_mtu_mode"], mode)
                # These never answer with more than a query allows: they take
                # no TCP, and give back a redirect an earlier mode added.
                self.assertNotIn("INPUT -p tcp", unit)
                self.assertNotIn("-p tcp --dport 53 -m comment --comment ragnar-slowdns -j REDIRECT --to-ports 5300 ||", unit)
                self.assertIn("-t nat -D PREROUTING ! -d 127.0.0.0/8 -p tcp --dport 53", unit)
        for mode, mtu in (("adaptive", ""), ("fixed", "900")):
            with self.subTest(mode=mode):
                commands, unit, _ = self.run_setup("ns.example.com", reapply=["", "", mtu, "", "", mode])
                self.assertIn(f" -mtu {mtu or 1232} -mtu-mode {mode} ", unit)
                self.assertEqual(self.settings["slowdns_mtu_mode"], mode)
                self.assertIn("systemctl restart slowdns", commands)
                # Large packets need the resolver's TCP retry to reach the server.
                self.assertEqual(unit.count("-p tcp --dport 53 -m comment --comment ragnar-slowdns "
                                            "-j REDIRECT --to-ports 5300"), 4)
        for args in (["", "", "", "", "", "automatic"], ["", "", "100"]):
            with self.subTest(args=args), self.assertRaises(AssertionError):
                self.run_setup("ns.example.com", reapply=args)

    def test_rotation_preserves_identity_on_failure_and_applies_new_keys_on_success(self):
        commands, _, _ = self.run_setup("ns.example.com", reapply=[], rotate=True)
        self.assertIn("systemctl restart slowdns", commands)

    def test_failed_apply_is_not_reported_or_cached_as_success(self):
        for command in ("daemon-reload", "enable slowdns", "restart slowdns",
                        "is-active --quiet slowdns"):
            with self.subTest(command=command):
                commands, _, _ = self.run_setup("ns.example.com", target="109", fail_once=command)
                self.assertIn("systemctl restart slowdns", commands)

    def test_blank_argument_keeps_stored_nameserver(self):
        self.assert_service_setup("", "stored.example.com")

    def test_unit_restores_empty_firewall_idempotently(self):
        self.run_setup("ns.example.com", restart=True)

    def test_unit_preserves_untagged_equivalents(self):
        self.run_setup("ns.example.com", restart=True, existing=True)

    def test_unit_tolerates_unavailable_firewall(self):
        self.run_setup("ns.example.com", restart=True, fail_insert=True)

    def test_patch_module_supports_bamsoftware_and_mygod_layouts(self):
        patch = load_patch_module()
        consts = "package turbotunnel\nconst QueueSize = 128\n"
        self.assertIn("var QueueSize = 2048", patch.patch_consts(consts))
        rmap = "\t} else {\n\t\t// Not found, create a new one.\n\t\trecord = &remoteRecord{}\n"
        self.assertIn("for len(inner.byAge) >= 1024 {", patch.patch_remotemap(rmap))

        bam_main = """package main
func acceptStreams() {
\tsmuxConfig.MaxStreamBuffer = 1 * 1024 * 1024 // default is 65536
}
func acceptSessions() {
\t\tlog.Printf("begin session %08x", conn.GetConv())
\t\tconn.SetNoDelay(
\t\t\t0,
\t\t\t0,
\t\t\t0,
\t\t\t1,
\t\t)
\t\tconn.SetWindowSize(turbotunnel.QueueSize/2, turbotunnel.QueueSize/2)
\t\tif rc := conn.SetMtu(mtu); !rc {
\t\t\tpanic(rc)
\t\t}
\t\tgo func() {
\t\t\tdefer func() {
\t\t\t\tlog.Printf("end session %08x", conn.GetConv())
\t\t\t\tconn.Close()
\t\t\t}()
\t\t}()
}
func responseFor(query *dns.Message, domain dns.Name) (*dns.Message, []byte) {
\tif query.Flags&0x8000 != 0 {
\t\treturn nil, nil
\t}
\tif len(query.Question) != 1 {
\t\treturn resp, nil
\t}
\tif payloadSize < maxUDPPayload {
\t\tresp.Flags |= dns.RcodeFormatError
\t\tlog.Printf("FORMERR: requester payload size %d is too small (minimum %d)", payloadSize, maxUDPPayload)
\t\treturn resp, nil
\t}

\treturn resp, payload
}
type record struct {
\tResp     *dns.Message
\tAddr     net.Addr
\tClientID turbotunnel.ClientID
}
func recvLoop(domain dns.Name, dnsConn net.PacketConn, ttConn *turbotunnel.QueuePacketConn, ch chan<- *record) error {
\t\tresp, payload := responseFor(&query, domain)
\t\tif n == len(clientID) {
\t\t\tttConn.QueueIncoming(p, clientID)
\t\t}
\t\t\tcase ch <- &record{resp, addr, clientID}:
}
func sendLoop() {
\t\tif rec.Resp.Rcode() == dns.RcodeNoError && len(rec.Resp.Question) == 1 {
\t\t\tlimit := maxEncodedPayload
\t\t\ttimer := time.NewTimer(maxResponseDelay)
\t\t\ttimerExpired := false
\t\t\tfor {
\t\t\t\tvar p []byte
\t\t\t\tunstash := ttConn.Unstash(rec.ClientID)
\t\t\t\toutgoing := ttConn.OutgoingQueue(rec.ClientID)
\t\t\t\tif len(p) == 0 {
\t\t\t\t\tbreak
\t\t\t\t}
\t\t\t\tif payload.Len() == 0 {
\t\t\t\t\t// No packet length check for the first
\t\t\t\t\t// packet.
\t\t\t\t}
\t\t\t\tbinary.Write(&payload, binary.BigEndian, uint16(len(p)))
\t\t\t}
\t\t\tif !timerExpired && !timer.Stop() {
\t\t\t\t<-timer.C
\t\t\t}
\t\t\trec.Resp.Answer[0].Data = dns.EncodeRDataTXT(payload.Bytes())
\t\t}
\t\tif len(buf) > maxUDPPayload {
\t\t\tlog.Printf("truncating response of %d bytes to max of %d", len(buf), maxUDPPayload)
\t\t\tbuf = buf[:maxUDPPayload]
\t\t\tbuf[2] |= 0x02 // TC = 1
\t\t}
}
func computeMaxEncodedPayload(limit int) int {
\tresp, _ := responseFor(query, dns.Name([][]byte{}))
\treturn 0
}
func run() {
\tttConn := turbotunnel.NewQueuePacketConn(turbotunnel.DummyAddr{}, idleTimeout*2)
\tmaxEncodedPayload := computeMaxEncodedPayload(maxUDPPayload)
\tmtu := maxEncodedPayload - 2
\tch := make(chan *record, 100)
\tdefer close(ch)
\tgo func() {
\t\tdefer done()
\t\terr := sendLoop(dnsConn, ttConn, ch, maxEncodedPayload)
\t\tif err != nil {
\t\t\tlog.Printf("sendLoop: %v", err)
\t\t}
\t}()
\tgo func() {
\t\tdefer done()
\t\terr := recvLoop(domain, dnsConn, ttConn, ch)
\t}()
}
func main() {
\t\tdnsConn, err := net.ListenPacket("udp", udpAddr)
\t\tif err != nil {
\t\t\tfmt.Fprintf(os.Stderr, "opening UDP listener: %v\\n", err)
\t\t\tos.Exit(1)
\t\t}
}
"""
        patched_bam = patch.patch_main(bam_main)
        for expected in (
            "smuxConfig.MaxStreamBuffer = smuxStreamMB * 1024 * 1024",
            "smuxConfig.MaxReceiveBuffer = smuxSessionMB * 1024 * 1024",
            "conn.SetNoDelay(1, 10, 2, 1)",
            "conn.SetWindowSize(kcpWindow, kcpWindow)",
            "conn.SetACKNoDelay(true)",
            "conn.SetWriteDelay(false)",
            "\t\tmtu := sessionStart(conn, mtu)\n",
            "conn.SetMtu(mtu)",
            "\t\t\t\tconn.Close()\n\t\t\t\tsessionEnd(conn)\n",
            "\tgo watchSessions(ttConn)\n",
            "\t\tif n == len(clientID) {\n\t\t\tobserveQuery(clientID, respMaxUDP)\n",
            "if limit <= 0 && !plan.strict {",
            "if !plan.drop {\n",
            "func adaptivePayloadLimit(",
            "func responseFor(query *dns.Message, domain dns.Name) (*dns.Message, []byte, int)",
            "uc.SetReadBuffer(16 * 1024 * 1024)",
            "uc.SetWriteBuffer(16 * 1024 * 1024)",
            "chs := make([]chan *record, sendWorkers)",
            "chs[int(clientID[0])%len(chs)] <- &record{resp, addr, clientID, respMaxUDP}:",
            "recvLoop(domain, dnsConn, ttConn, chs)",
            "defer done()",
        ):
            self.assertIn(expected, patched_bam)
        self.assertNotIn("timerExpired", patched_bam)
        self.assertNotIn("FORMERR: requester payload size", patched_bam)

        mygod_main = bam_main.replace(
            "ch chan<- *record)",
            "ch chan<- *record, fallbackMgr *FallbackManager)",
        ).replace(
            "\t\t\ttimerExpired := false\n", "",
        ).replace(
            "\t\t\tif !timerExpired && !timer.Stop() {\n\t\t\t\t<-timer.C\n\t\t\t}\n",
            "\t\t\ttimer.Stop()\n",
        ).replace(
            "\t\tdefer done()\n", "",
        ).replace(
            "recvLoop(domain, dnsConn, ttConn, ch)",
            "recvLoop(domain, dnsConn, ttConn, ch, fallbackMgr)",
        )
        patched_mygod = patch.patch_main(mygod_main)
        self.assertIn("recvLoop(domain, dnsConn, ttConn, chs, fallbackMgr)", patched_mygod)
        self.assertIn("chs := make([]chan *record, sendWorkers)", patched_mygod)
        self.assertNotIn("defer done()", patched_mygod)

        for source in (patched_bam, patched_mygod):
            # main.go closes a session only in its original deferred cleanup,
            # and sets its MTU once; auto's own close is in slowdns-mtu.go.
            self.assertEqual(source.count(".Close()"), 1)
            self.assertEqual(source.count(".SetMtu("), 1)
            self.assertNotIn('log.Printf("begin session', source)
            self.assertIn('log.Printf("end session %08x", conn.GetConv())\n\t\t\t\tconn.Close()', source)
            self.assertNotIn("clientSessions", source)
            self.assertNotIn("clientMaxUDP", source)
            self.assertIn("mtu, mtuErr := initialMTU()", source)
            self.assertIn("trackSession(conn)", source)
            self.assertIn("dnsConn = withTCPFallback(dnsConn)", source)
            self.assertIn("return computeMaxEncodedPayload(min(maxUDPPayload, 512)) - 2", source)
            self.assertIn("limit := adaptivePayloadLimit(rec.Resp, plan.limit)", source)
            self.assertIn("truncLimit := rec.MaxUDP", source)

        modes = (ROOT / "core/slowdns-mtu.go").read_text()
        self.assertIn('log.Printf("begin session %08x mode auto budget %d mtu %d", conn.GetConv(), budget, mtu)', modes)
        # One close for a session that auto gives up on, shared by the
        # misfit timer and the watchdog; auto itself never calls SetMtu.
        auto = modes[modes.index("// autoClient is"):modes.index("// tcpPeer is")]
        self.assertEqual(auto.count(".Close()"), 1)
        self.assertNotIn("SetMtu", auto)

        with self.assertRaises(ValueError):
            patch.patch_consts("package turbotunnel\n")

    @unittest.skipUnless(os.environ.get("DNSTT_SOURCE"), "set DNSTT_SOURCE to a pristine local dnstt checkout")
    def test_smaller_responses_preserve_outstanding_data(self):
        with tempfile.TemporaryDirectory() as directory:
            tree = Path(directory) / "dnstt"
            shutil.copytree(os.environ["DNSTT_SOURCE"], tree, ignore=shutil.ignore_patterns(".git"))
            load_patch_module().patch_tree(tree)
            shutil.copy(ROOT / "tests/slowdns_transfer_test.go", tree / "dnstt-server")
            subprocess.run(
                ["go", "test", "-count=1", "-timeout=60s", "./dnstt-server"],
                cwd=tree, check=True, timeout=120,
                env={**os.environ, "GOPROXY": "off", "GOTOOLCHAIN": "local", "GOWORK": "off"},
            )

    def test_failed_build_keeps_binary_and_marker(self):
        with tempfile.TemporaryDirectory() as directory:
            tmp = Path(directory)
            base = tmp / "ragnar"
            slowdns = base / "slowdns"
            slowdns.mkdir(parents=True)
            marker = slowdns / ".turbo_kcp_patched"
            (slowdns / "server.key").write_text("private-key\n")
            (slowdns / "server.pub").write_text("public-key\n")
            (base / "settings.json").write_text("{}")
            bin_dir = tmp / "bin"
            bin_dir.mkdir()
            binary = bin_dir / "dnstt-server"
            binary.write_text("#!/usr/bin/env bash\nexit 0\n")
            binary.chmod(0o755)
            for cmd, body in {
                "sysctl": "echo 33554432",
                "apt-get": "exit 1",
                "wget": "exit 1",
                "git": 'mkdir -p "$3/dnstt-server"',
                "go": """
if [ "$1" = version ]; then echo 'go version go1.24.4 linux/amd64'; exit 0; fi
while [ "$#" -gt 1 ] && [ "$1" != -o ]; do shift; done
echo partial > "$2"
exit 1
""",
            }.items():
                shim = bin_dir / cmd
                shim.write_text("#!/bin/sh\n" + body + "\n")
                shim.chmod(0o755)
            script = tmp / "slowdns-setup.sh"
            for helper in ("panel-state.py", "ragnar.py"):
                (tmp / helper).symlink_to(ROOT / "core" / helper)
            (tmp / "slowdns-patch.py").write_text("")
            script.write_text((ROOT / "core/slowdns-setup.sh").read_text().replace(
                'THEIR_DIR="/etc/vps-panel/slowdns"', f'THEIR_DIR="{tmp / "sister"}"'
            ).replace('BIN=/usr/local/bin/dnstt-server', f'BIN="{binary}"').replace(
                '/tmp/ragnar-slowdns-build.log', str(tmp / "build.log")
            ).replace(
                'mktemp -d -p /var/tmp', f'mktemp -d -p "{tmp}"'
            ))
            for version, force in (("turbo-v4.1", "0"), (load_patch_module().TURBO_VERSION, "1")):
                with self.subTest(version=version, force=force):
                    marker.write_text(version)
                    env = {"RAGNAR_DIR": str(base), "RAGNAR_SLOWDNS_REBUILD": force,
                           "PATH": f"{bin_dir}:/usr/bin:/bin"}
                    result = subprocess.run(["bash", str(script)], capture_output=True,
                                            text=True, env=env, timeout=10)
                    self.assertIn("dnstt-server build failed", result.stdout)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertEqual(binary.read_text(), "#!/usr/bin/env bash\nexit 0\n")
                    self.assertEqual(marker.read_text(), version)
                    self.assertEqual(list(bin_dir.glob("dnstt-server.*")), [])


if __name__ == "__main__":
    unittest.main()
