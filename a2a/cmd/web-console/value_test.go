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
	"sync/atomic"
	"testing"
	"time"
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
	if _, hasUsage := body["install_usage"]; hasUsage {
		t.Errorf("expected no install_usage when spend is absent, got %v", body["install_usage"])
	}
}

func TestHandleValueTTLCacheAndInstallUsage(t *testing.T) {
	resetValueCache()
	t.Cleanup(resetValueCache)
	origNow := valueNowFn
	now := time.Date(2026, 12, 22, 12, 0, 0, 0, time.UTC)
	valueNowFn = func() time.Time { return now }
	t.Cleanup(func() { valueNowFn = origNow })

	t.Setenv(envValueLedgerURL, "")
	t.Setenv(envValueLedgerFile, "")
	t.Setenv(envValueLedgerAuthToken, "")

	var hits atomic.Int32
	gw := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		hits.Add(1)
		days := r.URL.Query().Get("days")
		if days == "" {
			days = "30"
		}
		w.Header().Set("Content-Type", "application/json")
		_, _ = w.Write([]byte(`{"window":{"days":` + days + `},"totals":{"runs_total":3,"llm_cost_usd":0,"llm_cost_source":"unattributed","estimated_host_cost_usd":10,"total_agent_cost_usd":10,"verified_monthly_usd":0,"modeled_monthly_usd":100,"verified_roi_ratio":null}}`))
	}))
	defer gw.Close()

	_, s := setupServer(t)
	s.cfg.HermesURL = gw.URL
	s.usage.mu.Lock()
	s.usage.value = usageInfo{
		Source:       usageSourcePlatformAgent,
		usageReading: usageReading{SpendUSD: 42.75},
	}
	s.usage.readAt = time.Now()
	s.usage.mu.Unlock()

	h := s.routes()
	for i := 0; i < 2; i++ {
		rec := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint+"?days=30", nil))
		if rec.Code != http.StatusOK {
			t.Fatalf("call %d status = %d, want 200", i, rec.Code)
		}
		var body map[string]any
		if err := json.Unmarshal(rec.Body.Bytes(), &body); err != nil {
			t.Fatal(err)
		}
		iu, ok := body["install_usage"].(map[string]any)
		if !ok {
			t.Fatalf("expected install_usage on call %d, got %v", i, body["install_usage"])
		}
		if iu["source"] != usageSourcePlatformAgent || iu["spend_usd"] != 42.75 {
			t.Fatalf("unexpected install_usage = %v", iu)
		}
		totals := body["totals"].(map[string]any)
		if totals["llm_cost_usd"] != 0.0 || totals["verified_roi_ratio"] != nil {
			t.Fatalf("totals mutated: %v", totals)
		}
	}
	if got := hits.Load(); got != 1 {
		t.Fatalf("gateway hits within TTL = %d, want 1", got)
	}

	// Distinct days query misses cache.
	rec7 := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint+"?days=7", nil))
	if rec7.Code != http.StatusOK || hits.Load() != 2 {
		t.Fatalf("days=7 status=%d hits=%d, want 200 and 2", rec7.Code, hits.Load())
	}

	// Advancing past 30s TTL refetches days=30.
	now = now.Add(valueCacheTTL + time.Second)
	recExpired := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint+"?days=30", nil))
	if recExpired.Code != http.StatusOK || hits.Load() != 3 {
		t.Fatalf("expired status=%d hits=%d, want 200 and 3", recExpired.Code, hits.Load())
	}

	// VALUE_LEDGER_URL is cached too, and does NOT attach install_usage.
	t.Setenv(envValueLedgerURL, gw.URL)
	var urlBody map[string]any
	recURL1 := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint+"?days=30", nil))
	recURL2 := serve(h, httptest.NewRequest(http.MethodGet, testValueEndpoint+"?days=30", nil))
	if recURL1.Code != http.StatusOK || recURL2.Code != http.StatusOK || hits.Load() != 4 {
		t.Fatalf("VALUE_LEDGER_URL statuses=(%d,%d) hits=%d, want (200,200) and 4", recURL1.Code, recURL2.Code, hits.Load())
	}
	if err := json.Unmarshal(recURL2.Body.Bytes(), &urlBody); err != nil {
		t.Fatal(err)
	}
	if _, hasUsage := urlBody["install_usage"]; hasUsage {
		t.Errorf("VALUE_LEDGER_URL response must not attach install_usage: %v", urlBody["install_usage"])
	}
}

