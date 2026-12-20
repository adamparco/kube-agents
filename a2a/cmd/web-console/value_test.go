/*
Copyright 2026 Google LLC

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
*/

package main

import (
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
)

const testValueEndpoint = "http://localhost:8080/api/value"

func TestHandleValueUnconfigured(t *testing.T) {
	t.Setenv(envValueLedgerURL, "")
	t.Setenv(envValueLedgerFile, "")
	t.Setenv(envValueLedgerAuthToken, "")

	_, h := setup(t)
	rec := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint, nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200", rec.Code)
	}
	var body map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("decode json: %v", err)
	}
	if body["configured"] != false {
		t.Fatalf("configured = %v, want false", body["configured"])
	}
}

func TestHandleValueFromFile(t *testing.T) {
	dir := t.TempDir()
	path := filepath.Join(dir, "summary.json")
	raw := `{"window":{"days":30},"totals":{"runs_total":4,"modeled_monthly_usd":900.5,"verified_monthly_usd":320.0,"llm_cost_usd":12.5,"estimated_host_cost_usd":20.0,"total_agent_cost_usd":32.5,"verified_roi_ratio":9.8462}}`
	if err := os.WriteFile(path, []byte(raw), 0o600); err != nil {
		t.Fatal(err)
	}
	t.Setenv(envValueLedgerURL, "")
	t.Setenv(envValueLedgerFile, path)

	_, h := setup(t)
	rec := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint, nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200: %s", rec.Code, rec.Body.String())
	}
	var body map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatalf("decode json: %v", err)
	}
	if body["configured"] != true {
		t.Fatalf("configured = %v, want true", body["configured"])
	}
	totals := body["totals"].(map[string]any)
	if totals["modeled_monthly_usd"] != 900.5 || totals["verified_monthly_usd"] != 320.0 {
		t.Fatalf("modeled/verified mismatch: %v", totals)
	}
}

func TestHandleValueFromFileErrors(t *testing.T) {
	dir := t.TempDir()
	badJSON := filepath.Join(dir, "bad.json")
	if err := os.WriteFile(badJSON, []byte("{not-json"), 0o600); err != nil {
		t.Fatal(err)
	}
	tooBig := filepath.Join(dir, "big.json")
	if err := os.WriteFile(tooBig, []byte(strings.Repeat(" ", maxValueBodyBytes+8)), 0o600); err != nil {
		t.Fatal(err)
	}

	_, h := setup(t)
	t.Setenv(envValueLedgerURL, "")
	for _, candidate := range []string{filepath.Join(dir, "missing.json"), badJSON, tooBig, dir} {
		t.Setenv(envValueLedgerFile, candidate)
		rec := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint, nil))
		if rec.Code != http.StatusBadGateway {
			t.Errorf("file %q: status = %d, want 502", candidate, rec.Code)
		}
	}
}

