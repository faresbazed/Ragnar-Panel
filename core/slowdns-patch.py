#!/usr/bin/env python3
"""Apply Ragnar Turbo-v4 performance patches to a dnstt source tree.

Supports both upstream bamsoftware.com/git/dnstt.git and the Mygod/dnstt mirror.
Raises ValueError if any expected patch point is missing so builds never silently
ship an unpatched binary.
"""
from pathlib import Path
import re
import sys

TURBO_VERSION = "turbo-v4.5"
MTU_MODES = Path(__file__).with_name("slowdns-mtu.go")


def _sub_once(text, pattern, repl, label, flags=0):
    updated, count = re.subn(pattern, repl, text, count=1, flags=flags)
    if count != 1:
        raise ValueError(f"failed to apply patch step: {label}")
    return updated


def patch_consts(text):
    return _sub_once(
        text,
        r"const\s+QueueSize\s*=\s*\d+",
        # A variable, so the server's -queue-size flag can change it.
        "var QueueSize = 2048",
        "turbotunnel QueueSize",
    )


def patch_remotemap(text):
    # Cap RemoteMap entries so unauthenticated DNS floods with random ClientIDs
    # cannot exhaust memory with unbounded SendQueue allocations.
    return _sub_once(
        text,
        r"(\t\} else \{\n\t\t// Not found, create a new one\.\n)",
        (
            r"\1"
            "\t\tfor len(inner.byAge) >= 1024 {\n"
            "\t\t\theap.Pop(inner)\n"
            "\t\t}\n"
        ),
        "remotemap max entries cap",
    )


def _patch_response_for(text):
    m = re.search(
        r"func responseFor\(query \*dns\.Message, domain dns\.Name\) \(\*dns\.Message, \[\]byte\) \{\n"
        r".*?"
        r"\treturn resp, payload\n\}",
        text,
        flags=re.DOTALL,
    )
    if not m:
        raise ValueError("failed to apply patch step: responseFor adaptive EDNS")
    body = m.group(0)
    body = _sub_once(
        body,
        r"func responseFor\(query \*dns\.Message, domain dns\.Name\) \(\*dns\.Message, \[\]byte\) \{",
        "func responseFor(query *dns.Message, domain dns.Name) (*dns.Message, []byte, int) {",
        "responseFor signature",
    )
    body = body.replace("\t\treturn nil, nil\n", "\t\treturn nil, nil, 0\n")
    body = _sub_once(
        body,
        r"\tif payloadSize < maxUDPPayload \{\n"
        r"\t\tresp\.Flags \|= dns\.RcodeFormatError\n"
        r"\t\tlog\.Printf\([^\n]+\)\n"
        r"\t\treturn resp, nil\n"
        r"\t\}\n\n"
        r"\treturn resp, payload\n\}",
        (
            "\teffectiveUDP := payloadSize\n"
            "\tif effectiveUDP > maxUDPPayload {\n"
            "\t\teffectiveUDP = maxUDPPayload\n"
            "\t}\n\n"
            "\treturn resp, payload, effectiveUDP\n}"
        ),
        "responseFor adaptive payload size",
    )
    body = body.replace("\t\treturn resp, nil\n", "\t\treturn resp, nil, payloadSize\n")
    return text[:m.start()] + body + text[m.end():]


