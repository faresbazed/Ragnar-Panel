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

// tunnel is one KCP session through sendLoop, with DNS responses delivered
// by hand so that a test decides which ones the path loses.
type tunnel struct {
	t        *testing.T
	id       turbotunnel.ClientID
	packets  *turbotunnel.QueuePacketConn
	wire     *turbotunnel.QueuePacketConn
	sender   *kcp.KCP
	receiver *kcp.KCP
	budget   int
}

func newTunnel(t *testing.T, mode string) *tunnel {
	mtuMode = mode
	pathsMu.Lock()
	paths = map[turbotunnel.ClientID]*pathState{}
	pathsMu.Unlock()
	t.Cleanup(func() { mtuMode = "stable" })

	tn := &tunnel{t: t, id: turbotunnel.ClientID{1}}
	tn.packets = turbotunnel.NewQueuePacketConn(tn.id, 0)
	t.Cleanup(func() { tn.packets.Close() })
	tn.wire = turbotunnel.NewQueuePacketConn(tn.id, 0)
	t.Cleanup(func() { tn.wire.Close() })
	tn.sender = kcp.NewKCP(1, func(p []byte, n int) {
		if _, err := tn.packets.WriteTo(p[:n], tn.id); err != nil {
			t.Fatal(err)
		}
	})
	mtu, err := initialMTU()
	if err != nil || tn.sender.SetMtu(mtu) != 0 {
		t.Fatal("invalid session MTU")
	}
	tn.sender.NoDelay(1, 10, 2, 1)
	tn.receiver = kcp.NewKCP(1, func(p []byte, n int) {
		observeIncoming(tn.id, p[:n])
		if tn.sender.Input(p[:n], true, false) != 0 {
			t.Fatal("bad acknowledgement")
		}
	})
	tn.receiver.NoDelay(1, 10, 2, 1)
	tn.budget = computeMaxEncodedPayload(maxUDPPayload)
	return tn
}

// response answers one query whose resolver accepts limit bytes and returns
// the DNS message and the packets in it. tcp marks a query retried over TCP.
func (tn *tunnel) response(limit int, tcp bool) ([]byte, []byte) {
	tn.t.Helper()
	// Maximum-length question plus an OPT record leaves the least room.
	label := bytes.Repeat([]byte("A"), 63)
	q := &dns.Message{
		Question:   []dns.Question{{Name: dns.Name{label, label, label, label[:61]}, Type: dns.RRTypeTXT, Class: 1}},
		Additional: []dns.RR{{Type: dns.RRTypeOPT, Class: uint16(limit)}},
	}
	resp, _, size := responseFor(q, dns.Name{})
	if tcp {
		size = tcpResponseSize
	}
	ch := make(chan *record, 1)
	ch <- &record{Resp: resp, Addr: tn.id, ClientID: tn.id, MaxUDP: size}
	close(ch)
	if err := sendLoop(tn.wire, tn.packets, ch, tn.budget); err != nil {
		tn.t.Fatal(err)
	}
	var buf []byte
	select {
	case buf = <-tn.wire.OutgoingQueue(tn.id):
	default:
		tn.t.Fatal("no DNS response")
	}
	msg, err := dns.MessageFromWireFormat(buf)
	if err != nil || len(msg.Answer) != 1 {
		tn.t.Fatalf("invalid response: %v", err)
	}
	data, err := dns.DecodeRDataTXT(msg.Answer[0].Data)
	if err != nil {
		tn.t.Fatal(err)
	}
	return buf, data
}

// deliver hands a response's packets to the client.
func (tn *tunnel) deliver(data []byte) {
	tn.t.Helper()
	for len(data) > 0 {
		if len(data) < 2 {
			tn.t.Fatal("missing packet length")
		}
		n := int(binary.BigEndian.Uint16(data))
		if n > len(data)-2 {
			tn.t.Fatal("invalid packet")
		}
		// The client drops probe filler, as it does any foreign packet.
		if rc := tn.receiver.Input(data[2:2+n], true, false); rc != 0 && rc != -1 {
			tn.t.Fatal("invalid packet")
		}
		data = data[2+n:]
	}
	tn.receiver.Update()
}

func (tn *tunnel) path() *pathState {
	tn.t.Helper()
	st := lookupPath(tn.id, false)
	if st == nil {
		tn.t.Fatal("session is not tracked")
	}
	return st
}

