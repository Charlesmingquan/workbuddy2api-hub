package main

import (
	"bytes"
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"net/http"
	"os"
	"path/filepath"
	"strconv"
	"strings"
	"time"
)

// These errors can be logged by the scheduler. Never wrap an OS, proxy,
// JSON or HTTP error: it may include a credential, path, or response body.
var (
	errRefreshAccount = errors.New("refresh: ineligible account")
	errRefreshBusy    = errors.New("refresh: account locked")
	errRefreshChanged = errors.New("refresh: account or proxy changed")
	errRefreshProxy   = errors.New("refresh: unsupported network configuration")
	errRefreshRemote  = errors.New("refresh: upstream rejected or unavailable")
	errRefreshWrite   = errors.New("refresh: persistence failed")
	errRefreshNotDue  = errors.New("refresh: not due for keepalive")
)

type refreshAccount struct {
	UID, Realm, Domain, EnterpriseID, Source, Product string
	AccessToken, RefreshToken                         string
	DeviceToken                                       string
	Device                                            string `json:"device_token"`
	ClientPlatform                                    string `json:"-"`
	APIKey, AccountBanned, RefreshRevoked             bool
	Enabled                                           *bool
	ExpiresAt                                         json.RawMessage
	RefreshExpiresAt                                  json.RawMessage
	Proxy, ProxySlot                                  string
}

func refreshHeader(s string) bool {
	if len(s) == 0 || len(s) > diskDeviceTokenMaxBytes {
		return false
	}
	for i := 0; i < len(s); i++ {
		if s[i] < 33 || s[i] > 126 {
			return false
		}
	}
	return true
}

// A private transport avoids ambient proxies, redirects and pooled retries.
// Only the production entry point constructs it. Tests inject an in-memory
// RoundTripper, never an endpoint or a switch changing certificate checks.
func diskRefresh(ctx context.Context, dir, uid string) error {
	return diskRefreshForce(ctx, dir, uid, false)
}

func diskRefreshForce(ctx context.Context, dir, uid string, force bool) error {
	tr := newUpstreamTransport()
	tr.DisableKeepAlives = true
	tr.DisableCompression = true
	defer tr.CloseIdleConnections()
	return diskRefreshForceWith(ctx, dir, uid, tr, force)
}

// os.Stat on Windows may look up the file ID lazily by path, after a
// concurrent atomic replace. Stat a handle to capture its identity now.
func refreshIdentity(path string) (os.FileInfo, error) {
	f, err := os.Open(path)
	if err != nil {
		return nil, err
	}
	defer f.Close()
	return f.Stat()
}

func diskRefreshKeepalive(ctx context.Context, dir, uid string, leadSec, idleSec int64) error {
	tr := newUpstreamTransport()
	tr.DisableKeepAlives = true
	tr.DisableCompression = true
	defer tr.CloseIdleConnections()
	return diskRefreshKeepaliveWith(ctx, dir, uid, tr, leadSec, idleSec)
}

func diskRefreshWith(ctx context.Context, dir, uid string, tr http.RoundTripper) error {
	return diskRefreshForceWith(ctx, dir, uid, tr, false)
}

func diskRefreshForceWith(ctx context.Context, dir, uid string, tr http.RoundTripper, force bool) error {
	return diskRefreshOptionsWith(ctx, dir, uid, tr, refreshOptions{force: force})
}

func diskRefreshKeepaliveWith(ctx context.Context, dir, uid string, tr http.RoundTripper, leadSec, idleSec int64) error {
	return diskRefreshOptionsWith(ctx, dir, uid, tr, refreshOptions{keepalive: true, leadSec: leadSec, idleSec: idleSec})
}

type refreshOptions struct {
	force     bool
	keepalive bool
	leadSec   int64
	idleSec   int64
}

