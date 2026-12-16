package main

import (
	"bytes"
	"encoding/json"
	"net/http/httptest"
	"os"
	"path/filepath"
	"reflect"
	"strings"
	"testing"
	"time"

	"workbuddy2api-hub/wb-gateway/internal/dispatch"
)

func TestPromptCacheRetentionHint(t *testing.T) {
	for route, raw := range map[string]string{
		"chat":      `{"messages":[{"role":"user","content":"hi"}],"store":false,"prompt_cache_retention":"24h"}`,
		"responses": `{"input":"hi","prompt_cache_retention":"in-memory"}`,
	} {
		_, out := protocolTestPlan(t, route, raw, "mock")
		if _, ok := out["prompt_cache_retention"]; ok {
			t.Fatal("cache hint reached upstream")
		}
		body := protocolTestBody(t, raw)
		body["prompt_cache_retention"] = 24
		if _, err := deepProtocol(route, body, "mock", ""); err == nil {
			t.Fatal("accepted numeric hint")
		}
	}
}

func TestChatStoreOptOut(t *testing.T) {
	_, out := protocolTestPlan(t, "chat", `{"messages":[{"role":"user","content":"hi"}],"store":false}`, "mock")
	if _, forwarded := out["store"]; forwarded {
		t.Fatal("store must not be forwarded")
	}
}

func TestDeepProtocolPreservesClientReasoningEffort(t *testing.T) {
	plan, out := protocolTestPlan(t, "chat",
		`{"messages":[{"role":"user","content":"hi"}],"reasoning_effort":"max"}`,
		"deepseek-v4.1-flash")
	if plan.Effort != "max" || out["reasoning_effort"] != "max" {
		t.Fatalf("effort=%q body=%v", plan.Effort, out["reasoning_effort"])
	}
}

func TestCustomPromptAcrossRoutes(t *testing.T) {
	for _, tc := range []struct{ route, raw string }{
		{"chat", `{"messages":[{"role":"system","content":"old"},{"role":"user","content":"hello"}]}`},
		{"messages", `{"system":"old","max_tokens":16,"messages":[{"role":"user","content":"hello"}]}`},
		{"responses", `{"instructions":"old","input":"hello"}`},
		{"responses", `{"instructions":"old","input":[{"role":"developer","content":"old"},{"type":"message","role":"system","content":"old"},{"role":"user","content":"hello"}]}`},
	} {
		t.Run(tc.route, func(t *testing.T) {
			body := protocolTestBody(t, tc.raw)
			removeSystem(body)
			plan, err := deepProtocol(tc.route, body, "model", "custom")
			if err != nil {
				t.Fatal(err)
			}
			wire := protocolTestBody(t, string(plan.Upstream.Body))
			got := chatList(wire["messages"])
			if len(got) != 2 || chatMap(got[0])["role"] != "system" || chatMap(got[0])["content"] != "custom" ||
				chatMap(got[1])["role"] != "user" || chatMap(got[1])["content"] != "hello" {
				t.Fatalf("unexpected messages: %v", got)
			}
		})
	}
}

func protocolTestBody(t *testing.T, raw string) protocolObject {
	t.Helper()
	var m protocolObject
	if err := json.Unmarshal([]byte(raw), &m); err != nil {
		t.Fatal(err)
	}
	return m
}

func protocolTestPlan(t *testing.T, route, raw, model string) (nativePlan, protocolObject) {
	t.Helper()
	source := protocolTestBody(t, raw)
	before, _ := json.Marshal(source)
	p, err := deepProtocol(route, source, model, "fixture")
	if err != nil {
		t.Fatal(err)
	}
	after, _ := json.Marshal(source)
	if !bytes.Equal(before, after) {
		t.Fatal("converter mutated client request")
	}
	if p.Decision != "native" || p.Model != model || p.BilledModel != model || p.RouteKind != route || p.Upstream.Encoding != "identity" || p.Upstream.URL != "" || len(p.Upstream.Headers) > 0 {
		t.Fatal("unexpected transport plan")
	}
	if !json.Valid(p.Upstream.Body) || bytes.HasSuffix(p.Upstream.Body, []byte("\n")) {
		t.Fatal("invalid wire JSON")
	}
	out := protocolTestBody(t, string(p.Upstream.Body))
	if out["model"] != model || out["stream"] != true || chatMap(out["stream_options"])["include_usage"] != true {
		t.Fatal(out)
	}
	return p, out
}

