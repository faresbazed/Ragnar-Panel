package main

// Ragnar SlowDNS MTU modes (-mtu-mode).
//
//   stable    Every KCP segment fits the 512-byte DNS minimum, so data that
//             is already in flight can always be retransmitted.
//   adaptive  Each session starts like stable, proves a larger response size
//             with a probe, and only then grows.
//   fixed     Segments are sized for the -mtu value from the first packet.
//   auto      Each session is sized once, from the EDNS budget its own client
//             advertised (512 up to -mtu), and keeps that size for life.
//
// KCP cannot re-cut a segment once it has a sequence number, and kcp-go
// panics if the MTU is lowered below a segment it still holds, so a session's
// MTU only ever grows. When a later query allows less than a segment needs,
// the segment is rescued instead: it is sent at a size the path has already
// carried, or the resolver is told to retry over TCP (TC=1), where it fits.
//
// auto has no rescue and never sends a response larger than its query
// allows. A packet that does not fit waits; if the client's packets keep
// not fitting, the session is closed so that the client's next session is
// sized from the budget that works.

import (
	"bytes"
	"encoding/binary"
	"flag"
	"fmt"
	"io"
	"log"
	"math/rand"
	"net"
	"sync"
	"time"

	"github.com/xtaci/kcp-go/v5"
	"www.bamsoftware.com/git/dnstt.git/dns"
	"www.bamsoftware.com/git/dnstt.git/turbotunnel"
)

const (
	minResponseSize = 512  // every resolver must accept this much
	tcpResponseSize = 4096 // the dnstt client advertises and reads this much

	kcpHeaderLen = 24
	kcpMaxMTU    = 1500 // kcp-go refuses anything larger
	kcpCmdPush   = 81

	advertBucket    = 15 * time.Second // growth waits out a mixed resolver pool
	probeTimeoutMin = 300 * time.Millisecond
	rescueTimeout   = 2 * time.Second
	failBackoffMin  = 1 * time.Minute
	failBackoffMax  = 16 * time.Minute
	probeRetryMax   = 1 * time.Minute // the pause between probes stops doubling here
	sessionIdle     = 2 * time.Minute
	maxSessions     = 4096

	autoMisfit  = 2 * time.Second  // packets that do not fit for this long end the session
	autoSilence = 2 * time.Second  // so does a client that stops asking for queued data
	autoPenalty = 60 * time.Second // how long a budget that failed caps the client's sessions
	autoWatch   = 1 * time.Second

	tcpIdle = 10 * time.Second
)

var (
	mtuMode = "stable"

	// SlowDNS core settings; the defaults are the panel's tuned values.
	queueSize       = 2048
	sendWorkers     = 16
	smuxStreamMB    = 4
	smuxSessionMB   = 16
	kcpWindow       = 2048
	probeTimeoutMax = 1 * time.Second
	probeRetry      = 1 * time.Second
	probeStep       = 32 // stop searching when the gap is smaller than this
	tcpFallback     = "auto"
	tcpMaxConns     = 512
	tcpWriteWait    = 100 * time.Millisecond

	mtuCacheMu sync.Mutex
	mtuCache   = map[int]int{}

	pathsMu    sync.Mutex
	paths      = map[turbotunnel.ClientID]*pathState{}
	pathsSwept time.Time

	autoMu      sync.Mutex
	autoClients = map[turbotunnel.ClientID]*autoClient{}
	autoQueues  *turbotunnel.QueuePacketConn
)

