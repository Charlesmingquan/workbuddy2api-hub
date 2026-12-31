package main

import (
	"context"
	"encoding/base64"
	"encoding/json"
	"errors"
	"io"
	"net"
	"net/http"
	"net/url"
	"os"
	"regexp"
	"strconv"
	"strings"
	"time"
	"unicode/utf8"
)

func refreshProxyContext(ctx context.Context, raw string) (context.Context, error) {
	if raw == "" {
		return context.WithValue(ctx, proxyContextKey{}, (*url.URL)(nil)), nil
	}
	// Require a canonical slot/legacy proxy URL. In particular, never allow an
	// invalid proxy to silently become a direct connection.
	u, err := url.Parse(raw)
	if err != nil || u.Hostname() == "" || u.RawQuery != "" || u.ForceQuery || u.Fragment != "" ||
		u.Path != "" && u.Path != "/" || strings.ContainsAny(raw, "#\r\n\t ") || strings.HasSuffix(u.Host, ":") {
		return nil, errRefreshProxy
	}
	if strings.Contains(u.Hostname(), ":") && net.ParseIP(u.Hostname()) == nil {
		return nil, errRefreshProxy
	}
	if port := u.Port(); port != "" {
		n, e := strconv.ParseUint(port, 10, 16)
		if e != nil || n == 0 {
			return nil, errRefreshProxy
		}
	} else if u.Scheme == "socks5" || u.Scheme == "socks5h" {
		return nil, errRefreshProxy
	}
	proxy, ok := withUpstreamProxy(ctx, raw)
	if !ok {
		return nil, errRefreshProxy
	}
	return proxy, nil
}

type refreshJWTClaims struct {
	Sub, Iss   string
	Exp        json.RawMessage
	Enterprise string `json:"enterprise_id"`
}

// Claims only constrain identity and expiry. TLS authenticates the issuing endpoint.
func refreshClaims(token string) (refreshJWTClaims, bool) {
	var claims refreshJWTClaims
	parts := strings.Split(token, ".")
	if len(parts) != 3 || parts[0] == "" || parts[2] == "" {
		return claims, false
	}
	raw, err := base64.RawURLEncoding.DecodeString(strings.TrimRight(parts[1], "="))
	if err != nil || !utf8.Valid(raw) || !unambiguousJSON(raw) || json.Unmarshal(raw, &claims) != nil {
		return refreshJWTClaims{}, false
	}
	return claims, true
}

// Only fixed diagnostics may cross the disk/panel boundary. Neither 12153
// nor invalid_grant alone establishes that the refresh token was revoked.
type refreshRevocation string

func (e refreshRevocation) Error() string { return string(e) }

var (
	revokedToken       = regexp.MustCompile(`(?i)\brefresh[ _]token[ _]revoked\b`)
	externalRevocation = regexp.MustCompile(`(?i)\bexternalRevocation\b(?:["']?\s*[:=]\s*["']?(false|0)\b)?`)
	refreshCode12153   = regexp.MustCompile(`\b12153\b`)
)

// Older lastAuthError entries may contain the original HTTP error. Apply
// the same field allowlist to those records and to new refresh failures.
func refreshRevocationReason(text string) string {
	text = strings.TrimSpace(text)
	lower := strings.ToLower(text)
	if strings.Contains(lower, "<html") || strings.HasPrefix(lower, "http ") &&
		!strings.HasPrefix(lower, "http 400") && !strings.HasPrefix(lower, "http 401") {
		return ""
	}
	if i := strings.IndexByte(text, '{'); i >= 0 {
		raw := []byte(text[i:])
		var body map[string]any
		if !unambiguousJSON(raw) || json.Unmarshal(raw, &body) != nil {
			return ""
		}
		var messages []string
		for _, fields := range []map[string]any{body, chatMap(body["error"]), chatMap(body["data"])} {
			if fields["code"] == float64(12153) || fields["code"] == "12153" {
				messages = append(messages, "12153")
			}
			if fields["externalRevocation"] == true {
				messages = append(messages, "externalRevocation")
			}
			for _, key := range []string{"msg", "message", "error", "error_description", "reason"} {
				if msg, ok := fields[key].(string); ok {
					messages = append(messages, msg)
				}
			}
		}
		text = strings.Join(messages, "\n")
	}
	token := revokedToken.MatchString(text)
	marker := externalRevocation.FindStringSubmatch(text)
	external := marker != nil && marker[1] == "" // Ignore externalRevocation=false in legacy messages.
	if !token && !external {
		return ""
	}
	var markers []string
	if refreshCode12153.MatchString(text) {
		markers = append(markers, "12153")
	}
	if strings.Contains(strings.ToLower(text), "invalid_grant") {
		markers = append(markers, "invalid_grant")
	}
	if token {
		markers = append(markers, "refresh token revoked")
	}
	if external {
		markers = append(markers, "externalRevocation")
	}
	return strings.Join(markers, " ")
}