func TestDeepProtocolChat(t *testing.T) {
	p, out := protocolTestPlan(t, "chat", `{"model":"alias","messages":[{"role":"user","content":"你好 <&>"}],"max_completion_tokens":8,"temperature":0,"top_p":0.5,"stop":"end","context_length":4096,"stream_options":{"include_usage":false}}`, "gpt-6-astra")
	if p.EchoModel != "alias" || p.Stream || p.Effort != "high" || p.Plan["include_usage"] != false {
		t.Fatal("incorrect echo, effort or streaming")
	}
	if !bytes.Contains(p.Upstream.Body, []byte("你好 <&>")) {
		t.Fatal("wire text escaped")
	}
	expected := protocolTestBody(t, `{"model":"gpt-6-astra","messages":[{"role":"system","content":"fixture"},{"role":"user","content":"你好 <&>"}],"max_tokens":16,"temperature":0,"top_p":0.5,"stop":["end"],"context_length":4096,"stream":true,"stream_options":{"include_usage":true}}`)
	if !reflect.DeepEqual(out, expected) {
		t.Fatal(out)
	}
	_, out = protocolTestPlan(t, "chat", `{"messages":[{"role":"developer","content":"mine"},{"role":"user","content":"hi"}],"max_tokens":41,"max_completion_tokens":70,"thinking":{"type":"disabled"}}`, "deepseek-v4.1-flash")
	msgs := chatList(out["messages"])
	if len(msgs) != 2 || chatMap(msgs[0])["role"] != "system" || chatMap(msgs[0])["content"] != "mine" || out["max_tokens"] != float64(41) || out["reasoning_effort"] != nil {
		t.Fatal(out)
	}
}

func TestDeepProtocolClientHints(t *testing.T) {
	for _, tc := range []struct {
		name, route, raw string
	}{
		{"chat-store-false", "chat", `{"messages":[{"role":"user","content":"hi"}],"store":false}`},
		{"chat-store-true", "chat", `{"messages":[{"role":"user","content":"hi"}],"store":true}`},
		{"chat-store-null", "chat", `{"messages":[{"role":"user","content":"hi"}],"store":null}`},
		{"chat-retention-24h", "chat", `{"messages":[{"role":"user","content":"hi"}],"store":false,"prompt_cache_retention":"24h"}`},
		{"chat-retention-in-memory", "chat", `{"messages":[{"role":"user","content":"hi"}],"prompt_cache_retention":"in_memory"}`},
		{"chat-retention-null", "chat", `{"messages":[{"role":"user","content":"hi"}],"prompt_cache_retention":null}`},
		{"responses-store-and-retention", "responses", `{"input":"hi","store":false,"prompt_cache_retention":"24h"}`},
		{"responses-retention-null", "responses", `{"input":"hi","store":true,"prompt_cache_retention":null}`},
	} {
		t.Run(tc.name, func(t *testing.T) {
			_, out := protocolTestPlan(t, tc.route, tc.raw, "gpt-6-astra")
			for _, k := range []string{"store", "prompt_cache_retention"} {
				if _, exists := out[k]; exists {
					t.Fatalf("client-only field %q leaked upstream: %v", k, out)
				}
			}
		})
	}
}