func init() {
	flag.StringVar(&mtuMode, "mtu-mode", mtuMode, "stable, adaptive, fixed or auto")
	flag.IntVar(&queueSize, "queue-size", queueSize, "packets queued per client and for the listener")
	flag.IntVar(&sendWorkers, "workers", sendWorkers, "parallel response senders")
	flag.IntVar(&smuxStreamMB, "smux-stream-mb", smuxStreamMB, "smux receive buffer per stream, in MB")
	flag.IntVar(&smuxSessionMB, "smux-session-mb", smuxSessionMB, "smux receive buffer per session, in MB")
	flag.IntVar(&kcpWindow, "kcp-window", kcpWindow, "KCP send and receive window, in packets")
	flag.DurationVar(&probeTimeoutMax, "probe-timeout", probeTimeoutMax, "longest wait for an adaptive size probe")
	flag.DurationVar(&probeRetry, "probe-retry", probeRetry, "pause after a failed adaptive size probe")
	flag.IntVar(&probeStep, "probe-step", probeStep, "adaptive probing stops when the gap is under this many bytes")
	flag.StringVar(&tcpFallback, "tcp-fallback", tcpFallback, "auto (adaptive and fixed answer DNS over TCP) or off")
	flag.IntVar(&tcpMaxConns, "tcp-conns", tcpMaxConns, "DNS-over-TCP connections served at once")
	flag.DurationVar(&tcpWriteWait, "tcp-write-wait", tcpWriteWait, "longest wait to send one DNS-over-TCP response")
}

// applyCoreSettings checks the core settings before any queue is created.
func applyCoreSettings() error {
	for _, v := range []struct {
		name          string
		value, lo, hi int
	}{
		{"-queue-size", queueSize, 1, 8192}, // allocated per client before it is authenticated
		{"-workers", sendWorkers, 1, 256},
		{"-smux-stream-mb", smuxStreamMB, 1, smuxSessionMB},
		{"-smux-session-mb", smuxSessionMB, 1, 1024},
		{"-kcp-window", kcpWindow, 1, 32768},
		{"-probe-step", probeStep, 1, 1024},
		{"-tcp-conns", tcpMaxConns, 1, 4096},
	} {
		if v.value < v.lo || v.value > v.hi {
			return fmt.Errorf("%s %d is outside %d-%d", v.name, v.value, v.lo, v.hi)
		}
	}
	if probeTimeoutMax <= 0 || probeRetry <= 0 {
		return fmt.Errorf("-probe-timeout and -probe-retry must be positive")
	}
	// A TCP peer that stops reading holds a send worker for this long.
	if tcpWriteWait <= 0 || tcpWriteWait > time.Second {
		return fmt.Errorf("-tcp-write-wait %v is outside 1ms-1s", tcpWriteWait)
	}
	if tcpFallback != "auto" && tcpFallback != "off" {
		return fmt.Errorf("unknown -tcp-fallback %q (want auto or off)", tcpFallback)
	}
	turbotunnel.QueueSize = queueSize
	return nil
}

// mtuFor returns the KCP MTU whose packets fit any response of udpSize bytes.
func mtuFor(udpSize int) int {
	mtuCacheMu.Lock()
	defer mtuCacheMu.Unlock()
	mtu, ok := mtuCache[udpSize]
	if !ok {
		mtu = computeMaxEncodedPayload(udpSize) - 2
		if mtu > kcpMaxMTU {
			mtu = kcpMaxMTU // larger responses carry several packets
		}
		mtuCache[udpSize] = mtu
	}
	return mtu
}

func initialMTU() (int, error) {
	if err := applyCoreSettings(); err != nil {
		return 0, err
	}
	switch mtuMode {
	case "stable", "adaptive", "auto":
		// auto sizes each session itself; this is only the listener's default.
		return sessionMTU(), nil
	case "fixed":
		return mtuFor(maxUDPPayload), nil
	}
	return 0, fmt.Errorf("unknown -mtu-mode %q (want stable, adaptive, fixed or auto)", mtuMode)
}