// send queues data and lets KCP cut it into packets.
func (tn *tunnel) send(data []byte) {
	tn.t.Helper()
	if tn.sender.Send(data) != 0 {
		tn.t.Fatal("send failed")
	}
	time.Sleep(15 * time.Millisecond) // past KCP's flush interval
	tn.sender.Update()
}

// transfer sends want and delivers every response that the path accepts.
func (tn *tunnel) transfer(want []byte, limit int, accept func(buf []byte) bool) {
	tn.t.Helper()
	tn.send(want)
	tn.receive(want, limit, accept)
}

// receive waits for data that was already sent.
func (tn *tunnel) receive(want []byte, limit int, accept func(buf []byte) bool) {
	tn.t.Helper()
	got := make([]byte, 0, len(want))
	chunk := make([]byte, len(want))
	for deadline := time.Now().Add(8 * time.Second); time.Now().Before(deadline); {
		tn.sender.Update()
		for {
			buf, data := tn.response(limit, false)
			if buf[2]&2 != 0 {
				// A resolver retries a truncated answer over TCP.
				buf, data = tn.response(limit, true)
			} else if !accept(buf) {
				continue
			}
			if len(data) == 0 {
				break
			}
			tn.deliver(data)
		}
		for n := tn.receiver.Recv(chunk); n > 0; n = tn.receiver.Recv(chunk) {
			got = append(got, chunk[:n]...)
		}
		if len(got) == len(want) {
			if !bytes.Equal(got, want) {
				tn.t.Fatal("data mismatch")
			}
			return
		}
		time.Sleep(10 * time.Millisecond)
	}
	tn.t.Fatal("stream stalled")
}

// grow runs one probe to completion over a path that carries limit bytes.
func (tn *tunnel) grow(limit int) {
	tn.t.Helper()
	size := 0
	for i := 0; i < 4 && size != limit; i++ {
		tn.transfer(bytes.Repeat([]byte("x"), 100), limit, func([]byte) bool { return true })
		size = tn.path().size
	}
	if size != limit {
		tn.t.Fatalf("response size %d after a %d-byte probe was answered", size, limit)
	}
	if tn.sender.SetMtu(mtuFor(size)) != 0 { // trackSession does this for a live session
		tn.t.Fatal("invalid session MTU")
	}
}

func TestOutstandingDataSurvivesSmallerResponses(t *testing.T) {
	tn := newTunnel(t, "stable")
	want := bytes.Repeat([]byte("abcdef"), 150)
	tn.send(want)
	// Lose the first response, then keep the lower limit for every retry.
	if _, data := tn.response(1232, false); len(data) == 0 || tn.sender.WaitSnd() == 0 {
		t.Fatal("no outstanding data")
	}
	tn.receive(want, 512, func(buf []byte) bool {
		if len(buf) > 512 {
			t.Fatalf("%d-byte response to a 512-byte query", len(buf))
		}
		return true
	})
}

func TestMTUModes(t *testing.T) {
	old := maxUDPPayload
	defer func() { maxUDPPayload, mtuMode = old, "stable" }()
	maxUDPPayload = 900
	small, large := mtuFor(512), mtuFor(900)
	if small >= large {
		t.Fatalf("MTU %d for 512 bytes, %d for 900", small, large)
	}
	for mode, want := range map[string]int{"stable": small, "adaptive": small, "fixed": large} {
		mtuMode = mode
		if got, err := initialMTU(); err != nil || got != want {
			t.Errorf("%s: MTU %d, %v; want %d", mode, got, err, want)
		}
	}
	if mtu := mtuFor(4096); mtu > 1500 {
		t.Errorf("MTU %d for 4096 bytes is more than KCP accepts", mtu)
	}
	mtuMode = "auto"
	if _, err := initialMTU(); err == nil {
		t.Error("unknown mode accepted")
	}
}