func TestHandleValueFromURLAndAuth(t *testing.T) {
	const testToken = "ledger-unit-token"
	var gotPath, gotDays, gotAuth string
	upstream := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		gotPath = r.URL.Path
		gotDays = r.URL.Query().Get("days")
		gotAuth = r.Header.Get("Authorization")
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"window":{"days":14},"totals":{"modeled_monthly_usd":100,"verified_monthly_usd":50,"total_agent_cost_usd":10}}`))
	}))
	defer upstream.Close()

	t.Setenv(envValueLedgerURL, upstream.URL)
	t.Setenv(envValueLedgerFile, "/nonexistent/should-be-ignored.json")
	t.Setenv(envValueLedgerAuthToken, testToken)

	_, h := setup(t)
	rec := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint+"?days=14", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200: %s", rec.Code, rec.Body.String())
	}
	if gotPath != "/api/value" {
		t.Errorf("upstream path = %q, want /api/value", gotPath)
	}
	if gotDays != "14" {
		t.Errorf("upstream days = %q, want 14", gotDays)
	}
	if gotAuth != "Bearer "+testToken {
		t.Errorf("upstream Authorization = %q, want Bearer token", gotAuth)
	}
}

func TestHandleValueRefusesRedirectAndUpstreamError(t *testing.T) {
	redir := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		http.Redirect(w, r, "http://127.0.0.1:1/blocked", http.StatusFound)
	}))
	defer redir.Close()

	failing := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) {
		w.WriteHeader(http.StatusInternalServerError)
		_, _ = w.Write([]byte("internal trace"))
	}))
	defer failing.Close()

	_, h := setup(t)
	t.Setenv(envValueLedgerFile, "")
	for _, u := range []string{redir.URL, failing.URL} {
		t.Setenv(envValueLedgerURL, u)
		rec := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint, nil))
		if rec.Code != http.StatusBadGateway {
			t.Errorf("url %q: status = %d, want 502", u, rec.Code)
		}
		if strings.Contains(rec.Body.String(), "internal trace") {
			t.Errorf("response leaked upstream error body")
		}
	}
}

func TestHandleValueRejectsUnsafeURLsAndBadDays(t *testing.T) {
	_, h := setup(t)
	t.Setenv(envValueLedgerFile, "")
	for _, unsafe := range []string{
		"file:///etc/passwd",
		"gopher://127.0.0.1:70/",
		"ftp://example.com/value",
		"javascript:alert(1)",
		"http://user:pass@127.0.0.1:8710/api/value",
		"http://169.254.169.254/latest/meta-data",
		"http://metadata.google.internal/computeMetadata/v1/",
		"http://0.0.0.0:8710/api/value",
		"http://[::ffff:169.254.169.254]/api/value",
		"http:///missing-host",
	} {
		t.Setenv(envValueLedgerURL, unsafe)
		rec := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint, nil))
		if rec.Code != http.StatusBadGateway {
			t.Errorf("unsafe url %q: status = %d, want 502", unsafe, rec.Code)
		}
	}

	t.Setenv(envValueLedgerURL, "")
	for _, badDays := range []string{"0", "-5", "abc", "99999"} {
		rec := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint+"?days="+badDays, nil))
		if rec.Code != http.StatusBadRequest {
			t.Errorf("days=%q: status = %d, want 400", badDays, rec.Code)
		}
	}

	foreign := httptest.NewRequest(http.MethodGet, "http://evil.example/api/value", nil)
	if rec := serve(h, foreign); rec.Code != http.StatusForbidden {
		t.Errorf("foreign host status = %d, want 403", rec.Code)
	}
}

func TestIndexHTMLIncludesValueSummaryCard(t *testing.T) {
	raw, err := staticFS.ReadFile("static/index.html")
	if err != nil {
		t.Fatal(err)
	}
	page := string(raw)
	for _, want := range []string{
		`id="value-summary-card"`,
		`"/api/value"`,
		`Modeled savings`,
		`Verified savings`,
		`Agent spend`,
		`fetchValueSummary`,
	} {
		if !strings.Contains(page, want) {
			t.Errorf("index.html is missing %q", want)
		}
	}
}

func TestHandleValueDefaultsToHermesGateway(t *testing.T) {
	t.Setenv(envValueLedgerURL, "")
	t.Setenv(envValueLedgerFile, "")
	t.Setenv(envValueLedgerAuthToken, "")

	var gotAuth, gotDays string
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.URL.Path != "/api/value" {
			http.NotFound(w, r)
			return
		}
		gotAuth = r.Header.Get("Authorization")
		gotDays = r.URL.Query().Get("days")
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"window":{"days":7},"totals":{"runs_total":2,"modeled_monthly_usd":250,"verified_monthly_usd":125,"total_agent_cost_usd":25}}`))
	}))
	defer gw.Close()

	_, s := setupServer(t)
	s.cfg.HermesURL = gw.URL
	rec := serve(s.routes(), httptest.NewRequest(http.MethodGet, testValueEndpoint+"?days=7", nil))
	if rec.Code != http.StatusOK {
		t.Fatalf("status = %d, want 200: %s", rec.Code, rec.Body.String())
	}
	var body map[string]any
	if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
		t.Fatal(err)
	}
	if body["configured"] != true {
		t.Fatalf("configured = %v, want true", body["configured"])
	}
	if gotAuth != "Bearer "+testKey || gotDays != "7" {
		t.Errorf("gateway got auth=%q days=%q, want Bearer testKey and 7", gotAuth, gotDays)
	}
}