// pathState is what the server has learned about one client's DNS path.
type pathState struct {
	mu   sync.Mutex
	conn *kcp.UDPSession
	seen time.Time

	size     int // response size the KCP MTU is derived from; never lowered
	verified int // largest response size a probe has proven and no query has undercut
	trusted  int // largest size ever proven

	advertCur, advertPrev int
	advertSince           time.Time

	// A probe sends one new segment only in responses padded to probeSize.
	// The client can acknowledge it only if such a response arrived.
	probeSize  int
	probeSN    uint32
	probeSent  time.Time
	probeShort int // bytes by which the smallest padded response fell short
	nextProbe  time.Time
	maxSN      uint32 // sequence numbers below this have been sent before

	failSize    int // probes of this size and above were lost
	failUntil   time.Time
	failBackoff time.Duration
	probeFails  int // failed probes since the last one that was answered

	una        uint32 // next sequence number the client expects
	progressAt time.Time
	rescueTC   bool // rescue over TCP rather than with an oversized response
	rescueAt   time.Time
	rescueUsed time.Time
}

func lookupPath(id turbotunnel.ClientID, create bool) *pathState {
	now := time.Now()
	pathsMu.Lock()
	defer pathsMu.Unlock()
	if now.Sub(pathsSwept) > sessionIdle/2 || (create && len(paths) >= maxSessions) {
		pathsSwept = now
		for k, st := range paths {
			st.mu.Lock()
			idle := now.Sub(st.seen)
			st.mu.Unlock()
			if idle > sessionIdle {
				delete(paths, k)
			}
		}
	}
	st := paths[id]
	if st == nil && create && len(paths) < maxSessions {
		// A TCP retry is what a resolver does anyway when an answer does
		// not fit, so it is the first rescue to try.
		st = &pathState{size: minResponseSize, seen: now, advertSince: now, rescueTC: tcpFallback != "off"}
		if mtuMode == "fixed" {
			st.size, st.trusted = maxUDPPayload, maxUDPPayload
		}
		paths[id] = st
	}
	return st
}

// trackSession lets the adaptive controller resize a new KCP session.
func trackSession(conn *kcp.UDPSession) {
	if mtuMode != "adaptive" {
		return
	}
	id, ok := conn.RemoteAddr().(turbotunnel.ClientID)
	if !ok {
		return
	}
	if st := lookupPath(id, true); st != nil {
		st.mu.Lock()
		st.conn = conn
		conn.SetMtu(mtuFor(st.size))
		st.mu.Unlock()
	}
}

// advertFloor is the smallest size any recent query allowed.
func (st *pathState) advertFloor(now time.Time, advert int) int {
	if now.Sub(st.advertSince) >= advertBucket {
		st.advertPrev, st.advertCur, st.advertSince = st.advertCur, 0, now
	}
	if st.advertCur == 0 || advert < st.advertCur {
		st.advertCur = advert
	}
	floor := st.advertCur
	if st.advertPrev != 0 && st.advertPrev < floor {
		floor = st.advertPrev
	}
	return floor
}

// probeTimeout is how long a probe may hold its segment in padded responses.
// It bounds what a failed probe costs: the segment is late by at most this.
func (st *pathState) probeTimeout() time.Duration {
	timeout := probeTimeoutMin
	if st.conn != nil {
		if rtt := 4 * time.Duration(st.conn.GetSRTT()) * time.Millisecond; rtt > timeout {
			timeout = rtt
		}
	}
	if timeout > probeTimeoutMax {
		timeout = probeTimeoutMax
	}
	return timeout
}

// jitter stretches d by up to half, so clients whose probes failed together
// do not all probe again in the same instant.
func jitter(d time.Duration) time.Duration {
	return d + time.Duration(rand.Int63n(int64(d)/2+1))
}

// probePause is the wait before the next probe: -probe-retry, doubled for
// every probe that failed since the last answered one.
func probePause(fails int) time.Duration {
	pause := probeRetry
	for i := 1; i < fails && pause < probeRetryMax; i++ {
		pause *= 2
	}
	if pause > probeRetryMax && probeRetry < probeRetryMax {
		pause = probeRetryMax
	}
	return pause
}