func TestDeepProtocolResponsesReplay(t *testing.T) {
	p, out := protocolTestPlan(t, "responses", `{
 "model":"public","stream":true,"instructions":"client instruction","store":false,
 "reasoning":{"effort":"xhigh"},"max_output_tokens":500,"parallel_tool_calls":false,
 "text":{"format":{"type":"json_schema","name":"result","schema":{"type":"object"},"strict":true}},
 "input":[
 {"role":"user","content":[{"type":"input_text","text":"one"},{"type":"input_text","text":"two"}]},
 {"type":"reasoning","summary":[{"type":"summary_text","text":"think"}]},
 {"type":"message","role":"assistant","content":[{"type":"output_text","text":"checking"}]},
 {"type":"function_call","id":"fc_1","call_id":"a","name":"weather","arguments":"{}"},
 {"type":"custom_tool_call","id":"ctc_2","call_id":"b","name":"patch","input":"raw\n文本"},
 {"type":"function_call_output","call_id":"a","output":"sunny"},
 {"type":"custom_tool_call_output","call_id":"b","output":"ok"},
 {"type":"additional_tools","tools":[{"type":"custom","name":"patch","format":{"type":"grammar","definition":"root"}}]},
 {"role":"user","content":"continue"}],
 "tools":[{"type":"function","name":"weather","parameters":{"properties":{"n":{"type":"int","minimum":"1"}},"required":["n",null]}}],
 "tool_choice":{"type":"function","name":"weather"}}`, "deepseek-v4.1-flash")
	if p.EchoModel != "public" || !p.Stream || p.Effort != "high" || chatMap(p.Plan["custom_names"])["patch"] != true {
		t.Fatal("incorrect plan")
	}
	meta := chatMap(p.Plan["response_meta"])
	if meta["parallel_tool_calls"] != false || chatMap(meta["tool_choice"])["name"] != "weather" || len(chatList(meta["tools"])) != 2 {
		t.Fatal(meta)
	}
	if out["tool_choice"] != "weather" || out["max_tokens"] != float64(500) || chatMap(out["response_format"])["type"] != "json_schema" {
		t.Fatal(out)
	}
	msgs := chatList(out["messages"])
	if len(msgs) != 6 || chatMap(msgs[0])["content"] != "client instruction" || chatMap(msgs[1])["content"] != "one\ntwo" || chatMap(msgs[3])["tool_call_id"] != "a" || chatMap(msgs[4])["tool_call_id"] != "b" {
		t.Fatal(msgs)
	}
	a := chatMap(msgs[2])
	if a["content"] != "checking" || a["reasoning_content"] != "think" || a["reasoning"] != "think" {
		t.Fatal(a)
	}
	calls := chatList(a["tool_calls"])
	if len(calls) != 2 || chatMap(calls[0])["id"] != "a" || chatMap(calls[1])["id"] != "b" {
		t.Fatal(calls)
	}
	if protocolTestBody(t, chatString(chatMap(chatMap(calls[1])["function"])["arguments"]))["input"] != "raw\n文本" {
		t.Fatal(calls)
	}
	tools := chatList(out["tools"])
	schema := chatMap(chatMap(chatMap(tools[0])["function"])["parameters"])
	n := chatMap(chatMap(schema["properties"])["n"])
	if n["type"] != "integer" || n["minimum"] != float64(1) || len(chatList(schema["required"])) != 1 {
		t.Fatal(schema)
	}
	if !strings.Contains(chatString(chatMap(chatMap(tools[1])["function"])["description"]), "Grammar:\nroot") {
		t.Fatal(tools)
	}
}

func TestDeepProtocolMessagesBlocks(t *testing.T) {
	p, out := protocolTestPlan(t, "messages", `{
 "system":[{"type":"text","text":"first"},{"type":"text","text":"second"}],
 "messages":[{"role":"user","content":"check"},
 {"role":"assistant","content":[{"type":"thinking","thinking":"private","signature":"secret"},{"type":"tool_use","id":"t","name":"read","input":{"x":1}}]},
 {"role":"user","content":[{"type":"tool_result","tool_use_id":"t","is_error":true,"content":[{"type":"text","text":"look"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"YWJj"}}]},{"type":"text","text":"again"}]}],
 "thinking":{"type":"enabled","budget_tokens":32000},"max_tokens":2048,"metadata":{"user_id":"test-user"},
 "tools":[{"name":"read","input_schema":{"type":"object"}}],"tool_choice":{"type":"tool","name":"read","disable_parallel_tool_use":true},"stop_sequences":["","end"]}`, "deepseek-v4-pro")
	if bytes.Contains(p.Upstream.Body, []byte("private")) || bytes.Contains(p.Upstream.Body, []byte("secret")) {
		t.Fatal("unsigned thinking leaked")
	}
	if p.Effort != "xhigh" || out["user"] != "test-user" || out["tool_choice"] != "read" || out["parallel_tool_calls"] != false || len(chatList(out["stop"])) != 1 {
		t.Fatal(out)
	}
	msgs := chatList(out["messages"])
	if len(msgs) != 5 || chatMap(msgs[0])["content"] != "first\nsecond" || chatMap(msgs[2])["reasoning"] != " " || chatMap(msgs[4])["content"] != "again" {
		t.Fatal(msgs)
	}
	result := chatMap(msgs[3])
	parts := chatList(result["content"])
	if result["role"] != "tool" || result["tool_call_id"] != "t" || len(parts) != 3 || chatMap(parts[0])["text"] != "error:" || chatMap(chatMap(parts[2])["image_url"])["url"] != "data:image/png;base64,YWJj" {
		t.Fatal(result)
	}
}

