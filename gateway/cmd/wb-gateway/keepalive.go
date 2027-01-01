package main

import (
	"context"
	"crypto/sha256"
	"encoding/base64"
	"encoding/json"
	"errors"
	"log"
	"math"
	"path/filepath"
	"sort"
	"strings"
	"sync"
	"time"
)

// Proactive token keepalive for resident (Go-owned) mode. It never bypasses the
// diskRefresh sidecar lock, eligibility checks or post-exchange freshness checks,
// and it never marks credentials expired on transient transport/network errors.

const (
	keepaliveDefaultLeadSec  int64 = 72 * 3600
	keepaliveDefaultIdleSec  int64 = 24 * 3600
	keepaliveDefaultSpaceSec int64 = 15

	keepaliveMinLeadSec  int64 = 3600
	keepaliveMaxLeadSec  int64 = 336 * 3600
	keepaliveMinIdleSec  int64 = 3600
	keepaliveMaxIdleSec  int64 = 168 * 3600
	keepaliveMinSpaceSec int64 = 3
	keepaliveMaxSpaceSec int64 = 300

	keepaliveTickInterval    = 15 * time.Second
	keepaliveExchangeTimeout = 35 * time.Second
)

type keepaliveConfig struct {
	Enabled        bool
	LeadSec        int64
	IdleSec        int64
	SpacingSec     int64
	ClientPlatform string
}

func defaultKeepaliveConfig() keepaliveConfig {
	return keepaliveConfig{
		Enabled:    false,
		LeadSec:    keepaliveDefaultLeadSec,
		IdleSec:    keepaliveDefaultIdleSec,
		SpacingSec: keepaliveDefaultSpaceSec,
	}
}

func keepaliveNumericSeconds(raw json.RawMessage, def, min, max int64, scale float64) int64 {
	if len(raw) == 0 || string(raw) == "null" {
		return def
	}
	var value float64
	if json.Unmarshal(raw, &value) != nil || math.IsNaN(value) || math.IsInf(value, 0) {
		return def
	}
	sec := value * scale
	if sec < float64(min) || sec > float64(max) || math.Trunc(sec) != sec {
		return def
	}
	return int64(sec)
}

// parseKeepaliveSettings is deliberately lenient: token_keepalive is a panel
// setting outside diskSettings, so an invalid hand-edited value falls back to
// per-field defaults instead of failing gateway policy loading.
func parseKeepaliveSettings(data []byte) keepaliveConfig {
	cfg := defaultKeepaliveConfig()
	var root map[string]json.RawMessage
	if json.Unmarshal(data, &root) != nil {
		return cfg
	}
	raw, ok := root["token_keepalive"]
	if !ok || len(raw) == 0 || string(raw) == "null" {
		return cfg
	}
	var obj map[string]json.RawMessage
	if json.Unmarshal(raw, &obj) != nil || obj == nil {
		return cfg
	}
	if b, ok := obj["enabled"]; ok && len(b) > 0 && string(b) != "null" {
		var enabled bool
		if json.Unmarshal(b, &enabled) == nil {
			cfg.Enabled = enabled
		}
	}
	cfg.LeadSec = keepaliveNumericSeconds(obj["lead_hours"], cfg.LeadSec, keepaliveMinLeadSec, keepaliveMaxLeadSec, 3600)
	cfg.IdleSec = keepaliveNumericSeconds(obj["idle_hours"], cfg.IdleSec, keepaliveMinIdleSec, keepaliveMaxIdleSec, 3600)
	cfg.SpacingSec = keepaliveNumericSeconds(obj["spacing_seconds"], cfg.SpacingSec, keepaliveMinSpaceSec, keepaliveMaxSpaceSec, 1)
	if upRaw, ok := root["upstream"]; ok && len(upRaw) > 0 && string(upRaw) != "null" {
		var up map[string]json.RawMessage
		if json.Unmarshal(upRaw, &up) == nil && up != nil {
			if cpRaw, ok := up["client_platform"]; ok {
				var cp string
				if json.Unmarshal(cpRaw, &cp) == nil {
					cfg.ClientPlatform = normalizeClientPlatform(cp)
				}
			}
		}
	}
	return cfg
}

func keepaliveConfigForAccount(cfg keepaliveConfig, realm, product string) keepaliveConfig {
	// CN desktop accounts (Windows 5.13.x and Linux 5.11.8) share the official
	// 24h refresh cadence; other profiles keep the existing expiry-lead policy.
	product = strings.ToLower(strings.TrimSpace(product))
	if realm == "cn" && (product == "" || product == "workbuddy") {
		cfg.LeadSec = 24 * 3600
		cfg.IdleSec = 24 * 3600
	}
	return cfg
}

