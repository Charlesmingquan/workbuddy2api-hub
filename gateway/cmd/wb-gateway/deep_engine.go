package main

import (
	"bytes"
	"context"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"math"
	"net"
	"net/http"
	"net/url"
	"os"
	"path"
	"path/filepath"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
	"workbuddy2api-hub/wb-gateway/internal/ledger"
)

var paramInvalidRetryWait = 500 * time.Millisecond

// One policy snapshot per grant. Waiters reload it on publication. For
// managed mode the supervisor only
// publishes policy changes; no request or billing decision is sent to it.
type deepPolicy struct {
	routingPolicy
	AppendPrompt                           bool
	EffortAliases                          map[string]string
	ModelEfforts                           map[string]string
	AutoTrim, ContextGuard, RetryTransient bool
	Guards                                 creditScopes `json:"credit_guard,omitempty"`
	zone                                   *time.Location
	daily                                  map[string]dailyGuard
	Renew                                  map[string]int64           `json:"renew"`
	MediaBudgets                           map[string]deepMediaBudget `json:"media_budgets"`
	AccountsDir                            string                     `json:"accounts_dir"`
	AccountDeviceTokens                    map[string]string          `json:"-"`
	local                                  *autonomy

	Profiles           map[string]string              `json:"profiles"`
	IntlModels         map[string]string              `json:"intl_models"`
	RouteModels        map[string]map[string][]string `json:"route_models"`
	EmbeddingRealms    map[string]string              `json:"embedding_realms"`
	EmbeddingMaxInputs int                            `json:"embedding_max_inputs,omitempty"`
	dispatch.Config
	Default             string                       `json:"default_realm"`
	Aliases             map[string]string            `json:"aliases"`
	AgentModels         []string                     `json:"agent_models,omitempty"`
	ModelsOnlyAvailable bool                         `json:"models_only_available,omitempty"`
	FilterModelsByKey   *bool                        `json:"filter_models_by_key,omitempty"`
	ExposedModels       map[string][]string          `json:"exposed_models,omitempty"`
	Prompt              string                       `json:"prompt"`
	MaxPayloadMB        int                          `json:"max_payload_mb,omitempty"`
	ReplacePrompt       bool                         `json:"replace_prompt"`
	Features            map[string]bool              `json:"features"`
	Settings            string                       `json:"settings"`
	Digest              string                       `json:"digest"`
	ValidUntil          int64                        `json:"valid_until"`
	Deny                []string                     `json:"deny"`
	Since               int64                        `json:"since"`
	Headers             map[string]map[string]string `json:"media_headers"`
	Upstream            deepUpstreamTimeouts         `json:"upstream,omitempty"`
	Redact              promptRedactConfig           `json:"prompt_redact,omitempty"`
	StrictSettlement    bool                         `json:"strict_settlement,omitempty"`
	FreeModels          []string                     `json:"free_models,omitempty"`
	FreeModelsByRealm   map[string][]string          `json:"free_models_by_realm,omitempty"`
}
type deepEngine struct {
	restricted      sync.Map // uid -> realm; empty while the initial ledger write is pending
	restrictionWake chan struct{}
	waveMu          sync.Mutex
	waveHits        map[string]map[string]time.Time
	realmHoldUntil  map[string]time.Time

	renewMu      sync.Mutex
	renewAfter   map[string]int64
	resident     bool
	auth401      atomic.Pointer[refresh401Tracker]
	cooldownMu   sync.Mutex
	lastCooldown []byte

	videos                deepVideoStore
	store                 *ledger.Store
	pool                  *dispatch.Pool
	rescue                *contentRescueMemory
	policy                atomic.Pointer[deepPolicy]
	blocked               atomic.Bool
	active                atomic.Int64
	settled               atomic.Int64
	standalone            bool
	legacyLimitEventsPath string
	codeArtsCredit        *codeArtsCreditTracker
	keepalive             atomic.Pointer[keepaliveState]
}

func openDeep(file, epoch string) (*deepEngine, error) {
	db, err := ledger.Open(file, epoch)
	if err != nil {
		return nil, errors.New("cannot open exclusive Go ledger")
	}
	legacyDir := filepath.Dir(file)
	if info, statErr := os.Stat(file); statErr == nil && info.IsDir() {
		legacyDir = file
	}
	d := &deepEngine{store: db, pool: dispatch.New(), rescue: newContentRescueMemory(rescueDefaultTTL, rescueDefaultMaxEntries), legacyLimitEventsPath: filepath.Join(legacyDir, "limit-events.jsonl"), codeArtsCredit: newCodeArtsCreditTracker()}
	if err := d.restoreRestrictions(); err != nil {
		db.Close()
		return nil, errors.New("cannot restore account restrictions")
	}
	if err := d.migrateLegacyLimitEvents(); err != nil {
		db.Close()
		return nil, errors.New("cannot migrate legacy gateway quota events")
	}
	states, err := db.States("cooldown")
	if err == nil && states["pool"] != nil {
		err = d.pool.RestoreCooldown(states["pool"])
	}
	if err == nil {
		err = d.restoreCapCooldowns()
	}
	if err == nil {
		err = restoreDeepVideo(d)
	}
	if err != nil {
		db.Close()
		return nil, errors.New("cannot load durable gateway state")
	}
	d.lastCooldown = states["pool"]
	d.persistCooldown()
	return d, nil
}

func (d *deepEngine) rescueCache() *contentRescueMemory {
	if d == nil {
		return nil
	}
	return d.rescue
}

type upstreamCapEvent struct {
	At      float64 `json:"at"`
	Account string  `json:"account"`
	Realm   string  `json:"realm"`
	Model   string  `json:"model"`
	Reset   float64 `json:"reset"`
	Sample  float64 `json:"sample"`
}

func (d *deepEngine) migrateLegacyLimitEvents() error {
	info, err := os.Lstat(d.legacyLimitEventsPath)
	if os.IsNotExist(err) {
		return nil
	}
	if err != nil {
		return err
	}
	if !info.Mode().IsRegular() || info.Size() <= 0 || info.Size() > 64<<20 {
		return errors.New("invalid legacy quota event sidecar")
	}
	raw, err := os.ReadFile(d.legacyLimitEventsPath)
	if err != nil {
		return err
	}
	if len(raw) == 0 || len(raw) > 64<<20 {
		return errors.New("invalid legacy quota event sidecar")
	}
	if raw[len(raw)-1] != '\n' {
		raw = append(raw, '\n')
	}
	if _, err = d.store.ImportAuxiliaryOnce("limit-events.jsonl", "v1", raw); err != nil {
		return err
	}
	archive := d.legacyLimitEventsPath + ".bak"
	if _, err := os.Lstat(archive); os.IsNotExist(err) {
		// The SQLite import is already durable. If archival is interrupted, the
		// transaction marker prevents duplicate imports on the next takeover.
		_ = os.Rename(d.legacyLimitEventsPath, archive)
	}
	return nil
}

func (d *deepEngine) restoreCapCooldowns() error {
	raw, err := d.store.ReadAuxiliary("limit-events.jsonl")
	if err != nil {
		return err
	}
	now := time.Now()
	for _, line := range bytes.Split(raw, []byte{'\n'}) {
		if len(bytes.TrimSpace(line)) == 0 {
			continue
		}
		var event upstreamCapEvent
		if err := json.Unmarshal(line, &event); err != nil || event.Account == "" || event.Model == "" || event.Reset <= 0 {
			continue
		}
		reset := time.Unix(0, int64(event.Reset*float64(time.Second))).UTC()
		if reset.After(now) && reset.Before(now.Add(7*24*time.Hour+time.Second)) {
			d.pool.HoldUntil(event.Account, event.Model, reset)
		}
	}
	return nil
}

