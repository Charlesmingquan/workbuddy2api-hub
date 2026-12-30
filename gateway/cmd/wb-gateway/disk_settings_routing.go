package main

import (
	"encoding/json"
	"slices"
	"strings"
	"unicode/utf8"
)

type modelFallbackConfig struct {
	Enabled   bool                `json:"enabled"`
	Chains    map[string][]string `json:"chains"`
	AutoChain bool                `json:"auto_chain"`
}

type routingPolicy struct {
	UnifiedModelsEnabled   bool                         `json:"unified_models_enabled"`
	UnifiedModels          map[string]map[string]string `json:"unified_models"`
	AutoRoute              bool                         `json:"auto_route_enabled"`
	RealmPriority          []string                     `json:"realm_priority"`
	RealmFallbackChain     string                       `json:"realm_fallback_chain"`
	RealmFallbackEnabled   bool                         `json:"realm_fallback_enabled"`
	RealmFallbackKeyRealm  string                       `json:"realm_fallback_key_realm"`
	RemainingPriority      bool                         `json:"remaining_priority_enabled"`
	ExpiringTodayFirst     bool                         `json:"expiring_today_first"`
	AffinityStableKey      *bool                        `json:"affinity_stable_key_enabled,omitempty"`
	RestrictionHoldSeconds *int                         `json:"restriction_hold_seconds,omitempty"`
	ModelFallback          modelFallbackConfig          `json:"model_fallback,omitempty"`
	RoutingOrder           []string                     `json:"-"`
	RoutingKeyOrders       map[string][]string          `json:"-"`
}

// DefaultRoutingOrder mirrors backend/wb_routing_order.py. The locked stages
// are fixed; only model_fallback and realm_fallback may swap places.
var defaultRoutingOrder = []string{
	"alias", "unified", "hard_gate", "pinned", "restriction", "credit", "account",
	"model_fallback", "realm_fallback",
}

func normalizeRoutingOrder(raw []string) ([]string, bool) {
	if len(raw) == 0 {
		return append([]string(nil), defaultRoutingOrder...), true
	}
	if len(raw) != len(defaultRoutingOrder) {
		return append([]string(nil), defaultRoutingOrder...), false
	}
	seen := map[string]bool{}
	out := make([]string, 0, len(raw))
	for _, item := range raw {
		item = strings.ToLower(strings.TrimSpace(item))
		if item == "" || seen[item] {
			return append([]string(nil), defaultRoutingOrder...), false
		}
		seen[item] = true
		out = append(out, item)
	}
	for _, item := range defaultRoutingOrder {
		if !seen[item] {
			return append([]string(nil), defaultRoutingOrder...), false
		}
	}
	for i, locked := range defaultRoutingOrder[:7] {
		if out[i] != locked {
			return append([]string(nil), defaultRoutingOrder...), false
		}
	}
	return out, true
}

// realmFirst reports whether cross-realm fallback should run before the model
// fallback chain for this API key (per-key override wins over the global order).
func (q routingPolicy) realmFirst(keyID string) bool {
	order := q.RoutingOrder
	if keyID != "" && len(q.RoutingKeyOrders[keyID]) > 0 {
		order = q.RoutingKeyOrders[keyID]
	}
	realmIdx, modelIdx := -1, -1
	for i, stage := range order {
		switch stage {
		case "realm_fallback":
			realmIdx = i
		case "model_fallback":
			modelIdx = i
		}
	}
	return realmIdx >= 0 && modelIdx >= 0 && realmIdx < modelIdx
}