// probeFailed falls back at once: the segment's next retransmission goes out
// unpadded, and the failed size is not tried again until the backoff expires.
func (st *pathState) probeFailed(id turbotunnel.ClientID, now time.Time) {
	size := st.probeSize
	st.probeSize = 0
	st.probeFails++
	st.nextProbe = now.Add(jitter(probePause(st.probeFails)))
	if st.failBackoff == 0 {
		st.failBackoff = failBackoffMin
	} else if st.failSize == size && st.failBackoff < failBackoffMax {
		st.failBackoff *= 2
	}
	st.failSize, st.failUntil = size, now.Add(jitter(st.failBackoff))
	log.Printf("client %x: %d-byte probe failed, staying at %d", id[:4], size, st.size)
}

// nextProbeSize picks the next size worth proving, or 0.
func (st *pathState) nextProbeSize(now time.Time, floor int) int {
	lo := st.verified
	if lo < minResponseSize {
		lo = minResponseSize
	}
	hi := floor
	if hi > maxUDPPayload {
		hi = maxUDPPayload
	}
	if st.failSize != 0 && now.Before(st.failUntil) && hi >= st.failSize {
		if st.failSize-lo < probeStep {
			return 0
		}
		return lo + (st.failSize-lo)/2
	}
	if hi-lo < probeStep {
		return 0
	}
	return hi
}

// responsePlan carries one response's sizing decisions through sendLoop.
type responsePlan struct {
	id       turbotunnel.ClientID
	st       *pathState
	advert   int
	limit    int // response size that data is packed up to
	room     int
	resp     *dns.Message
	probe    int // a probe of this size may start in this response
	pad      int // response size to pad to
	oversize bool
	tc       bool
	strict   bool // auto: a packet that does not fit is never sent
	drop     bool // the packet that did not fit belonged to a session that was just closed
}

func planResponse(id turbotunnel.ClientID, addr net.Addr, advert int) *responsePlan {
	plan := &responsePlan{id: id, advert: advert, limit: advert}
	if mtuMode == "auto" {
		plan.strict = true
		return plan
	}
	if mtuMode == "stable" {
		return plan
	}
	if _, tcp := addr.(*tcpPeer); tcp {
		// A TCP query says nothing about the UDP path, and what it
		// delivers proves nothing either.
		if st := lookupPath(id, false); st != nil {
			st.mu.Lock()
			st.probeSize = 0
			st.mu.Unlock()
		}
		return plan
	}
	st := lookupPath(id, true)
	if st == nil {
		plan.limit = minResponseSize
		return plan
	}
	plan.st = st
	now := time.Now()
	st.mu.Lock()
	defer st.mu.Unlock()
	st.seen = now
	if mtuMode != "adaptive" {
		return plan
	}
	floor := st.advertFloor(now, advert)

	if advert < st.verified {
		// Responses shrank. Segments that are already cut are rescued;
		// nothing larger is trusted again until a new probe proves it.
		log.Printf("client %x: responses shrank from %d to %d", id[:4], st.verified, advert)
		st.verified = advert
	}
	if st.probeSize != 0 && now.Sub(st.probeSent) > st.probeTimeout() {
		st.probeFailed(id, now)
	}

	plan.limit = st.verified
	if plan.limit < minResponseSize {
		plan.limit = minResponseSize
	}
	if plan.limit > advert {
		plan.limit = advert
	}
	if st.probeSize == 0 && !now.Before(st.nextProbe) {
		if size := st.nextProbeSize(now, floor); size > plan.limit && size <= advert {
			plan.probe = size
		}
	}
	return plan
}

func (plan *responsePlan) start(resp *dns.Message, room int) {
	plan.resp, plan.room = resp, room
}

