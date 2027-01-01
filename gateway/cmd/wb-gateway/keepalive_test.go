package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"sync"
	"sync/atomic"
	"testing"
	"time"
)

func refreshJWTWithIAT(uid string, iat, expiry int64) string {
	raw, _ := json.Marshal(map[string]any{"sub": uid, "iat": iat, "exp": expiry, "enterprise_id": "unit"})
	return "e30." + base64.RawURLEncoding.EncodeToString(raw) + ".fake"
}

func TestKeepaliveConfigLenientParsing(t *testing.T) {
	def := defaultKeepaliveConfig()
	if def.Enabled {
		t.Fatalf("default keepalive must be disabled: %+v", def)
	}
	for _, raw := range []string{`{}`, `{"token_keepalive":null}`, `{"token_keepalive":"bad"}`, `not json`} {
		if got := parseKeepaliveSettings([]byte(raw)); got != def {
			t.Fatalf("default fallback mismatch for %s: %+v", raw, got)
		}
	}
	got := parseKeepaliveSettings([]byte(`{"token_keepalive":{"enabled":true,"lead_hours":48,"idle_hours":12,"spacing_seconds":30}}`))
	if !got.Enabled || got.LeadSec != 48*3600 || got.IdleSec != 12*3600 || got.SpacingSec != 30 {
		t.Fatalf("explicit config mismatch: %+v", got)
	}
	// Mixed valid and invalid fields: only valid fields override defaults.
	mixed := parseKeepaliveSettings([]byte(`{"token_keepalive":{"enabled":"true","lead_hours":-2,"idle_hours":48,"spacing_seconds":1}}`))
	if mixed.Enabled || mixed.LeadSec != def.LeadSec || mixed.IdleSec != 48*3600 || mixed.SpacingSec != def.SpacingSec {
		t.Fatalf("mixed config fallback mismatch: %+v", mixed)
	}
	frac := parseKeepaliveSettings([]byte(`{"token_keepalive":{"lead_hours":1.5,"idle_hours":1,"spacing_seconds":3.5}}`))
	if frac.LeadSec != 5400 || frac.SpacingSec != def.SpacingSec {
		t.Fatalf("fractional hours / non-integer spacing mismatch: %+v", frac)
	}

	now := time.Now().Unix()
	tok := refreshJWTWithIAT("u1", now-100, now+1000)
	if got := keepaliveTokenIAT(tok); got != now-100 {
		t.Fatalf("iat decode = %d, want %d", got, now-100)
	}
	for _, bad := range []string{"", "not-a-jwt", "e30.e30.", refreshJWT("u1", now+1000)} {
		if got := keepaliveTokenIAT(bad); got != 0 {
			t.Fatalf("unexpected iat %d for %q", got, bad)
		}
	}

	cfg := keepaliveConfig{LeadSec: 3600, IdleSec: 3600}
	j1 := keepaliveJitterSec("uid-a", 3600)
	if j1 != keepaliveJitterSec("uid-a", 3600) || j1 < 0 || j1 > 900 {
		t.Fatalf("jitter must be deterministic and within [0, idle/4]: %d", j1)
	}
	// Lead trigger: 30m left (< 1h lead), anchor only 10m ago.
	if due, _ := keepaliveDue("u1", now+1800, now-600, now, cfg); !due {
		t.Fatal("lead window must trigger renewal")
	}
	// Idle trigger: expiry far away (10d), anchor older than 1h + max jitter.
	if due, _ := keepaliveDue("uid-a", now+10*86400, now-3700-j1-1, now, cfg); !due {
		t.Fatal("idle window must trigger rolling rotation")
	}
	// Neither: expiry 2h away, token issued 10m ago -> next due is lead boundary.
	due, nextAt := keepaliveDue("u1", now+2*3600, now-600, now, cfg)
	if due || nextAt != now+2*3600-3600 {
		t.Fatalf("unexpected not-due result: due=%v nextAt=%d", due, nextAt)
	}
}

