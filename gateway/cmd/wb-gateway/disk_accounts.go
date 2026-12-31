package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"path/filepath"
	"slices"
	"strings"
	"time"
	"unicode/utf8"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

type diskAccountOptions struct {
	Guards creditScopes `json:"credit_guard"`
	Slots  []struct {
		ID, URL string
		Enabled *bool
	} `json:"proxy_slots"`
	Separate bool `json:"pool_separation_enabled"`
	Compat   bool `json:"desktop_chat_compat"`
	Identity struct {
		Private string `json:"private_data"`
	}
	IdentityVersions   map[string]string        `json:"identity_versions"`
	Upstream           diskUpstreamDeviceConfig `json:"upstream"`
	AccountsDir        string                   `json:"-"`
	Limits             map[string]map[string]*float64
	Reserve            float64 `json:"reserve_credits"`
	ExpiringTodayFirst bool    `json:"expiring_today_first"`
}
type diskAccountDetails struct {
	Domain, Product, PoolScope, EnterpriseID, DeviceToken   string
	Device                                                  string `json:"device_token"`
	RefreshToken, Source                                    string
	APIKey, AuthFailed401                                   bool
	RefreshRevoked                                          bool
	RefreshExpiresAt                                        json.RawMessage
	Priority                                                int
	WarmupUntil                                             float64 `json:"warmupUntil"`
	Models, AllowedModels                                   []string
	Credits                                                 json.RawMessage
	ReserveCreditsOverride                                  *float64
	DailyTokenLimit, DailyCreditLimit, ModelDailyTokenLimit float64
	ModelCooldowns                                          map[string]float64
}