func diskRouting(m diskFields, p *deepPolicy) bool {
	var q routingPolicy
	if !m.read("unified_models_enabled", &q.UnifiedModelsEnabled) ||
		!m.read("auto_route_enabled", &q.AutoRoute) ||
		!m.read("realm_fallback_enabled", &q.RealmFallbackEnabled) ||
		!m.read("realm_fallback_chain", &q.RealmFallbackChain) ||
		!m.read("realm_fallback_key_realm", &q.RealmFallbackKeyRealm) ||
		!m.read("remaining_priority_enabled", &q.RemainingPriority) ||
		!m.read("expiring_today_first", &q.ExpiringTodayFirst) {
		return false
	}
	if !m.read("realm_priority", &q.RealmPriority) {
		var order string
		if !m.read("realm_priority", &order) {
			return false
		}
		q.RealmPriority = strings.FieldsFunc(order, func(r rune) bool { return strings.ContainsRune(",>， ", r) })
	}
	for i, r := range q.RealmPriority {
		q.RealmPriority[i] = routeLower(r)
		if !diskRealm(q.RealmPriority[i]) {
			return false
		}
	}
	if q.UnifiedModelsEnabled {
		var raw map[string]json.RawMessage
		if !m.read("unified_models", &raw) || len(raw) > 200 {
			return false
		}
		q.UnifiedModels = make(map[string]map[string]string)
		for name, data := range raw {
			name = strings.ToLower(strings.TrimSpace(name))
			var row map[string]json.RawMessage
			if name == "" || utf8.RuneCountInString(name) > 200 || json.Unmarshal(data, &row) != nil {
				continue
			}
			clean := map[string]string{}
			for r, b := range row {
				var target string
				r = routeLower(r)
				if !diskRealm(r) || json.Unmarshal(b, &target) != nil {
					continue
				}
				target = strings.TrimSpace(target)
				if target != "" && utf8.RuneCountInString(target) <= 200 {
					clean[r] = target
				}
			}
			if len(clean) > 0 {
				q.UnifiedModels[name] = clean
			}
		}
	}
	var stableKey bool
	if _, has := m["affinity_stable_key_enabled"]; has && m.read("affinity_stable_key_enabled", &stableKey) {
		q.AffinityStableKey = &stableKey
	}
	var holdSec int
	if _, has := m["restriction_hold_seconds"]; has && m.read("restriction_hold_seconds", &holdSec) && holdSec >= 0 && holdSec <= 86400 {
		q.RestrictionHoldSeconds = &holdSec
	}
	var mfRaw struct {
		Enabled   bool                `json:"enabled"`
		Chains    map[string][]string `json:"chains"`
		AutoChain bool                `json:"auto_chain"`
	}
	if _, has := m["model_fallback"]; has && m.read("model_fallback", &mfRaw) {
		q.ModelFallback.Enabled = mfRaw.Enabled
		q.ModelFallback.AutoChain = mfRaw.AutoChain
		if len(mfRaw.Chains) > 0 {
			q.ModelFallback.Chains = make(map[string][]string, len(mfRaw.Chains))
			for k, vals := range mfRaw.Chains {
				lk := strings.ToLower(strings.TrimSpace(k))
				if lk == "" {
					continue
				}
				var cleaned []string
				for _, v := range vals {
					lv := strings.ToLower(strings.TrimSpace(v))
					if lv != "" && lv != lk && !slices.Contains(cleaned, lv) {
						cleaned = append(cleaned, lv)
					}
				}
				if len(cleaned) > 0 {
					q.ModelFallback.Chains[lk] = cleaned
				}
			}
		}
	}
	q.RoutingOrder = append([]string(nil), defaultRoutingOrder...)
	q.RoutingKeyOrders = map[string][]string{}
	if _, has := m["routing"]; has {
		var rr struct {
			Order     []string            `json:"order"`
			KeyOrders map[string][]string `json:"key_orders"`
		}
		if m.read("routing", &rr) {
			q.RoutingOrder, _ = normalizeRoutingOrder(rr.Order)
			if len(rr.KeyOrders) > 256 {
				rr.KeyOrders = nil
			}
			for keyID, order := range rr.KeyOrders {
				keyID = strings.TrimSpace(keyID)
				if keyID == "" {
					continue
				}
				clean, ok := normalizeRoutingOrder(order)
				if ok && len(order) > 0 {
					q.RoutingKeyOrders[keyID] = clean
				}
			}
		}
	}
	p.routingPolicy = q
	diskSchedule(m, p)
	p.KeyFallback = nil
	if slices.Contains([]string{"preference", "prefer", "1", "true"}, routeLower(q.RealmFallbackKeyRealm)) {
		p.KeyFallback = q.fallbacks()
	}
	return true
}

func (q routingPolicy) fallbacks() map[string][]string {
	result := map[string][]string{}
	if utf8.RuneCountInString(q.RealmFallbackChain) <= 200 {
		for _, edge := range strings.Split(strings.ReplaceAll(q.RealmFallbackChain, "，", ","), ",") {
			a, b, _ := strings.Cut(edge, ">")
			a, b = routeLower(a), routeLower(b)
			if a != b && diskRealm(a) && diskRealm(b) && !slices.Contains(result[a], b) {
				result[a] = append(result[a], b)
			}
		}
	}
	if q.RealmFallbackEnabled && len(result["intl"]) == 0 {
		result["intl"] = append(result["intl"], "cn")
	}
	return result
}