func TestKeepalivePlatformPolicy(t *testing.T) {
	linuxCfg := parseKeepaliveSettings([]byte(`{"upstream":{"client_platform":"linux"},"token_keepalive":{"enabled":true}}`))
	if linuxCfg.ClientPlatform != "linux" {
		t.Fatalf("client_platform = %q, want linux", linuxCfg.ClientPlatform)
	}
	lin := keepaliveConfigForAccount(linuxCfg, "cn", "workbuddy")
	if lin.LeadSec != 24*3600 || lin.IdleSec != 24*3600 {
		t.Fatalf("linux policy = %+v, want 24h lead/idle", lin)
	}
	if got := keepaliveConfigForAccount(linuxCfg, "cn", "cli"); got.LeadSec != linuxCfg.LeadSec || got.IdleSec != linuxCfg.IdleSec {
		t.Fatalf("cli account must keep default policy: %+v", got)
	}
	winCfg := parseKeepaliveSettings([]byte(`{"upstream":{"client_platform":""},"token_keepalive":{"enabled":true}}`))
	if winCfg.ClientPlatform != "" {
		t.Fatalf("windows client_platform = %q, want empty", winCfg.ClientPlatform)
	}
	if got := keepaliveConfigForAccount(winCfg, "cn", "workbuddy"); got.LeadSec != 24*3600 || got.IdleSec != 24*3600 {
		t.Fatalf("windows CN desktop must use 24h policy: %+v", got)
	}
	if got := keepaliveConfigForAccount(winCfg, "cn", "cli"); got.LeadSec != winCfg.LeadSec || got.IdleSec != winCfg.IdleSec {
		t.Fatalf("cli account must keep default policy: %+v", got)
	}
}

func TestDiskRefreshKeepaliveGatesAndSafety(t *testing.T) {
	now := time.Now().Unix()
	exp := now + 3*86400 // 3 days remaining: normal 180s refresh skips it
	newIAT := time.Now().Unix()
	newToken := refreshJWTWithIAT("acct", newIAT, newIAT+28*86400)

	setup := func(t *testing.T) (string, string, map[string]any) {
		dir, path, doc := refreshFixture(t)
		doc["accessToken"] = refreshJWTWithIAT("acct", now-25*3600, exp)
		doc["expiresAt"] = exp
		doc["refreshToken"] = "ka-rt-old-1"
		doc["tokenExpired"] = true
		doc["authFailed401"] = true
		doc["refreshRevoked"] = false
		refreshSave(t, path, doc)
		return dir, path, doc
	}

	t.Run("idle rotation renews and clears stale auth flags", func(t *testing.T) {
		dir, path, _ := setup(t)
		calls := 0
		tr := refreshMock(func(r *http.Request) (*http.Response, error) {
			calls++
			return refreshResponse(200, `{"data":{"data":{"accessToken":"`+newToken+`","refreshToken":"ka-rt-new-2"}}}`), nil
		})
		if err := diskRefreshWith(context.Background(), dir, "acct", tr); err != nil || calls != 0 {
			t.Fatalf("normal 180s refresh must skip a token with 3d left: err=%v calls=%d", err, calls)
		}
		if err := diskRefreshKeepaliveWith(context.Background(), dir, "acct", tr, 72*3600, 24*3600); err != nil {
			t.Fatalf("keepalive rotation failed: %v", err)
		}
		if calls != 1 {
			t.Fatalf("expected exactly 1 upstream call, got %d", calls)
		}
		raw, ok := localRead(path)
		if !ok {
			t.Fatal("account file unreadable")
		}
		var got map[string]any
		if json.Unmarshal(raw, &got) != nil {
			t.Fatal("account file invalid json")
		}
		if got["accessToken"] != newToken || got["refreshToken"] != "ka-rt-new-2" {
			t.Fatal("rotated tokens were not persisted")
		}
		if got["refreshRevoked"] != false || got["tokenExpired"] != false || got["authFailed401"] != false {
			t.Fatalf("stale auth flags not cleared: %v", got)
		}
		// Immediately calling again must not rotate a second time (now iat is fresh).
		if err := diskRefreshKeepaliveWith(context.Background(), dir, "acct", tr, 72*3600, 24*3600); !errors.Is(err, errRefreshNotDue) || calls != 1 {
			t.Fatalf("fresh token after rotation must return errRefreshNotDue without HTTP: err=%v calls=%d", err, calls)
		}
	})

	t.Run("disabled and refreshRevoked accounts never refreshed", func(t *testing.T) {
		dir, path, doc := setup(t)
		calls := 0
		tr := refreshMock(func(r *http.Request) (*http.Response, error) {
			calls++
			return refreshResponse(500, `{}`), nil
		})
		doc["enabled"] = false
		refreshSave(t, path, doc)
		if err := diskRefreshKeepaliveWith(context.Background(), dir, "acct", tr, 72*3600, 24*3600); !errors.Is(err, errRefreshAccount) {
			t.Fatalf("disabled account must be ineligible: %v", err)
		}
		doc["enabled"] = true
		doc["refreshRevoked"] = true
		refreshSave(t, path, doc)
		if err := diskRefreshKeepaliveWith(context.Background(), dir, "acct", tr, 72*3600, 24*3600); !errors.Is(err, errRefreshAccount) {
			t.Fatalf("refreshRevoked account must be ineligible for keepalive: %v", err)
		}
		if calls != 0 {
			t.Fatalf("ineligible accounts must never reach upstream, calls=%d", calls)
		}
	})

	t.Run("transient or non-revocation rejection leaves file untouched", func(t *testing.T) {
		for _, tc := range []struct {
			code int
			body string
		}{
			{500, `{"error":"upstream busy"}`},
			{429, `{"code":429,"msg":"rate limited"}`},
			// invalid_grant alone without "refresh token revoked" is NOT confirmed revocation.
			{400, `{"code":12153,"msg":"invalid_grant"}`},
		} {
			dir, path, _ := setup(t)
			before, err := os.ReadFile(path)
			if err != nil {
				t.Fatal(err)
			}
			tr := refreshMock(func(r *http.Request) (*http.Response, error) {
				return refreshResponse(tc.code, tc.body), nil
			})
			err = diskRefreshKeepaliveWith(context.Background(), dir, "acct", tr, 72*3600, 24*3600)
			if err == nil || errors.As(err, new(refreshRevocation)) {
				t.Fatalf("expected non-revocation failure for status %d, got %v", tc.code, err)
			}
			after, _ := os.ReadFile(path)
			if string(before) != string(after) {
				t.Fatalf("file must be byte-identical after non-revocation failure (status %d)", tc.code)
			}
		}
	})

	t.Run("confirmed revocation persisted atomically", func(t *testing.T) {
		dir, path, _ := setup(t)
		tr := refreshMock(func(r *http.Request) (*http.Response, error) {
			return refreshResponse(401, `{"code":12153,"msg":"12153:refresh token failed:idsvc token: invalid_grant: refresh token revoked (http 401)"}`), nil
		})
		err := diskRefreshKeepaliveWith(context.Background(), dir, "acct", tr, 72*3600, 24*3600)
		if _, ok := err.(refreshRevocation); !ok {
			t.Fatalf("expected refreshRevocation, got %v", err)
		}
		raw, _ := os.ReadFile(path)
		var got map[string]any
		_ = json.Unmarshal(raw, &got)
		if got["refreshRevoked"] != true || got["tokenExpired"] != true || got["authFailed401"] != true {
			t.Fatalf("revocation flags not persisted: %v", got)
		}
	})
}

