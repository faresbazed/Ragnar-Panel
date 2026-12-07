#!/usr/bin/env python3
"""Apply Ragnar Turbo-v3 performance patches to a dnstt source tree.

Supports both upstream bamsoftware.com/git/dnstt.git and the Mygod/dnstt mirror.
Raises ValueError if any expected patch point is missing so builds never silently
ship an unpatched binary.
"""
from pathlib import Path
import re
import sys

TURBO_VERSION = "turbo-v3"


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
    #    no congestion window), immediate ACKs, immediate writes, and 2048
    #    static window matched to turbotunnel.QueueSize.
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

    # 3. Explicit 16 MB UDP socket buffers on the DNS listener so reboots do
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

    # 4. Shard sendLoop across 16 workers (4096 total queued queries vs 100)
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
        "case chs[int(clientID[0])%len(chs)] <- &record{resp, addr, clientID}:",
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

    # 5. Fast-path sendLoop: hoist Unstash/OutgoingQueue lookups out of the
    #    inner packing loop (avoids 2 mutex locks + heap fixes per packet) and
    #    only allocate a response-delay timer when no data is immediately ready.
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
