package main

import (
	"encoding/json"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// readCatalogMetadata reads the cached WorkBuddy product-config for a realm.
// The Python panel uses the same file to build the rich /v1/models entries;
// the Go engine must return the same capability data or the panel's model
// catalog loses names, limits and reasoning controls whenever Go serves
// /v1/models.
func readCatalogMetadata(accountsDir, realm string) (map[string]map[string]any, map[string]any) {
	realm = strings.ToLower(strings.TrimSpace(realm))
	if realm == "raccoon" || realm == "codearts" {
		return readProviderCatalogMetadata(accountsDir, realm)
	}
	if realm != "cn" && realm != "intl" {
		return nil, nil
	}
	dir := diskMediaDir(accountsDir, "WB_PROXY_CATALOG_DIR", "catalog")
	name := "product-config-" + realm + ".json"
	raw, err := diskMediaFile(dir, name)
	if err != nil || len(raw) == 0 {
		return nil, nil
	}
	var doc struct {
		Data struct {
			Models []map[string]any `json:"models"`
		} `json:"data"`
		Models []map[string]any `json:"models"`
	}
	if json.Unmarshal(raw, &doc) != nil {
		return nil, nil
	}
	models := doc.Data.Models
	if models == nil {
		models = doc.Models
	}
	meta := make(map[string]map[string]any, len(models))
	for _, m := range models {
		id := strings.ToLower(strings.TrimSpace(chatString(m["id"])))
		if id != "" {
			meta[id] = m
		}
	}
	if len(meta) == 0 {
		return nil, nil
	}
	source := map[string]any{"source": "cache"}
	if info, err := os.Stat(filepath.Join(dir, name)); err == nil {
		stamp := float64(info.ModTime().Unix())
		source["fetched_at"] = stamp
		source["file_mtime"] = stamp
	}
	return meta, source
}

func readProviderCatalogMetadata(accountsDir, realm string) (map[string]map[string]any, map[string]any) {
	if strings.TrimSpace(accountsDir) == "" {
		return nil, nil
	}
	path := filepath.Join(accountsDir, realm, diskProviderCatalogFile)
	raw, ok := localRead(path)
	if !ok || len(raw) == 0 || len(raw) > 1<<20 {
		return nil, nil
	}
	var doc struct {
		Metadata map[string]map[string]any `json:"metadata"`
	}
	if json.Unmarshal(raw, &doc) != nil || len(doc.Metadata) == 0 {
		return nil, nil
	}
	meta := make(map[string]map[string]any, len(doc.Metadata))
	for k, v := range doc.Metadata {
		if id := strings.ToLower(strings.TrimSpace(k)); id != "" && v != nil {
			meta[id] = v
		}
	}
	if len(meta) == 0 {
		return nil, nil
	}
	source := map[string]any{"source": "cache"}
	if info, err := os.Stat(path); err == nil {
		stamp := float64(info.ModTime().Unix())
		source["fetched_at"] = stamp
		source["file_mtime"] = stamp
	}
	return meta, source
}

func catalogModelEntries(models []string, aliases map[string]string, meta map[string]map[string]any, realm string) []map[string]any {
	data := make([]map[string]any, 0, len(models))
	for _, id := range models {
		target := id
		if alias := aliases[id]; alias != "" {
			target = alias
		}
		item := catalogModelEntry(target, meta[strings.ToLower(target)], realm)
		if target != id {
			item["id"] = id
			item["name"] = id
		}
		data = append(data, item)
	}
	return data
}

func catalogModelEntry(id string, meta map[string]any, realm string) map[string]any {
	item := map[string]any{
		"id":       id,
		"object":   "model",
		"created":  time.Now().Unix(),
		"owned_by": "workbuddy",
	}
	// The cached product-config is written by the Python management worker
	// after startup; keep the protocol defaults available so the model
	// catalogue does not lose reasoning controls during that window.
	spec := protocolModelDefaults(strings.ToLower(id))
	ctx := catalogInt(meta["maxInputTokens"])
	if ctx <= 0 {
		ctx = catalogInt(chatMap(meta["contextWindow"])["defaultLength"])
	}
	if ctx <= 0 {
		ctx = knownContextWindows[strings.ToLower(id)]
	}
	if ctx == 0 {
		ctx = defaultContextWindow
	}
	item["context_length"] = ctx
	item["max_input_tokens"] = ctx
	item["maxInputTokens"] = ctx
	if spec.maxOutput > 0 {
		item["max_output_tokens"] = spec.maxOutput
		item["max_completion_tokens"] = spec.maxOutput
	}
	if spec.levels != "" {
		item["reasoning_efforts"] = strings.Fields(spec.levels)
	}
	if spec.pinned != "" {
		item["reasoning_fixed_effort"] = spec.pinned
	}
	if spec.level != "" {
		item["reasoning_default_effort"] = spec.level
	}
	if spec.levels != "" || spec.pinned != "" || spec.level != "" {
		item["supports_reasoning"] = true
		item["reasoning_can_disable"] = !spec.mandatory
		if spec.mandatory {
			item["always_reasoning"] = true
		}
	} else if len(meta) == 0 && strings.HasPrefix(strings.ToLower(id), "sn-deepseek-v4-1-flash") {
		item["supports_reasoning"] = true
		item["reasoning_efforts"] = []string{"low", "medium", "max"}
		item["reasoning_can_disable"] = true
	}
	if len(meta) == 0 {
		return item
	}
	if name := strings.TrimSpace(chatString(meta["name"])); name != "" {
		item["name"] = name
	}
	descEn := strings.TrimSpace(chatString(meta["descriptionEn"]))
	descZh := strings.TrimSpace(chatString(meta["descriptionZh"]))
	if descEn != "" {
		item["description"] = descEn
	} else if descZh != "" {
		item["description"] = descZh
	}
	if descZh != "" {
		item["description_zh"] = descZh
	}
	if descEn != "" {
		item["description_en"] = descEn
	}

	vision := catalogBool(meta["supportsImages"]) && !catalogBool(meta["disabledMultimodal"])
	// WorkBuddy issue #315: its glm-5.3-flash channel advertises images but does
	// not accept them. CodeArts serves the same ID with working vision, so the
	// override must stay scoped to WorkBuddy realms.
	switch strings.ToLower(strings.TrimSpace(realm)) {
	case "cn", "intl":
		if strings.EqualFold(id, "glm-5.3-flash") {
			vision = false
			item["vision_note"] = "上游宣告多模态但实际通道不支持读图，已修正为纯文本"
		}
	}
	tools := catalogBool(meta["supportsToolCall"])
	reasoning := chatMap(meta["reasoning"])
	thinks, declared := meta["supportsReasoning"].(bool)
	if !declared {
		thinks = catalogBool(item["supports_reasoning"]) || catalogBool(meta["onlyReasoning"]) ||
			len(catalogStrings(reasoning["supportedEfforts"])) > 0 ||
			chatString(reasoning["effort"]) != "" || chatString(reasoning["defaultEffort"]) != ""
	}
	inputs := []string{"text"}
	if vision {
		inputs = append(inputs, "image")
	}
	item["capabilities"] = map[string]any{
		"vision":     vision,
		"tool_calls": tools,
		"reasoning":  thinks,
	}
	item["supports_vision"] = vision
	item["supports_images"] = vision
	item["supports_tool_calls"] = tools
	item["supports_reasoning"] = thinks
	item["vision"] = vision
	item["multimodal"] = vision
	item["abilities"] = map[string]any{
		"vision":        vision,
		"functionCall":  tools,
		"function_call": tools,
		"reasoning":     thinks,
	}
	item["input_modalities"] = inputs
	item["output_modalities"] = []string{"text"}
	item["modalities"] = map[string]any{"input": inputs, "output": []string{"text"}}
	item["architecture"] = map[string]any{
		"input_modalities":  inputs,
		"output_modalities": []string{"text"},
		"modality":          strings.Join(inputs, "+") + "->text",
	}

	if out := catalogInt(meta["maxOutputTokens"]); out > 0 {
		item["max_output_tokens"] = out
		item["max_completion_tokens"] = out
		item["maxOutputTokens"] = out
	}
	if windows := catalogInts(chatList(chatMap(meta["contextWindow"])["supportedLengths"])); len(windows) > 0 {
		item["context_windows"] = windows
	}

	if !thinks {
		for _, key := range []string{"reasoning_efforts", "reasoning_fixed_effort", "reasoning_default_effort", "reasoning_can_disable", "always_reasoning"} {
			delete(item, key)
		}
	} else if reasoning != nil {
		if efforts := catalogStrings(reasoning["supportedEfforts"]); len(efforts) > 0 {
			item["reasoning_efforts"] = efforts
		}
		if effort := strings.TrimSpace(chatString(reasoning["effort"])); effort != "" {
			item["reasoning_fixed_effort"] = effort
		}
		if effort := strings.TrimSpace(chatString(reasoning["defaultEffort"])); effort != "" {
			item["reasoning_default_effort"] = effort
		}
		if value, ok := reasoning["canDisableThinking"]; ok && value != nil {
			item["reasoning_can_disable"] = catalogBool(value)
		}
	}
	if value, ok := meta["onlyReasoning"]; thinks && ok && value != nil {
		item["always_reasoning"] = catalogBool(value)
	}
	if credits, ok := meta["credits"]; ok && credits != nil {
		if s, isString := credits.(string); !isString || strings.TrimSpace(s) != "" {
			item["credits"] = credits
		}
	}
	if vendor := strings.TrimSpace(chatString(meta["vendor"])); vendor != "" {
		item["vendor"] = vendor
	}
	if value, ok := meta["temperature"]; ok && value != nil {
		item["temperature"] = value
	}
	if value, ok := meta["top_p"]; ok && value != nil {
		item["top_p"] = value
	} else if value, ok := meta["topP"]; ok && value != nil {
		item["top_p"] = value
	}
	if value, ok := meta["isDefault"]; ok && catalogBool(value) {
		item["is_default"] = true
	}
	var tags []string
	for _, tag := range catalogStrings(meta["tags"]) {
		if !strings.HasPrefix(tag, "badge:") {
			tags = append(tags, tag)
		}
	}
	if len(tags) > 0 {
		item["tags"] = tags
	}
	return item
}

func catalogBool(v any) bool {
	b, _ := v.(bool)
	return b
}

func catalogInt(v any) int {
	switch n := v.(type) {
	case float64:
		return int(n)
	case int:
		return n
	case int64:
		return int(n)
	case json.Number:
		i, _ := n.Int64()
		return int(i)
	case string:
		i, _ := strconv.Atoi(strings.TrimSpace(n))
		return i
	}
	return 0
}

func catalogInts(values []any) []int {
	out := make([]int, 0, len(values))
	for _, value := range values {
		if n := catalogInt(value); n > 0 {
			out = append(out, n)
		}
	}
	return out
}

func catalogStrings(v any) []string {
	switch values := v.(type) {
	case []string:
		return values
	case []any:
		out := make([]string, 0, len(values))
		for _, value := range values {
			if s := strings.TrimSpace(chatString(value)); s != "" {
				out = append(out, s)
			}
		}
		return out
	}
	return nil
}