func (d *deepEngine) recordUpstreamModelCap(account, realm, model, upstreamModel string, at, reset time.Time) {
	if account == "" || model == "" || reset.IsZero() || !reset.After(at) || reset.After(at.Add(7*24*time.Hour)) {
		return
	}
	p := d.policy.Load()
	strict := p != nil && p.StrictSettlement
	if err := persistUpstreamModelCap(d.store, account, realm, model, upstreamModel, at, reset, !strict); err != nil {
		// In strict mode fail closed; in lightweight mode log and still enforce
		// the in-memory HoldUntil cooldown without locking out the entire gateway.
		if strict {
			d.blocked.Store(true)
		}
		log.Printf("Go model-cap event persistence failed")
	}
	d.pool.HoldUntil(account, model, reset)
	d.persistCooldown()
}
func (d *deepEngine) persistCooldown() {
	d.cooldownMu.Lock()
	defer d.cooldownMu.Unlock()
	data := d.pool.SnapshotCooldown()
	if bytes.Equal(d.lastCooldown, data) {
		return
	}
	p := d.policy.Load()
	var err error
	if p == nil || !p.StrictSettlement {
		err = d.store.PutStateBestEffort("cooldown", "pool", data)
	} else {
		err = d.store.PutState("cooldown", "pool", data)
	}
	if err != nil {
		if p != nil && p.StrictSettlement {
			d.blocked.Store(true)
		}
		return
	}
	d.lastCooldown = data
}
func (p *deepPolicy) current() bool {
	if p == nil || p.ValidUntil > 0 && time.Now().Unix() >= p.ValidUntil && (p.local == nil || time.Now().Unix() >= p.ValidUntil+300) {
		return false
	}
	if p.local != nil {
		// Local authority verifies the same settings digest with a bounded,
		// regular-file read and also checks the bound account files.
		return p.local.current(p)
	}
	if p.Settings == "" {
		return true
	}
	f, e := os.ReadFile(p.Settings)
	if e != nil {
		return false
	}
	sum := sha256.Sum256(f)
	return hex.EncodeToString(sum[:]) == p.Digest
}
func (d *deepEngine) install(p *deepPolicy) bool {
	return d.installWithReason(p) == ""
}

func (d *deepEngine) installWithReason(p *deepPolicy) string {
	if !p.current() {
		return "policy expired or digest mismatch"
	}
	if !d.standalone && (p.Settings == "" || p.ValidUntil == 0) {
		return "missing settings path or valid_until"
	}
	for _, s := range p.Deny {
		_, _, e := net.ParseCIDR(s)
		if e != nil && net.ParseIP(s) == nil {
			return "invalid deny IP/CIDR"
		}
	}
	if d.resident && p.AccountsDir != "" && p.local == nil {
		p.local = newAutonomy(p.AccountsDir)
		p.local.capture(p)
		if !p.current() {
			return "autonomy snapshot rejected"
		}
	}
	if !p.Guards.valid() {
		return "invalid credit guard policy"
	}
	if !p.StrictSettlement && d.store != nil {
		// Lightweight mode: convert any leftover unresolved markers to
		// non-blocking go_usage_review and keep admission open unless a real
		// storage fault requires explicit operator ClearUnresolved().
		if _, err := d.store.ReclassifyUnresolved(); err == nil && !d.store.StorageFault() {
			d.blocked.Store(false)
		}
	}
	if d.loadCreditSpend(p) != nil {
		return "credit spend unavailable"
	}
	if d.pool == nil {
		// Policy-only engines have no waiters.
		d.policy.Store(p)
	} else {
		d.pool.Publish(func() { d.policy.Store(p) })
	}
	return ""
}
func (p *deepPolicy) denied(addr string) bool {
	host, _, e := net.SplitHostPort(addr)
	if e != nil {
		return true
	}
	ip := net.ParseIP(host)
	if ip == nil {
		return true
	}
	return p.deniedIP(ip)
}

func (p *deepPolicy) deniedIP(ip net.IP) bool {
	if ip == nil {
		return true
	}
	if v4 := ip.To4(); v4 != nil {
		ip = v4
	}
	for _, s := range p.Deny {
		_, block, e := net.ParseCIDR(s)
		if e == nil && block.Contains(ip) || ip.Equal(net.ParseIP(s)) {
			return true
		}
	}
	return false
}

func trustedProxyIP(ip net.IP) bool {
	if ip == nil {
		return false
	}
	if v4 := ip.To4(); v4 != nil {
		ip = v4
	}
	if ip.IsLoopback() {
		return true
	}
	raw := strings.TrimSpace(os.Getenv("WB_TRUSTED_PROXIES"))
	if raw == "" {
		return false
	}
	for _, part := range strings.Split(raw, ",") {
		entry := strings.TrimSpace(part)
		if entry == "" {
			continue
		}
		if _, block, err := net.ParseCIDR(entry); err == nil {
			if block.Contains(ip) {
				return true
			}
		} else if parsed := net.ParseIP(entry); parsed != nil {
			if parsed.Equal(ip) {
				return true
			}
		}
	}
	return false
}

func (p *deepPolicy) deniedRequest(r *http.Request) bool {
	if r == nil {
		return true
	}
	host, _, e := net.SplitHostPort(r.RemoteAddr)
	if e != nil {
		return true
	}
	peer := net.ParseIP(host)
	if peer == nil {
		return true
	}
	if trustedProxyIP(peer) {
		if xri := strings.TrimSpace(r.Header.Get("X-Real-IP")); xri != "" {
			if ip := net.ParseIP(xri); ip != nil {
				return p.deniedIP(ip)
			}
		}
		if xff := strings.TrimSpace(r.Header.Get("X-Forwarded-For")); xff != "" {
			parts := strings.Split(xff, ",")
			for i := len(parts) - 1; i >= 0; i-- {
				if ip := net.ParseIP(strings.TrimSpace(parts[i])); ip != nil {
					if !trustedProxyIP(ip) {
						return p.deniedIP(ip)
					}
				}
			}
		}
	}
	return p.deniedIP(peer)
}
func (p *deepPolicy) validSecret(secret string) bool {
	if len(p.Keys) == 0 {
		return true
	}
	_, ok := dispatch.RouteKey(p.Config, secret)
	return ok
}

func isFreeModelPolicy(p *deepPolicy, model string) bool {
	return isFreeModelPolicyRealm(p, model, "")
}

func isFreeModelPolicyRealm(p *deepPolicy, model, realm string) bool {
	m := strings.ToLower(strings.TrimSpace(model))
	if m == "" {
		return false
	}
	r := strings.ToLower(strings.TrimSpace(realm))
	// Prefer live catalog free sets whenever the policy covers this realm so
	// non-zero catalog price overrides take precedence over fallback defaults.
	if p != nil && r != "" && len(p.FreeModelsByRealm) > 0 {
		if list, ok := p.FreeModelsByRealm[r]; ok {
			for _, fm := range list {
				if strings.EqualFold(strings.TrimSpace(fm), m) {
					return true
				}
			}
			for _, a := range p.Accounts {
				if a.Guard == nil || !strings.EqualFold(a.Realm, r) {
					continue
				}
				for _, fm := range a.Guard.FreeModels {
					if strings.EqualFold(strings.TrimSpace(fm), m) {
						return true
					}
				}
			}
			return false
		}
	}
	if p != nil && r != "" {
		hasRealmGuard := false
		for _, a := range p.Accounts {
			if a.Guard == nil || !strings.EqualFold(a.Realm, r) {
				continue
			}
			hasRealmGuard = true
			for _, fm := range a.Guard.FreeModels {
				if strings.EqualFold(strings.TrimSpace(fm), m) {
					return true
				}
			}
		}
		if hasRealmGuard {
			return false
		}
	}
	switch m {
	case "hy4flash-free", "hy4free":
		return true
	case "hy4-preview-f":
		if r == "" || r == "cn" {
			return true
		}
	}
	if p == nil {
		return false
	}
	for _, fm := range p.FreeModels {
		if strings.EqualFold(strings.TrimSpace(fm), m) {
			return true
		}
	}
	for _, a := range p.Accounts {
		if a.Guard == nil || (r != "" && !strings.EqualFold(a.Realm, r)) {
			continue
		}
		for _, fm := range a.Guard.FreeModels {
			if strings.EqualFold(strings.TrimSpace(fm), m) {
				return true
			}
		}
	}
	return false
}

func deepRetryCap(accountCount int, authOrCredit bool) int {
	if !authOrCredit {
		return 2
	}
	limit := accountCount - 1
	if limit < 2 {
		limit = 2
	}
	if limit > 8 {
		limit = 8
	}
	return limit
}