func diskAccounts(dir string, settings []byte, p *deepPolicy) error {
	invalid := errors.New("invalid local account configuration")
	if p == nil || !filepath.IsAbs(dir) || !localDirectory(dir) {
		return invalid
	}
	settings = bytes.TrimPrefix(settings, []byte{0xef, 0xbb, 0xbf})
	var opts *diskAccountOptions
	if !utf8.Valid(settings) || !unambiguousJSON(settings) || json.Unmarshal(settings, &opts) != nil || opts == nil {
		return invalid
	}
	if !opts.Guards.valid() {
		return invalid
	}
	p.Guards = opts.Guards
	free := map[string][]string{}
	freeByRealm := map[string][]string{}
	freeSet := map[string]bool{}
	for _, realm := range []string{"cn", "intl"} {
		models := creditFreeModels(dir, realm)
		if len(models) > 0 {
			slices.Sort(models)
			freeByRealm[realm] = models
			for _, m := range models {
				if lm := strings.ToLower(strings.TrimSpace(m)); lm != "" {
					freeSet[lm] = true
				}
			}
		}
		if opts.Guards.resolve(realm) != nil {
			free[realm] = models
		}
	}
	if len(freeByRealm) > 0 {
		p.FreeModelsByRealm = freeByRealm
		allFree := make([]string, 0, len(freeSet))
		for m := range freeSet {
			allFree = append(allFree, m)
		}
		slices.Sort(allFree)
		p.FreeModels = allFree
	} else {
		p.FreeModelsByRealm = nil
		p.FreeModels = nil
	}
	switch opts.Identity.Private {
	case "":
		opts.Identity.Private = "true"
	case "auto", "true", "false":
	default:
		return invalid
	}
	slots := map[string]string{}
	for i, slot := range opts.Slots {
		id := strings.TrimSpace(slot.ID)
		if id == "" {
			id = fmt.Sprintf("slot-%d", i+1)
		}
		if _, dup := slots[id]; dup {
			return invalid
		}
		slots[id] = ""
		if slot.Enabled == nil || *slot.Enabled {
			slots[id] = strings.TrimSpace(slot.URL)
		}
	}
	docs := readCredentials(dir, "")
	if docs == nil {
		return invalid
	}
	ids := make([]string, 0, len(docs))
	for id := range docs {
		ids = append(ids, id)
	}
	slices.Sort(ids)
	p.AccountsDir = dir
	opts.AccountsDir = dir
	p.AccountDeviceTokens = make(map[string]string)
	p.Accounts = nil
	p.RouteModels = make(map[string]map[string][]string)
	p.Profiles = make(map[string]string)
	p.Renew = make(map[string]int64)
	p.Headers = make(map[string]map[string]string)
	p.EmbeddingRealms = nil
	if p.IntlModels == nil {
		p.IntlModels = map[string]string{}
	}
	chatModels := map[string][]string{
		"cn":   diskRealmChatModels(dir, "cn"),
		"intl": diskRealmChatModels(dir, "intl"),
	}
	const flash = "deepseek-v4.1-flash"
	switch strings.ToLower(strings.TrimSpace(os.Getenv("WB_INTL_MODEL_ALIAS"))) {
	case "1", "true", "yes", "on", "force":
		p.IntlModels[flash] = flash + "-sg"
	case "0", "no", "off", "false":
		delete(p.IntlModels, flash)
	default:
		if slices.Contains(chatModels["intl"], flash) {
			delete(p.IntlModels, flash)
		} else if _, ok := p.IntlModels[flash]; !ok {
			p.IntlModels[flash] = flash + "-sg"
		}
	}
	now := time.Now().Unix()
	for _, uid := range ids {
		doc := docs[uid]
		if doc.file.path == "" || doc.AccessToken == "" || doc.Enabled != nil && !*doc.Enabled {
			continue
		}
		raw, ok := localRead(doc.file.path)
		if !ok || sha256.Sum256(raw) != doc.file.sum {
			return invalid
		}
		var info diskAccountDetails
		if json.Unmarshal(raw, &info) != nil || !diskKnownAccess(raw) {
			continue
		}
		proxy := strings.TrimSpace(doc.Proxy)
		if doc.ProxySlot != "" {
			proxy = slots[strings.TrimSpace(doc.ProxySlot)]
			if proxy == "" {
				continue
			}
		}
		if proxy != "" {
			if doc.ProxySlot != "" && !strings.Contains(proxy, "://") {
				proxy = "http://" + proxy
			}
			proxy = diskResolveProxyTemplate(proxy, uid)
			u, e := url.Parse(proxy)
			if _, valid := withUpstreamProxy(context.Background(), proxy); !valid || e != nil || u.Port() == "0" || u.RawQuery != "" || u.Fragment != "" || u.Path != "" && u.Path != "/" {
				continue
			}
		}
		realm, base, h, profile, ok := diskIdentity(doc, info, opts)
		if !ok {
			continue
		}
		acctDevTok := strings.TrimSpace(info.DeviceToken)
		if acctDevTok == "" {
			acctDevTok = strings.TrimSpace(info.Device)
		}
		if acctDevTok != "" {
			p.AccountDeviceTokens[uid] = acctDevTok
		}
		// Renewal is independent of admission, including cold starts where
		// every usable OAuth account has already expired.
		refreshExpired := false
		if rexp := localEpoch(info.RefreshExpiresAt); rexp > 0 && rexp <= time.Now().Unix() {
			refreshExpired = true
		}
		if !staticKey(doc.AccessToken) && !info.APIKey && info.Source != "api-key" && info.Source != "api_key" && strings.TrimSpace(info.RefreshToken) != "" && !info.RefreshRevoked && !refreshExpired && !doc.AccountBanned && !doc.Capped {
			exp := localEpoch(doc.ExpiresAt)
			if _, jwtExp := tokenClaims(doc.AccessToken); jwtExp != 0 && (exp == 0 || jwtExp < exp) {
				exp = jwtExp
			}
			if exp > 0 {
				p.Renew[uid] = exp
			}
		}
		if info.AuthFailed401 || !opts.permits(info, realm) {
			continue
		}
		a := dispatch.Account{UID: uid, Realm: realm, PoolScope: diskMediaScope(info.PoolScope), Enabled: true, URL: base + "/v2/chat/completions", Proxy: proxy, Headers: h, Priority: info.Priority, WarmupUntil: int64(info.WarmupUntil), Weight: max(1, min(100, doc.Weight))}
		a.Guard = opts.accountGuard(info, realm, free[realm])
		if len(info.Credits) > 0 {
			rem := diskMediaNumber(info.Credits)
			var upd float64
			var cobj struct {
				Remain, Updated json.RawMessage
				At              json.RawMessage `json:"updated_at"`
			}
			if json.Unmarshal(info.Credits, &cobj) == nil {
				rem = diskMediaNumber(cobj.Remain)
				stamp := cobj.At
				if len(stamp) == 0 {
					stamp = cobj.Updated
				}
				if at := diskMediaNumber(stamp); at != nil && *at > 0 {
					upd = *at
				}
			}
			if rem != nil && *rem >= 0 {
				a.CachedRemain = rem
				if upd > 1e11 {
					upd /= 1000
				}
				a.CachedUpdated = upd
			}
		}
		stamp, ok := doc.bind(localSource(p, a), a, p, now)
		if !ok {
			continue
		}
		a.Expires = stamp.until
		denied := make(map[string]bool, len(stamp.denied))
		for m, blocked := range stamp.denied {
			if blocked {
				denied[strings.ToLower(strings.TrimSpace(m))] = true
			}
		}
		for m, until := range info.ModelCooldowns {
			if until > float64(now) {
				denied[strings.ToLower(strings.TrimSpace(m))] = true
			}
		}
		if realm == "intl" {
			for src, target := range p.IntlModels {
				if denied[strings.ToLower(strings.TrimSpace(target))] {
					denied[strings.ToLower(strings.TrimSpace(src))] = true
				}
			}
		}
		a.AllowUnlistedChat = true
		if len(denied) > 0 {
			a.DeniedModels = denied
		}
		a.AllowedModels = diskAccountModelAllowlist(info.Models, info.AllowedModels)
		for _, model := range chatModels[realm] {
			target := model
			if realm == "intl" && p.IntlModels[model] != "" {
				target = p.IntlModels[model]
			}
			if stamp.denied[model] || stamp.denied[target] || info.ModelCooldowns[model] > float64(now) || info.ModelCooldowns[target] > float64(now) {
				continue
			}
			if !diskAllowsModel(info.Models, model) || !diskAllowsModel(info.AllowedModels, model) {
				continue
			}
			a.Models = append(a.Models, model)
		}
		if len(a.Models) == 0 {
			continue
		}
		p.Accounts = append(p.Accounts, a)
		p.RouteModels[uid] = map[string][]string{"chat": a.Models}
		if profile != "" {
			p.Profiles[uid] = profile
		}
	}
	return nil
}