func TestDeepProtocolMultimodal(t *testing.T) {
	for route, raw := range map[string]string{
		"chat":      `{"messages":[{"role":"user","content":[{"type":"text","text":"hi"},{"type":"image_url","image_url":{"url":"data:image/png;base64,YWJj"}}]}]}`,
		"responses": `{"input":[{"role":"user","content":[{"type":"input_text","text":"hi"},{"type":"input_image","image_url":"data:image/png;base64,YWJj"}]}]}`,
		"messages":  `{"messages":[{"role":"user","content":[{"type":"text","text":"hi"},{"type":"image","source":{"type":"base64","media_type":"image/png","data":"YWJj"}}]}]}`,
	} {
		t.Run(route, func(t *testing.T) {
			_, out := protocolTestPlan(t, route, raw, "deepseek-v4.1-flash")
			expected := protocolTestBody(t, `{"model":"deepseek-v4.1-flash","messages":[{"role":"system","content":"fixture"},{"role":"user","content":[{"type":"text","text":"hi"},{"type":"image_url","image_url":{"url":"data:image/png;base64,YWJj"}}]}],"max_tokens":128000,"thinking":{"type":"enabled"},"reasoning_effort":"high","stream":true,"stream_options":{"include_usage":true}}`)
			if !reflect.DeepEqual(out, expected) {
				t.Fatal(out)
			}
		})
	}
}

func TestDeepProtocolReject(t *testing.T) {
	for _, tc := range []struct{ route, raw string }{
		{"responses", `{"input":"x","text":{"format":{"type":"json_schema","schema":{"not":{"$ref":"https://invalid"}}}}}`},
		{"chat", `{"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"data:image/png;base64,!!!"}}]}]}`},
		{"other", `{}`}, {"chat", `{"messages":[]}`}, {"chat", `{"messages":[{"role":"user","content":"sensitive"}],"upstream":"http://invalid"}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"n":2}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"store":123}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"store":"false"}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"stream":"false"}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"max_tokens":-2}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"store":"false"}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"store":1}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"prompt_cache_retention":24}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"prompt_cache_retention":""}`},
		{"chat", `{"messages":[{"role":"user","content":"x"}],"prompt_cache_retention":" "}`},
		{"chat", `{"messages":[{"role":"user","content":[{"type":"image_url","image_url":{"url":"file:///x"}}]}]}`},
		{"responses", `{"input":"x","previous_response_id":"resp_1"}`},
		{"responses", `{"input":"x","tools":[{"type":"code_interpreter"}]}`},
		{"responses", `{"input":"x","client_metadata":"bad"}`},
		{"responses", `{"input":"x","client_metadata":123}`},
		{"responses", `{"input":"x","tools":[{"type":"web_search"}],"tool_choice":{"type":"web_search"}}`},
		{"responses", `{"input":"x","tools":[{"type":"namespace","name":"ns","tools":[]}]}`},
		{"responses", `{"input":[{"type":"compaction","encrypted_content":"sensitive"}]}`},
		{"responses", `{"input":"x","store":"true"}`},
		{"responses", `{"input":"x","prompt_cache_retention":24}`},
		{"responses", `{"input":"x","prompt_cache_retention":""}`},
		{"responses", `{"input":"x","prompt_cache_retention":" "}`},
		{"responses", `{"input":"x","tools":[{"type":"function","name":"x","parameters":{"$ref":"https://invalid"}}]}`},
		{"messages", `{"messages":[{"role":"user","content":[{"type":"document","source":{"type":"base64","data":"abc"}}]}]}`},
		{"messages", `{"messages":[{"role":"user","content":"x"}],"tools":[{"type":"web_search_20250305","name":"web_search"}]}`},
		{"messages", `{"messages":[{"role":"user","content":"x"}],"store":false}`},
		{"messages", `{"messages":[{"role":"user","content":"x"}],"prompt_cache_retention":"24h"}`},
	} {
		plan, err := deepProtocol(tc.route, protocolTestBody(t, tc.raw), "mock", "fixture")
		if err == nil || len(plan.Upstream.Body) > 0 || strings.Contains(err.Error(), "sensitive") {
			t.Errorf("failed to reject %s", tc.raw)
		}
	}
}