func TestAdaptiveStartsSmallAndGrowsAfterProbe(t *testing.T) {
	tn := newTunnel(t, "adaptive")
	tn.send(bytes.Repeat([]byte("x"), 4000))
	// The first response is the probe: padded to the size under test, but
	// every data packet in it still fits a 512-byte response.
	buf, data := tn.response(1232, false)
	if len(buf) <= 512 || len(buf) > 1232 {
		t.Fatalf("%d-byte probe for a 1232-byte query", len(buf))
	}
	for rest := data; len(rest) > 2; {
		n := int(binary.BigEndian.Uint16(rest))
		if p := rest[2 : 2+n]; binary.LittleEndian.Uint32(p) == 1 && n > mtuFor(512) {
			t.Fatalf("%d-byte packet before the path was proven", n)
		}
		rest = rest[2+n:]
	}
	// Until the probe is answered, nothing else exceeds 512 bytes.
	if buf, _ := tn.response(1232, false); len(buf) > 512 {
		t.Fatalf("%d-byte response before the probe was answered", len(buf))
	}
	if st := tn.path(); st.size != 512 || st.probeSize != 1232 {
		t.Fatalf("size %d, probing %d", st.size, st.probeSize)
	}
	tn.deliver(data)
	if st := tn.path(); st.size != 1232 || st.verified != 1232 {
		t.Fatalf("size %d, verified %d after the probe was answered", st.size, st.verified)
	}
}

func TestAdaptiveFailedProbeFallsBack(t *testing.T) {
	tn := newTunnel(t, "adaptive")
	// The path drops everything above 700 bytes, whatever queries claim.
	lost := 0
	accept := func(buf []byte) bool {
		if len(buf) > 700 {
			lost++
		}
		return len(buf) <= 700
	}
	tn.send(bytes.Repeat([]byte("x"), 3000))
	if buf, _ := tn.response(1232, false); len(buf) <= 700 {
		t.Fatalf("%d-byte response, want a probe", len(buf))
	}
	st := tn.path()
	st.mu.Lock()
	st.probeSent = time.Now().Add(-2 * probeTimeoutMax) // let the probe time out
	st.mu.Unlock()
	// The fallback is immediate: nothing after the timeout is padded, and
	// the data the probe carried still arrives.
	tn.receive(bytes.Repeat([]byte("x"), 3000), 1232, accept)
	if lost != 0 {
		t.Fatalf("%d more responses lost after the probe failed", lost)
	}
	if st.size != 512 || st.failSize != 1232 || !st.failUntil.After(time.Now()) {
		t.Fatalf("size %d, failed size %d", st.size, st.failSize)
	}
	// The next probe searches below the size that failed.
	if size := st.nextProbeSize(time.Now(), 1232); size <= 512 || size >= 1232 {
		t.Fatalf("next probe is %d bytes", size)
	}
}

func TestAdaptiveShrinkKeepsOutstandingData(t *testing.T) {
	for _, tcp := range []bool{true, false} {
		tn := newTunnel(t, "adaptive")
		tn.grow(1232)
		want := bytes.Repeat([]byte("abcdef"), 500)
		tn.send(want)
		// Lose a full-size response, then every query allows only 512 bytes.
		if buf, _ := tn.response(1232, false); len(buf) <= 512 || tn.sender.WaitSnd() == 0 {
			t.Fatal("no large outstanding data")
		}
		st := tn.path()
		st.mu.Lock()
		st.rescueTC = tcp
		st.mu.Unlock()
		large := 0
		tn.receive(want, 512, func(buf []byte) bool {
			if len(buf) > 512 {
				large++
			}
			return true
		})
		if tcp && large != 0 {
			t.Fatalf("%d oversized UDP responses although TCP was available", large)
		}
		if st.verified != 512 {
			t.Fatalf("still trusting %d bytes after responses shrank", st.verified)
		}
		// The size must be proven again before it is used for new probes.
		if buf, _ := tn.response(512, false); len(buf) > 512 {
			t.Fatalf("%d-byte response to a 512-byte query", len(buf))
		}
	}
}

func TestFixedShrinkKeepsOutstandingData(t *testing.T) {
	tn := newTunnel(t, "fixed")
	want := bytes.Repeat([]byte("abcdef"), 500)
	tn.send(want)
	if buf, _ := tn.response(1232, false); len(buf) <= 512 || tn.sender.WaitSnd() == 0 {
		t.Fatal("no large outstanding data")
	}
	tn.receive(want, 512, func(buf []byte) bool {
		if len(buf) > 512 {
			t.Fatalf("%d-byte UDP response to a 512-byte query", len(buf))
		}
		return true
	})
}