func diskAllowsModel(list []string, model string) bool {
	if len(list) == 0 {
		return true
	}
	for _, name := range list {
		if strings.EqualFold(strings.TrimSpace(name), model) {
			return true
		}
	}
	return false
}

func diskAccountModelAllowlist(models, allowed []string) []string {
	clean := func(list []string) []string {
		var out []string
		for _, item := range list {
			if name := strings.TrimSpace(item); name != "" {
				out = append(out, name)
			}
		}
		return out
	}
	m := clean(models)
	a := clean(allowed)
	if len(m) == 0 {
		return a
	}
	if len(a) == 0 {
		return m
	}
	var out []string
	for _, item := range m {
		if diskAllowsModel(a, item) {
			out = append(out, item)
		}
	}
	return out
}

func (o *diskAccountOptions) permits(info diskAccountDetails, realm string) bool {
	switch strings.ToLower(strings.TrimSpace(info.PoolScope)) {
	case "", "text", "chat", "llm", "txt", "文本", "对话":
	case "media", "image", "video", "img", "媒体", "图片", "视频":
		if o.Separate {
			return false
		}
	default:
		return false
	}
	// SQLite enforces global and realm daily guards. Account-file overrides
	// are not supported by that path, so they must not grant access.
	if info.DailyTokenLimit != 0 || info.DailyCreditLimit != 0 || info.ModelDailyTokenLimit != 0 {
		return false
	}

	reserve := o.reserve(info, realm)
	if reserve < 0 {
		return false
	}
	if reserve == 0 || o.Guards.resolve(realm) != nil {
		return true
	}
	var balance *float64
	if json.Unmarshal(info.Credits, &balance) != nil {
		var obj struct{ Remain *float64 }
		if json.Unmarshal(info.Credits, &obj) != nil {
			return false
		}
		balance = obj.Remain
	}
	if reserve > 0 && balance != nil && *balance > reserve {
		return true
	}
	if o.ExpiringTodayFirst && balance != nil && *balance > 0 {
		sched := creditSchedule(info.Credits, time.Now(), 0, 0, false)
		if sched.TodayUntil > time.Now().Unix() {
			return true
		}
	}
	return false
}

// Do not interpret an unknown permission vocabulary as a public account.
// Non-policy metadata (nickname, timestamps, etc.) remains forward compatible.
func diskKnownAccess(raw []byte) bool {
	var fields map[string]json.RawMessage
	if json.Unmarshal(raw, &fields) != nil {
		return false
	}
	for name, value := range fields {
		switch name {
		case "enabled", "accountBanned", "tokenExpired", "refreshRevoked", "disabledModels", "modelCaps", "modelCooldowns", "models", "allowedModels", "poolScope", "proxySlot", "proxy", "restrictedUntil", "cooldownUntil", "dailyTokenLimit", "dailyCreditLimit", "modelDailyTokenLimit":
			if string(value) == "null" {
				return false
			}
		case "reserveCreditsOverride":
		default:
			n := strings.ToLower(strings.ReplaceAll(name, "_", ""))
			if strings.HasPrefix(n, "allowed") || strings.HasPrefix(n, "denied") || strings.HasPrefix(n, "permission") || strings.HasSuffix(n, "limit") || strings.HasSuffix(n, "allowlist") || strings.HasSuffix(n, "denylist") {
				return false
			}
			switch n {
			case "disabled", "disabledmodels", "accountbanned", "tokenexpired", "enabled", "refreshrevoked", "modelcaps", "modelcooldowns", "poolscope", "proxyslot", "restricteduntil", "cooldownuntil", "reservecreditsoverride", "banned", "authfailed", "blocked", "scope", "scopes", "models":
				return false
			}
		}
	}
	return true
}