// deferOversize reports whether a packet that does not fit this response
// should wait for the resolver's TCP retry instead of being sent now.
func (plan *responsePlan) deferOversize(p []byte) bool {
	if plan.strict {
		if plan.room >= 2+len(p) {
			return false
		}
		plan.drop = !autoMisfitted(plan.id, plan.advert)
		return true
	}
	st := plan.st
	if st == nil || plan.room >= 2+len(p) {
		return false
	}
	now := time.Now()
	st.mu.Lock()
	defer st.mu.Unlock()
	// A query that allows the packet again carries it, and proves the size
	// again when the packet is a probe, as long as that is delivering.
	if now.Sub(st.progressAt) <= rescueTimeout &&
		2+len(p) <= adaptivePayloadLimit(plan.resp, plan.advert) {
		return false
	}
	// Switch method whenever the current one has stopped delivering.
	if now.Sub(st.rescueUsed) > rescueTimeout {
		// The first oversized packet in a while: give this method a full
		// timeout before judging it.
		st.rescueAt = now
	}
	st.rescueUsed = now
	if now.Sub(st.progressAt) > rescueTimeout && now.Sub(st.rescueAt) > rescueTimeout {
		// Without the TCP listener a TC=1 answer can never be retried.
		st.rescueTC, st.rescueAt = !st.rescueTC && tcpFallback != "off", now
		how := "oversized responses"
		if st.rescueTC {
			how = "TCP retries"
		}
		log.Printf("client %x: no progress, rescuing large packets with %s", plan.id[:4], how)
	}
	plan.tc = st.rescueTC
	return plan.tc
}

// packet notes one KCP packet that is about to be added to the response.
func (plan *responsePlan) packet(p []byte) {
	if plan.room < 2+len(p) {
		plan.oversize = true
	}
	plan.room -= 2 + len(p)
	if plan.strict {
		autoFitted(plan.id)
	}
	st := plan.st
	if st == nil || mtuMode != "adaptive" {
		return
	}
	st.mu.Lock()
	defer st.mu.Unlock()
	for len(p) >= kcpHeaderLen {
		n := int(binary.LittleEndian.Uint32(p[20:]))
		if n < 0 || n > len(p)-kcpHeaderLen {
			break
		}
		if p[4] == kcpCmdPush {
			sn := binary.LittleEndian.Uint32(p[12:])
			first := int32(sn-st.maxSN) >= 0
			if first {
				st.maxSN = sn + 1
			}
			switch {
			case st.probeSize == 0 && plan.probe != 0 && first:
				// Only a segment that has never been sent can prove
				// anything: no other copy of it is on its way.
				st.probeSize, st.probeSN = plan.probe, sn
				st.probeSent, st.probeShort = time.Now(), 0
				plan.pad = plan.probe
			case st.probeSize != 0 && sn == st.probeSN && st.probeSize <= plan.advert:
				plan.pad = st.probeSize
			case st.probeSize != 0 && sn == st.probeSN:
				// This query cannot carry the probe; let the
				// segment through and try again later.
				st.probeSize = 0
			}
		}
		p = p[kcpHeaderLen+n:]
	}
}

// finish pads a response that carries a probe's segment to the size under
// test, with a packet for a conversation the client does not have.
func (plan *responsePlan) finish(payload *bytes.Buffer) {
	if plan.strict {
		autoAnswered(plan.id, payload.Len() > 0)
	}
	if plan.pad == 0 {
		return
	}
	n := adaptivePayloadLimit(plan.resp, plan.pad) - payload.Len() - 2
	if n >= 0 {
		filler := make([]byte, n)
		for i := 0; i < 4 && i < n; i++ {
			filler[i] = 0xff
		}
		binary.Write(payload, binary.BigEndian, uint16(n))
		payload.Write(filler)
		return
	}
	st := plan.st
	st.mu.Lock()
	if short := -n; st.probeSize == plan.pad && short > st.probeShort {
		st.probeShort = short
	}
	st.mu.Unlock()
}

// truncLimit decides how large this response may be on the wire. Truncating
// a packet never delivers it, so a packet cut for an earlier, larger response
// goes out whole at a size the path has already carried.
func (plan *responsePlan) truncLimit(limit, size int) int {
	if !plan.oversize || plan.st == nil || size > maxUDPPayload {
		return limit
	}
	plan.st.mu.Lock()
	defer plan.st.mu.Unlock()
	if size <= plan.st.trusted {
		return size
	}
	return limit
}