func diskRefreshOptionsWith(ctx context.Context, dir, uid string, tr http.RoundTripper, opts refreshOptions) error {
	force := opts.force
	if err := ctx.Err(); err != nil {
		return err
	}
	if !filepath.IsAbs(dir) || !localDirectory(dir) || !refreshHeader(uid) || len(uid) > 256 || strings.ContainsAny(uid, "/\\:") || uid == "." || uid == ".." {
		return errRefreshAccount
	}
	root, err := refreshIdentity(dir)
	if err != nil {
		return errRefreshAccount
	}
	// Reuse the gateway's nonblocking kernel lock. Keep the empty sidecar:
	// unlinking a locked inode would allow a second owner on Unix.
	digest := sha256.Sum256([]byte(uid))
	lockPath := filepath.Join(dir, ".wb-refresh-"+hex.EncodeToString(digest[:])+".lock")
	release, err := openDiskGatewayLock(lockPath)
	if err != nil {
		return errRefreshBusy
	}
	defer release()
	// Match the policy reader, including imported filenames and duplicate UIDs.
	id := readCredentials(dir, "")[uid]
	if id.file.path == "" || id.Capped || id.explicitlyRevoked() || !restoreClear(dir) {
		return errRefreshAccount
	}
	original, err := refreshIdentity(id.file.path)
	if err != nil || !original.Mode().IsRegular() {
		return errRefreshAccount
	}
	raw, ok := localRead(id.file.path)
	if !ok || sha256.Sum256(raw) != id.file.sum {
		return errRefreshChanged
	}
	var a refreshAccount
	var doc map[string]json.RawMessage
	if json.Unmarshal(raw, &a) != nil || json.Unmarshal(raw, &doc) != nil ||
		(!force && ((a.Enabled != nil && !*a.Enabled) || a.RefreshRevoked)) ||
		a.APIKey || a.Source == "api-key" || a.AccountBanned ||
		!refreshHeader(a.RefreshToken) || !refreshHeader(a.AccessToken) || staticKey(a.AccessToken) {
		return errRefreshAccount
	}
	// encoding/json also accepts case-insensitive field names. Do not write a
	// second spelling of an existing field into an otherwise valid document.
	for k := range doc {
		for _, field := range []string{"uid", "realm", "accessToken", "refreshToken", "expiresAt", "refreshExpiresAt", "refreshRevoked", "lastAuthError", "lastAuthErrorAt", "tokenExpired", "authFailed401", "proxy", "proxySlot"} {
			if strings.EqualFold(k, field) && k != field {
				return errRefreshAccount
			}
		}
	}
	claims, valid := refreshClaims(a.AccessToken)
	if !valid && strings.Count(a.AccessToken, ".") == 2 {
		return errRefreshAccount
	}
	hint := diskRealmHint(claims.Iss)
	if hint == "" {
		hint = diskRealmHint(a.Domain)
	}
	if a.Realm == "" {
		a.Realm = hint
	}
	if a.Realm != "cn" && a.Realm != "intl" || hint != "" && hint != a.Realm {
		return errRefreshAccount
	}
	if a.EnterpriseID == "" {
		a.EnterpriseID = claims.Enterprise
	}
	sub, exp := claims.Sub, localEpoch(claims.Exp)
	if a.UID == "" {
		a.UID = sub
	}
	if a.UID != uid || sub != "" && sub != uid {
		return errRefreshAccount
	}
	expiry := localEpoch(a.ExpiresAt)
	if exp != 0 && (expiry == 0 || exp < expiry) {
		expiry = exp
	}
	if opts.keepalive {
		// Keepalive never overrides disabled or refreshRevoked flags above, and
		// re-checks due-ness inside the sidecar lock against the latest token so a
		// rotation that happened while this refresh queued is never repeated.
		if expiry <= 0 {
			return errRefreshAccount
		}
		nowUnix := time.Now().Unix()
		cfg := keepaliveConfig{LeadSec: opts.leadSec, IdleSec: opts.idleSec}
		if due, _ := keepaliveDue(uid, expiry, keepaliveTokenIAT(a.AccessToken), nowUnix, cfg); !due {
			return errRefreshNotDue
		}
	} else if !force {
		if expiry <= 0 {
			return errRefreshAccount
		}
		// A newer writer may already have rotated the account.
		if expiry > time.Now().Unix()+180 {
			return nil
		}
	}
	proxy, settings, err := diskRefreshProxy(dir, a)
	if err != nil {
		return err
	}
	current := func() bool {
		base, e := os.Lstat(dir)
		record, e1 := os.Lstat(id.file.path)
		return e == nil && e1 == nil && base.IsDir() && os.SameFile(base, root) && os.SameFile(original, record) && restoreClear(dir) &&
			settings.current() && id.file.current()
	}
	if !current() {
		return errRefreshChanged
	}
	// A local refresh token expiry is a definitive credential fact: never send
	// it upstream just to earn a 12153 revocation. The operator must re-login,
	// exactly like the Python kernel's refresh pre-check.
	if rexp := localEpoch(a.RefreshExpiresAt); rexp > 0 && rexp <= time.Now().Unix() {
		return errRefreshAccount
	}
	upCfg := readDiskUpstreamDeviceConfig(dir)
	if diskLinuxCNClient(upCfg, a.Realm, a.Product) {
		a.ClientPlatform = "linux"
		a.DeviceToken = ""
	} else if diskDeviceTokenAllowed(upCfg, a.Realm) {
		a.DeviceToken = resolveDiskDeviceToken(dir, upCfg, a.Realm, a.UID, a.DeviceToken, a.Device)
	} else {
		a.DeviceToken = ""
	}
	a.Device = ""
	exchanged, exchangeErr := exchangeRefreshFull(ctx, a, proxy, tr)
	access, refresh, expires := exchanged.AccessToken, exchanged.RefreshToken, exchanged.ExpiresAt
	if revoked, ok := exchangeErr.(refreshRevocation); ok {
		doc["refreshRevoked"] = json.RawMessage("true")
		doc["tokenExpired"] = json.RawMessage("true")
		doc["authFailed401"] = json.RawMessage("true")
		doc["enabled"] = json.RawMessage("false")
		doc["lastAuthError"], _ = json.Marshal(revoked)
		doc["lastAuthErrorAt"], _ = json.Marshal(time.Now().Unix())
	} else if exchangeErr != nil {
		return exchangeErr
	} else {
		doc["accessToken"], _ = json.Marshal(access)
		if refresh != "" {
			doc["refreshToken"], _ = json.Marshal(refresh)
		}
		doc["expiresAt"], _ = json.Marshal(expires)
		if exchanged.RefreshExpiresAt > 0 {
			doc["refreshExpiresAt"], _ = json.Marshal(exchanged.RefreshExpiresAt)
		}
		doc["refreshRevoked"] = json.RawMessage("false")
		doc["lastAuthError"] = json.RawMessage(`""`)
		doc["lastAuthErrorAt"] = json.RawMessage("0")
		for _, key := range []string{"tokenExpired", "authFailed401"} {
			if _, ok := doc[key]; ok {
				doc[key] = json.RawMessage("false")
			}
		}
		delete(doc, "lastError")
		delete(doc, "cooldownUntil")
	}
	data, err := json.MarshalIndent(doc, "", "  ")
	if err != nil || len(data) >= 16<<20 {
		return errRefreshWrite
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if !current() {
		return errRefreshChanged
	}
	tmp, err := os.CreateTemp(dir, ".wb-refresh-*.tmp")
	if err != nil {
		return errRefreshWrite
	}
	defer os.Remove(tmp.Name())
	if _, err = tmp.Write(append(data, '\n')); err == nil {
		err = tmp.Sync()
	}
	written, statErr := tmp.Stat()
	if closeErr := tmp.Close(); err != nil || closeErr != nil || statErr != nil {
		return errRefreshWrite
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	if readCredentials(dir, "")[uid].file != id.file || !current() {
		return errRefreshChanged
	}
	if err := ctx.Err(); err != nil {
		return err
	}
	st, err := os.Lstat(tmp.Name())
	if err != nil || !st.Mode().IsRegular() || !os.SameFile(written, st) {
		return errRefreshChanged
	}
	if err := os.Rename(tmp.Name(), id.file.path); err != nil {
		return errRefreshWrite
	}
	if parent, err := os.Open(dir); err == nil {
		parent.Sync()
		parent.Close()
	}
	return exchangeErr
}

func diskRefreshProxy(dir string, a refreshAccount) (string, fileStamp, error) {
	var stamp fileStamp
	proxy := strings.TrimSpace(a.Proxy)
	if slot := strings.TrimSpace(a.ProxySlot); slot != "" {
		stamp.path = filepath.Join(dir, "settings.json")
		raw, ok := localRead(stamp.path)
		stamp.sum = sha256.Sum256(raw)
		raw = bytes.TrimPrefix(raw, []byte{0xef, 0xbb, 0xbf})
		var settings struct {
			Slots []struct {
				ID, URL string
				Enabled *bool
			} `json:"proxy_slots"`
		}
		if !ok || !unambiguousJSON(raw) || json.Unmarshal(raw, &settings) != nil {
			return "", stamp, errRefreshProxy
		}
		proxy = ""
		for i, s := range settings.Slots {
			key := strings.TrimSpace(s.ID)
			if key == "" {
				key = "slot-" + strconv.Itoa(i+1)
			}
			if key != slot {
				continue
			}
			if proxy != "" || s.Enabled != nil && !*s.Enabled || strings.TrimSpace(s.URL) == "" {
				return "", stamp, errRefreshProxy
			}
			proxy = strings.TrimSpace(s.URL)
		}
		if proxy == "" {
			return "", stamp, errRefreshProxy
		}
	}
	if proxy != "" && !strings.Contains(proxy, "://") {
		proxy = "http://" + proxy
	}
	proxy = diskResolveProxyTemplate(proxy, a.UID)
	return proxy, stamp, nil
}

// diskResolveProxyTemplate expands {uid} and {session} inside the userinfo
// segment of a proxy URL using the same sha256("wb-sticky:"+uid)[:12] token as
// Python wb_settings.resolve_proxy_url(). Non-template URLs pass through intact.
func diskResolveProxyTemplate(raw, uid string) string {
	s := strings.TrimSpace(raw)
	if s == "" || (!strings.Contains(s, "{uid}") && !strings.Contains(s, "{session}")) {
		return s
	}
	schemeEnd := strings.Index(s, "://")
	if schemeEnd < 0 {
		return s
	}
	rest := s[schemeEnd+3:]
	slash := strings.IndexByte(rest, '/')
	authority := rest
	if slash >= 0 {
		authority = rest[:slash]
	}
	at := strings.LastIndexByte(authority, '@')
	if at < 0 {
		return s
	}
	userinfo := authority[:at]
	if !strings.Contains(userinfo, "{uid}") && !strings.Contains(userinfo, "{session}") {
		return s
	}
	seed := strings.TrimSpace(uid)
	if seed == "" {
		seed = "probe"
	}
	sum := sha256.Sum256([]byte("wb-sticky:" + seed))
	tok := hex.EncodeToString(sum[:])[:12]
	replaced := strings.ReplaceAll(strings.ReplaceAll(userinfo, "{uid}", tok), "{session}", tok)
	return s[:schemeEnd+3] + replaced + rest[at:]
}