func requestRealm(r *http.Request) string {
	if realm := strings.TrimSpace(r.Header.Get("X-Realm")); realm != "" {
		return realm
	}
	if r.URL.RawQuery != "" {
		if q, err := url.ParseQuery(r.URL.RawQuery); err == nil {
			for name, vals := range q {
				if strings.EqualFold(name, "realm") && len(vals) == 1 {
					if v := strings.TrimSpace(vals[0]); v != "" {
						return v
					}
				}
			}
		}
	}
	return ""
}

func requestFreeModel(p *deepPolicy, r *http.Request, secret, requested string, chat bool) bool {
	if p == nil {
		return false
	}
	explicitRealm := requestRealm(r)
	if chat {
		candidates := routeCandidates(p, p.Config, secret, requested, explicitRealm)
		if len(candidates) == 0 {
			realm := explicitRealm
			if realm == "" {
				realm = p.Default
			}
			return isFreeModelPolicyRealm(p, routeModel(p, requested, realm), realm)
		}
		for _, realm := range candidates {
			if isFreeModelPolicyRealm(p, routeModel(p, requested, realm), realm) {
				return true
			}
		}
		return false
	}
	realm := explicitRealm
	if realm == "" {
		realm = p.Default
	}
	model := strings.TrimSpace(requested)
	if target := p.Aliases[strings.ToLower(model)]; target != "" {
		model = target
	}
	return isFreeModelPolicyRealm(p, model, realm)
}

func deepSecret(r *http.Request) string {
	value := ""
	for _, name := range []string{"Authorization", "X-Api-Key", "X-Goog-Api-Key", "Api-Key", "X-Auth-Token"} {
		if len(r.Header.Values(name)) > 1 {
			return ""
		}
		v := strings.TrimSpace(r.Header.Get(name))
		if v == "" {
			continue
		}
		if name == "Authorization" {
			parts := strings.Fields(v)
			if len(parts) == 2 && strings.EqualFold(parts[0], "Bearer") {
				v = parts[1]
			} else if len(parts) == 1 {
				v = parts[0]
			} else {
				return ""
			}
			if len(v) >= 2 && ((v[0] == '"' && v[len(v)-1] == '"') || (v[0] == '\'' && v[len(v)-1] == '\'')) {
				v = strings.TrimSpace(v[1 : len(v)-1])
			}
			if v == "" {
				return ""
			}
		}
		if value != "" && value != v {
			return ""
		}
		value = v
	}
	if r.URL.RawQuery != "" {
		q, err := url.ParseQuery(r.URL.RawQuery)
		if err != nil {
			return ""
		}
		for name, vals := range q {
			switch strings.ToLower(name) {
			case "key", "api_key", "api-key":
				if len(vals) != 1 {
					return ""
				}
				v := strings.TrimSpace(vals[0])
				if v == "" {
					return ""
				}
				if value != "" && value != v {
					return ""
				}
				value = v
			}
		}
	}
	return value
}

func deepRoute(p string) string {
	switch strings.TrimSuffix(p, "/") {
	case "/v1/chat/completions", "/chat/completions":
		return "chat"
	case "/v1/messages", "/messages":
		return "messages"
	case "/v1/responses", "/responses":
		return "responses"
	case "/v1/embeddings", "/embeddings":
		return "embeddings"
	case "/v1/images/generations", "/v1/images/edits", "/images/generations", "/images/edits":
		return "image"
	case "/v1/audio/speech", "/audio/speech":
		return "tts"
	case "/v1/audio/transcriptions", "/audio/transcriptions":
		return "asr"
	case "/v1/videos", "/videos":
		return "video"
	}
	if strings.HasPrefix(p, "/v1/videos/") || strings.HasPrefix(p, "/videos/") {
		return "video"
	}
	return ""
}
func (g *gateway) deepServe(w http.ResponseWriter, r *http.Request) bool {
	d := g.deep
	clean := path.Clean("/" + strings.ReplaceAll(r.URL.Path, "\\", "/"))
	routeName := deepRoute(clean)
	if routeName == "" {
		if strings.HasPrefix(clean, "/v1beta/models/") {
			if secret := deepSecret(r); secret != "" {
				c := r.Clone(r.Context())
				if q, err := url.ParseQuery(c.URL.RawQuery); err == nil {
					for name := range q {
						switch strings.ToLower(name) {
						case "key", "api_key", "api-key":
							q.Del(name)
						}
					}
					c.URL.RawQuery = q.Encode()
				}
				c.Header.Set("Authorization", "Bearer "+secret)
				if g.tryGemini(w, c) {
					return true
				}
			} else {
				nativeError(streamWriter{w}, "chat", 401, false, "missing API key")
				return true
			}
		}

		// Management is still served by Python. Unknown inference paths may
		// never fall through to a second scheduler.
		if clean == "/v1/models" || clean == "/models" || clean == "/codex/models" {
			if (d.resident || d.standalone) && r.Method == "GET" {
				if clean == "/codex/models" {
					d.codexCatalog(w, r)
				} else {
					d.catalog(w, r)
				}
				return true
			}
			if !d.standalone {
				return false
			}
		}
		if !d.standalone && !strings.HasPrefix(clean, "/v1/") && !strings.HasPrefix(clean, "/v1beta/") && !strings.HasPrefix(clean, "/messages/") && !strings.HasPrefix(clean, "/responses/") && !strings.HasPrefix(clean, "/completions") && clean == r.URL.Path {
			return false
		}
		nativeError(streamWriter{w}, "chat", 404, false, "unsupported independent route")
		return true
	}
	g.deepRequest(w, r, routeName)
	return true
}

type deepWriter struct {
	http.ResponseWriter
	status int
}

func (w *deepWriter) Unwrap() http.ResponseWriter { return w.ResponseWriter }
func (w *deepWriter) WriteHeader(status int) {
	if w.status == 0 {
		w.status = status
		w.ResponseWriter.WriteHeader(status)
	}
}
func (w *deepWriter) Write(b []byte) (int, error) {
	if w.status == 0 {
		w.WriteHeader(200)
	}
	return w.ResponseWriter.Write(b)
}
func (w *deepWriter) Flush() { _ = w.FlushError() }
func (w *deepWriter) FlushError() error {
	if w.status == 0 {
		w.WriteHeader(200)
	}
	return http.NewResponseController(w.ResponseWriter).Flush()
}