func keepaliveTokenIAT(token string) int64 {
	parts := strings.Split(token, ".")
	if len(parts) != 3 || parts[1] == "" {
		return 0
	}
	payload, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(parts[1], "="))
	if err != nil {
		return 0
	}
	var claims struct {
		Iat json.RawMessage `json:"iat"`
	}
	if json.Unmarshal(payload, &claims) != nil {
		return 0
	}
	iat := localEpoch(claims.Iat)
	if iat <= 0 {
		return 0
	}
	return iat
}

// keepaliveJitterSec adds a deterministic per-account 0..25% extra idle spread
// so accounts issued in the same batch do not rotate at the exact same instant.
// Positive-only: the configured idle interval remains the guaranteed minimum.
func keepaliveJitterSec(uid string, idleSec int64) int64 {
	if idleSec < 4 {
		return 0
	}
	digest := sha256.Sum256([]byte("wb-keepalive-jitter:" + uid))
	span := idleSec / 4
	n := int64(digest[0])<<32 | int64(digest[1])<<24 | int64(digest[2])<<16 | int64(digest[3])<<8 | int64(digest[4])
	return n % (span + 1)
}

// keepaliveDue reports whether a token with expiry exp and issue time anchor
// should be renewed at now. Returns the earliest next due timestamp.
func keepaliveDue(uid string, exp, anchor, now int64, cfg keepaliveConfig) (bool, int64) {
	leadAt := exp - cfg.LeadSec
	idleAt := int64(0)
	if anchor > 0 && cfg.IdleSec > 0 {
		idleAt = anchor + cfg.IdleSec + keepaliveJitterSec(uid, cfg.IdleSec)
	}
	nextAt := leadAt
	if idleAt > 0 && idleAt < nextAt {
		nextAt = idleAt
	}
	return now >= nextAt, nextAt
}

type keepaliveState struct {
	mu             sync.Mutex
	dir            string
	cfg            keepaliveConfig
	cfgSum         [32]byte
	cfgLoaded      bool
	running        bool
	inflight       bool
	lastCheckAt    int64
	lastRunAt      int64
	lastSuccessAt  int64
	totalRefreshed int64
	totalRevoked   int64
	nextDueInSec   int64
	fails          map[string]int
	backoffUntil   map[string]int64
	lastErr        map[string]string
	lastErrUID     string
	lastErrAt      int64
	wake           chan struct{}

	// refreshFn is a seam for loop tests; production uses diskRefreshKeepalive.
	refreshFn func(ctx context.Context, dir, uid string, leadSec, idleSec int64) error
}

func newKeepaliveState() *keepaliveState {
	return &keepaliveState{
		cfg:          defaultKeepaliveConfig(),
		fails:        make(map[string]int),
		backoffUntil: make(map[string]int64),
		lastErr:      make(map[string]string),
		wake:         make(chan struct{}, 1),
		refreshFn:    diskRefreshKeepalive,
	}
}

func (d *deepEngine) keepaliveState() *keepaliveState {
	if d == nil {
		return nil
	}
	if s := d.keepalive.Load(); s != nil {
		return s
	}
	s := newKeepaliveState()
	if d.keepalive.CompareAndSwap(nil, s) {
		return s
	}
	return d.keepalive.Load()
}

func (s *keepaliveState) config(dir string) keepaliveConfig {
	raw, ok := localRead(filepath.Join(dir, "settings.json"))
	if !ok {
		s.mu.Lock()
		defer s.mu.Unlock()
		if s.cfgLoaded {
			return s.cfg
		}
		cfg := defaultKeepaliveConfig()
		s.cfg, s.cfgLoaded = cfg, true
		return cfg
	}
	sum := sha256.Sum256(raw)
	s.mu.Lock()
	defer s.mu.Unlock()
	if s.cfgLoaded && s.cfgSum == sum {
		return s.cfg
	}
	cfg := parseKeepaliveSettings(raw)
	s.cfg, s.cfgSum, s.cfgLoaded = cfg, sum, true
	return cfg
}

func (s *keepaliveState) requestRun() {
	if s == nil {
		return
	}
	select {
	case s.wake <- struct{}{}:
	default:
	}
}

func keepaliveSafeErrLabel(err error) string {
	switch {
	case errors.Is(err, errRefreshRemote):
		return errRefreshRemote.Error()
	case errors.Is(err, errRefreshWrite):
		return errRefreshWrite.Error()
	case errors.Is(err, context.DeadlineExceeded):
		return "refresh timeout"
	default:
		return "refresh failed"
	}
}

func keepaliveShortUID(uid string) string {
	if len(uid) > 8 {
		return uid[:8]
	}
	return uid
}