// observeIncoming watches the client's KCP packets for progress and for
// the acknowledgement of a probe's segment.
func observeIncoming(id turbotunnel.ClientID, p []byte) {
	if mtuMode == "stable" || mtuMode == "auto" || len(p) < kcpHeaderLen {
		return
	}
	st := lookupPath(id, false)
	if st == nil {
		return
	}
	now := time.Now()
	st.mu.Lock()
	defer st.mu.Unlock()
	st.seen = now
	for len(p) >= kcpHeaderLen {
		n := int(binary.LittleEndian.Uint32(p[20:]))
		if n < 0 || n > len(p)-kcpHeaderLen {
			break
		}
		if una := binary.LittleEndian.Uint32(p[16:]); int32(una-st.una) > 0 {
			st.una, st.progressAt = una, now
		}
		p = p[kcpHeaderLen+n:]
	}
	if st.probeSize == 0 || int32(st.una-st.probeSN) <= 0 {
		return
	}
	size := st.probeSize - st.probeShort
	st.probeSize, st.probeFails = 0, 0
	if size <= st.verified {
		return
	}
	st.verified = size
	if size > st.trusted {
		st.trusted = size
	}
	if st.failSize != 0 && size >= st.failSize {
		st.failSize, st.failBackoff = 0, 0
	}
	if size > st.size {
		log.Printf("client %x: response size %d -> %d, MTU %d (probe answered)", id[:4], st.size, size, mtuFor(size))
		st.size = size
		if st.conn != nil {
			st.conn.SetMtu(mtuFor(size))
		}
	}
}

// autoClient is what auto mode knows about one client.
type autoClient struct {
	seen   time.Time // last query
	budget int       // response size the last query allowed

	penalty      int // a budget this client's packets did not fit
	penaltyUntil time.Time

	conn        *kcp.UDPSession
	misfitSince time.Time
	// answered is when the last response left, if it carried data: a client
	// that received data asks for more at once, an idle one backs off.
	answered time.Time
}

// observeQuery records the response size a client's query allows.
func observeQuery(id turbotunnel.ClientID, budget int) {
	if mtuMode != "auto" || budget <= 0 {
		return
	}
	now := time.Now()
	autoMu.Lock()
	defer autoMu.Unlock()
	c := autoClients[id]
	if c == nil {
		if len(autoClients) >= maxSessions {
			sweepAutoClients(now, autoSilence)
		}
		if len(autoClients) >= maxSessions {
			return // its session starts at the 512-byte minimum
		}
		c = &autoClient{}
		autoClients[id] = c
	}
	c.seen, c.budget = now, budget
}

// sweepAutoClients forgets clients that have been silent for idle. A client
// with a session or a penalty is kept for as long as a session can live.
func sweepAutoClients(now time.Time, idle time.Duration) {
	for id, c := range autoClients {
		silent := now.Sub(c.seen)
		if silent > sessionIdle ||
			(silent > idle && c.conn == nil && !now.Before(c.penaltyUntil)) {
			delete(autoClients, id)
		}
	}
}

// sessionStart returns the MTU for a new session. In auto mode that is the
// only MTU the session ever has.
func sessionStart(conn *kcp.UDPSession, mtu int) int {
	if mtuMode != "auto" {
		log.Printf("begin session %08x", conn.GetConv())
		return mtu
	}
	budget := minResponseSize
	if id, ok := conn.RemoteAddr().(turbotunnel.ClientID); ok {
		now := time.Now()
		autoMu.Lock()
		if c := autoClients[id]; c != nil {
			budget = c.budget
			if now.Before(c.penaltyUntil) && c.penalty < budget {
				budget = c.penalty
			}
			c.conn, c.misfitSince, c.answered = conn, time.Time{}, time.Time{}
		}
		autoMu.Unlock()
	}
	if budget > maxUDPPayload {
		budget = maxUDPPayload
	}
	if budget < minResponseSize {
		budget = minResponseSize
	}
	mtu = mtuFor(budget)
	log.Printf("begin session %08x mode auto budget %d mtu %d", conn.GetConv(), budget, mtu)
	return mtu
}