func TestKeepaliveStepPacingBackoffAndOutcomes(t *testing.T) {
	t.Setenv("WB_TLS_FINGERPRINT", "auto")
	dir := t.TempDir()
	now := time.Now().Unix()
	exp1, exp2 := now+5*86400, now+5*86400

	writeAcct := func(uid string) {
		doc := map[string]any{
			"uid": uid, "realm": "cn", "enabled": true,
			"accessToken":  refreshJWTWithIAT(uid, now-30*3600, exp1), // 30h old: idle-due
			"refreshToken": "rt-" + uid, "expiresAt": exp1,
		}
		refreshSave(t, filepath.Join(dir, uid+".json"), doc)
	}
	writeAcct("u1")
	writeAcct("u2")
	if err := os.WriteFile(filepath.Join(dir, "settings.json"), []byte(`{"token_keepalive":{"enabled":true,"spacing_seconds":15}}`), 0600); err != nil {
		t.Fatal(err)
	}

	engine := &deepEngine{resident: true}
	policy := &deepPolicy{Renew: map[string]int64{"u1": exp1, "u2": exp2}}
	engine.policy.Store(policy)
	w := &diskWatcher{dir: dir, engine: engine}

	st := newKeepaliveState()
	var calls []string
	var scriptErr error
	st.refreshFn = func(ctx context.Context, d, uid string, leadSec, idleSec int64) error {
		calls = append(calls, uid)
		return scriptErr
	}

	t0 := time.Unix(now, 0)
	// First call picks one due account (u1 or u2 deterministically by nextAt/uid).
	out := st.step(context.Background(), w, t0)
	if out != "refreshed" || len(calls) != 1 {
		t.Fatalf("first step: out=%s calls=%v", out, calls)
	}
	// Keep policy non-nil (reload may nil it on minimal fixture).
	engine.policy.Store(policy)
	// Immediately stepping again is throttled by global spacing (15s).
	if out := st.step(context.Background(), w, t0.Add(10*time.Second)); out != "spacing" || len(calls) != 1 {
		t.Fatalf("spacing gate failed: out=%s calls=%d", out, len(calls))
	}

	// Transient failure: exponential backoff 900s, 1800s, ... and never touches policy cooldowns.
	scriptErr = errRefreshRemote
	out = st.step(context.Background(), w, t0.Add(20*time.Second))
	if out != "failed" || len(calls) != 2 {
		t.Fatalf("expected failure outcome, got %s calls=%d", out, len(calls))
	}
	failedUID := calls[1]
	if st.backoffUntil[failedUID] != now+20+900 || st.fails[failedUID] != 1 {
		t.Fatalf("first failure backoff mismatch: %+v fails=%v", st.backoffUntil, st.fails)
	}
	// Disable u2 so we isolate u1 backoff behavior.
	if failedUID == "u1" {
		delete(policy.Renew, "u2")
	} else {
		delete(policy.Renew, "u1")
	}
	policy.Renew[failedUID] = exp1
	if out := st.step(context.Background(), w, t0.Add(100*time.Second)); out != "backoff" || len(calls) != 2 {
		t.Fatalf("backoff window must suppress attempts: out=%s calls=%d", out, len(calls))
	}
	// After backoff expires, next failure doubles to 1800s.
	out = st.step(context.Background(), w, t0.Add(920*time.Second))
	if out != "failed" || st.backoffUntil[failedUID] != now+920+1800 {
		t.Fatalf("second failure backoff mismatch: out=%s backoff=%d", out, st.backoffUntil[failedUID])
	}

	// Busy error does not increment fails.
	scriptErr = errRefreshBusy
	out = st.step(context.Background(), w, t0.Add(3000*time.Second))
	if out != "busy" || st.fails[failedUID] != 2 || st.backoffUntil[failedUID] != now+3000+60 {
		t.Fatalf("busy handling mismatch: out=%s fails=%d backoff=%d", out, st.fails[failedUID], st.backoffUntil[failedUID])
	}

	// Proxy transport not ready does not increment fails.
	scriptErr = errRefreshProxy
	out = st.step(context.Background(), w, t0.Add(3200*time.Second))
	if out != "proxy-deferred" || st.fails[failedUID] != 2 || st.backoffUntil[failedUID] != now+3200+300 {
		t.Fatalf("proxy-deferred handling mismatch: out=%s fails=%d", out, st.fails[failedUID])
	}

	// Success clears fails and increments totalRefreshed.
	scriptErr = nil
	out = st.step(context.Background(), w, t0.Add(3600*time.Second))
	if out != "refreshed" || st.fails[failedUID] != 0 {
		t.Fatalf("success must clear failure count: out=%s fails=%d", out, st.fails[failedUID])
	}

	// Disabled config (and omitted key default) stops all attempts.
	engine.policy.Store(policy)
	if err := os.WriteFile(filepath.Join(dir, "settings.json"), []byte(`{}`), 0600); err != nil {
		t.Fatal(err)
	}
	beforeCalls := len(calls)
	if out := st.step(context.Background(), w, t0.Add(7000*time.Second)); out != "disabled" || len(calls) != beforeCalls {
		t.Fatalf("default omitted config must not call refresh: out=%s", out)
	}
	if err := os.WriteFile(filepath.Join(dir, "settings.json"), []byte(`{"token_keepalive":{"enabled":false}}`), 0600); err != nil {
		t.Fatal(err)
	}
	if out := st.step(context.Background(), w, t0.Add(7200*time.Second)); out != "disabled" || len(calls) != beforeCalls {
		t.Fatalf("disabled config must not call refresh: out=%s", out)
	}
}

