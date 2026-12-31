package main

import (
	"context"
	"encoding/json"
	"net/http"
	"path/filepath"
	"strconv"
	"testing"
	"time"
)

func TestDiskRefreshExpiredRefreshTokenIsNotSent(t *testing.T) {
	dir, path, doc := refreshFixture(t)
	doc["refreshExpiresAt"] = time.Now().Add(-time.Minute).Unix()
	refreshSave(t, path, doc)
	called := false
	tr := refreshMock(func(r *http.Request) (*http.Response, error) {
		called = true
		return nil, nil
	})
	if err := diskRefreshWith(context.Background(), dir, "acct", tr); err != errRefreshAccount {
		t.Fatalf("expired refresh token should be ineligible, got %v", err)
	}
	if called {
		t.Fatal("expired refresh token must not hit upstream")
	}
}

func TestDiskRefreshPersistsRefreshExpiresAt(t *testing.T) {
	dir, path, doc := refreshFixture(t)
	now := time.Now().Unix()
	doc["refreshExpiresAt"] = now + 3600
	refreshSave(t, path, doc)
	deadline := now + 3600
	token := refreshJWT("acct", deadline)
	wantRefreshExpiry := now + 7200
	tr := refreshMock(func(r *http.Request) (*http.Response, error) {
		return refreshResponse(200, `{"data":{"accessToken":"`+token+`","refreshToken":"mock-new","refreshExpiresAt":`+strconv.FormatInt(wantRefreshExpiry*1000, 10)+`}}`), nil
	})
	if err := diskRefreshWith(context.Background(), dir, "acct", tr); err != nil {
		t.Fatal(err)
	}
	raw, ok := localRead(path)
	if !ok {
		t.Fatal("missing account file")
	}
	var got refreshAccount
	if json.Unmarshal(raw, &got) != nil {
		t.Fatal("invalid account json")
	}
	if localEpoch(got.RefreshExpiresAt) != wantRefreshExpiry {
		t.Fatalf("refreshExpiresAt not persisted: %d", localEpoch(got.RefreshExpiresAt))
	}
}

func TestDiskAccountsRefreshExpirySkipsRenew(t *testing.T) {
	dir := t.TempDir()
	now := time.Now().Unix()
	diskFixtureAccount(t, dir, "expired-refresh", map[string]any{
		"expiresAt":        (now - 60) * 1000,
		"refreshExpiresAt": (now - 60) * 1000,
	})
	saveAuthority(t, filepath.Join(dir, "settings.json"), map[string]any{"api_keys": []any{map[string]any{"id": "test-key", "key": "test-local-secret", "enabled": true, "realm": "cn"}}})
	p, err := readDiskPolicy(dir)
	if err != nil {
		t.Fatal(err)
	}
	if len(p.Renew) != 0 {
		t.Fatalf("expired refresh token must not be scheduled for renewal: %v", p.Renew)
	}
}
