// Run in the patched dnstt-server package (see test_slowdns_setup.py).
package main

import (
	"bytes"
	"encoding/binary"
	"testing"
	"time"

	"github.com/xtaci/kcp-go/v5"
	"www.bamsoftware.com/git/dnstt.git/dns"
	"www.bamsoftware.com/git/dnstt.git/turbotunnel"
)

func TestOutstandingDataSurvivesSmallerResponses(t *testing.T) {
	id := turbotunnel.ClientID{1}
	packets := turbotunnel.NewQueuePacketConn(id, 0)
	defer packets.Close()
	wire := turbotunnel.NewQueuePacketConn(id, 0)
	defer wire.Close()
	sender := kcp.NewKCP(1, func(p []byte, n int) {
		if _, err := packets.WriteTo(p[:n], id); err != nil {
			t.Fatal(err)
		}
	})
	if sender.SetMtu(sessionMTU()) != 0 {
		t.Fatal("invalid session MTU")
	}
	sender.NoDelay(1, 10, 2, 1)
	receiver := kcp.NewKCP(1, func(p []byte, n int) {
		if sender.Input(p[:n], true, false) != 0 {
			t.Fatal("bad acknowledgement")
		}
	})

	// Maximum-length question plus an OPT record leaves the least room.
	label := bytes.Repeat([]byte("A"), 63)
	name := dns.Name{label, label, label, label[:61]}
	budget := computeMaxEncodedPayload(maxUDPPayload)
	response := func(limit int) []byte {
		t.Helper()
		q := &dns.Message{
			Question:   []dns.Question{{Name: name, Type: dns.RRTypeTXT, Class: 1}},
			Additional: []dns.RR{{Type: dns.RRTypeOPT, Class: uint16(limit)}},
		}
		resp, _, size := responseFor(q, dns.Name{})
		ch := make(chan *record, 1)
		ch <- &record{Resp: resp, Addr: id, ClientID: id, MaxUDP: size}
		close(ch)
		if err := sendLoop(wire, packets, ch, budget); err != nil {
			t.Fatal(err)
		}
		var buf []byte
		select {
		case buf = <-wire.OutgoingQueue(id):
		default:
			t.Fatal("no DNS response")
		}
		if len(buf) < 12 || len(buf) > limit || buf[2]&2 != 0 {
			t.Fatalf("oversized or truncated response at %d bytes", limit)
		}
		msg, err := dns.MessageFromWireFormat(buf)
		if err != nil || len(msg.Answer) != 1 {
			t.Fatalf("invalid response: %v", err)
		}
		data, err := dns.DecodeRDataTXT(msg.Answer[0].Data)
		if err != nil {
			t.Fatal(err)
		}
		return data
	}

	want := bytes.Repeat([]byte("abcdef"), 150)
	if sender.Send(want) != 0 {
		t.Fatal("send failed")
	}
	sender.Update()
	// Lose the first response, then keep the lower limit for every retry.
	if len(response(1232)) == 0 || sender.WaitSnd() == 0 {
		t.Fatal("no outstanding data")
	}
	got := make([]byte, len(want))
	for deadline := time.Now().Add(3 * time.Second); time.Now().Before(deadline); {
		sender.Update()
		for data := response(512); len(data) > 0; {
			if len(data) < 2 {
				t.Fatal("missing packet length")
			}
			n := int(binary.BigEndian.Uint16(data))
			if n > len(data)-2 || receiver.Input(data[2:2+n], true, true) != 0 {
				t.Fatal("invalid packet")
			}
			data = data[2+n:]
		}
		if n := receiver.Recv(got); n >= 0 {
			if !bytes.Equal(got[:n], want) {
				t.Fatal("data mismatch")
			}
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	t.Fatal("original stream stalled")
}