func TestKeepaliveAdminAuthAndStatus(t *testing.T) {
	engine := &deepEngine{resident: true}
	g := &gateway{deep: engine}
	g.cfg.Token = "ka-admin-token"
	g.cfg.Epoch = "ka-admin-epoch"

	// No headers -> 403; wrong epoch -> 409.
	for _, tc := range []struct {
		method string
		path   string
		want   int
	}{
		{"GET", "/keepalive-status", 403},
		{"POST", "/keepalive-run", 403},
	} {
		rec := httptest.NewRecorder()
		g.admin(rec, httptest.NewRequest(tc.method, tc.path, nil))
		if rec.Code != tc.want {
			t.Fatalf("%s %s without auth: got %d want %d", tc.method, tc.path, rec.Code, tc.want)
		}
		rec2 := httptest.NewRecorder()
		r2 := httptest.NewRequest(tc.method, tc.path, nil)
		r2.Header.Set(tokenHeader, "ka-admin-token")
		r2.Header.Set(epochHeader, "wrong-epoch")
		g.admin(rec2, r2)
		if rec2.Code != 409 {
			t.Fatalf("wrong epoch must give 409, got %d", rec2.Code)
		}
	}

	// Authenticated status & run.
	rec := httptest.NewRecorder()
	r := httptest.NewRequest("GET", "/keepalive-status", nil)
	r.Header.Set(tokenHeader, "ka-admin-token")
	r.Header.Set(epochHeader, "ka-admin-epoch")
	g.admin(rec, r)
	if rec.Code != 200 {
		t.Fatalf("status code = %d body=%s", rec.Code, rec.Body.String())
	}
	var snap map[string]any
	if json.Unmarshal(rec.Body.Bytes(), &snap) != nil || snap["epoch"] != "ka-admin-epoch" || snap["managed"] != true {
		t.Fatalf("bad status payload: %s", rec.Body.String())
	}

	st := engine.keepaliveState()
	rec2 := httptest.NewRecorder()
	r2 := httptest.NewRequest("POST", "/keepalive-run", nil)
	r2.Header.Set(tokenHeader, "ka-admin-token")
	r2.Header.Set(epochHeader, "ka-admin-epoch")
	g.admin(rec2, r2)
	if rec2.Code != 200 {
		t.Fatalf("run code = %d", rec2.Code)
	}
	select {
	case <-st.wake:
	default:
		t.Fatal("keepalive-run must enqueue a wake signal")
	}
}