func TestDeepProtocolTranslation(t *testing.T) {
	const src = `data: {"choices":[{"index":0,"delta":{"role":"assistant","content":"hello"},"finish_reason":"stop"}]}

data: {"choices":[],"usage":{"prompt_tokens":3,"completion_tokens":2,"total_tokens":5}}

`
	for route, terminal := range map[string]string{"chat": "data: [DONE]", "responses": "event: response.completed", "messages": "event: message_stop"} {
		t.Run(route, func(t *testing.T) {
			for _, stream := range []string{"true", "false"} {
				input := `"messages":[{"role":"user","content":"hi"}]`
				if route == "responses" {
					input = `"input":"hi","parallel_tool_calls":false`
				}
				p, _ := protocolTestPlan(t, route, `{"model":"alias","stream":`+stream+`,`+input+`}`, "deepseek-v4-pro")
				var emitted bytes.Buffer
				emit := func(b []byte) error { _, err := emitted.Write(b); return err }
				res, err := translateNative(p, strings.NewReader(src+"data: [DONE]\n\n"), emit)
				if err != nil || res.Usage["total_tokens"] != float64(5) {
					t.Fatalf("usage=%v err=%v", res.Usage, err)
				}
				final := string(res.Final)
				if stream == "true" {
					if emitted.Len() == 0 || strings.Contains(emitted.String(), terminal) || !strings.Contains(final, terminal) {
						t.Fatalf("terminal %s", final)
					}
				} else {
					m := protocolTestBody(t, final)
					if emitted.Len() != 0 || m["model"] != "alias" || (route == "responses" && m["parallel_tool_calls"] != false) {
						t.Fatal(m)
					}
				}
				for _, s := range []string{`"model":"alias"`, "hello"} {
					if !strings.Contains(emitted.String()+final, s) {
						t.Fatalf("missing %s", s)
					}
				}
				bad, err := translateNative(p, strings.NewReader(src), emit)
				if err == nil || len(bad.Final) != 0 {
					t.Fatal("accepted truncated stream")
				}
			}
		})
	}
}

func TestDeepProtocolHistory(t *testing.T) {
	_, out := protocolTestPlan(t, "chat", `{"messages":[
 {"role":"user","content":"start"},
 {"role":"tool","tool_call_id":"b","content":"second"},
 {"role":"assistant","reasoning_content":"thought","tool_calls":[{"id":"a","type":"function","function":{"name":"read","arguments":"{}"}}]},
 {"role":"assistant","tool_calls":[{"id":"b","type":"function","function":{"name":"read","arguments":"{}"}},{"id":"missing","type":"function","function":{"name":"read","arguments":"{}"}}]},
 {"role":"tool","tool_call_id":"orphan","content":"discard"},
 {"role":"tool","tool_call_id":"a","content":"first"},
 {"role":"user","content":"next"}]}`, "kimi-k2.5")
	msgs := chatList(out["messages"])
	if len(msgs) != 6 || len(chatList(chatMap(msgs[2])["tool_calls"])) != 2 || chatMap(msgs[2])["reasoning"] != "thought" || chatMap(msgs[3])["tool_call_id"] != "b" || chatMap(msgs[4])["tool_call_id"] != "a" || chatMap(msgs[5])["content"] != "next" {
		t.Fatal(msgs)
	}
}