type refreshExchangeResult struct {
	AccessToken, RefreshToken   string
	ExpiresAt, RefreshExpiresAt int64
}

// exchangeRefresh keeps the historical 3-value signature for existing tests.
func exchangeRefresh(parent context.Context, a refreshAccount, proxy string, tr http.RoundTripper) (string, string, int64, error) {
	res, err := exchangeRefreshFull(parent, a, proxy, tr)
	return res.AccessToken, res.RefreshToken, res.ExpiresAt, err
}

func exchangeRefreshFull(parent context.Context, a refreshAccount, proxy string, tr http.RoundTripper) (refreshExchangeResult, error) {
	ctx, cancel := context.WithTimeout(parent, 30*time.Second)
	defer cancel()
	if err := ctx.Err(); err != nil {
		return refreshExchangeResult{}, err
	}
	var err error
	// In explicit node mode route the refresh HTTPS exchange through the local
	// uTLS bridge (it handles upstream proxy chaining via X-WB-Upstream-Proxy),
	// so the wire ClientHello matches node fingerprint instead of Go's stdlib.
	useBridge := strings.EqualFold(strings.TrimSpace(os.Getenv("WB_TLS_FINGERPRINT")), "node")
	if !useBridge {
		ctx, err = refreshProxyContext(ctx, proxy)
		if err != nil {
			return refreshExchangeResult{}, err
		}
	}
	cnLinux := a.Realm == "cn" && strings.EqualFold(strings.TrimSpace(a.ClientPlatform), "linux") &&
		!strings.EqualFold(strings.TrimSpace(a.Product), "cli") && !strings.EqualFold(strings.TrimSpace(a.Product), "vscode")
	var base, domain, origin, ua, source, lang, clientVer, clientProduct string
	switch a.Realm {
	case "cn":
		base = "https://copilot.tencent.com"
		switch strings.TrimRight(strings.TrimSpace(os.Getenv("WB_CN_CHAT_UPSTREAM")), "/") {
		case "", base:
		case "https://www.workbuddy.cn":
			base = "https://www.workbuddy.cn"
		default:
			return refreshExchangeResult{}, errRefreshProxy
		}
		domain, origin, ua, source, lang, clientVer, clientProduct = "www.workbuddy.cn", "https://www.workbuddy.cn", "WorkBuddy/5.13.2", "plugin", "zh-CN", "5.13.2", "WorkBuddy"
		if strings.EqualFold(strings.TrimSpace(a.Product), "cli") {
			domain = "www.codebuddy.cn"
		}
		if cnLinux {
			base = "https://www.workbuddy.cn"
			domain = "www.workbuddy.cn"
			origin = "https://www.workbuddy.cn"
			clientVer = linuxClientVersionCN
			ua = "WorkBuddy/" + linuxClientVersionCN + " WorkBuddy/" + linuxClientVersionCN + " CLI/" + linuxCLIVersionCN
		}
	case "intl":
		base = "https://www.workbuddy.ai"
		domain, origin, ua, source, lang, clientVer, clientProduct = "www.workbuddy.ai", base, "WorkBuddy/5.13.4", "plugin", "en-US", "5.13.4", "workbuddy-ai"
	default:
		return refreshExchangeResult{}, errRefreshAccount
	}
	if a.Domain != "" && strings.ToLower(strings.TrimSpace(a.Domain)) != "copilot.tencent.com" {
		domain = a.Domain
	}
	if !refreshHeader(domain) || a.EnterpriseID != "" && !refreshHeader(a.EnterpriseID) {
		return refreshExchangeResult{}, errRefreshAccount
	}
	req, err := http.NewRequestWithContext(ctx, http.MethodPost, base+"/v2/plugin/auth/token/refresh", strings.NewReader("{}"))
	if err != nil {
		return refreshExchangeResult{}, errRefreshRemote
	}
	req.GetBody = nil
	req.Header.Set("Content-Type", "application/json")
	req.Header.Set("Accept", "application/json, text/plain, */*")
	req.Header.Set("X-Requested-With", "XMLHttpRequest")
	req.Header.Set("User-Agent", ua)
	req.Header.Set("X-Refresh-Token", a.RefreshToken)
	req.Header.Set("X-Auth-Refresh-Source", source)
	req.Header.Set("X-User-Id", a.UID)
	req.Header.Set("X-Domain", domain)
	platform := clientPlatform()
	if cnLinux {
		platform = "linux"
		req.Header.Set("X-Request-ID", newChatID("", 16))
	} else {
		req.Header.Set("Origin", origin)
		req.Header.Set("Referer", origin+"/")
		req.Header.Set("X-CodeBuddy-Request", "1")
		req.Header.Set("Accept-Language", lang)
		trace := newChatID("", 16)
		span := newChatID("", 8)
		req.Header.Set("X-Trace-ID", trace)
		req.Header.Set("traceparent", "00-"+trace+"-"+span+"-01")
		req.Header.Set("b3", trace+"-"+span+"-1")
		req.Header.Set("X-B3-TraceId", trace)
		req.Header.Set("X-B3-SpanId", span)
		req.Header.Set("X-B3-Sampled", "1")
	}
	req.Header.Set("X-Client-Version", clientVer)
	req.Header.Set("X-Client-Platform", platform)
	req.Header.Set("X-Client-Product", clientProduct)
	if a.EnterpriseID != "" {
		req.Header.Set("X-Enterprise-Id", a.EnterpriseID)
	}
	if !cnLinux {
		devTok := strings.TrimSpace(a.DeviceToken)
		if devTok == "" {
			devTok = strings.TrimSpace(a.Device)
		}
		if devTok != "" && refreshHeader(devTok) {
			req.Header.Set("X-Device-Token", devTok)
		}
	}
	// One exchange, no Client redirect policy, no retries on ambiguous failures.
	var resp *http.Response
	if useBridge {
		resp, err = roundTripRefreshBridge(ctx, req, proxy)
		if err != nil && errors.Is(err, errRefreshProxy) {
			return refreshExchangeResult{}, errRefreshProxy
		}
	} else {
		resp, err = tr.RoundTrip(req)
	}
	if err != nil {
		if ctx.Err() != nil {
			return refreshExchangeResult{}, ctx.Err()
		}
		return refreshExchangeResult{}, errRefreshRemote
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK && resp.StatusCode != http.StatusBadRequest && resp.StatusCode != http.StatusUnauthorized {
		return refreshExchangeResult{}, errRefreshRemote
	}
	const limit = 1 << 20
	raw, err := io.ReadAll(io.LimitReader(resp.Body, limit+1))
	if err != nil || len(raw) > limit || !utf8.Valid(raw) {
		return refreshExchangeResult{}, errRefreshRemote
	}
	if resp.StatusCode != http.StatusOK {
		if reason := refreshRevocationReason(string(raw)); reason != "" {
			return refreshExchangeResult{}, refreshRevocation("HTTP " + strconv.Itoa(resp.StatusCode) + ": " + reason)
		}
		return refreshExchangeResult{}, errRefreshRemote
	}
	var envelope struct{ Data json.RawMessage }
	if !unambiguousJSON(raw) || json.Unmarshal(raw, &envelope) != nil {
		return refreshExchangeResult{}, errRefreshRemote
	}
	type credentials struct {
		AccessToken, RefreshToken string
		Data                      json.RawMessage
		RefreshExpiresAt          json.RawMessage
	}
	var result credentials
	if json.Unmarshal(envelope.Data, &result) != nil {
		return refreshExchangeResult{}, errRefreshRemote
	}
	if len(result.Data) > 0 {
		nested := result.Data
		result = credentials{}
		if json.Unmarshal(nested, &result) != nil {
			return refreshExchangeResult{}, errRefreshRemote
		}
	}
	claims, ok := refreshClaims(result.AccessToken)
	sub, exp, enterprise := claims.Sub, localEpoch(claims.Exp), claims.Enterprise
	if hint := diskRealmHint(claims.Iss); hint != "" && hint != a.Realm {
		return refreshExchangeResult{}, errRefreshRemote
	}
	if !ok || !refreshHeader(result.AccessToken) || staticKey(result.AccessToken) || sub != "" && sub != a.UID ||
		enterprise != "" && a.EnterpriseID != "" && enterprise != a.EnterpriseID || exp <= time.Now().Unix() ||
		result.RefreshToken != "" && !refreshHeader(result.RefreshToken) {
		return refreshExchangeResult{}, errRefreshRemote
	}
	return refreshExchangeResult{
		AccessToken: result.AccessToken, RefreshToken: result.RefreshToken,
		ExpiresAt: exp, RefreshExpiresAt: localEpoch(result.RefreshExpiresAt),
	}, nil
}
