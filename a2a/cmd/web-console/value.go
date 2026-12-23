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

// GET /api/value: exposes the optional P5 outcome and value ledger summary.
// Reads VALUE_LEDGER_URL (http/https only, bounded timeout, redirects refused,
// link-local/metadata hosts blocked) when set, or VALUE_LEDGER_FILE as a local
// JSON summary file. Returns HTTP 200 {"configured": false} when neither is set.

package main

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"maps"
	"math"
	"net/http"
	"net/netip"
	"net/url"
	"os"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"time"
)

const (
	envValueLedgerURL       = "VALUE_LEDGER_URL"
	envValueLedgerFile      = "VALUE_LEDGER_FILE"
	envValueLedgerAuthToken = "VALUE_LEDGER_AUTH_TOKEN" // #nosec G101 -- environment variable name, not a credential

	valueFetchTimeout    = 3 * time.Second
	valueCacheTTL        = 30 * time.Second
	maxValueCacheEntries = 64
	maxValueBodyBytes    = 1 << 20
	maxValueExportBytes  = 4 << 20
	valueDefaultDays     = 30
	valueMinDays         = 1
	valueMaxDays         = 3650
	valueDefaultAPIPath  = "/api/value"
	valueExportCSVPath   = "/api/value/export.csv"
	valueExportMDPath    = "/api/value/export.md"
	valueRunsPathPrefix  = "/api/value/runs/"
	valueConfiguredKey   = "configured"
	valueInstallUsageKey = "install_usage"
	valueDaysParam       = "days"
	valuePackParam       = "pack"
	valueFormatParam     = "format"
	valueRouteURL        = "url"
	valueRouteGateway    = "gateway"

	valueContentTypeCSV      = "text/csv; charset=utf-8"
	valueContentTypeMarkdown = "text/markdown; charset=utf-8"
	valueCacheControlNoStore = "no-store"
	valueNoSniff             = "nosniff"

	valueSchemeHTTP  = "http"
	valueSchemeHTTPS = "https"

	valueErrInvalidQuery = "invalid_query"
	valueErrInvalidCfg   = "value_ledger_invalid_config"
	valueErrUnavailable  = "value_ledger_unavailable"
	valueErrNotFound     = "not_found"
)