func (g *gateway) deepRequest(w http.ResponseWriter, r *http.Request, routeName string) {
	d := g.deep
	start := time.Now()
	p := d.policy.Load()
	bucket := route(r.URL.Path)
	reject := func(code int, msg string) {
		g.hit("rejected", bucket)
		nativeError(streamWriter{w}, bucket, code, false, msg)
	}
	valid := p.current()
	if !valid && g.panel != nil && g.panel.watcher.reload(time.Now()) {
		p = d.policy.Load()
		valid = p.current()
	}
	if !valid {
		reject(503, "Go policy or ledger unavailable")
		return
	}
	if p.deniedRequest(r) {
		reject(403, "access denied")
		return
	}
	secret := deepSecret(r)
	historySecret := secret
	if uid, _ := r.Context().Value(pinnedAccount{}).(string); uid != "" {
		historySecret += "\x00" + uid
	}
	if secret == "" {
		reject(401, "missing API key")
		return
	}
	if !p.validSecret(secret) {
		reject(401, "invalid API key")
		return
	}
	if r.Method != "POST" && !(routeName == "video" && (r.Method == "GET" || r.Method == "DELETE")) {
		reject(405, "method not supported")
		return
	}
	chat := routeName == "chat" || routeName == "messages" || routeName == "responses"
	if chat && !g.cfg.enabled(routeName) || routeName != "chat" && routeName != "responses" && !p.Features[routeName] {
		reject(403, "route disabled")
		return
	}
	if r.Header.Get("Content-Encoding") != "" {
		reject(415, "unsupported encoding")
		return
	}
	// PATCHED-BY-OPS (2026-12-15): chat used to share maxFrame (2 MiB), which
	// rejected every long CodeArts conversation before the provider saw it.
	// Chat now gets its own larger cap; the payload is still shrunk to the
	// provider's real tolerance by trimProviderPayload before it is sent.
	limit := int64(maxChatBody)
	if p.MaxPayloadMB > 0 && p.MaxPayloadMB <= 256 {
		limit = int64(p.MaxPayloadMB) << 20
	}
	if !chat {
		limit = 32 << 20
	}
	raw, err := io.ReadAll(http.MaxBytesReader(w, r.Body, limit))
	if err != nil {
		reject(413, "body too large")
		return
	}
	r.Body = io.NopCloser(bytes.NewReader(raw))
	body := map[string]any{}
	if len(raw) > 0 && !strings.HasPrefix(strings.ToLower(r.Header.Get("Content-Type")), "multipart/") {
		if json.Unmarshal(raw, &body) != nil || body == nil {
			reject(400, "invalid JSON")
			return
		}
	}
	if routeName == "responses" {
		body, err = g.resumeHistory(historySecret, body)
		if err != nil {
			reject(400, "invalid or expired previous_response_id")
			return
		}
	}
	// PATCHED-BY-OPS (2026-12-15): trim the conversation at the ingress,
	// before the account is selected, so the rule covers every exit
	// (cn/intl via deepProtocol AND codearts/raccoon via deepProvider) instead
	// of only the provider branch. The provider-level call inside deepProvider
	// stays as a second line of defence: providerMessages re-shapes the body
	// and can grow it again.
	if chat && len(raw) > maxProviderBytes && goOption("AUTO_TRIM", p.AutoTrim) {
		if trimmed, dropped := trimChatBody(body); trimmed {
			logTrim(routeName, chatString(body["model"]), dropped)
		}
	}
	requested := strings.TrimSpace(chatString(body["model"]))
	if strings.HasPrefix(strings.ToLower(r.Header.Get("Content-Type")), "multipart/") {
		if routeName != "image" && routeName != "asr" {
			reject(415, "unsupported form")
			return
		}
		requested, err = deepMediaFormModel(raw, r.Header.Get("Content-Type"))
		if err != nil {
			reject(400, "invalid multipart form")
			return
		}
	}
	if requested == "" && routeName == "chat" && body["model"] == nil {
		requested = "hy4-preview"
		body["model"] = requested
	}
	model := requested
	if target := p.Aliases[strings.ToLower(model)]; target != "" {
		model = target
	}
	if model == "" && chat {
		reject(400, "model required")
		return
	}
	freeModel := requestFreeModel(p, r, secret, requested, chat)
	if d.blocked.Load() && !freeModel {
		// Zero-cost models never carry credit risk and stay available even when
		// strict settlement pauses paid traffic.
		w.Header().Set("Retry-After", "5")
		reject(503, "Go policy or ledger unavailable")
		return
	}
	videoRead := routeName == "video" && strings.HasPrefix(strings.TrimPrefix(r.URL.Path, "/v1"), "/videos/")
	owner, _ := r.Context().Value(pinnedAccount{}).(string)
	videoRealm := ""
	if videoRead {
		owner, model, videoRealm = deepMediaVideoTarget(d, r)
		if owner == "" {
			reject(404, "video task not found")
			return
		}
	}
	probe, _ := r.Context().Value(probeKey{}).(*probeState)
	if probe != nil && probe.uid != "" {
		owner = probe.uid
	}
	var cfg dispatch.Config
	var input dispatch.Input
	var reqSession, reqBaseKey string
	candidateIndex := 0
	var candidates []string
	initialModel := model
	fallbackActive := false
	initialAlias := p.Aliases[strings.ToLower(requested)]
	load := func() (dispatch.Config, dispatch.Input, error) {
		retriedStale := false
	rebuild:
		latest := d.policy.Load()
		if latest == p && !p.current() {
			if !retriedStale && g.panel != nil {
				retriedStale = true
				g.panel.watcher.reload(time.Now())
				latest = d.policy.Load()
			}
			if !latest.current() {
				return dispatch.Config{}, dispatch.Input{}, dispatch.ErrPolicyUpdating
			}
		}
		if latest != p {
			// Rebuild all admission checks when settings change while waiting. Never
			// reinterpret an already parsed model as a different alias or route.
			if !latest.current() {
				return dispatch.Config{}, dispatch.Input{}, dispatch.ErrPolicyUpdating
			}
			if latest.deniedRequest(r) ||
				latest.Aliases[strings.ToLower(requested)] != initialAlias ||
				routeName != "chat" && routeName != "responses" && !latest.Features[routeName] {
				return dispatch.Config{}, dispatch.Input{}, errors.New("policy changed")
			}
			p = latest
		}
		model = initialModel
		cfg = p.Config
		if !chat {
			cfg.KeyFallback = nil
		}
		realm := requestRealm(r)
		lookupModel := requested
		if fallbackActive {
			lookupModel = initialModel
		}
		if chat {
			candidates = routeCandidates(p, cfg, secret, lookupModel, realm)
			for candidateIndex < len(candidates) && d.blocked.Load() && !isFreeModelPolicyRealm(p, routeModel(p, lookupModel, candidates[candidateIndex]), candidates[candidateIndex]) {
				candidateIndex++
			}
			if candidateIndex >= len(candidates) {
				if d.blocked.Load() {
					return dispatch.Config{}, dispatch.Input{}, errors.New("policy changed")
				}
				return dispatch.Config{}, dispatch.Input{}, dispatch.ErrPolicyUpdating
			}
			realm = candidates[candidateIndex]
			model = routeModel(p, lookupModel, realm)
		} else if realm == "" {
			if videoRead && videoRealm != "" {
				realm = videoRealm
			} else {
				realm = p.Default
			}
		}
		if chat {
			if rem := d.restrictionHoldRemaining(realm, time.Now()); rem > 0 {
				return dispatch.Config{}, dispatch.Input{}, fmt.Errorf("realm %s paused after restriction wave (%ds remaining)", realm, int(math.Ceil(rem.Seconds())))
			}
		}
		if d.blocked.Load() && !isFreeModelPolicyRealm(p, model, realm) {
			return dispatch.Config{}, dispatch.Input{}, errors.New("policy changed")
		}
		cfg.Accounts = nil
		for _, a := range p.Accounts {
			if owner != "" && owner != a.UID {
				continue
			}
			if routeName == "embeddings" {
				if a.Realm != "embeddings" {
					continue
				}
				if source := p.EmbeddingRealms[a.UID]; source != "" {
					a.Realm = source
					a.UID = strings.TrimPrefix(a.UID, "embeddings:")
				}
				if model == "" && len(a.Models) > 0 {
					model = a.Models[0]
				}
			} else if a.Realm == "embeddings" {
				continue
			} else if byRoute, ok := p.RouteModels[a.UID]; ok {
				key := routeName
				if chat {
					key = "chat"
				} else {
					a.AllowUnlistedChat = false
				}
				a.Models = byRoute[key]
				if len(a.Models) == 0 {
					continue
				}
			} else if !chat && (a.Realm == "codearts" || a.Realm == "raccoon") {
				continue
			} else if !chat {
				a.AllowUnlistedChat = false
			}
			if _, held := d.restricted.Load(a.UID); held {
				continue
			}
			cfg.Accounts = append(cfg.Accounts, a)
		}
		if p.local != nil {
			beforeFilter := len(cfg.Accounts)
			cfg = p.local.filter(p, cfg)
			if beforeFilter > 0 && len(cfg.Accounts) == 0 {
				if !retriedStale && g.panel != nil {
					retriedStale = true
					if g.panel.watcher.reload(time.Now()) {
						if newP := d.policy.Load(); newP != p && newP.current() {
							goto rebuild
						}
					}
				}
				return dispatch.Config{}, dispatch.Input{}, dispatch.ErrPolicyUpdating
			}
			cfg.Accounts, err = d.dailyAllowed(p, cfg.Accounts, model)
			if err != nil {
				return dispatch.Config{}, dispatch.Input{}, errors.New("daily usage unavailable")
			}
		}
		if model == "" {
			model = routeName
		}
		session, carrySession := reqSession, reqBaseKey
		// Raccoon enforces tight per-account short-window call limits (~50 calls);
		// skipping session stickiness spreads long agent loops evenly across all accounts.
		if realm == "raccoon" {
			session = ""
		}
		input = dispatch.Input{Exclude: input.Exclude, Secret: secret, Model: model, Requested: requested, Realm: realm, Session: session, CarryFrom: carrySession}
		d.projectCreditCosts(p, &cfg, &input, routeName, chat, videoRead, body)
		return cfg, input, nil
	}
	var remainingCredit float64
	quota := func(id string) (int64, float64, error) {
		day := p.dayStart(time.Now())
		tokens, _, e := d.store.Quota(id, day)
		if e != nil {
			return 0, 0, e
		}
		_, credit, e := d.store.Quota(id, 0)
		remainingCredit = credit
		return tokens, credit, e
	}
	var id [16]byte
	if _, err = rand.Read(id[:]); err != nil {
		reject(503, "random source unavailable")
		return
	}
	rid := "req_" + hex.EncodeToString(id[:])
	var lease, last *dispatch.Lease
	var written deepWriter
	written.ResponseWriter = w
	status := 503
	blocked := false
	// Local admission failures must not change the shared account health.
	attempted := false
	upstreamBadRequest := false
	truncatedToolCall := ""
	paramInvalidRetried := false
	trialActivatedUIDs := map[string]bool{}
	var localMediaMessage string
	started := false
	terminal := false
	outcome := "completed"
	d.active.Add(1)
	defer d.active.Add(-1)
	defer func() {
		if !terminal && (started || outcome == "unresolved") {
			if p.StrictSettlement {
				d.blocked.Store(true)
				_ = d.store.Unresolved(rid)
			} else {
				_ = d.store.Review(rid)
			}
		}
		if lease != nil && lease != last {
			if blocked || !attempted {
				lease.Release(0) // neutral: release slots without changing account health
			} else {
				lease.Release(status)
				d.persistCooldown()
			}
		}
	}()
	var usage map[string]any
	var effort string
	var final []byte
	var contentType string
	var errKind string
	var accountRestricted bool
	var fallbackModels []string
	var fallbackIdx int
	var triedModels = map[string]bool{}
	var redact *redactSession
	if chat && p.Redact.Enabled {
		redact = newRedactSession(p.Redact)
		body = redact.redactBody(routeName, body)
	}
	// One derivation per request: session is the (possibly extended) affinity
	// key, baseKey is the prefix-only key that stays constant from turn one and
	// feeds both the turn-two binding carry and the outbound conversation id.
	reqSession, reqBaseKey = requestSessionWithCarry(r, body)
	var first time.Duration
	var providerDone time.Time
	var providerErr *providerHTTPError
	streaming, _ := body["stream"].(bool)
	for {
		var code int
		lease, code, err = d.pool.AcquireLive(r.Context(), load, quota)
		if err != nil {
			if (code == 503 || code == 429) && (!started || status == 401 || status == 429 || status >= 500) && candidateIndex+1 < len(candidates) && r.Context().Err() == nil && p.current() && (!d.blocked.Load() || requestFreeModel(p, r, secret, requested, chat)) {
				candidateIndex++
				continue
			}
			if started {
				lease = last
				outcome = "failed"
				break
			}
			if code < 400 || code > 599 {
				code = 503
			}
			var hourlyErr *dispatch.HourlyLimitError
			if errors.As(err, &hourlyErr) {
				waitSec := max(1, int(math.Ceil(hourlyErr.RetryAfter.Seconds())))
				reject(429, fmt.Sprintf("hourly limit reached (retry after %ds)", waitSec))
				return
			}
			var coolErr *dispatch.CooldownError
			if errors.As(err, &coolErr) {
				waitSec := max(1, int(math.Ceil(coolErr.RetryAfter.Seconds())))
				reject(429, fmt.Sprintf("all candidate accounts are cooling down (retry after %ds)", waitSec))
				return
			}
			reject(code, admissionRejectMessage(code, err))
			return
		}
		providerErr = nil
		blocked = false
		localMediaMessage = ""
		a := lease.Account
		if chat && a.Guard != nil && a.Guard.Precheck && a.Guard.Cost == 0 && a.Guard.Applies(input.Model, false) {
			notifyMissingRate()
		}
		provider := a.Realm == "codearts" || a.Realm == "raccoon" || routeName == "embeddings"
		var plan nativePlan
		if chat && !provider {
			if p.ReplacePrompt {
				removeSystem(body)
			}
			wireModel := model
			if target := p.IntlModels[strings.ToLower(model)]; a.Realm == "intl" && target != "" {
				wireModel = target
			}
			plan, err = deepProtocolPolicy(routeName, body, wireModel, p)
			if err != nil {
				status = 400
				switch err {
				case errProtocolField, errProtocolInput, errProtocolTool, errProtocolContent:
					reject(400, "gateway validation: "+err.Error())
				default:
					reject(400, "unsupported request")
				}
				return
			}
			plan.EchoModel = requested
			plan.LogicalModel = model
			plan.Realm = a.Realm
			plan.Redact = redact
			plan.Upstream.URL = a.URL
			plan.Upstream.Proxy = a.Proxy
			plan.Upstream.AccountUID = a.UID
			plan.Upstream.HeaderMS = p.Upstream.headerMS()
			plan.Upstream.IdleMS = p.Upstream.idleMS(model, plan.Effort)
			plan.Upstream.BodyMS = p.Upstream.bodyMS(model, plan.Effort)
			convID := conversationIDFor(a.UID, reqBaseKey)
			if err = prepareDeepWire(&plan, a.Headers, p.Profiles[a.UID], wireModel, convID); err != nil {
				status = 500
				reject(status, "request encoding failed")
				return
			}
		}
		latest := d.policy.Load()
		allowed := p.current() && (latest == p || latest.current())
		if allowed && latest.local != nil {
			// An account can be revoked while a lease waits in the queue.
			// Re-read only the leased credential here. The first selection already
			// checked every candidate, and no other account can use this lease.
			selected := latest.Config
			selected.Accounts = nil
			for _, candidate := range latest.Accounts {
				if (candidate.UID == a.UID && candidate.Realm == a.Realm) || (candidate.Realm == "embeddings" && candidate.UID == "embeddings:"+a.UID && latest.EmbeddingRealms[candidate.UID] == a.Realm) {
					selected.Accounts = append(selected.Accounts, candidate)
				}
			}
			current := latest.local.filter(latest, selected)
			current.Accounts, err = d.dailyAllowed(latest, current.Accounts, model)
			if err != nil {
				current.Accounts = nil
			}
			allowed = false
			for _, candidate := range current.Accounts {
				if localSource(latest, candidate) == localSource(p, a) && candidate.Headers["Authorization"] == a.Headers["Authorization"] {
					allowed = true
					break
				}
			}
		}
		if !allowed || r.Context().Err() != nil || (d.blocked.Load() && !isFreeModelPolicyRealm(latest, model, a.Realm)) {
			status = 503
			if !started {
				reject(503, "policy changed")
				return
			}
			outcome = "failed"
			break
		}
		if !started {
			k := lease.Key
			// Account for known input and requested output. The actual debit
			// always comes from upstream usage, never the reservation.
			estimate := int64((len(raw) + 3) / 4)
			for _, name := range []string{"max_tokens", "max_completion_tokens", "max_output_tokens"} {
				if n, ok := body[name].(float64); ok && n > 0 && n <= 1e9 {
					estimate += int64(n)
					break
				}
			}
			hold := 0.0
			freeNow := isFreeModelPolicyRealm(latest, model, a.Realm)
			if !freeNow && k.DailyCredit > 0 {
				hold = max(0., min(0.01, k.DailyCredit-remainingCredit))
			}
			day := p.dayStart(time.Now())
			var reserveErr error
			if freeNow {
				reserveErr = d.store.BeginReservedFree(rid, k.ID, day, k.DailyTokens, k.DailyCredit, estimate, 0)
			} else {
				reserveErr = d.store.BeginReserved(rid, k.ID, day, k.DailyTokens, k.DailyCredit, estimate, hold)
			}
			if reserveErr != nil {
				if errors.Is(reserveErr, ledger.ErrQuota) {
					status = 403
					reject(403, "quota reserved or exhausted")
					return
				}
				w.Header().Set("Retry-After", "5")
				reject(503, "ledger unavailable")
				return
			}
			started = true
			g.hit("native", bucket)
		}
		attempted = true
		// Keep the last attempted plan if acquiring a retry lease fails.
		effort = plan.Effort
		var providerTruncated string
		if provider || !chat {
			if !chat && routeName != "embeddings" {
				if h := p.Headers[a.UID]; len(h) > 0 && (routeName == "image" || routeName == "video") {
					a.Headers = h
				}
			}
			if provider {
				pr := r
				if redact.hasEntries() {
					pr = r.WithContext(context.WithValue(r.Context(), redactCtxKey{}, redact))
				}
				var timing *providerTiming
				if strings.EqualFold(a.Realm, "codearts") && routeName != "embeddings" {
					timing = &providerTiming{start: start}
				}
				usage, status, err = g.deepProvider(&written, pr, a, routeName, body, model, timing)
				if timing != nil {
					// A non-streaming retry may have seen content before failing.
					// Use the latest CodeArts attempt's timing, not a failed attempt's.
					first = timing.first
					providerDone = timing.done
					if timing.truncatedToolCall != "" {
						providerTruncated = timing.truncatedToolCall
					}
				} else {
					first = 0
					providerDone = time.Time{}
				}
				blocked = errors.Is(err, errContentBlocked)
				var httpErr *providerHTTPError
				if errors.As(err, &httpErr) {
					providerErr = httpErr
					if httpErr.waf {
						// WAF block is not an account fault: release neutrally so
						// the lease does not cool down the account.
						blocked = true
					}
				}
				var window contextWindowError
				if errors.As(err, &window) {
					localMediaMessage = window.Error()
					attempted = false
				}
			} else {
				providerDone = time.Time{}
				usage, status, err = g.deepMedia(&written, r, a, model)
				var failure *mediaFailure
				if errors.As(err, &failure) && failure.local {
					localMediaMessage = "gateway media: " + failure.message
					attempted = false
				}
			}
			if err != nil || status >= 400 {
				outcome = "failed"
				if status < 400 || status > 599 {
					status = 502
				}
				retry5xx := p.RetryTransient && chat && (status == 500 || status == 502 || status == 503 || status == 504)
				retryAuth := chat && status == 401
				if provider && !blocked && (status == 429 || retryAuth || retry5xx) && r.Context().Err() == nil && written.status == 0 && len(usage) == 0 && len(input.Exclude) < deepRetryCap(len(cfg.Accounts), status == 429 || retryAuth) && (len(cfg.Accounts) > 1 || candidateIndex+1 < len(candidates)) {
					input.Exclude = append(input.Exclude, a.UID)
					last = lease
					lease.Release(status)
					attempted = false
					d.persistCooldown()
					lease = nil
					outcome = "completed"
					continue
				}
			}
			if status == 0 {
				status = 200
			}
			if providerTruncated != "" && outcome == "completed" {
				truncatedToolCall = providerTruncated
				outcome = "upstream_aborted"
				log.Printf("WARN: 工具调用被剪断（参数 JSON 不完整: %s, model=%s）", truncatedToolCall, model)
			}
			break
		}
		sw := streamWriter{&written}
		sessionBound := false
		emitFrame := func(frame []byte) error {
			// attempt() only emits after upstream returned HTTP 200 and produced a
			// response frame. Bind right now instead of waiting for stream EOF so
			// concurrent same-session requests, CarryFrom and the NewSession credit
			// guard see warm affinity during a live stream (like Python urlopen).
			if !sessionBound {
				sessionBound = true
				lease.BindSession()
			}
			if written.status == 0 {
				w.Header().Set("Content-Type", "text/event-stream; charset=utf-8")
				w.Header().Set("Cache-Control", "no-cache")
			}
			if first == 0 && contentFrame(frame) {
				first = time.Since(start)
			}
			if _, e := sw.Write(frame); e != nil {
				return e
			}
			return sw.FlushError()
		}
		baseRawBody := plan.Upstream.RawBody
		if len(baseRawBody) == 0 {
			baseRawBody = plan.Upstream.Body
		}
		baseEncoding := plan.Upstream.Encoding
		applyRescueBody := func(raw []byte) bool {
			plan.Upstream.RawBody = raw
			if baseEncoding == "gzip" {
				gz, gzErr := gzipBytes(raw)
				if gzErr != nil {
					return false
				}
				plan.Upstream.Body = gz
				plan.Upstream.Encoding = "gzip"
				return true
			}
			plan.Upstream.Body = raw
			return true
		}
		rescueAllowed := chat && !provider && !p.ReplacePrompt
		rescueKeyVal := ""
		rescueStage := 0
		rescueFromCache := false
		ensureRescueKey := func() string {
			if rescueKeyVal == "" {
				rescueModel := plan.Model
				if rescueModel == "" {
					rescueModel = model
				}
				rescueKeyVal = rescueKeyFromBody(a.Realm, rescueModel, "passthrough", baseRawBody)
			}
			return rescueKeyVal
		}
		if rescueAllowed && !d.rescueCache().isEmpty() {
			if cached := d.rescueCache().get(ensureRescueKey(), time.Now()); cached > 0 {
				if staged, stageErr := applyRescueStageJSON(baseRawBody, cached); stageErr == nil {
					if applyRescueBody(staged) {
						rescueStage = cached
						rescueFromCache = true
					}
				}
			}
		}
		if p.AccountsDir != "" && !provider && plan.Upstream.Headers != nil {
			upCfg := readDiskUpstreamDeviceConfig(p.AccountsDir)
			if diskLinuxCNClient(upCfg, a.Realm, p.Profiles[a.UID]) {
				delete(plan.Upstream.Headers, "X-Device-Token")
				plan.Upstream.Headers["X-Device-Token-Error"] = linuxDeviceTokenError
			} else if diskDeviceTokenAllowed(upCfg, a.Realm) {
				freshDevTok := resolveDiskDeviceToken(p.AccountsDir, upCfg, a.Realm, a.UID, p.AccountDeviceTokens[a.UID], "")
				if freshDevTok != "" {
					plan.Upstream.Headers["X-Device-Token"] = freshDevTok
					delete(plan.Upstream.Headers, "X-Device-Token-Error")
				} else {
					delete(plan.Upstream.Headers, "X-Device-Token")
					if p.Profiles[a.UID] == "vscode" && plan.Upstream.Headers["X-Enterprise-Id"] == "" {
						plan.Upstream.Headers["X-Device-Token-Error"] = "sdk_not_initialized"
					} else {
						delete(plan.Upstream.Headers, "X-Device-Token-Error")
					}
				}
			} else {
				delete(plan.Upstream.Headers, "X-Device-Token")
				if p.Profiles[a.UID] != "vscode" {
					delete(plan.Upstream.Headers, "X-Device-Token-Error")
				}
			}
		}
		out := g.attempt(r.Context(), plan, emitFrame)
		attempted = out.kind != "invalid_plan"
		usage, status, final, contentType = out.Usage, out.status, out.Final, out.ContentType
		for rescueAllowed && out.kind == "http_error" && (status == 400 || status == 403) && out.channelRejected && !workBuddyRestriction(a.Realm, out) && written.status == 0 && len(usage) == 0 && r.Context().Err() == nil {
			if rescueFromCache {
				d.rescueCache().invalidate(ensureRescueKey())
				rescueFromCache = false
				rescueStage = 0
				if !applyRescueBody(baseRawBody) {
					break
				}
			} else if rescueStage < rescueMaxStage {
				rescueStage++
				staged, stageErr := applyRescueStageJSON(baseRawBody, rescueStage)
				if stageErr != nil || !applyRescueBody(staged) {
					break
				}
			} else {
				break
			}
			out = g.attempt(r.Context(), plan, emitFrame)
			attempted = out.kind != "invalid_plan"
			usage, status, final, contentType = out.Usage, out.status, out.Final, out.ContentType
		}
		if rescueAllowed && out.kind == "" && rescueStage > 0 && !rescueFromCache {
			d.rescueCache().remember(ensureRescueKey(), rescueStage, time.Now())
		}
		if chat && out.kind == "http_error" && status == 400 && out.errCode == 11133 && !paramInvalidRetried && written.status == 0 && len(usage) == 0 {
			paramInvalidRetried = true
			if paramInvalidRetryWait > 0 {
				timer := time.NewTimer(paramInvalidRetryWait)
				select {
				case <-timer.C:
				case <-r.Context().Done():
					timer.Stop()
				}
			}
			if r.Context().Err() == nil {
				out = g.attempt(r.Context(), plan, emitFrame)
				attempted = out.kind != "invalid_plan"
				usage, status, final, contentType = out.Usage, out.status, out.Final, out.ContentType
			}
		}
		if chat && workBuddyTrialNotActivated(a.Realm, out) && !trialActivatedUIDs[a.UID] && written.status == 0 && len(usage) == 0 && r.Context().Err() == nil {
			trialActivatedUIDs[a.UID] = true
			if g.activateIntlTrial(r.Context(), a.UID, a.Realm) && r.Context().Err() == nil {
				out = g.attempt(r.Context(), plan, emitFrame)
				attempted = out.kind != "invalid_plan"
				usage, status, final, contentType = out.Usage, out.status, out.Final, out.ContentType
			}
		}
		if out.kind == "" {
			if out.TruncatedToolCall != "" {
				truncatedToolCall = out.TruncatedToolCall
				outcome = "upstream_aborted"
				log.Printf("WARN: 工具调用被剪断（参数 JSON 不完整: %s, model=%s）", truncatedToolCall, model)
			}
			break
		}
		// End this request on 11140 (or text restriction markers). Default ON
		// to match Python's persistent ban + realm-wide wave protection.
		if out.kind == "http_error" && status == 403 && workBuddyRestriction(a.Realm, out) {
			hold := defaultRestrictionHold
			if p.RestrictionHoldSeconds != nil {
				hold = time.Duration(*p.RestrictionHoldSeconds) * time.Second
			}
			if d.noteRestrictionWave(a.Realm, a.UID, hold, time.Now()) {
				log.Printf("WARN: %s realm paused for %v after restriction wave", a.Realm, hold)
			}
			if g.panel != nil && goOption("DISABLE_ON_11140", true) {
				d.restrictAccount(a.UID, a.Realm)
				accountRestricted = true
			} else {
				d.pool.CooldownAccount(a.UID, 12*time.Hour)
				d.persistCooldown()
			}
			errKind = out.kind
			outcome = "failed"
			break
		}
		if chat && !provider && out.kind == "http_error" && status == 429 && out.errCode == 14018 {
			resetAt := nextCSTReset(time.Now())
			d.pool.CooldownAccount(a.UID, max(time.Minute, time.Until(resetAt)))
			d.persistCooldown()
		}
		// A chat 401 can mean an upstream-revoked access token whose local exp is
		// still weeks away. Kick a bounded background credential refresh in
		// managed mode while keeping this request's retry/rotation unchanged.
		// Match retryPreEmit's exact status==401 condition: upstream 401 can be
		// classified as http_error or unexpected_status depending on transport.
		if chat && status == 401 && r.Context().Err() == nil {
			g.scheduleRefreshAfter401(a.UID, a.Realm)
		}
		retry5xx := p.RetryTransient && out.safeRetry && chat && out.kind == "http_error" && (status == 500 || status == 502 || status == 503 || status == 504) && len(input.Exclude) == 0
		retryPreEmit := chat && (status == 401 || out.kind == "dial_error" || out.kind == "header_timeout")
		if (status == 429 || retry5xx || retryPreEmit) && r.Context().Err() == nil && written.status == 0 && len(usage) == 0 && len(input.Exclude) < deepRetryCap(len(cfg.Accounts), status == 429 || retryPreEmit) && (len(cfg.Accounts) > 1 || candidateIndex+1 < len(candidates)) {
			input.Exclude = append(input.Exclude, a.UID)
			last = lease
			lease.Release(status)
			attempted = false
			d.persistCooldown()
			lease = nil
			continue
		}
		if chat && !provider && status == 429 && p.ModelFallback.Enabled && written.status == 0 && len(usage) == 0 && r.Context().Err() == nil {
			// Realm-first routing order: try the remaining exits with the current
			// model before hopping along the 6004 model chain. Mirrors Python
			// wb_realm_fallback._open_realm_first.
			if key, ok := dispatch.RouteKey(cfg, secret); p.realmFirst(func() string {
				if ok {
					return key.ID
				}
				return ""
			}()) && candidateIndex+1 < len(candidates) {
				candidateIndex++
				last = lease
				lease.Release(status)
				attempted = false
				d.persistCooldown()
				lease = nil
				continue
			}
			if fallbackModels == nil {
				triedModels[strings.ToLower(initialModel)] = true
				for _, cand := range resolveModelFallbackCandidates(p, a.Realm, initialModel, cfg.Accounts) {
					if dispatch.AllowsModelPattern(lease.Key.Models, cand) {
						fallbackModels = append(fallbackModels, cand)
					}
				}
			}
			for fallbackIdx < len(fallbackModels) && triedModels[fallbackModels[fallbackIdx]] {
				fallbackIdx++
			}
			if fallbackIdx < len(fallbackModels) {
				nextModel := fallbackModels[fallbackIdx]
				fallbackIdx++
				triedModels[nextModel] = true
				fallbackActive = true
				initialModel = nextModel
				model = nextModel
				candidateIndex = 0
				input.Exclude = nil
				last = lease
				lease.Release(status)
				attempted = false
				d.persistCooldown()
				lease = nil
				continue
			}
		}
		errKind = out.kind
		outcome = "failed"
		upstreamBadRequest = out.kind == "http_error" && status == 400
		if out.kind != "http_error" && out.kind != "unexpected_status" && out.kind != "invalid_plan" && out.kind != "dial_error" &&
			out.kind != "header_timeout" && out.kind != "transport_error" {
			if !hasTokenUsage(usage) && !(d.standalone && chat && (out.kind == "stream_error" || out.kind == "idle_timeout" || out.kind == "body_timeout")) {
				outcome = "unresolved"
			} else {
				outcome = "upstream_aborted"
			}
		}
		break
	}
	if clientAbortOverrides(outcome, usage, r.Context().Err() != nil) {
		// The client may close right after receiving the last byte while the
		// provider still runs a post-request credit sample on a background
		// context. A request that already completed with token usage must stay
		// completed, otherwise the dashboard drops its speed and credit as an
		// aborted row.
		outcome = "client_aborted"
		status = 499
	}
	if lease == nil {
		nativeError(streamWriter{w}, bucket, 503, written.status != 0, "upstream result unresolved")
		return
	}
	if outcome == "unresolved" {
		if p.StrictSettlement {
			d.blocked.Store(true)
			_ = d.store.Unresolved(rid)
			terminal = true
			nativeError(streamWriter{w}, bucket, 503, written.status != 0, "upstream result unresolved")
			return
		}
		_ = d.store.Review(rid)
		terminal = true
		nativeError(streamWriter{w}, bucket, 502, written.status != 0, "upstream interrupted; usage pending review")
		return
	}
	if videoRead && len(usage) == 0 {
		if err = d.store.CompleteRead(rid); err == nil {
			terminal = true
		}
		if written.status == 0 {
			nativeError(streamWriter{w}, bucket, status, false, "video request failed")
		}
		return
	}
	kind := routeName
	if chat {
		kind = "chat"
	} else if kind == "embeddings" {
		kind = "embedding"
	}
	row := deepRow(rid, lease, model, requested, kind, outcome, status, usage, start, first, streaming, len(input.Exclude) > 0, effort, providerDone)
	if p != nil && p.zone != nil {
		row["iso"] = time.UnixMilli(int64(row["at"].(float64) * 1000)).In(p.zone).Format("2006-01-02T15:04:05")
	}
	if chat {
		if unified := routeUnifiedName(p, requested, lease.Account.Realm, model); unified != "" {
			row["unified_name"] = unified
		}
	}
	failureMessage := "upstream request failed"
	if truncatedToolCall != "" && outcome == "upstream_aborted" {
		failureMessage = "工具调用被剪断（参数 JSON 不完整: " + truncatedToolCall + "）"
		row["truncated_tool_call"] = true
		row["message"] = failureMessage
	}
	if outcome == "upstream_aborted" && !hasTokenUsage(usage) {
		row["review_required"] = true
		if row["message"] == nil {
			failureMessage = "upstream interrupted; usage pending review"
			row["message"] = failureMessage
		}
	}
	if localMediaMessage != "" && outcome == "failed" {
		failureMessage = localMediaMessage
		row["message"] = failureMessage
	}
	if upstreamBadRequest && outcome == "failed" {
		failureMessage = "upstream rejected request (HTTP 400)"
		row["message"] = failureMessage
	}
	if accountRestricted && outcome == "failed" {
		failureMessage = "WorkBuddy account restricted (HTTP 403, code 11140). Account disabled. Do not retry."
		row["message"] = failureMessage
		row["error_code"] = "11140"
	} else if blocked && outcome == "failed" {
		failureMessage = errContentBlocked.Error()
		row["message"] = failureMessage
		row["error_code"] = "81011"
	} else if providerErr != nil && outcome == "failed" && localMediaMessage == "" {
		msg := providerErr.message
		if msg == "" {
			msg = "upstream request failed"
		}
		if providerErr.code != "" && !strings.Contains(msg, providerErr.code) {
			msg = "[" + providerErr.code + "] " + msg
		}
		failureMessage = msg
		row["message"] = msg
		if providerErr.code != "" {
			row["error_code"] = providerErr.code
		}
	} else if outcome == "failed" && (errKind == "header_timeout" || errKind == "transport_error") {
		failureMessage = "upstream " + strings.ReplaceAll(errKind, "_", " ")
		row["message"] = errKind
	}
	if err = d.store.Commit(rid, row); err != nil {
		if written.status == 0 || streaming {
			nativeError(streamWriter{w}, bucket, 503, written.status != 0, "settlement unavailable")
		}
		return
	}
	terminal = true
	lease.SettleCredits(mediaCredit(row["credit"]))
	if probe != nil {
		probe.id = rid
	}
	if routeName == "responses" && outcome == "completed" {
		if streaming {
			g.observeHistory(historySecret, body, final)
		} else {
			g.rememberHistory(historySecret, body, final)
		}
	}
	d.settled.Add(1)
	if outcome != "completed" && !(truncatedToolCall != "" && outcome == "upstream_aborted") {
		if outcome != "client_aborted" {
			nativeError(streamWriter{w}, bucket, status, written.status != 0, failureMessage)
		}
		return
	}
	if contentType != "" && written.status == 0 {
		w.Header().Set("Content-Type", contentType)
	}
	if len(final) > 0 {
		streamWriter{w}.Write(final)
	}
}

