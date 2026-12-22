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
	valueMinDays         = 1
	valueMaxDays         = 3650
	valueDefaultAPIPath  = "/api/value"
	valueConfiguredKey   = "configured"
	valueInstallUsageKey = "install_usage"
	valueDaysParam       = "days"
	valueRouteURL        = "url"
	valueRouteGateway    = "gateway"

	valueSchemeHTTP  = "http"
	valueSchemeHTTPS = "https"

	valueErrInvalidQuery = "invalid_query"
	valueErrInvalidCfg   = "value_ledger_invalid_config"
	valueErrUnavailable  = "value_ledger_unavailable"
)

var (
	blockedValueHosts = map[string]bool{
		"metadata.google.internal": true,
		"metadata.goog":            true,
		"metadata":                 true,
	}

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

func makeValueCacheKey(s *server, route, daysRaw, targetURL, bearerToken string) valueCacheKey {
	daysKey := daysRaw
	if daysKey == "" {
		daysKey = "default"
	}
	return valueCacheKey{
		serverAddr: fmt.Sprintf("%p", s),
		route:      route,
		days:       daysKey,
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

func (s *server) fetchCachedValueLedger(ctx context.Context, route, daysRaw, targetURL, bearerToken string) (map[string]any, int, error) {
	key := makeValueCacheKey(s, route, daysRaw, targetURL, bearerToken)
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
		} else if totals, ok := s.readUsageTotals(usageCtx); ok {
			source = usageSourcePlatformAgent
			spendUSD = float64(totals.SpendMicrosUSD) / usageMicrosPerUSD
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

func (s *server) handleValue(w http.ResponseWriter, r *http.Request) {
	daysRaw := strings.TrimSpace(r.URL.Query().Get(valueDaysParam))
	if daysRaw != "" {
		days, err := strconv.Atoi(daysRaw)
		if err != nil || days < valueMinDays || days > valueMaxDays {
			writeError(w, http.StatusBadRequest, valueErrInvalidQuery,
				fmt.Sprintf("days must be an integer between %d and %d", valueMinDays, valueMaxDays))
			return
		}
	}

	rawURL := strings.TrimSpace(os.Getenv(envValueLedgerURL))
	if rawURL != "" {
		targetURL, err := parseValueLedgerURL(rawURL, daysRaw)
		if err != nil {
			log.Printf(logPrefix+"invalid %s: %v", envValueLedgerURL, err)
			writeError(w, http.StatusBadGateway, valueErrInvalidCfg, "VALUE_LEDGER_URL is invalid.")
			return
		}
		payload, _, err := s.fetchCachedValueLedger(r.Context(), valueRouteURL, daysRaw, targetURL, strings.TrimSpace(os.Getenv(envValueLedgerAuthToken)))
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

	// Default to the gateway's built-in /api/value route backed by the existing
	// Session KV SQLite database; treat 404/405/501 from older gateways as unconfigured.
	if hermesURL, apiKey := strings.TrimSpace(s.cfg.HermesURL), strings.TrimSpace(s.cfg.APIServerKey); hermesURL != "" && apiKey != "" {
		targetURL, err := parseValueLedgerURL(hermesURL, daysRaw)
		if err == nil {
			payload, status, fetchErr := s.fetchCachedValueLedger(r.Context(), valueRouteGateway, daysRaw, targetURL, apiKey)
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

func parseValueLedgerURL(raw, daysRaw string) (string, error) {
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
	if parsed.Path == "" || parsed.Path == "/" {
		parsed.Path = valueDefaultAPIPath
	}
	if daysRaw != "" {
		q := parsed.Query()
		q.Set(valueDaysParam, daysRaw)
		parsed.RawQuery = q.Encode()
	}
	parsed.Fragment = ""
	return parsed.String(), nil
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