func TestDeepProtocolResponsesCodexCompat(t *testing.T) {
	p, out := protocolTestPlan(t, "responses", `{
		"model":"gpt-5",
		"input":[{"role":"user","content":[{"type":"input_text","text":"hello"}]}],
		"client_metadata":{"x-codex-turn-metadata":"{\"workspaces\":{}}"},
		"tools":[
			{"type":"function","name":"exec_command","description":"run","strict":false,"parameters":{"type":"object","properties":{}}},
			{"type":"namespace","name":"mcp__fs","description":"fs","tools":[{"type":"function","name":"read","description":"read","parameters":{"type":"object","properties":{}}}]},
			{"type":"web_search","external_web_access":true},
			{"type":"web_search_preview"}
		]
	}`, "mock")
	if out["client_metadata"] != nil {
		t.Fatalf("client_metadata leaked upstream: %v", out["client_metadata"])
	}
	tools := chatList(out["tools"])
	if len(tools) != 2 {
		t.Fatalf("expected 2 upstream function tools, got %d: %v", len(tools), tools)
	}
	metaTools := chatList(chatMap(p.Plan["response_meta"])["tools"])
	if len(metaTools) != 4 {
		t.Fatalf("expected 4 preserved raw tools in response_meta, got %d", len(metaTools))
	}
	_, onlySearchOut := protocolTestPlan(t, "responses", `{"input":"hi","tools":[{"type":"web_search"}]}`, "mock")
	if onlySearchOut["tools"] != nil {
		t.Fatalf("expected upstream tools to be omitted when only web_search passed, got %v", onlySearchOut["tools"])
	}
}

func TestReadCatalogMetadataAndReasoningEfforts(t *testing.T) {
	cat := t.TempDir()
	t.Setenv("WB_PROXY_CATALOG_DIR", cat)
	doc := map[string]any{
		"data": map[string]any{
			"models": []any{
				map[string]any{
					"id":                "deepseek-v4.1-flash",
					"name":              "DeepSeek-V4.1-Flash",
					"descriptionZh":     "中文说明",
					"descriptionEn":     "English description",
					"supportsImages":    true,
					"supportsToolCall":  true,
					"supportsReasoning": true,
					"reasoning": map[string]any{
						"supportedEfforts":   []any{"low", "high", "max"},
						"defaultEffort":      "high",
						"canDisableThinking": true,
					},
					"contextWindow": map[string]any{
						"defaultLength":    300000,
						"supportedLengths": []any{300000, 600000, 1000000},
					},
					"maxInputTokens":  1000000,
					"maxOutputTokens": 128000,
					"credits":         "x0.11",
					"vendor":          "f",
					"temperature":     1,
					"onlyReasoning":   true,
				},
			},
		},
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(cat, "product-config-cn.json"), raw, 0600); err != nil {
		t.Fatal(err)
	}
	meta, source := readCatalogMetadata(t.TempDir(), "cn")
	if source == nil || source["source"] != "cache" {
		t.Fatalf("source=%v", source)
	}
	if meta["deepseek-v4.1-flash"] == nil {
		t.Fatalf("metadata missing: %v", meta)
	}
	data := catalogModelEntries([]string{"deepseek-v4.1-flash", "flash-alias"},
		map[string]string{"flash-alias": "deepseek-v4.1-flash"}, meta)
	if len(data) != 2 {
		t.Fatalf("entries=%v", data)
	}
	entry := data[0]
	if entry["id"] != "deepseek-v4.1-flash" || entry["name"] != "DeepSeek-V4.1-Flash" ||
		entry["description_zh"] != "中文说明" || entry["description_en"] != "English description" {
		t.Fatalf("identity fields=%v", entry)
	}
	if !reflect.DeepEqual(entry["reasoning_efforts"], []string{"low", "high", "max"}) ||
		entry["reasoning_default_effort"] != "high" || entry["reasoning_can_disable"] != true ||
		entry["supports_reasoning"] != true || entry["always_reasoning"] != true {
		t.Fatalf("reasoning fields=%v", entry)
	}
	if entry["context_length"] != 1000000 || entry["max_output_tokens"] != 128000 {
		t.Fatalf("limits=%v", entry)
	}
	if entry["credits"] != "x0.11" || entry["supports_vision"] != true || entry["supports_tool_calls"] != true ||
		!reflect.DeepEqual(entry["context_windows"], []int{300000, 600000, 1000000}) {
		t.Fatalf("capabilities=%v", entry)
	}
	alias := data[1]
	if alias["id"] != "flash-alias" || alias["name"] != "flash-alias" ||
		!reflect.DeepEqual(alias["reasoning_efforts"], []string{"low", "high", "max"}) {
		t.Fatalf("alias=%v", alias)
	}
}