var (
	blockedValueHosts = map[string]bool{
		"metadata.google.internal": true,
		"metadata.goog":            true,
		"metadata":                 true,
	}

	valuePackPattern  = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$`)
	valueRunIDPattern = regexp.MustCompile(`^[A-Za-z0-9][A-Za-z0-9._:@-]{0,255}$`)

	valueHTTPClient = &http.Client{
		Timeout:   valueFetchTimeout,
		Transport: &http.Transport{Proxy: nil},
		CheckRedirect: func(_ *http.Request, _ []*http.Request) error {
			return http.ErrUseLastResponse
		},
	}

	valueNowFn = time.Now

	valueRespCache = &valueTTLCache{
		entries: map[valueCacheKey]valueCacheEntry{},
	}
)

type valueCacheKey struct {
	serverAddr string
	route      string
	days       string
	pack       string
	targetURL  string
	authHash   [sha256.Size]byte
}

type valueCacheEntry struct {
	payload map[string]any
	readAt  time.Time
}

type valueTTLCache struct {
	mu      sync.Mutex
	entries map[valueCacheKey]valueCacheEntry
}

func makeValueCacheKey(s *server, route, daysRaw, pack, targetURL, bearerToken string) valueCacheKey {
	daysKey := daysRaw
	if daysKey == "" {
		daysKey = "default"
	}
	return valueCacheKey{
		serverAddr: fmt.Sprintf("%p", s),
		route:      route,
		days:       daysKey,
		pack:       pack,
		targetURL:  targetURL,
		authHash:   sha256.Sum256([]byte(bearerToken)),
	}
}

func (c *valueTTLCache) get(key valueCacheKey) (map[string]any, bool) {
	now := valueNowFn()
	c.mu.Lock()
	defer c.mu.Unlock()
	entry, ok := c.entries[key]
	if !ok {
		return nil, false
	}
	if now.Sub(entry.readAt) >= valueCacheTTL {
		delete(c.entries, key)
		return nil, false
	}
	return maps.Clone(entry.payload), true
}

func (c *valueTTLCache) set(key valueCacheKey, payload map[string]any) {
	now := valueNowFn()
	c.mu.Lock()
	defer c.mu.Unlock()
	if len(c.entries) >= maxValueCacheEntries {
		for k, v := range c.entries {
			if now.Sub(v.readAt) >= valueCacheTTL {
				delete(c.entries, k)
			}
		}
		for len(c.entries) >= maxValueCacheEntries {
			var oldestKey valueCacheKey
			var oldestTime time.Time
			first := true
			for k, v := range c.entries {
				if first || v.readAt.Before(oldestTime) {
					oldestKey = k
					oldestTime = v.readAt
					first = false
				}
			}
			delete(c.entries, oldestKey)
		}
	}
	c.entries[key] = valueCacheEntry{
		payload: maps.Clone(payload),
		readAt:  now,
	}
}

func resetValueCache() {
	valueRespCache.mu.Lock()
	clear(valueRespCache.entries)
	valueRespCache.mu.Unlock()
}

func (s *server) fetchCachedValueLedger(ctx context.Context, route, daysRaw, pack, targetURL, bearerToken string) (map[string]any, int, error) {
	key := makeValueCacheKey(s, route, daysRaw, pack, targetURL, bearerToken)
	if cached, ok := valueRespCache.get(key); ok {
		return cached, http.StatusOK, nil
	}
	payload, status, err := fetchValueLedgerURL(ctx, targetURL, bearerToken)
	if err != nil {
		return nil, status, err
	}
	valueRespCache.set(key, payload)
	return maps.Clone(payload), status, nil
}

func (s *server) readInstallUsage(ctx context.Context) map[string]any {
	usageCtx, cancel := context.WithTimeout(ctx, valueFetchTimeout)
	defer cancel()

	var source string
	var spendUSD float64
	if s.cfg.LiteLLMPeersHost != "" {
		u := s.currentUsage(usageCtx)
		source = u.Source
		spendUSD = u.SpendUSD
	} else {
		s.usage.mu.Lock()
		fresh := !s.usage.readAt.IsZero() && time.Since(s.usage.readAt) < usageCacheTTL
		cached := s.usage.value
		s.usage.mu.Unlock()
		if fresh {
			source = cached.Source
			spendUSD = cached.SpendUSD
		} else {
			s.usage.refresh.Lock()
			s.usage.mu.Lock()
			fresh = !s.usage.readAt.IsZero() && time.Since(s.usage.readAt) < usageCacheTTL
			cached = s.usage.value
			s.usage.mu.Unlock()
			if fresh {
				source = cached.Source
				spendUSD = cached.SpendUSD
			} else if totals, ok := s.readUsageTotals(usageCtx); ok {
				source = usageSourcePlatformAgent
				spendUSD = float64(totals.SpendMicrosUSD) / usageMicrosPerUSD
				if usageCtx.Err() == nil {
					s.usage.mu.Lock()
					s.usage.value = usageInfo{
						Source: usageSourcePlatformAgent,
						usageReading: usageReading{
							InputTokens:  totals.InputTokens,
							OutputTokens: totals.OutputTokens,
							TotalTokens:  totals.InputTokens + totals.OutputTokens,
							SpendUSD:     spendUSD,
						},
					}
					s.usage.readAt = time.Now()
					s.usage.mu.Unlock()
				}
			}
			s.usage.refresh.Unlock()
		}
	}
	if source == "" || math.IsNaN(spendUSD) || math.IsInf(spendUSD, 0) || spendUSD <= 0 {
		return nil
	}
	return map[string]any{
		"source":    source,
		"spend_usd": spendUSD,
	}
}

func parseValueQuery(r *http.Request) (days int, daysRaw string, pack string, errMsg string) {
	days = valueDefaultDays
	rawDays := strings.TrimSpace(r.URL.Query().Get(valueDaysParam))
	if rawDays != "" {
		parsed, err := strconv.Atoi(rawDays)
		if err != nil || parsed < valueMinDays || parsed > valueMaxDays {
			return 0, "", "", fmt.Sprintf("days must be an integer between %d and %d", valueMinDays, valueMaxDays)
		}
		days = parsed
		daysRaw = strconv.Itoa(parsed)
	}
	pack = strings.TrimSpace(r.URL.Query().Get(valuePackParam))
	if pack != "" && !valuePackPattern.MatchString(pack) {
		return 0, "", "", "pack must start with an alphanumeric character and contain only letters, digits, '.', '_', or '-' (max 128 chars)"
	}
	return days, daysRaw, pack, ""
}

func buildValueQuery(daysRaw, pack string) url.Values {
	q := url.Values{}
	if daysRaw != "" {
		q.Set(valueDaysParam, daysRaw)
	}
	if pack != "" {
		q.Set(valuePackParam, pack)
	}
	return q
}

func (s *server) resolveValueUpstream(apiPath string, query url.Values) (route, targetURL, bearerToken string, configured bool, err error) {
	if rawURL := strings.TrimSpace(os.Getenv(envValueLedgerURL)); rawURL != "" {
		u, parseErr := parseValueEndpointURL(rawURL, apiPath, query)
		if parseErr != nil {
			return valueRouteURL, "", "", true, parseErr
		}
		return valueRouteURL, u, strings.TrimSpace(os.Getenv(envValueLedgerAuthToken)), true, nil
	}
	if strings.TrimSpace(os.Getenv(envValueLedgerFile)) != "" {
		return "", "", "", false, nil
	}
	if hermesURL, apiKey := strings.TrimSpace(s.cfg.HermesURL), strings.TrimSpace(s.cfg.APIServerKey); hermesURL != "" && apiKey != "" {
		u, parseErr := parseValueEndpointURL(hermesURL, apiPath, query)
		if parseErr != nil {
			return valueRouteGateway, "", "", false, nil
		}
		return valueRouteGateway, u, apiKey, true, nil
	}
	return "", "", "", false, nil
}

func (s *server) handleValue(w http.ResponseWriter, r *http.Request) {
	_, daysRaw, pack, errMsg := parseValueQuery(r)
	if errMsg != "" {
		writeError(w, http.StatusBadRequest, valueErrInvalidQuery, errMsg)
		return
	}
	query := buildValueQuery(daysRaw, pack)

	rawURL := strings.TrimSpace(os.Getenv(envValueLedgerURL))
	if rawURL != "" {
		targetURL, err := parseValueEndpointURL(rawURL, valueDefaultAPIPath, query)
		if err != nil {
			log.Printf(logPrefix+"invalid %s: %v", envValueLedgerURL, err)
			writeError(w, http.StatusBadGateway, valueErrInvalidCfg, "VALUE_LEDGER_URL is invalid.")
			return
		}
		payload, _, err := s.fetchCachedValueLedger(r.Context(), valueRouteURL, daysRaw, pack, targetURL, strings.TrimSpace(os.Getenv(envValueLedgerAuthToken)))
		if err != nil {
			log.Printf(logPrefix+"value ledger fetch failed: %v", err)
			writeError(w, http.StatusBadGateway, valueErrUnavailable, "Value ledger is unavailable.")
			return
		}
		writeJSON(w, http.StatusOK, payload)
		return
	}

	rawFile := strings.TrimSpace(os.Getenv(envValueLedgerFile))
	if rawFile != "" {
		payload, err := readValueLedgerFile(rawFile)
		if err != nil {
			log.Printf(logPrefix+"value ledger file read failed: %v", err)
			writeError(w, http.StatusBadGateway, valueErrUnavailable, "Value ledger file could not be read.")
			return
		}
		writeJSON(w, http.StatusOK, payload)
		return
	}

	// Default to the gateway's built-in /api/value route backed by the sibling
	// outcome_ledger.db SQLite database; treat 404/405/501 from older gateways as unconfigured.
	if hermesURL, apiKey := strings.TrimSpace(s.cfg.HermesURL), strings.TrimSpace(s.cfg.APIServerKey); hermesURL != "" && apiKey != "" {
		targetURL, err := parseValueEndpointURL(hermesURL, valueDefaultAPIPath, query)
		if err == nil {
			payload, status, fetchErr := s.fetchCachedValueLedger(r.Context(), valueRouteGateway, daysRaw, pack, targetURL, apiKey)
			if fetchErr == nil {
				if installUsage := s.readInstallUsage(r.Context()); installUsage != nil {
					payload[valueInstallUsageKey] = installUsage
				}
				writeJSON(w, http.StatusOK, payload)
				return
			}
			if status == http.StatusNotFound || status == http.StatusMethodNotAllowed || status == http.StatusNotImplemented {
				writeJSON(w, http.StatusOK, map[string]any{valueConfiguredKey: false})
				return
			}
			log.Printf(logPrefix+"default gateway value ledger fetch failed: %v", fetchErr)
			writeError(w, http.StatusBadGateway, valueErrUnavailable, "Value ledger is unavailable.")
			return
		}
	}

	writeJSON(w, http.StatusOK, map[string]any{valueConfiguredKey: false})
}

func (s *server) handleValueExport(w http.ResponseWriter, r *http.Request) {
	format := strings.ToLower(strings.TrimSpace(r.URL.Query().Get(valueFormatParam)))
	var upstreamPath, contentType, ext string
	switch format {
	case "csv":
		upstreamPath = valueExportCSVPath
		contentType = valueContentTypeCSV
		ext = "csv"
	case "markdown":
		upstreamPath = valueExportMDPath
		contentType = valueContentTypeMarkdown
		ext = "md"
	default:
		writeError(w, http.StatusBadRequest, valueErrInvalidQuery, "format must be 'csv' or 'markdown'")
		return
	}

	days, daysRaw, pack, errMsg := parseValueQuery(r)
	if errMsg != "" {
		writeError(w, http.StatusBadRequest, valueErrInvalidQuery, errMsg)
		return
	}
	if daysRaw == "" {
		daysRaw = strconv.Itoa(days)
	}
	query := buildValueQuery(daysRaw, pack)

	route, targetURL, bearerToken, configured, err := s.resolveValueUpstream(upstreamPath, query)
	if err != nil {
		log.Printf(logPrefix+"invalid %s: %v", envValueLedgerURL, err)
		writeError(w, http.StatusBadGateway, valueErrInvalidCfg, "VALUE_LEDGER_URL is invalid.")
		return
	}
	if !configured {
		writeError(w, http.StatusNotFound, valueErrNotFound, "Value ledger export is not configured.")
		return
	}

	body, status, fetchErr := fetchValueLedgerRaw(r.Context(), targetURL, bearerToken, contentType, maxValueExportBytes)
	if fetchErr != nil {
		if route == valueRouteGateway && (status == http.StatusNotFound || status == http.StatusMethodNotAllowed || status == http.StatusNotImplemented) {
			writeError(w, http.StatusNotFound, valueErrNotFound, "Value ledger export is not available on this gateway.")
			return
		}
		if status == http.StatusBadRequest {
			writeError(w, http.StatusBadRequest, valueErrInvalidQuery, "Invalid export query parameters.")
			return
		}
		log.Printf(logPrefix+"value ledger export fetch failed: %v", fetchErr)
		writeError(w, http.StatusBadGateway, valueErrUnavailable, "Value ledger export is unavailable.")
		return
	}

	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Content-Disposition", fmt.Sprintf(`attachment; filename="kube-agents-value-%dd.%s"`, days, ext))
	w.Header().Set("X-Content-Type-Options", valueNoSniff)
	w.Header().Set("Cache-Control", valueCacheControlNoStore)
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(body)
}

func hasEncodedTraversal(rawPath string) bool {
	if rawPath == "" {
		return false
	}
	lower := strings.ToLower(rawPath)
	for _, needle := range []string{"%2f", "%5c", "%2e", "%00"} {
		if strings.Contains(lower, needle) {
			return true
		}
	}
	return false
}

func (s *server) handleValueRunEvidence(w http.ResponseWriter, r *http.Request) {
	if hasEncodedTraversal(r.URL.RawPath) {
		writeError(w, http.StatusBadRequest, valueErrInvalidQuery, "invalid run_id")
		return
	}
	runID := r.PathValue("run_id")
	if !valueRunIDPattern.MatchString(runID) || strings.Contains(runID, "..") {
		writeError(w, http.StatusBadRequest, valueErrInvalidQuery, "invalid run_id")
		return
	}
	format := strings.ToLower(strings.TrimSpace(r.URL.Query().Get(valueFormatParam)))
	if format == "" {
		format = "json"
	}
	var contentType string
	query := url.Values{}
	switch format {
	case "json":
		contentType = contentTypeJSON
		query.Set(valueFormatParam, "json")
	case "md":
		contentType = valueContentTypeMarkdown
		query.Set(valueFormatParam, "md")
	default:
		writeError(w, http.StatusBadRequest, valueErrInvalidQuery, "format must be 'json' or 'md'")
		return
	}

	upstreamPath := valueRunsPathPrefix + url.PathEscape(runID) + "/evidence"
	_, targetURL, bearerToken, configured, err := s.resolveValueUpstream(upstreamPath, query)
	if err != nil {
		log.Printf(logPrefix+"invalid %s: %v", envValueLedgerURL, err)
		writeError(w, http.StatusBadGateway, valueErrInvalidCfg, "VALUE_LEDGER_URL is invalid.")
		return
	}
	if !configured {
		writeError(w, http.StatusNotFound, valueErrNotFound, "Value ledger is not configured.")
		return
	}

	body, status, fetchErr := fetchValueLedgerRaw(r.Context(), targetURL, bearerToken, contentType, maxValueBodyBytes)
	if fetchErr != nil {
		if status == http.StatusNotFound {
			writeError(w, http.StatusNotFound, valueErrNotFound, "Run evidence not found.")
			return
		}
		if status == http.StatusBadRequest {
			writeError(w, http.StatusBadRequest, valueErrInvalidQuery, "Invalid evidence request.")
			return
		}
		log.Printf(logPrefix+"value ledger evidence fetch failed: %v", fetchErr)
		writeError(w, http.StatusBadGateway, valueErrUnavailable, "Value ledger evidence is unavailable.")
		return
	}

	w.Header().Set("Content-Type", contentType)
	w.Header().Set("X-Content-Type-Options", valueNoSniff)
	w.Header().Set("Cache-Control", valueCacheControlNoStore)
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(body)
}

func parseValueEndpointURL(raw, apiPath string, query url.Values) (string, error) {
	parsed, err := url.Parse(raw)
	if err != nil {
		return "", err
	}
	scheme := strings.ToLower(parsed.Scheme)
	if scheme != valueSchemeHTTP && scheme != valueSchemeHTTPS {
		return "", fmt.Errorf("unsupported scheme %q", parsed.Scheme)
	}
	if parsed.Opaque != "" || parsed.User != nil {
		return "", errors.New("userinfo and opaque URLs are not allowed")
	}
	if strings.Contains(parsed.Host, `\`) {
		return "", errors.New("backslash in host is not allowed")
	}
	host := strings.ToLower(strings.TrimSuffix(parsed.Hostname(), "."))
	if host == "" {
		return "", errors.New("host is required")
	}
	if blockedValueHosts[host] {
		return "", fmt.Errorf("host %q is not allowed", host)
	}
	if addr, parseErr := netip.ParseAddr(host); parseErr == nil {
		addr = addr.Unmap()
		if addr.IsLinkLocalUnicast() || addr.IsLinkLocalMulticast() || addr.IsUnspecified() || addr.IsMulticast() {
			return "", fmt.Errorf("address %q is not allowed", host)
		}
	}
	basePath := strings.TrimRight(parsed.Path, "/")
	basePath = strings.TrimSuffix(basePath, valueDefaultAPIPath)
	parsed.Path = basePath + apiPath
	parsed.RawPath = ""
	if len(query) > 0 {
		q := parsed.Query()
		for k, vals := range query {
			if len(vals) > 0 {
				q.Set(k, vals[len(vals)-1])
			}
		}
		parsed.RawQuery = q.Encode()
	}
	parsed.Fragment = ""
	return parsed.String(), nil
}

func fetchValueLedgerRaw(parent context.Context, targetURL, bearerToken, accept string, maxBytes int64) ([]byte, int, error) {
	ctx, cancel := context.WithTimeout(parent, valueFetchTimeout)
	defer cancel()

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, targetURL, nil) // #nosec G704 -- targetURL comes from operator-configured VALUE_LEDGER_URL or HERMES_URL validated by parseValueEndpointURL
	if err != nil {
		return nil, 0, err
	}
	if accept != "" {
		req.Header.Set("Accept", accept)
	}
	if bearerToken != "" {
		req.Header.Set("Authorization", bearerPrefix+bearerToken)
	}
	resp, err := valueHTTPClient.Do(req) // #nosec G704 -- same validated URL; redirects are refused
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, resp.StatusCode, fmt.Errorf("upstream status %d", resp.StatusCode)
	}
	raw, err := io.ReadAll(io.LimitReader(resp.Body, maxBytes+1))
	if err != nil {
		return nil, resp.StatusCode, err
	}
	if int64(len(raw)) > maxBytes {
		return nil, resp.StatusCode, errors.New("response exceeds maximum size")
	}
	return raw, resp.StatusCode, nil
}

func fetchValueLedgerURL(parent context.Context, targetURL, bearerToken string) (map[string]any, int, error) {
	ctx, cancel := context.WithTimeout(parent, valueFetchTimeout)
	defer cancel()

	req, err := http.NewRequestWithContext(ctx, http.MethodGet, targetURL, nil) // #nosec G704 -- targetURL comes from operator-configured VALUE_LEDGER_URL or HERMES_URL validated by parseValueLedgerURL
	if err != nil {
		return nil, 0, err
	}
	req.Header.Set("Accept", contentTypeJSON)
	if bearerToken != "" {
		req.Header.Set("Authorization", bearerPrefix+bearerToken)
	}
	resp, err := valueHTTPClient.Do(req) // #nosec G704 -- same validated URL; redirects are refused
	if err != nil {
		return nil, 0, err
	}
	defer resp.Body.Close()
	if resp.StatusCode != http.StatusOK {
		return nil, resp.StatusCode, fmt.Errorf("upstream status %d", resp.StatusCode)
	}
	payload, err := decodeValuePayload(resp.Body)
	return payload, resp.StatusCode, err
}

func readValueLedgerFile(rawPath string) (map[string]any, error) {
	cleaned := filepath.Clean(rawPath)
	info, err := os.Stat(cleaned) // #nosec G304,G703 -- operator-configured VALUE_LEDGER_FILE path, never taken from request
	if err != nil {
		return nil, err
	}
	if !info.Mode().IsRegular() {
		return nil, errors.New("not a regular file")
	}
	if info.Size() > maxValueBodyBytes {
		return nil, errors.New("file exceeds maximum size")
	}
	f, err := os.Open(cleaned) // #nosec G304,G703 -- operator-configured VALUE_LEDGER_FILE path, never taken from request
	if err != nil {
		return nil, err
	}
	defer f.Close()
	return decodeValuePayload(f)
}

func decodeValuePayload(r io.Reader) (map[string]any, error) {
	raw, err := io.ReadAll(io.LimitReader(r, maxValueBodyBytes+1))
	if err != nil {
		return nil, err
	}
	if len(raw) > maxValueBodyBytes {
		return nil, errors.New("response exceeds maximum size")
	}
	var payload map[string]any
	if err := json.Unmarshal(raw, &payload); err != nil {
		return nil, err
	}
	if payload == nil {
		return nil, errors.New("payload must be a JSON object")
	}
	payload[valueConfiguredKey] = true
	return payload, nil
}