func removeSystem(body map[string]any) {
	delete(body, "instructions")
	delete(body, "system")
	// Responses embeds system/developer messages in input alongside tool
	// results and reasoning items. Keep non-message items and scalar input.
	for _, field := range []string{"messages", "input"} {
		list, ok := body[field].([]any)
		if !ok {
			continue
		}
		out := make([]any, 0, len(list))
		for _, v := range list {
			item := chatMap(v)
			role := chatString(item["role"])
			typ := chatString(item["type"])
			message := field == "messages" || typ == "" || typ == "message" || typ == "user"
			if !message || (role != "system" && role != "developer") {
				out = append(out, v)
			}
		}
		body[field] = out
	}
}

func clientAbortOverrides(outcome string, usage map[string]any, ctxErr bool) bool {
	return ctxErr && (outcome != "completed" || !hasTokenUsage(usage))
}

func hasTokenUsage(usage map[string]any) bool {
	if len(usage) == 0 {
		return false
	}
	for _, key := range []string{"prompt_tokens", "completion_tokens", "total_tokens"} {
		if v, ok := usage[key]; ok && v != nil {
			return true
		}
	}
	return false
}

func deepRow(id string, l *dispatch.Lease, model, requested, kind, outcome string, status int, usage map[string]any, start time.Time, first time.Duration, stream, retry bool, effort string, done ...time.Time) map[string]any {
	now := time.Now()
	measured := now
	if len(done) > 0 && !done[0].IsZero() {
		measured = done[0]
	}
	elapsed := measured.Sub(start)
	if elapsed < 0 {
		elapsed = 0
	}
	row := map[string]any{"at": float64(now.UnixMilli()) / 1000, "iso": now.Format("2006-01-02T15:04:05"), "request_id": id, "gateway_event_id": id + ":0", "key": l.Key.ID, "account": l.Account.UID, "realm": l.Account.Realm, "model": model, "kind": kind, "stream": stream, "outcome": outcome, "status": status, "auto_retry": retry, "elapsed_ms": elapsed.Milliseconds(), "engine": "go"}
	if outcome != "completed" {
		row["error"] = true
	}
	if requested != "" && requested != model {
		row["requested_model"] = requested
	}
	if effort != "" {
		row["reasoning_effort"] = effort
	}
	if first > 0 {
		row["ttft_ms"] = first.Milliseconds()
		row["gen_ms"] = elapsed.Milliseconds() - first.Milliseconds()
	}
	if !hasTokenUsage(usage) && (kind == "chat" || usage["credit"] == nil) {
		row["usage_missing"] = true
		row["credit"] = 0
	}
	switch {
	case l.Account.Realm == "codearts":
		row["cost_policy"] = "codearts:unpriced"
	case l.Account.Realm == "raccoon":
		row["cost_policy"] = "raccoon:unpriced"
	case kind == "embedding":
		row["cost_policy"] = "embedding"
	case kind == "tts" || kind == "asr":
		row["cost_policy"] = "audio"
	case kind == "image" || kind == "video":
		row["cost_policy"] = "media"
	}
	for _, key := range []string{"prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens", "credit"} {
		if n, ok := usage[key]; ok && n != nil {
			row[key] = n
		}
	}
	if source := strings.TrimSpace(chatString(usage["credit_source"])); source != "" {
		row["credit_source"] = source
	}
	for _, key := range []string{"prompt_tokens_details", "completion_tokens_details"} {
		if v := chatMap(usage[key])["reasoning_tokens"]; v != nil {
			row["reasoning_tokens"] = v
		}
	}
	if hasTokenUsage(usage) {
		cached := chatCachedTokens(usage)
		row["cached_tokens"] = cached
		if prompt := chatNumber(usage["prompt_tokens"]); prompt > 0 {
			row["cache_hit_pct"] = math.Round(cached*100.0/prompt*10) / 10
		}
		if genMs, ok := row["gen_ms"].(int64); ok && genMs > 0 {
			if comp := chatNumber(usage["completion_tokens"]); comp > 0 {
				row["tokens_per_sec"] = math.Round(comp/(float64(genMs)/1000.0)*100) / 100
			}
		}
	}
	return row
}

