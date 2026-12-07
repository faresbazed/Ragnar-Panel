#!/usr/bin/env python3
"""Apply Ragnar Turbo-v4 performance patches to a dnstt source tree.

Supports both upstream bamsoftware.com/git/dnstt.git and the Mygod/dnstt mirror.
Raises ValueError if any expected patch point is missing so builds never silently
ship an unpatched binary.
"""
from pathlib import Path
import re
import sys

TURBO_VERSION = "turbo-v4"


def _sub_once(text, pattern, repl, label, flags=0):
    updated, count = re.subn(pattern, repl, text, count=1, flags=flags)
    if count != 1:
        raise ValueError(f"failed to apply patch step: {label}")
    return updated


def patch_consts(text):
    return _sub_once(
        text,
        r"const\s+QueueSize\s*=\s*\d+",
        "const QueueSize = 2048",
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
    # 1. SMUX buffers: 4 MB per-stream, 16 MB total session receive buffer so
    #    one stream cannot starve concurrent multiplexed streams.
    text = _sub_once(
        text,
        r"smuxConfig\.MaxStreamBuffer\s*=\s*[^\n]+",
        (
            "smuxConfig.MaxStreamBuffer = 4 * 1024 * 1024\n"
            "\tsmuxConfig.MaxReceiveBuffer = 16 * 1024 * 1024"
        ),
        "smux buffers",
    )

    # 2. KCP turbo parameters: aggressive nodelay (10ms tick, fast resend=2,
    #    no congestion window), immediate ACKs, immediate writes, 2048 static
    #    window matched to turbotunnel.QueueSize, and per-client adaptive MTU.
    text = _sub_once(
        text,
        r"conn\.SetNoDelay\([^)]*\)\s*\n\s*conn\.SetWindowSize\([^)]*\)",
        (
            "conn.SetNoDelay(1, 10, 2, 1)\n"
            "\t\tconn.SetWindowSize(2048, 2048)\n"
            "\t\tconn.SetACKNoDelay(true)\n"
            "\t\tconn.SetWriteDelay(false)"
        ),
        "KCP turbo parameters",
        flags=re.DOTALL,
    )
    text = _sub_once(
        text,
        r"\t\tif rc := conn\.SetMtu\(mtu\); !rc \{\n\t\t\tpanic\(rc\)\n\t\t\}",
        (
            "\t\tsessionMTU := mtu\n"
            "\t\tif clientLimit := getClientMaxUDP(conn.RemoteAddr()); clientLimit > 0 && clientLimit < maxUDPPayload {\n"
            "\t\t\tif m := computeMaxEncodedPayload(clientLimit) - 2; m >= 80 && m < sessionMTU {\n"
            "\t\t\t\tsessionMTU = m\n"
            "\t\t\t}\n"
            "\t\t}\n"
            "\t\tif rc := conn.SetMtu(sessionMTU); !rc {\n"
            "\t\t\tpanic(rc)\n"
            "\t\t}\n"
            "\t\tregisterClientSession(conn.RemoteAddr(), conn)"
        ),
        "per-client adaptive KCP MTU",
    )
    text = _sub_once(
        text,
        r"\t\t\tdefer func\(\) \{\n\t\t\t\tlog\.Printf\(\"end session %08x\", conn\.GetConv\(\)\)\n\t\t\t\tconn\.Close\(\)\n\t\t\t\}\(\)",
        (
            "\t\t\tdefer func() {\n"
            "\t\t\t\tunregisterClientSession(conn.RemoteAddr(), conn)\n"
            "\t\t\t\tlog.Printf(\"end session %08x\", conn.GetConv())\n"
            "\t\t\t\tconn.Close()\n"
            "\t\t\t}()"
        ),
        "unregister client session on close",
    )

    # 3. Adaptive EDNS packing: never FORMERR smaller resolvers, track per-client
    #    advertised EDNS payload size, and compute exact per-response TXT budget
    #    using the actual QNAME length instead of the 255-byte worst case.
    text = _patch_response_for(text)
    text = _sub_once(
        text,
        r"type record struct \{\n"
        r"\tResp\s+\*dns\.Message\n"
        r"\tAddr\s+net\.Addr\n"
        r"\tClientID\s+turbotunnel\.ClientID\n"
        r"\}",
        (
            "var (\n"
            "\tclientMaxUDPMu sync.RWMutex\n"
            "\tclientMaxUDP   = make(map[turbotunnel.ClientID]int)\n"
            "\tclientSessions = make(map[turbotunnel.ClientID]*kcp.UDPSession)\n"
            ")\n\n"
            "func registerClientSession(addr net.Addr, sess *kcp.UDPSession) {\n"
            "\tif id, ok := addr.(turbotunnel.ClientID); ok {\n"
            "\t\tclientMaxUDPMu.Lock()\n"
            "\t\tif len(clientSessions) >= 1024 {\n"
            "\t\t\tfor k := range clientSessions {\n"
            "\t\t\t\tdelete(clientSessions, k)\n"
            "\t\t\t\tbreak\n"
            "\t\t\t}\n"
            "\t\t}\n"
            "\t\tclientSessions[id] = sess\n"
            "\t\tclientMaxUDPMu.Unlock()\n"
            "\t}\n"
            "}\n\n"
            "func unregisterClientSession(addr net.Addr, sess *kcp.UDPSession) {\n"
            "\tif id, ok := addr.(turbotunnel.ClientID); ok {\n"
            "\t\tclientMaxUDPMu.Lock()\n"
            "\t\tif clientSessions[id] == sess {\n"
            "\t\t\tdelete(clientSessions, id)\n"
            "\t\t}\n"
            "\t\tclientMaxUDPMu.Unlock()\n"
            "\t}\n"
            "}\n\n"
            "func setClientMaxUDP(id turbotunnel.ClientID, size int) {\n"
            "\tif size <= 0 {\n"
            "\t\treturn\n"
            "\t}\n"
            "\tvar activeSess *kcp.UDPSession\n"
            "\tclientMaxUDPMu.Lock()\n"
            "\tif cur, ok := clientMaxUDP[id]; ok {\n"
            "\t\tif size < cur {\n"
            "\t\t\tclientMaxUDP[id] = size\n"
            "\t\t\tactiveSess = clientSessions[id]\n"
            "\t\t}\n"
            "\t} else {\n"
            "\t\tif len(clientMaxUDP) >= 1024 {\n"
            "\t\t\tfor k := range clientMaxUDP {\n"
            "\t\t\t\tdelete(clientMaxUDP, k)\n"
            "\t\t\t\tbreak\n"
            "\t\t\t}\n"
            "\t\t}\n"
            "\t\tclientMaxUDP[id] = size\n"
            "\t}\n"
            "\tclientMaxUDPMu.Unlock()\n"
            "\tif activeSess != nil {\n"
            "\t\tif m := computeMaxEncodedPayload(size) - 2; m >= 80 {\n"
            "\t\t\t_ = activeSess.SetMtu(m)\n"
            "\t\t}\n"
            "\t}\n"
            "}\n\n"
            "func getClientMaxUDP(addr net.Addr) int {\n"
            "\tif id, ok := addr.(turbotunnel.ClientID); ok {\n"
            "\t\tclientMaxUDPMu.RLock()\n"
            "\t\tsize := clientMaxUDP[id]\n"
            "\t\tclientMaxUDPMu.RUnlock()\n"
            "\t\tif size > 0 {\n"
            "\t\t\treturn size\n"
            "\t\t}\n"
            "\t}\n"
            "\treturn maxUDPPayload\n"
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
        "resp, payload, respMaxUDP := responseFor(&query, domain)",
        "recvLoop responseFor call",
    )
    text = _sub_once(
        text,
        r"if n == len\(clientID\) \{\n",
        "if n == len(clientID) {\n\t\t\tsetClientMaxUDP(clientID, respMaxUDP)\n",
        "recvLoop track client MaxUDP",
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
            '\t\t}'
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
            "chs := make([]chan *record, 16)\n"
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
            "\t\t\tlimit := adaptivePayloadLimit(rec.Resp, respLimit)\n"
            "\t\t\tif limit <= 0 {\n"
            "\t\t\t\tlimit = maxEncodedPayload\n"
            "\t\t\t}\n"
        ),
        "sendLoop adaptive payload limit",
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
    main_path.write_text(patch_main(main_path.read_text()))


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("Usage: slowdns-patch.py <dnstt-source-dir>")
    try:
        patch_tree(sys.argv[1])
    except (OSError, ValueError) as exc:
        sys.exit(f"[slowdns-patch] ERROR: {exc}")