// sessionEnd forgets a session that is over.
func sessionEnd(conn *kcp.UDPSession) {
	if mtuMode != "auto" {
		return
	}
	autoMu.Lock()
	defer autoMu.Unlock()
	if id, ok := conn.RemoteAddr().(turbotunnel.ClientID); ok {
		if c := autoClients[id]; c != nil && c.conn == conn {
			c.conn = nil
		}
	}
}

// autoFitted notes that one of the client's packets fit a response.
func autoFitted(id turbotunnel.ClientID) {
	autoMu.Lock()
	if c := autoClients[id]; c != nil {
		c.misfitSince = time.Time{}
	}
	autoMu.Unlock()
}

// autoAnswered notes whether the response that is about to leave carries data.
func autoAnswered(id turbotunnel.ClientID, data bool) {
	autoMu.Lock()
	if c := autoClients[id]; c != nil {
		c.answered = time.Time{}
		if data {
			c.answered = time.Now()
		}
	}
	autoMu.Unlock()
}

// autoMisfitted is called when the client's next packet does not fit a
// response of budget bytes. It reports whether the packet should wait for a
// larger response; it does not once its session has been closed for it.
func autoMisfitted(id turbotunnel.ClientID, budget int) bool {
	now := time.Now()
	autoMu.Lock()
	c := autoClients[id]
	if c == nil || c.conn == nil {
		autoMu.Unlock()
		return true
	}
	if c.misfitSince.IsZero() {
		c.misfitSince = now
	}
	if now.Sub(c.misfitSince) < autoMisfit {
		autoMu.Unlock()
		return true
	}
	// The client's queries have settled on a smaller budget than its
	// session was sized for. KCP cannot re-cut what it has sent, so end the
	// session; the next one is sized from the budget that failed here.
	conn := c.conn
	c.conn, c.misfitSince = nil, time.Time{}
	c.penalty, c.penaltyUntil = budget, now.Add(autoPenalty)
	autoMu.Unlock()
	log.Printf("client %x: session %08x packets have not fit %d-byte responses for %v, closing",
		id[:4], conn.GetConv(), budget, autoMisfit)
	closeSession(conn, id)
	return false
}

// closeSession ends a session and discards what it had queued for its client.
func closeSession(conn *kcp.UDPSession, id turbotunnel.ClientID) {
	conn.Close()
	q := autoQueues
	if q == nil {
		return
	}
	for {
		select {
		case _, ok := <-q.Unstash(id):
			if !ok {
				return
			}
		case _, ok := <-q.OutgoingQueue(id):
			if !ok {
				return
			}
		default:
			return
		}
	}
}

// watchSessions closes auto sessions whose client stopped asking for the
// data it was being sent. Without it such a session lingers, retransmitting
// into its queue, until the two-minute idle timeout. An idle client polls
// rarely, so only a client whose last response carried data is judged.
func watchSessions(q *turbotunnel.QueuePacketConn) {
	if mtuMode != "auto" {
		return
	}
	autoQueues = q
	for now := range time.Tick(autoWatch) {
		for id, conn := range silentSessions(now) {
			if len(q.OutgoingQueue(id)) == 0 && len(q.Unstash(id)) == 0 {
				continue
			}
			autoMu.Lock()
			c := autoClients[id]
			stale := c != nil && c.conn == conn && now.Sub(c.seen) >= autoSilence
			if stale {
				c.conn = nil
			}
			autoMu.Unlock()
			if stale {
				log.Printf("client %x: session %08x has queued data but no query for %v, closing",
					id[:4], conn.GetConv(), autoSilence)
				closeSession(conn, id)
			}
		}
	}
}

// silentSessions returns the sessions whose client received data and has
// not sent a query since, for autoSilence.
func silentSessions(now time.Time) map[turbotunnel.ClientID]*kcp.UDPSession {
	autoMu.Lock()
	defer autoMu.Unlock()
	sweepAutoClients(now, sessionIdle)
	var silent map[turbotunnel.ClientID]*kcp.UDPSession
	for id, c := range autoClients {
		if c.conn == nil || c.answered.IsZero() ||
			now.Sub(c.answered) < autoSilence || now.Sub(c.seen) < autoSilence {
			continue
		}
		if silent == nil {
			silent = map[turbotunnel.ClientID]*kcp.UDPSession{}
		}
		silent[id] = c.conn
	}
	return silent
}