func admissionRejectMessage(code int, err error) string {
	if err == nil {
		return "admission denied"
	}
	if code == 401 || err.Error() == "invalid api key" {
		return "invalid api key"
	}
	switch err.Error() {
	case "model not permitted":
		return "model not permitted for this api key"
	case "daily token quota exhausted":
		return "daily token quota exhausted"
	case "daily credit quota exhausted":
		return "daily credit quota exhausted"
	case "no eligible account":
		return "no eligible account for requested model"
	case "dispatch wait timed out":
		return "dispatch wait timed out"
	default:
		return "admission denied"
	}
}

func resolveModelFallbackCandidates(p *deepPolicy, realm, model string, accounts []dispatch.Account) []string {
	if p == nil || !p.ModelFallback.Enabled {
		return nil
	}
	low := strings.ToLower(strings.TrimSpace(model))
	var out []string
	seen := map[string]bool{low: true}
	add := func(m string) {
		lm := strings.ToLower(strings.TrimSpace(m))
		if lm == "" || seen[lm] || len(out) >= 3 {
			return
		}
		seen[lm] = true
		out = append(out, lm)
	}
	for _, cand := range p.ModelFallback.Chains[low] {
		add(cand)
	}
	if p.ModelFallback.AutoChain && len(out) < 3 {
		for _, fm := range p.FreeModelsByRealm[realm] {
			add(fm)
		}
		for _, a := range accounts {
			if a.Realm != realm {
				continue
			}
			for _, m := range a.Models {
				add(m)
			}
		}
	}
	return out
}
