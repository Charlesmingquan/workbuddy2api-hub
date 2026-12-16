package main

import (
	"bytes"
	"crypto/rand"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"math"
	"net"
	"net/http"
	"os"
	"path"
	"strings"
	"sync"
	"sync/atomic"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
	"workbuddy2api-hub/wb-gateway/internal/ledger"
)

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
	local                                  *autonomy

	Profiles        map[string]string              `json:"profiles"`
	IntlModels      map[string]string              `json:"intl_models"`
	RouteModels     map[string]map[string][]string `json:"route_models"`
	EmbeddingRealms map[string]string              `json:"embedding_realms"`
	dispatch.Config
	Default       string                       `json:"default_realm"`
	Aliases       map[string]string            `json:"aliases"`
	Prompt        string                       `json:"prompt"`
	MaxPayloadMB  int                          `json:"max_payload_mb,omitempty"`
	ReplacePrompt bool                         `json:"replace_prompt"`
	Features      map[string]bool              `json:"features"`
	Settings      string                       `json:"settings"`
	Digest        string                       `json:"digest"`
	ValidUntil    int64                        `json:"valid_until"`
	Deny          []string                     `json:"deny"`
	Since         int64                        `json:"since"`
	Headers       map[string]map[string]string `json:"media_headers"`
	Upstream      deepUpstreamTimeouts         `json:"upstream,omitempty"`
}
type deepEngine struct {
	renewMu      sync.Mutex
	renewAfter   map[string]int64
	resident     bool
	cooldownMu   sync.Mutex
	lastCooldown []byte

	videos     deepVideoStore
	store      *ledger.Store
	pool       *dispatch.Pool
	policy     atomic.Pointer[deepPolicy]
	blocked    atomic.Bool
	active     atomic.Int64
	settled    atomic.Int64
	standalone bool
}