func TestPageValueSummaryAndMarkdownRendering(t *testing.T) {
	script := `
const SKILL_BY_NAME = {};
const skillUsage = new Map();
const nodes = {};
const $ = id => (nodes[id] ||= { textContent: "", dataset: {}, hidden: true, title: "" });
const setText = (id, text) => { $(id).textContent = text; };
const formatCount = n => String(n);
const formatUSD = n => "$" + Number(n || 0).toFixed(2);
` + pageJS(
		t,
		"LABEL_IGNORABLE", "escapeHtml", "skillInfo", "linkLabelMisnamesHost",
		"renderInline", "artifactSeq", "artifactStore", "artifactIdByKey",
		"registerArtifact", "renderMarkdown", "renderStepsSummaryHtml",
		"renderAuthorBody", "VALUE_DEFAULT_DAYS", "renderValueSummary",
	) + `
renderValueSummary({
  configured: true,
  window: { days: 30 },
  totals: {
    runs_total: 5,
    findings_fixed: 2,
    findings_total: 4,
    modeled_monthly_usd: 100,
    verified_monthly_usd: 0,
    llm_cost_usd: 0,
    llm_cost_source: "unattributed",
    estimated_host_cost_usd: 185,
    total_agent_cost_usd: 185,
    verified_roi_ratio: null,
  },
  install_usage: { source: "platformagent", spend_usd: 355.13 },
});
const spendWithInstall = $("val-spend-sub").textContent;

renderValueSummary({
  configured: true,
  window: { days: 30 },
  totals: {
    runs_total: 5,
    findings_fixed: 2,
    findings_total: 4,
    modeled_monthly_usd: 100,
    verified_monthly_usd: 0,
    llm_cost_usd: 0,
    llm_cost_source: "unattributed",
    estimated_host_cost_usd: 185,
    total_agent_cost_usd: 185,
    verified_roi_ratio: null,
  },
});
const spendNoInstall = $("val-spend-sub").textContent;

const md = renderMarkdown(
  "<!-- kube-agents-pr-gate:abc123456789 -->\n" +
  "## Heading <img src=x onerror=alert(1)>\n\n" +
  "- one\n* two\n\n" +
  "1. first\n2. second\n\n" +
  "| Col A | Col B |\n| --- | ---: |\n| <b>x</b> | a\\|b |\n\n" +
  "\x60\x60\x60html\n<!-- kube-agents-keep-in-code -->\n\x60\x60\x60"
);

const longAssistant = renderAuthorBody("agent", "A".repeat(2600));
console.log(JSON.stringify({ spendWithInstall, spendNoInstall, md, longAssistant }));`

	var got map[string]string
	if err := json.Unmarshal([]byte(runPageJS(t, script)), &got); err != nil {
		t.Fatalf("decode: %v", err)
	}
	if want := "LLM untracked in ledger · Host $185.00 · Install LLM $355.13 (since install)"; got["spendWithInstall"] != want {
		t.Errorf("spendWithInstall = %q, want %q", got["spendWithInstall"], want)
	}
	if want := "LLM untracked in ledger · Host $185.00"; got["spendNoInstall"] != want {
		t.Errorf("spendNoInstall = %q, want %q", got["spendNoInstall"], want)
	}
	for _, want := range []string{
		`<h3 class="md-h">Heading &lt;img src=x onerror=alert(1)&gt;</h3>`,
		`<ul class="md-list"><li>one</li><li>two</li></ul>`,
		`<ol class="md-list"><li>first</li><li>second</li></ol>`,
		`<div class="md-table-wrap"><table><thead><tr><th>Col A</th><th>Col B</th></tr></thead><tbody><tr><td>&lt;b&gt;x&lt;/b&gt;</td><td>a|b</td></tr></tbody></table></div>`,
		`&lt;!-- kube-agents-keep-in-code --&gt;`,
	} {
		if !strings.Contains(got["md"], want) {
			t.Errorf("rendered md missing %q\ngot: %s", want, got["md"])
		}
	}
	for _, forbid := range []string{"kube-agents-pr-gate", "<img", "<b>x</b>"} {
		if strings.Contains(got["md"], forbid) {
			t.Errorf("rendered md unexpectedly contained %q\ngot: %s", forbid, got["md"])
		}
	}
	for _, want := range []string{`class="msg-clamp"`, `data-clamped="1"`, `data-toggle-clamp`, `data-open-art=`, `Show full message`} {
		if !strings.Contains(got["longAssistant"], want) {
			t.Errorf("longAssistant missing %q: %s", want, got["longAssistant"])
		}
	}
}