func TestKeepaliveConcurrentStepsNeverOverlap(t *testing.T) {
	t.Setenv("WB_TLS_FINGERPRINT", "auto")
	dir := t.TempDir()
	now := time.Now().Unix()
	exp := now + 5*86400
	doc := map[string]any{
		"uid": "u1", "realm": "cn", "enabled": true,
		"accessToken":  refreshJWTWithIAT("u1", now-30*3600, exp),
		"refreshToken": "rt-u1", "expiresAt": exp,
	}
	refreshSave(t, filepath.Join(dir, "u1.json"), doc)
	if err := os.WriteFile(filepath.Join(dir, "settings.json"), []byte(`{"token_keepalive":{"enabled":true,"spacing_seconds":3}}`), 0600); err != nil {
		t.Fatal(err)
	}
	engine := &deepEngine{resident: true}
	policy := &deepPolicy{Renew: map[string]int64{"u1": exp}}
	engine.policy.Store(policy)
	w := &diskWatcher{dir: dir, engine: engine}

	st := newKeepaliveState()
	var inflight, peak, httpCalls atomic.Int32
	st.refreshFn = func(ctx context.Context, d, uid string, leadSec, idleSec int64) error {
		n := inflight.Add(1)
		for {
			old := peak.Load()
			if n <= old || peak.CompareAndSwap(old, n) {
				break
			}
		}
		httpCalls.Add(1)
		time.Sleep(15 * time.Millisecond)
		inflight.Add(-1)
		return errRefreshNotDue // no token change on disk
	}

	var wg sync.WaitGroup
	for i := 0; i < 12; i++ {
		wg.Add(1)
		go func() {
			defer wg.Done()
			for j := 0; j < 25; j++ {
				base := time.Unix(now+int64(j*10), 0)
				st.step(context.Background(), w, base)
				_ = st.statusSnapshot()
				if j%7 == 0 {
					st.requestRun()
				}
			}
		}()
	}
	wg.Wait()
	if peak.Load() > 1 {
		t.Fatalf("overlapping keepalive exchanges detected: peak=%d", peak.Load())
	}
	snap := st.statusSnapshot()
	if _, ok := snap["inflight"].(bool); !ok {
		t.Fatalf("inflight flag missing from snapshot: %v", snap)
	}
	st.mu.Lock()
	leftover := st.inflight
	st.mu.Unlock()
	if leftover {
		t.Fatal("inflight flag leaked after all steps finished")
	}
}