func openDeep(file, epoch string) (*deepEngine, error) {
	db, err := ledger.Open(file, epoch)
	if err != nil {
		return nil, errors.New("cannot open exclusive Go ledger")
	}
	d := &deepEngine{store: db, pool: dispatch.New()}
	states, err := db.States("cooldown")
	if err == nil && states["pool"] != nil {
		err = d.pool.RestoreCooldown(states["pool"])
	}
	if err == nil {
		err = restoreDeepVideo(d)
	}
	if err != nil {
		db.Close()
		return nil, errors.New("cannot load durable gateway state")
	}
	d.lastCooldown = states["pool"]
	return d, nil
}
func (d *deepEngine) persistCooldown() {
	d.cooldownMu.Lock()
	defer d.cooldownMu.Unlock()
	data := d.pool.SnapshotCooldown()
	if bytes.Equal(d.lastCooldown, data) {
		return
	}
	if err := d.store.PutState("cooldown", "pool", data); err != nil {
		d.blocked.Store(true)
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
	if !p.current() || (!d.standalone && (p.Settings == "" || p.ValidUntil == 0)) {
		return false
	}
	for _, s := range p.Deny {
		_, _, e := net.ParseCIDR(s)
		if e != nil && net.ParseIP(s) == nil {
			return false
		}
	}
	if d.resident && p.AccountsDir != "" && p.local == nil {
		p.local = newAutonomy(p.AccountsDir)
		p.local.capture(p)
		if !p.current() {
			return false
		}
	}
	if !p.Guards.valid() || d.loadCreditSpend(p) != nil {
		return false
	}
	if d.pool == nil {
		// Policy-only engines have no waiters.
		d.policy.Store(p)
	} else {
		d.pool.Publish(func() { d.policy.Store(p) })
	}
	return true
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
	for _, s := range p.Deny {
		_, block, e := net.ParseCIDR(s)
		if e == nil && block.Contains(ip) || ip.Equal(net.ParseIP(s)) {
			return true
		}
	}
	return false
}
func deepSecret(r *http.Request) string {
	value := ""
	for _, name := range []string{"Authorization", "X-Api-Key", "X-Goog-Api-Key"} {
		if len(r.Header.Values(name)) > 1 {
			return ""
		}
		v := r.Header.Get(name)
		if v == "" {
			continue
		}
		if name == "Authorization" {
			parts := strings.Fields(v)
			if len(parts) != 2 || !strings.EqualFold(parts[0], "Bearer") {
				return ""
			}
			v = parts[1]
		}
		if value != "" && value != v {
			return ""
		}
		value = v
	}
	if v, ok := r.URL.Query()["key"]; ok {
		if len(v) != 1 || value != "" && value != v[0] {
			return ""
		}
		value = v[0]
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
				q := c.URL.Query()
				q.Del("key")
				c.URL.RawQuery = q.Encode()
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
		if clean == "/v1/models" || clean == "/models" {
			if (d.resident || d.standalone) && r.Method == "GET" {
				d.catalog(w, r)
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
	if !valid || d.blocked.Load() {
		reject(503, "Go policy or ledger unavailable")
		return
	}
	if p.denied(r.RemoteAddr) {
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
	videoRead := routeName == "video" && strings.HasPrefix(strings.TrimPrefix(r.URL.Path, "/v1"), "/videos/")
	owner, _ := r.Context().Value(pinnedAccount{}).(string)
	if videoRead {
		owner, model = deepMediaVideoTarget(d, r)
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
	candidateIndex := 0
	var candidates []string
	initialModel := model
	initialAlias := p.Aliases[strings.ToLower(requested)]
	load := func() (dispatch.Config, dispatch.Input, error) {
		latest := d.policy.Load()
		if latest != p {
			// Rebuild all admission checks when settings change while waiting. Never
			// reinterpret an already parsed model as a different alias or route.
			if !latest.current() {
				return dispatch.Config{}, dispatch.Input{}, dispatch.ErrPolicyUpdating
			}
			if latest.denied(r.RemoteAddr) || d.blocked.Load() ||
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
		realm := r.Header.Get("X-Realm")
		if realm == "" {
			realm = r.URL.Query().Get("realm")
		}
		if chat {
			candidates = routeCandidates(p, cfg, secret, requested, realm)
			if candidateIndex >= len(candidates) {
				return dispatch.Config{}, dispatch.Input{}, dispatch.ErrPolicyUpdating
			}
			realm = candidates[candidateIndex]
			model = routeModel(p, requested, realm)
		} else if realm == "" {
			realm = p.Default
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
				}
				a.Models = byRoute[key]
				if len(a.Models) == 0 {
					continue
				}
			} else if !chat && (a.Realm == "codearts" || a.Realm == "raccoon") {
				continue
			}
			cfg.Accounts = append(cfg.Accounts, a)
		}
		if p.local != nil {
			cfg = p.local.filter(p, cfg)
			cfg.Accounts, err = d.dailyAllowed(p, cfg.Accounts, model)
			if err != nil {
				return dispatch.Config{}, dispatch.Input{}, errors.New("daily usage unavailable")
			}
		}
		if model == "" {
			model = routeName
		}
		input = dispatch.Input{Exclude: input.Exclude, Secret: secret, Model: model, Realm: realm, Session: requestSession(r, body)}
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
	var localMediaMessage string
	started := false
	terminal := false
	d.active.Add(1)
	defer d.active.Add(-1)
	defer func() {
		if started && !terminal {
			d.blocked.Store(true)
			d.store.Unresolved(rid)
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
	var first time.Duration
	var providerErr *providerHTTPError
	outcome := "completed"
	streaming, _ := body["stream"].(bool)
	for {
		var code int
		lease, code, err = d.pool.AcquireLive(r.Context(), load, quota)
		if err != nil {
			if code == 503 && (!started || (status == 429 || status >= 500)) && candidateIndex+1 < len(candidates) && r.Context().Err() == nil && p.current() && !d.blocked.Load() {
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
			var coolErr *dispatch.CooldownError
			if errors.As(err, &coolErr) {
				waitSec := max(1, int(math.Ceil(coolErr.RetryAfter.Seconds())))
				reject(429, fmt.Sprintf("all candidate accounts are cooling down (retry after %ds)", waitSec))
				return
			}
			reject(code, "admission denied")
			return
		}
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
			plan.Upstream.URL = a.URL
			plan.Upstream.Proxy = a.Proxy
			plan.Upstream.AccountUID = a.UID
			plan.Upstream.HeaderMS = p.Upstream.headerMS()
			plan.Upstream.IdleMS = p.Upstream.idleMS(model, plan.Effort)
			plan.Upstream.BodyMS = p.Upstream.bodyMS(model, plan.Effort)
			if err = prepareDeepWire(&plan, a.Headers, p.Profiles[a.UID], wireModel); err != nil {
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
		if !allowed || r.Context().Err() != nil || d.blocked.Load() {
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
			if k.DailyCredit > 0 {
				hold = max(0., min(0.01, k.DailyCredit-remainingCredit))
			}
			day := p.dayStart(time.Now())
			if e := d.store.BeginReserved(rid, k.ID, day, k.DailyTokens, k.DailyCredit, estimate, hold); e != nil {
				if errors.Is(e, ledger.ErrQuota) {
					status = 403
					reject(403, "quota reserved or exhausted")
					return
				}
				reject(503, "ledger unavailable")
				return
			}
			started = true
			g.hit("native", bucket)
		}
		attempted = true
		// Keep the last attempted plan if acquiring a retry lease fails.
		effort = plan.Effort
		if provider || !chat {
			if !chat && routeName != "embeddings" {
				if h := p.Headers[a.UID]; len(h) > 0 && (routeName == "image" || routeName == "video") {
					a.Headers = h
				}
			}
			if provider {
				usage, status, err = g.deepProvider(&written, r, a, routeName, body, model)
				blocked = errors.Is(err, errContentBlocked)
				var httpErr *providerHTTPError
				if errors.As(err, &httpErr) {
					providerErr = httpErr
				}
				var window contextWindowError
				if errors.As(err, &window) {
					localMediaMessage = window.Error()
					attempted = false
				}
			} else {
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
				if provider && !blocked && (status == 429 || retry5xx) && written.status == 0 && len(usage) == 0 && len(input.Exclude) < 2 && (len(cfg.Accounts) > 1 || candidateIndex+1 < len(candidates)) {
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
			break
		}
		sw := streamWriter{&written}
		out := g.attempt(r.Context(), plan, func(frame []byte) error {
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
		})
		attempted = out.kind != "invalid_plan"
		usage, status, final, contentType = out.Usage, out.status, out.Final, out.ContentType
		if out.kind == "" {
			break
		}
		retry5xx := p.RetryTransient && out.safeRetry && chat && out.kind == "http_error" && (status == 500 || status == 502 || status == 503 || status == 504) && len(input.Exclude) == 0
		if (status == 429 || retry5xx) && written.status == 0 && len(usage) == 0 && len(input.Exclude) < 2 && (len(cfg.Accounts) > 1 || candidateIndex+1 < len(candidates)) {
			input.Exclude = append(input.Exclude, a.UID)
			last = lease
			lease.Release(status)
			attempted = false
			d.persistCooldown()
			lease = nil
			continue
		}
		errKind = out.kind
		outcome = "failed"
		upstreamBadRequest = out.kind == "http_error" && status == 400
		if out.kind != "http_error" && out.kind != "invalid_plan" && out.kind != "dial_error" &&
			out.kind != "header_timeout" && out.kind != "transport_error" {
			if len(usage) == 0 && !(d.standalone && chat && (out.kind == "stream_error" || out.kind == "idle_timeout" || out.kind == "body_timeout")) {
				outcome = "unresolved"
			} else {
				outcome = "upstream_aborted"
			}
		}
		break
	}
	if r.Context().Err() != nil {
		outcome = "client_aborted"
		status = 499
	}
	if lease == nil || outcome == "unresolved" {
		nativeError(streamWriter{w}, bucket, 503, written.status != 0, "upstream result unresolved")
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
	row := deepRow(rid, lease, model, requested, kind, outcome, status, usage, start, first, streaming, len(input.Exclude) > 0, effort)
	failureMessage := "upstream request failed"
	if outcome == "upstream_aborted" && len(usage) == 0 {
		failureMessage = "upstream interrupted; usage pending review"
		row["review_required"] = true
		row["message"] = failureMessage
	}
	if localMediaMessage != "" && outcome == "failed" {
		failureMessage = localMediaMessage
		row["message"] = failureMessage
	}
	if upstreamBadRequest && outcome == "failed" {
		failureMessage = "upstream rejected request (HTTP 400)"
		row["message"] = failureMessage
	}
	if blocked && outcome == "failed" {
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
	if outcome != "completed" {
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

func deepRow(id string, l *dispatch.Lease, model, requested, kind, outcome string, status int, usage map[string]any, start time.Time, first time.Duration, stream, retry bool, effort string) map[string]any {
	now := time.Now()
	row := map[string]any{"at": float64(now.UnixMilli()) / 1000, "iso": now.Format("2006-01-02T15:04:05"), "request_id": id, "gateway_event_id": id + ":0", "key": l.Key.ID, "account": l.Account.UID, "realm": l.Account.Realm, "model": model, "kind": kind, "stream": stream, "outcome": outcome, "status": status, "auto_retry": retry, "elapsed_ms": now.Sub(start).Milliseconds(), "engine": "go"}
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
		row["gen_ms"] = now.Sub(start).Milliseconds() - first.Milliseconds()
	}
	if len(usage) == 0 {
		row["usage_missing"] = true
		row["credit"] = 0
	}
	for _, key := range []string{"prompt_tokens", "completion_tokens", "total_tokens", "reasoning_tokens", "credit"} {
		if n, ok := usage[key]; ok && n != nil {
			row[key] = n
		}
	}
	for _, key := range []string{"prompt_tokens_details", "completion_tokens_details"} {
		if v := chatMap(usage[key])["reasoning_tokens"]; v != nil {
			row["reasoning_tokens"] = v
		}
	}
	if len(usage) > 0 {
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