// step runs at most one keepalive exchange. It never holds s.mu during file I/O
// or network calls. Returned string is a fixed outcome label (also used by tests).
func (s *keepaliveState) step(ctx context.Context, w *diskWatcher, now time.Time) string {
	if s == nil || w == nil || w.engine == nil {
		return "idle"
	}
	dir := w.dir
	cfg := s.config(dir)
	nowUnix := now.Unix()

	s.mu.Lock()
	s.lastCheckAt = nowUnix
	s.mu.Unlock()

	if !cfg.Enabled {
		return "disabled"
	}
	if !w.engine.resident {
		return "not-resident"
	}
	policy := w.engine.policy.Load()
	if policy == nil || policy.Renew == nil {
		return "idle"
	}

	creds := readCredentials(dir, "")
	type candidate struct {
		uid     string
		nextDue int64
		leadSec int64
		idleSec int64
	}
	var dueList []candidate
	var minNext int64
	for uid, exp := range policy.Renew {
		c, exists := creds[uid]
		if !exists || c.file.path == "" || c.RefreshRevoked || c.AccountBanned ||
			(c.Enabled != nil && !*c.Enabled) || c.AccessToken == "" {
			continue
		}
		if w.engine.revocationHoldRemaining(c.Realm, egressKey(c.Proxy), now) > 0 {
			continue
		}
		anchor := keepaliveTokenIAT(c.AccessToken)
		accountCfg := keepaliveConfigForAccount(cfg, c.Realm, c.Product)
		due, nextAt := keepaliveDue(uid, exp, anchor, nowUnix, accountCfg)
		if due {
			dueList = append(dueList, candidate{uid: uid, nextDue: nextAt, leadSec: accountCfg.LeadSec, idleSec: accountCfg.IdleSec})
		} else if minNext == 0 || nextAt < minNext {
			minNext = nextAt
		}
	}
	sort.Slice(dueList, func(i, j int) bool {
		if dueList[i].nextDue != dueList[j].nextDue {
			return dueList[i].nextDue < dueList[j].nextDue
		}
		return dueList[i].uid < dueList[j].uid
	})

	s.mu.Lock()
	if s.inflight {
		s.mu.Unlock()
		return "inflight"
	}
	if s.lastRunAt > 0 && nowUnix-s.lastRunAt < cfg.SpacingSec {
		s.mu.Unlock()
		return "spacing"
	}
	if len(dueList) == 0 {
		s.nextDueInSec = 0
		if minNext > nowUnix {
			s.nextDueInSec = minNext - nowUnix
		}
		s.mu.Unlock()
		return "idle"
	}
	// Skip accounts still inside backoff; pick the earliest non-backed-off due one.
	chosen := ""
	chosenLead, chosenIdle := cfg.LeadSec, cfg.IdleSec
	for _, cand := range dueList {
		if s.backoffUntil[cand.uid] <= nowUnix {
			chosen = cand.uid
			chosenLead, chosenIdle = cand.leadSec, cand.idleSec
			break
		}
	}
	if chosen == "" {
		s.mu.Unlock()
		return "backoff"
	}
	s.inflight = true
	s.lastRunAt = nowUnix
	s.dir = dir
	refreshFn := s.refreshFn
	s.mu.Unlock()

	// Detach from shutdown cancellation once an exchange starts so a rotated
	// token pair is never abandoned half-written; bound by its own timeout.
	exchangeCtx, cancel := context.WithTimeout(context.Background(), keepaliveExchangeTimeout)
	err := refreshFn(exchangeCtx, dir, chosen, chosenLead, chosenIdle)
	cancel()
	_ = ctx

	var reloadPolicy bool
	var outcome string

	s.mu.Lock()
	s.inflight = false
	switch {
	case errors.Is(err, errRefreshNotDue):
		// Another writer already rotated it after our scan: fresh now, not a failure.
		delete(s.backoffUntil, chosen)
		outcome = "not-due"
	case err == nil:
		s.totalRefreshed++
		s.lastSuccessAt = nowUnix
		delete(s.fails, chosen)
		delete(s.lastErr, chosen)
		delete(s.backoffUntil, chosen)
		reloadPolicy = true
		outcome = "refreshed"
		log.Printf("WorkBuddy keepalive rotated token (account %s)", keepaliveShortUID(chosen))
	case errors.Is(err, errRefreshBusy), errors.Is(err, errRefreshChanged):
		// Transient local writer contention: retry shortly, not a failure count.
		s.backoffUntil[chosen] = nowUnix + 60
		outcome = "busy"
	case errors.Is(err, errRefreshProxy):
		// Local bridge/proxy configuration not ready (e.g. bridge starting or
		// unsupported proxy scheme): defer without counting toward backoff fails.
		s.backoffUntil[chosen] = nowUnix + 300
		s.lastErr[chosen] = errRefreshProxy.Error()
		s.lastErrUID, s.lastErrAt = chosen, nowUnix
		outcome = "proxy-deferred"
	case errors.Is(err, errRefreshAccount):
		s.backoffUntil[chosen] = nowUnix + 1800
		outcome = "ineligible"
	default:
		if _, revoked := err.(refreshRevocation); revoked {
			s.totalRevoked++
			delete(s.fails, chosen)
			s.backoffUntil[chosen] = nowUnix + 86400
			s.lastErr[chosen] = "credential revoked"
			s.lastErrUID, s.lastErrAt = chosen, nowUnix
			reloadPolicy = true
			outcome = "revoked"
		} else {
			fails := s.fails[chosen] + 1
			s.fails[chosen] = fails
			backoffSec := int64(900)
			for i := 1; i < fails && backoffSec < 7200; i++ {
				backoffSec *= 2
			}
			if backoffSec > 7200 {
				backoffSec = 7200
			}
			s.backoffUntil[chosen] = nowUnix + backoffSec
			label := keepaliveSafeErrLabel(err)
			s.lastErr[chosen] = label
			s.lastErrUID, s.lastErrAt = chosen, nowUnix
			log.Printf("token keepalive refresh deferred (account %s, consecutive failures %d, retry in %ds): %s",
				keepaliveShortUID(chosen), fails, backoffSec, label)
			outcome = "failed"
		}
	}
	s.mu.Unlock()

	if outcome == "revoked" {
		log.Printf("token keepalive: confirmed upstream credential revocation (account %s); sign in again", keepaliveShortUID(chosen))
	}
	if reloadPolicy {
		w.reload(time.Now())
	}
	return outcome
}