// tcpPeer is the return address of a query that arrived over TCP.
type tcpPeer struct {
	conn net.Conn
	mu   sync.Mutex
}

func (p *tcpPeer) Network() string { return "tcp" }
func (p *tcpPeer) String() string  { return p.conn.RemoteAddr().String() }

type dnsPacket struct {
	buf  []byte
	addr net.Addr
	err  error
}

// dnsMux adds DNS-over-TCP to the UDP listener, so a resolver that was told
// to retry over TCP gets the packet that did not fit its UDP response.
type dnsMux struct {
	net.PacketConn
	in chan dnsPacket
}

// withTCPFallback listens for DNS over TCP on the UDP listener's port. The
// modes that never send a response larger than its query allows do not need it.
func withTCPFallback(udp net.PacketConn) net.PacketConn {
	if mtuMode == "stable" || mtuMode == "auto" || tcpFallback == "off" {
		return udp
	}
	local, ok := udp.LocalAddr().(*net.UDPAddr)
	if !ok {
		return udp
	}
	ln, err := net.ListenTCP("tcp", &net.TCPAddr{IP: local.IP, Port: local.Port, Zone: local.Zone})
	if err != nil {
		log.Printf("no TCP fallback: %v", err)
		return udp
	}
	mux := &dnsMux{PacketConn: udp, in: make(chan dnsPacket, 1024)}
	go func() {
		for {
			buf := make([]byte, 4096)
			n, addr, err := udp.ReadFrom(buf)
			mux.in <- dnsPacket{buf[:n], addr, err}
			if err != nil {
				ln.Close()
				return
			}
		}
	}()
	go func() {
		slots := make(chan struct{}, tcpMaxConns)
		for {
			conn, err := ln.Accept()
			if err != nil {
				return
			}
			select {
			case slots <- struct{}{}:
				go func() {
					defer func() { <-slots }()
					mux.serveTCP(conn)
				}()
			default:
				conn.Close()
			}
		}
	}()
	return mux
}

func (mux *dnsMux) serveTCP(conn net.Conn) {
	defer conn.Close()
	peer := &tcpPeer{conn: conn}
	for {
		conn.SetReadDeadline(time.Now().Add(tcpIdle))
		var length uint16
		if binary.Read(conn, binary.BigEndian, &length) != nil {
			return
		}
		buf := make([]byte, length)
		if _, err := io.ReadFull(conn, buf); err != nil {
			return
		}
		if _, err := dns.MessageFromWireFormat(buf); err != nil {
			return
		}
		select {
		case mux.in <- dnsPacket{buf, peer, nil}:
		default:
		}
	}
}

func (mux *dnsMux) ReadFrom(p []byte) (int, net.Addr, error) {
	pkt := <-mux.in
	return copy(p, pkt.buf), pkt.addr, pkt.err
}

func (mux *dnsMux) WriteTo(p []byte, addr net.Addr) (int, error) {
	peer, ok := addr.(*tcpPeer)
	if !ok {
		return mux.PacketConn.WriteTo(p, addr)
	}
	peer.mu.Lock()
	defer peer.mu.Unlock()
	// A peer that does not read must not hold up the other clients' responses.
	// A failed TCP write only loses this response; KCP sends the data again.
	peer.conn.SetWriteDeadline(time.Now().Add(tcpWriteWait))
	if _, err := peer.conn.Write(append(binary.BigEndian.AppendUint16(nil, uint16(len(p))), p...)); err != nil {
		peer.conn.Close()
	}
	return len(p), nil
}

// transportLimit is the response size a query's transport allows.
func transportLimit(addr net.Addr, limit int) int {
	if _, ok := addr.(*tcpPeer); ok {
		return tcpResponseSize
	}
	return limit
}