func TestCatalogModelEntryFallback(t *testing.T) {
	entry := catalogModelEntry("unknown", nil)
	if entry["id"] != "unknown" || entry["object"] != "model" || entry["owned_by"] != "workbuddy" {
		t.Fatalf("entry=%v", entry)
	}
	if _, ok := entry["reasoning_efforts"]; ok {
		t.Fatalf("unexpected reasoning_efforts: %v", entry)
	}
}

func TestCatalogModelEntryProtocolDefaults(t *testing.T) {
	entry := catalogModelEntry("deepseek-v4.1-flash", nil)
	if !reflect.DeepEqual(entry["reasoning_efforts"], []string{"low", "high", "max"}) ||
		entry["reasoning_default_effort"] != "high" ||
		entry["supports_reasoning"] != true ||
		entry["context_length"] != 1000000 ||
		entry["max_output_tokens"] != 128000 {
		t.Fatalf("fallback entry=%v", entry)
	}
}

func TestDeepRowRecordsReasoningEffort(t *testing.T) {
	lease := &dispatch.Lease{
		Key:     dispatch.Key{ID: "key"},
		Account: dispatch.Account{UID: "account", Realm: "cn"},
	}
	row := deepRow("req", lease, "model", "model", "chat", "completed", 200,
		map[string]any{"prompt_tokens": float64(1)}, time.Now(), 0, false, false, "max")
	if row["reasoning_effort"] != "max" {
		t.Fatalf("reasoning_effort=%v", row["reasoning_effort"])
	}
	row = deepRow("req", lease, "model", "model", "chat", "completed", 200,
		nil, time.Now(), 0, false, false, "")
	if _, ok := row["reasoning_effort"]; ok {
		t.Fatalf("empty effort recorded: %v", row["reasoning_effort"])
	}
}

func TestDeepRowDerivedRates(t *testing.T) {
	lease := &dispatch.Lease{
		Key:     dispatch.Key{ID: "key"},
		Account: dispatch.Account{UID: "account", Realm: "cn"},
	}
	start := time.Now().Add(-3 * time.Second)
	row := deepRow("req", lease, "model", "model", "chat", "completed", 200,
		map[string]any{
			"prompt_tokens":     float64(4719),
			"completion_tokens": float64(200),
			"prompt_tokens_details": map[string]any{
				"cached_tokens": float64(4480),
			},
			"completion_tokens_details": map[string]any{
				"cached_tokens": float64(0),
			},
		}, start, time.Second, true, false, "")
	if row["cache_hit_pct"] != 94.9 {
		t.Fatalf("cache_hit_pct=%v, want 94.9", row["cache_hit_pct"])
	}
	tps, ok := row["tokens_per_sec"].(float64)
	if !ok || tps <= 0 {
		t.Fatalf("tokens_per_sec=%v, want > 0", row["tokens_per_sec"])
	}
	// Non-streaming (first == 0): no gen_ms, so tokens_per_sec omitted, cache_hit_pct still recorded.
	nonStream := deepRow("req2", lease, "model", "model", "chat", "completed", 200,
		map[string]any{
			"prompt_tokens":     float64(1000),
			"completion_tokens": float64(50),
			"cached_tokens":     float64(500),
		}, start, 0, false, false, "")
	if nonStream["cache_hit_pct"] != 50.0 {
		t.Fatalf("non-stream cache_hit_pct=%v, want 50.0", nonStream["cache_hit_pct"])
	}
	if _, ok := nonStream["tokens_per_sec"]; ok {
		t.Fatalf("non-stream should not record tokens_per_sec: %v", nonStream["tokens_per_sec"])
	}
}

func TestCatalogAliasWithoutCache(t *testing.T) {
	entry := catalogModelEntries([]string{"alias"}, map[string]string{"alias": "deepseek-v4.1-flash"}, nil)[0]
	if entry["id"] != "alias" || entry["reasoning_default_effort"] != "high" || entry["max_output_tokens"] != 128000 {
		t.Fatalf("alias defaults=%v", entry)
	}
}