func (s *keepaliveState) statusSnapshot() map[string]any {
	s.mu.Lock()
	dir := s.dir
	lastCheckAt, lastRunAt, lastSuccessAt := s.lastCheckAt, s.lastRunAt, s.lastSuccessAt
	totalRefreshed, totalRevoked := s.totalRefreshed, s.totalRevoked
	nextDueInSec, inflight, running := s.nextDueInSec, s.inflight, s.running
	lastErr, lastErrUID, lastErrAt := "", "", int64(0)
	if s.lastErrUID != "" {
		lastErr = s.lastErr[s.lastErrUID]
		lastErrUID = keepaliveShortUID(s.lastErrUID)
		lastErrAt = s.lastErrAt
	}
	s.mu.Unlock()

	cfg := defaultKeepaliveConfig()
	if dir != "" {
		cfg = s.config(dir)
	}
	return map[string]any{
		"ok":                      true,
		"managed":                 true,
		"running":                 running,
		"enabled":                 cfg.Enabled,
		"lead_hours":              float64(cfg.LeadSec) / 3600,
		"idle_hours":              float64(cfg.IdleSec) / 3600,
		"spacing_seconds":         cfg.SpacingSec,
		"last_check_at":           lastCheckAt,
		"last_success_at":         lastSuccessAt,
		"last_refresh_started_at": lastRunAt,
		"total_refreshed":         totalRefreshed,
		"total_revoked_detected":  totalRevoked,
		"next_due_in_sec":         nextDueInSec,
		"inflight":                inflight,
		"last_error":              lastErr,
		"last_error_uid8":         lastErrUID,
		"last_error_at":           lastErrAt,
	}
}

func mergeKeepaliveStatus(s *keepaliveState, epoch string) map[string]any {
	if s == nil {
		out := newKeepaliveState().statusSnapshot()
		out["epoch"] = epoch
		return out
	}
	out := s.statusSnapshot()
	out["epoch"] = epoch
	return out
}

func runKeepaliveLoop(ctx context.Context, w *diskWatcher) {
	if w == nil || w.engine == nil || !w.engine.resident {
		return
	}
	s := w.engine.keepaliveState()
	if s == nil {
		return
	}
	s.mu.Lock()
	s.running = true
	if s.dir == "" {
		s.dir = w.dir
	}
	s.mu.Unlock()
	defer func() {
		s.mu.Lock()
		s.running = false
		s.mu.Unlock()
	}()

	// Let initial policy load and optional local bridge warm up before first scan.
	timer := time.NewTimer(5 * time.Second)
	defer timer.Stop()
	for {
		select {
		case <-ctx.Done():
			return
		case <-s.wake:
		case <-timer.C:
		}
		s.step(ctx, w, time.Now())

		cfg := s.config(w.dir)
		wait := keepaliveTickInterval
		s.mu.Lock()
		lastRun := s.lastRunAt
		s.mu.Unlock()
		if cfg.SpacingSec > 0 && lastRun > 0 {
			spacingDur := time.Duration(cfg.SpacingSec) * time.Second
			rem := spacingDur - time.Since(time.Unix(lastRun, 0))
			if rem < wait {
				wait = rem
			}
		}
		if wait < 2*time.Second {
			wait = 2 * time.Second
		}
		timer.Reset(wait)
	}
}