def patch_main(text):
    # The numbers named below are the defaults of the flags in slowdns-mtu.go.
    # 1. SMUX buffers: 4 MB per-stream, 16 MB total session receive buffer so
    #    one stream cannot starve concurrent multiplexed streams.
    text = _sub_once(
        text,
        r"smuxConfig\.MaxStreamBuffer\s*=\s*[^\n]+",
        (
            "smuxConfig.MaxStreamBuffer = smuxStreamMB * 1024 * 1024\n"
            "\tsmuxConfig.MaxReceiveBuffer = smuxSessionMB * 1024 * 1024"
        ),
        "smux buffers",
    )

    # 2. KCP turbo parameters: aggressive nodelay (10ms tick, fast resend=2,
    #    no congestion window), immediate ACKs, immediate writes, 2048 static
    #    window matched to turbotunnel.QueueSize.
    text = _sub_once(
        text,
        r"conn\.SetNoDelay\([^)]*\)\s*\n\s*conn\.SetWindowSize\([^)]*\)",
        (
            "conn.SetNoDelay(1, 10, 2, 1)\n"
            "\t\tconn.SetWindowSize(kcpWindow, kcpWindow)\n"
            "\t\tconn.SetACKNoDelay(true)\n"
            "\t\tconn.SetWriteDelay(false)"
        ),
        "KCP turbo parameters",
        flags=re.DOTALL,
    )
    text = _sub_once(
        text,
        r"mtu := maxEncodedPayload - 2\b",
        (
            "mtu, mtuErr := initialMTU()\n"
            "\tif mtuErr != nil {\n"
            "\t\treturn mtuErr\n"
            "\t}"
        ),
        "session MTU for the selected MTU mode",
    )
    # The session's one SetMtu call uses the MTU chosen here.
    text = _sub_once(
        text,
        r'(\t+)log\.Printf\("begin session %08x", conn\.GetConv\(\)\)\n',
        r"\1mtu := sessionStart(conn, mtu)\n",
        "per-session MTU",
    )
    text = _sub_once(
        text,
        r'(log\.Printf\("end session %08x", conn\.GetConv\(\)\)\n(\t+)conn\.Close\(\)\n)',
        r"\1\2sessionEnd(conn)\n",
        "forget ended sessions",
    )
    text = _sub_once(
        text,
        r"(\tttConn := turbotunnel\.NewQueuePacketConn\([^\n]*\)\n)",
        r"\1\tgo watchSessions(ttConn)\n",
        "session watchdog",
    )
    text = _sub_once(
        text,
        r"(\t\tif rc := conn\.SetMtu\(mtu\); !rc \{\n\t\t\tpanic\(rc\)\n\t\t\}\n)",
        r"\1\t\ttrackSession(conn)\n",
        "track sessions for adaptive MTU",
    )
    text = _sub_once(
        text,
        r"(\t+)(ttConn\.QueueIncoming\(p, clientID\))",
        r"\1observeIncoming(clientID, p)\n\1\2",
        "observe client acknowledgements",
    )

    # 3. Larger responses may still pack multiple complete packets.
    text = _patch_response_for(text)
    text = _sub_once(
        text,
        r"type record struct \{\n"
        r"\tResp\s+\*dns\.Message\n"
        r"\tAddr\s+net\.Addr\n"
        r"\tClientID\s+turbotunnel\.ClientID\n"
        r"\}",
        (
            "// Retransmissions must fit even if the next query only supports 512 bytes.\n"
            "func sessionMTU() int {\n"
            "\treturn computeMaxEncodedPayload(min(maxUDPPayload, 512)) - 2\n"
            "}\n\n"
            "func adaptivePayloadLimit(resp *dns.Message, maxUDP int) int {\n"
            "\tif maxUDP <= 0 {\n"
            "\t\tmaxUDP = maxUDPPayload\n"
            "\t}\n"
            "\tqnameLen := 1\n"
            "\tif len(resp.Question) > 0 {\n"
            "\t\tfor _, label := range resp.Question[0].Name {\n"
            "\t\t\tqnameLen += len(label) + 1\n"
            "\t\t}\n"
            "\t}\n"
            "\toverhead := 12 + (qnameLen + 4) + 12\n"
            "\tif len(resp.Additional) > 0 {\n"
            "\t\toverhead += 11\n"
            "\t}\n"
            "\trdataMax := maxUDP - overhead\n"
            "\tif rdataMax <= 1 {\n"
            "\t\treturn 0\n"
            "\t}\n"
            "\treturn rdataMax - (rdataMax+255)/256\n"
            "}\n\n"
            "type record struct {\n"
            "\tResp     *dns.Message\n"
            "\tAddr     net.Addr\n"
            "\tClientID turbotunnel.ClientID\n"
            "\tMaxUDP   int\n"
            "}"
        ),
        "record MaxUDP and adaptive EDNS helpers",
    )
    text = _sub_once(
        text,
        r"resp, payload := responseFor\(&query, domain\)",
        (
            "resp, payload, respMaxUDP := responseFor(&query, domain)\n"
            "\t\trespMaxUDP = transportLimit(addr, respMaxUDP)"
        ),
        "recvLoop responseFor call",
    )
    text = _sub_once(
        text,
        r"(\t+)(if n == len\(clientID\) \{\n)",
        r"\1\2\1\tobserveQuery(clientID, respMaxUDP)\n",
        "record each client's EDNS budget",
    )
    text = _sub_once(
        text,
        r"resp, _ := responseFor\(query, dns\.Name\(\[\]\[\]byte\{\}\)\)",
        "resp, _, _ := responseFor(query, dns.Name([][]byte{}))",
        "computeMaxEncodedPayload responseFor call",
    )

    # 4. Explicit 16 MB UDP socket buffers on the DNS listener so reboots do
    #    not drop back to net.core.rmem_default (512 KB).
    text = _sub_once(
        text,
        r'(dnsConn, err := net\.ListenPacket\("udp", udpAddr\)\n'
        r'\t\tif err != nil \{\n'
        r'\t\t\tfmt\.Fprintf\(os\.Stderr, "opening UDP listener: %v\\n", err\)\n'
        r'\t\t\tos\.Exit\(1\)\n'
        r'\t\t\})',
        (
            r'\1\n'
            '\t\tif uc, ok := dnsConn.(*net.UDPConn); ok {\n'
            '\t\t\t_ = uc.SetReadBuffer(16 * 1024 * 1024)\n'
            '\t\t\t_ = uc.SetWriteBuffer(16 * 1024 * 1024)\n'
            '\t\t}\n'
            '\t\tdnsConn = withTCPFallback(dnsConn)'
        ),
        "UDP socket buffers",
    )

    # 5. Shard sendLoop across 16 workers (4096 total queued queries vs 100)
    #    keyed by ClientID[0] so different clients run in parallel without
    #    evicting each other's waits, while each client stays ordered.
    text = _sub_once(
        text,
        r"(func recvLoop\([^)]*?)ch chan<- \*record",
        r"\1chs []chan *record",
        "recvLoop signature",
    )
    text = _sub_once(
        text,
        r"case ch <- &record\{resp, addr, clientID\}:",
        "case chs[int(clientID[0])%len(chs)] <- &record{resp, addr, clientID, respMaxUDP}:",
        "recvLoop sharded dispatch",
    )
    text = _sub_once(
        text,
        r"ch := make\(chan \*record, \d+\)\n\tdefer close\(ch\)",
        (
            "chs := make([]chan *record, sendWorkers)\n"
            "\tfor i := range chs {\n"
            "\t\tchs[i] = make(chan *record, 256)\n"
            "\t\tdefer close(chs[i])\n"
            "\t}"
        ),
        "run sharded channels",
    )
    text = _sub_once(
        text,
        r"go func\(\) \{\n(\t\tdefer done\(\)\n)?\t\terr := sendLoop\(dnsConn, ttConn, ch, maxEncodedPayload\)\n"
        r"\t\tif err != nil \{\n\t\t\tlog\.Printf\(\"sendLoop: %v\", err\)\n\t\t\}\n\t\}\(\)",
        lambda m: (
            "for _, workerCh := range chs {\n"
            "\t\tworkerCh := workerCh\n"
            "\t\tgo func() {\n"
            + (("\t\t\tdefer done()\n") if m.group(1) else "")
            + "\t\t\terr := sendLoop(dnsConn, ttConn, workerCh, maxEncodedPayload)\n"
            "\t\t\tif err != nil {\n"
            "\t\t\t\tlog.Printf(\"sendLoop: %v\", err)\n"
            "\t\t\t}\n"
            "\t\t}()\n"
            "\t}"
        ),
        "run parallel sendLoop workers",
    )
    text = _sub_once(
        text,
        r"recvLoop\(domain, dnsConn, ttConn, ch([,)])",
        r"recvLoop(domain, dnsConn, ttConn, chs\1",
        "run recvLoop call",
    )

    # 6. Fast-path sendLoop with per-response adaptive packing & truncation.
    text = _sub_once(
        text,
        r"\t\t\tlimit := maxEncodedPayload\n",
        (
            "\t\t\trespLimit := rec.MaxUDP\n"
            "\t\t\tif respLimit <= 0 {\n"
            "\t\t\t\trespLimit = maxUDPPayload\n"
            "\t\t\t}\n"
            "\t\t\tplan = planResponse(rec.ClientID, rec.Addr, respLimit)\n"
            "\t\t\tlimit := adaptivePayloadLimit(rec.Resp, plan.limit)\n"
            "\t\t\tif limit <= 0 && !plan.strict {\n"
            "\t\t\t\tlimit = maxEncodedPayload\n"
            "\t\t\t}\n"
            "\t\t\tplan.start(rec.Resp, limit)\n"
        ),
        "sendLoop adaptive payload limit",
    )
    text = _sub_once(
        text,
        r"(\t\tif rec\.Resp\.Rcode\(\) == dns\.RcodeNoError && len\(rec\.Resp\.Question\) == 1 \{\n)",
        r"\t\tvar plan *responsePlan\n\1",
        "sendLoop response plan",
    )
    # A first packet that cannot fit may wait for the resolver's TCP retry.
    text = _sub_once(
        text,
        r"(\t+)if payload\.Len\(\) == 0 \{\n(\t+// No packet length check)",
        (
            r"\1if payload.Len() == 0 && plan.deferOversize(p) {\n"
            r"\1\tif !plan.drop {\n"
            r"\1\t\tttConn.Stash(p, rec.ClientID)\n"
            r"\1\t}\n"
            r"\1\tbreak\n"
            r"\1} else if payload.Len() == 0 {\n\2"
        ),
        "sendLoop oversized packet rescue",
    )
    text = _sub_once(
        text,
        r"(\t+)(binary\.Write\(&payload, binary\.BigEndian, uint16\(len\(p\)\)\))",
        r"\1plan.packet(p)\n\1\2",
        "sendLoop packet accounting",
    )
    text = _sub_once(
        text,
        r"(\t+)(rec\.Resp\.Answer\[0\]\.Data = dns\.EncodeRDataTXT\(payload\.Bytes\(\)\))",
        r"\1plan.finish(&payload)\n\1\2",
        "sendLoop probe padding",
    )
    text = _sub_once(
        text,
        r"\t\tif len\(buf\) > maxUDPPayload \{\n"
        r"\t\t\tlog\.Printf\(\"truncating response of %d bytes to max of %d\", len\(buf\), maxUDPPayload\)\n"
        r"\t\t\tbuf = buf\[:maxUDPPayload\]\n"
        r"\t\t\tbuf\[2\] \|= 0x02 // TC = 1\n"
        r"\t\t\}",
        (
            "\t\ttruncLimit := rec.MaxUDP\n"
            "\t\tif truncLimit <= 0 {\n"
            "\t\t\ttruncLimit = maxUDPPayload\n"
            "\t\t}\n"
            "\t\tif plan != nil {\n"
            "\t\t\ttruncLimit = plan.truncLimit(truncLimit, len(buf))\n"
            "\t\t\tif plan.tc {\n"
            "\t\t\t\tbuf[2] |= 0x02 // TC = 1: retry over TCP\n"
            "\t\t\t}\n"
            "\t\t}\n"
            "\t\tif len(buf) > truncLimit {\n"
            "\t\t\tlog.Printf(\"truncating response of %d bytes to max of %d\", len(buf), truncLimit)\n"
            "\t\t\tbuf = buf[:truncLimit]\n"
            "\t\t\tbuf[2] |= 0x02 // TC = 1\n"
            "\t\t}"
        ),
        "sendLoop adaptive truncation",
    )
    text = _sub_once(
        text,
        r"\t\t\ttimer := time\.NewTimer\(maxResponseDelay\)\n"
        r"(?:\t\t\ttimerExpired := false\n)?"
        r"\t\t\tfor \{\n"
        r"\t\t\t\tvar p \[\]byte\n"
        r"\t\t\t\tunstash := ttConn\.Unstash\(rec\.ClientID\)\n"
        r"\t\t\t\toutgoing := ttConn\.OutgoingQueue\(rec\.ClientID\)\n"
        r".*?"
        r"\t\t\t\tif len\(p\) == 0 \{",
        (
            "\t\t\tunstash := ttConn.Unstash(rec.ClientID)\n"
            "\t\t\toutgoing := ttConn.OutgoingQueue(rec.ClientID)\n"
            "\t\t\tfor {\n"
            "\t\t\t\tvar p []byte\n"
            "\t\t\t\tselect {\n"
            "\t\t\t\tcase p = <-unstash:\n"
            "\t\t\t\tdefault:\n"
            "\t\t\t\t\tselect {\n"
            "\t\t\t\t\tcase p = <-unstash:\n"
            "\t\t\t\t\tcase p = <-outgoing:\n"
            "\t\t\t\t\tdefault:\n"
            "\t\t\t\t\t\tif payload.Len() > 0 {\n"
            "\t\t\t\t\t\t\tbreak\n"
            "\t\t\t\t\t\t}\n"
            "\t\t\t\t\t\ttimer := time.NewTimer(maxResponseDelay)\n"
            "\t\t\t\t\t\tselect {\n"
            "\t\t\t\t\t\tcase p = <-unstash:\n"
            "\t\t\t\t\t\tcase p = <-outgoing:\n"
            "\t\t\t\t\t\tcase <-timer.C:\n"
            "\t\t\t\t\t\tcase nextRec = <-ch:\n"
            "\t\t\t\t\t\t}\n"
            "\t\t\t\t\t\tif !timer.Stop() {\n"
            "\t\t\t\t\t\t\tselect {\n"
            "\t\t\t\t\t\t\tcase <-timer.C:\n"
            "\t\t\t\t\t\t\tdefault:\n"
            "\t\t\t\t\t\t\t}\n"
            "\t\t\t\t\t\t}\n"
            "\t\t\t\t\t}\n"
            "\t\t\t\t}\n"
            "\t\t\t\tif len(p) == 0 {"
        ),
        "sendLoop fast path",
        flags=re.DOTALL,
    )
    text = _sub_once(
        text,
        r"(?:\t\t\tif !timerExpired && !timer\.Stop\(\) \{\n\t\t\t\t<-timer\.C\n\t\t\t\}|\t\t\ttimer\.Stop\(\))\n",
        "",
        "sendLoop trailing timer stop",
    )

    return text


def patch_tree(root):
    root = Path(root)
    consts_path = root / "turbotunnel" / "consts.go"
    remotemap_path = root / "turbotunnel" / "remotemap.go"
    main_path = root / "dnstt-server" / "main.go"
    if not consts_path.is_file() or not remotemap_path.is_file() or not main_path.is_file():
        raise ValueError(f"not a dnstt source tree: {root}")
    consts_path.write_text(patch_consts(consts_path.read_text()))
    remotemap_path.write_text(patch_remotemap(remotemap_path.read_text()))
    main = main_path.read_text()
    module = re.search(r'"([^"\n]+)/turbotunnel"', main)
    if not module:
        raise ValueError("failed to apply patch step: dnstt module path")
    main_path.write_text(patch_main(main))
    (main_path.parent / "ragnar_mtu.go").write_text(
        MTU_MODES.read_text().replace("www.bamsoftware.com/git/dnstt.git", module.group(1)))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: slowdns-patch.py <dnstt-source-dir>")
    try:
        patch_tree(sys.argv[1])
    except (OSError, ValueError) as exc:
        sys.exit(f"[slowdns-patch] ERROR: {exc}")