func TestMergedCatalogMetadataScope(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("WB_PROXY_CATALOG_DIR", dir)
	p := &deepPolicy{}
	p.Default = "cn"
	p.Keys = []dispatch.Key{{ID: "limited", Enabled: true, Secret: "test-merged", Accounts: []string{"intl"}}}
	for _, scope := range []string{"cn", "intl"} {
		p.Accounts = append(p.Accounts, dispatch.Account{UID: scope, Enabled: true, Realm: scope, Models: []string{"shared"}})
		raw := []byte(`{"models":[{"id":"shared","name":"` + scope + `"},{"id":"private"}]}`)
		if err := os.WriteFile(filepath.Join(dir, "product-config-"+scope+".json"), raw, 0600); err != nil {
			t.Fatal(err)
		}
	}
	d := &deepEngine{}
	d.policy.Store(p)
	r := httptest.NewRequest("GET", "http://example.org/v1/models?realm=all", nil)
	r.Header.Set("Authorization", "Bearer test-merged")
	w := httptest.NewRecorder()
	d.catalog(w, r)
	var got struct{ Data []map[string]any }
	if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &got) != nil || len(got.Data) != 1 || got.Data[0]["name"] != "intl" || got.Data[0]["realm"] != "intl" {
		t.Fatalf("wrong metadata or scope: %s", w.Body.String())
	}
}

func TestCatalogRealmAndVisibility(t *testing.T) {
	dir := t.TempDir()
	t.Setenv("WB_PROXY_CATALOG_DIR", dir)
	t.Setenv("WB_PANEL_LOOPBACK_OPEN", "1")
	for _, realm := range []string{"cn", "intl"} {
		raw := []byte(`{"models":[{"id":"deepseek-v4.1-flash","name":"` + realm + `","maxInputTokens":123456},{"id":"hidden"}]}`)
		if err := os.WriteFile(filepath.Join(dir, "product-config-"+realm+".json"), raw, 0600); err != nil {
			t.Fatal(err)
		}
	}
	p := &deepPolicy{}
	p.Keys = []dispatch.Key{{ID: "test", Enabled: true, Secret: "offline", Realm: "intl"}}
	for _, realm := range []string{"cn", "intl"} {
		p.Accounts = append(p.Accounts, dispatch.Account{UID: realm, Enabled: true, Realm: realm, Models: []string{"deepseek-v4.1-flash"}})
	}
	d := &deepEngine{}
	d.policy.Store(p)
	for _, tc := range []struct{ host, key, want string }{{"localhost", "", "cn"}, {"example.org", "offline", "intl"}, {"example.org", "", ""}} {
		r := httptest.NewRequest("GET", "http://"+tc.host+"/v1/models?realm=cn", nil)
		r.RemoteAddr = "127.0.0.1:1234"
		if tc.key != "" {
			r.Header.Set("Authorization", "Bearer "+tc.key)
		}
		w := httptest.NewRecorder()
		d.catalog(w, r)
		if tc.want == "" {
			if w.Code != 401 {
				t.Fatalf("unauthorized status=%d", w.Code)
			}
			continue
		}
		var got struct {
			Realm string
			Data  []map[string]any
		}
		if w.Code != 200 || json.Unmarshal(w.Body.Bytes(), &got) != nil || got.Realm != tc.want || len(got.Data) != 1 || got.Data[0]["name"] != tc.want || got.Data[0]["context_length"] != float64(123456) {
			t.Fatalf("want %s, got %d %s", tc.want, w.Code, w.Body.String())
		}
	}
}

func TestCatalogCachedReasoning(t *testing.T) {
	entry := catalogModelEntry("new-model", map[string]any{"reasoning": map[string]any{"effort": "medium", "canDisableThinking": false}})
	if entry["supports_reasoning"] != true || entry["reasoning_fixed_effort"] != "medium" || entry["reasoning_can_disable"] != false {
		t.Fatalf("fixed=%v", entry)
	}
	entry = catalogModelEntry("deepseek-v4.1-flash", map[string]any{"supportsReasoning": false})
	if entry["supports_reasoning"] != false || entry["reasoning_efforts"] != nil {
		t.Fatalf("disabled=%v", entry)
	}
}
