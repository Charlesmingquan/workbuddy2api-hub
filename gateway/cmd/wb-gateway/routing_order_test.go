package main

import (
	"testing"
)

func TestRoutingOrderRealmFirstAndKeyOverride(t *testing.T) {
	diskSettingsEnv(t)
	p := &deepPolicy{}
	raw := []byte(`{
		"api_keys":[{"id":"k1","key":"fixture"}],
		"default_realm":"intl",
		"realm_priority":["intl","cn"],
		"realm_fallback_enabled":true,
		"realm_fallback_chain":"intl>cn",
		"realm_fallback_key_realm":"preference",
		"model_fallback":{"enabled":true,"auto_chain":false,"chains":{}},
		"routing":{
			"order":["alias","unified","hard_gate","pinned","restriction","credit","account","realm_fallback","model_fallback"],
			"key_orders":{"k2":["alias","unified","hard_gate","pinned","restriction","credit","account","model_fallback","realm_fallback"]}
		}
	}`)
	if err := diskSettings(raw, p); err != nil {
		t.Fatal(err)
	}
	if !p.realmFirst("k1") {
		t.Fatal("global realm-first order not applied")
	}
	if p.realmFirst("k2") {
		t.Fatal("per-key model-first override should win")
	}
	if !p.realmFirst("") {
		t.Fatal("empty key should use global order")
	}
}

func TestRoutingOrderInvalidFallsBackToDefault(t *testing.T) {
	diskSettingsEnv(t)
	p := &deepPolicy{}
	raw := []byte(`{
		"api_keys":[{"id":"k1","key":"fixture"}],
		"default_realm":"intl",
		"realm_priority":["intl","cn"],
		"realm_fallback_enabled":true,
		"realm_fallback_chain":"intl>cn",
		"realm_fallback_key_realm":"preference",
		"routing":{"order":["alias","unified"]}
	}`)
	if err := diskSettings(raw, p); err != nil {
		t.Fatal(err)
	}
	if p.realmFirst("k1") {
		t.Fatal("invalid order must fall back to default model-first order")
	}
}
