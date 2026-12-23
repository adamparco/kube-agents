// Copyright 2026 Google LLC
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

package main

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"reflect"
	"strings"
	"testing"
	"time"
)

func auditJSON(t *testing.T, insertID, principal, method, resourceName, userAgent string, ts time.Time) []byte {
	t.Helper()
	entry := map[string]any{
		"insertId":  insertID,
		"timestamp": ts.UTC().Format(time.RFC3339),
		"resource": map[string]any{
			"type": "k8s_cluster",
			"labels": map[string]string{
				"project_id":   "example-project",
				"location":     "us-central1",
				"cluster_name": "prod-a",
			},
		},
		"protoPayload": map[string]any{
			"serviceName":        "k8s.io",
			"methodName":         method,
			"resourceName":       resourceName,
			"authenticationInfo": map[string]string{"principalEmail": principal},
			"requestMetadata":    map[string]string{"callerSuppliedUserAgent": userAgent},
			"status":             map[string]any{"code": 0},
		},
	}
	raw, err := json.Marshal(entry)
	if err != nil {
		t.Fatalf("marshal audit JSON: %v", err)
	}
	return raw
}

func makeBurstEvent(insertID, ackID, principal, ns, resource, name, subresource, verb, ua string, ts time.Time) DriftEvent {
	return DriftEvent{
		Record: AuditRecord{
			InsertID:  insertID,
			AckID:     ackID,
			Principal: principal,
			Verb:      verb,
			UserAgent: ua,
			Cluster:   "prod-a",
			Project:   "example-project",
			Location:  "us-central1",
			Timestamp: ts,
			Resource: ResourceRef{
				Namespace:   ns,
				Resource:    resource,
				Name:        name,
				Subresource: subresource,
			},
		},
		Outcome: joinEnriched,
	}
}

func TestAckAfterDeliverNacksAndRetriesAfterFailure(t *testing.T) {
	daemon, url := newFakeDaemon(t)
	daemon.mu.Lock()
	daemon.injectStatus = http.StatusServiceUnavailable
	daemon.mu.Unlock()

	handler := handlerAgainst(t, url)
	coalescer := newBurstCoalescer(5*time.Second, 50, handler.Handle, handler.AlreadyInjected)
	filter := newDriftFilter(NewClassifier("", ""), newJoiner(nil, nil, nil, handler.AlreadyInjected, coalescer.Handle).Handle, false)

	src := &fakeSource{}
	sub := newSubscriber(src, filter.Handle, defaultMaxMessages, defaultBatchJoinBudget)
	sub.flushBatch = coalescer.Flush

	t0 := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	msg := receivedMessage{
		AckID: "ack-1",
		Data:  auditJSON(t, "ins-1", "ada@example.com", "io.k8s.apps.v1.deployments.patch", "apps/v1/namespaces/prod/deployments/api", "kubectl/v1.32", t0),
	}

	sub.processBatch(context.Background(), []receivedMessage{msg})

	if len(src.acked) != 0 {
		t.Errorf("acked = %v, want empty after failed inject", src.acked)
	}
	if !reflect.DeepEqual(src.nacked, []string{"ack-1"}) {
		t.Errorf("nacked = %v, want [ack-1]", src.nacked)
	}
	if handler.AlreadyInjected("ins-1") {
		t.Error("AlreadyInjected(ins-1) = true after failed inject, want false")
	}

	// Daemon recovers; redelivery now delivers, marks seen, and acks.
	daemon.mu.Lock()
	daemon.injectStatus = 0
	daemon.mu.Unlock()
	src.acked = nil
	src.nacked = nil

	msg.AckID = "ack-2"
	sub.processBatch(context.Background(), []receivedMessage{msg})

	if !reflect.DeepEqual(src.acked, []string{"ack-2"}) {
		t.Errorf("acked = %v, want [ack-2]", src.acked)
	}
	if len(src.nacked) != 0 {
		t.Errorf("nacked = %v, want empty after recovery", src.nacked)
	}
	if !handler.AlreadyInjected("ins-1") {
		t.Error("AlreadyInjected(ins-1) = false after successful inject, want true")
	}
}

func TestAckAfterDeliverBacklogFailureDoesNotMarkSeen(t *testing.T) {
	daemon, url := newFakeDaemon(t)
	handler := backlogHandlerAgainst(t, daemon, url)
	daemon.mu.Lock()
	daemon.backlogStatus = http.StatusInternalServerError
	daemon.mu.Unlock()

	err := handler.Handle(context.Background(), backlogEvent("ins-backlog-1"))
	if err == nil {
		t.Fatal("expected error from failed backlog post")
	}
	if handler.AlreadyInjected("ins-backlog-1") {
		t.Error("backlog insertId was marked seen despite post failure")
	}
}

func TestBurstCoalescerGroupsSameScopeAndPayloadFields(t *testing.T) {
	daemon, url := newFakeDaemon(t)
	handler := handlerAgainst(t, url)
	coalescer := newBurstCoalescer(5*time.Second, 50, handler.Handle, handler.AlreadyInjected)

	t0 := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	e1 := makeBurstEvent("i1", "a1", "ada@example.com", "prod", "deployments", "api", "", "patch", "custom-client", t0)
	e2 := makeBurstEvent("i2", "a2", "ada@example.com", "prod", "deployments", "web", "", "patch", "custom-client", t0.Add(2*time.Second))
	e3 := makeBurstEvent("i3", "a3", "ada@example.com", "prod", "deployments", "worker", "", "patch", "custom-client", t0.Add(4*time.Second))
	// Outside the 5s window -> separate event.
	e4 := makeBurstEvent("i4", "a4", "ada@example.com", "prod", "deployments", "cron", "", "patch", "custom-client", t0.Add(10*time.Second))

	for _, ev := range []DriftEvent{e1, e2, e3, e4} {
		if err := coalescer.Handle(context.Background(), ev); !errors.Is(err, errDeferred) {
			t.Fatalf("Handle(%s) = %v, want errDeferred", ev.Record.InsertID, err)
		}
	}
	acked, nacked := coalescer.Flush(context.Background(), false)
	if len(nacked) != 0 {
		t.Fatalf("nacked = %v, want empty", nacked)
	}
	if !reflect.DeepEqual(acked, []string{"a1", "a2", "a3", "a4"}) {
		t.Errorf("acked = %v, want [a1 a2 a3 a4]", acked)
	}

	daemon.mu.Lock()
	payloads := append([]DriftInjectPayload(nil), daemon.payloads...)
	daemon.mu.Unlock()
	if len(payloads) != 2 {
		t.Fatalf("len(payloads) = %d, want 2", len(payloads))
	}
	if payloads[0].CoalescedCount != 3 {
		t.Errorf("payloads[0].CoalescedCount = %d, want 3", payloads[0].CoalescedCount)
	}
	if !reflect.DeepEqual(payloads[0].CoalescedInsertIDs, []string{"i1", "i2", "i3"}) {
		t.Errorf("CoalescedInsertIDs = %v, want [i1 i2 i3]", payloads[0].CoalescedInsertIDs)
	}
	if len(payloads[0].CoalescedObjects) != 3 || payloads[0].CoalescedObjects[2].InsertID != "i3" {
		t.Errorf("CoalescedObjects = %+v, want 3 objects ending with i3", payloads[0].CoalescedObjects)
	}
	if !strings.Contains(payloads[0].CoalescedSummary, "3 events coalesced") || !strings.Contains(payloads[0].CoalescedSummary, "i3") {
		t.Errorf("CoalescedSummary = %q, want 3 events coalesced including i3", payloads[0].CoalescedSummary)
	}
	if !strings.Contains(payloads[0].Summary, "+2 coalesced") {
		t.Errorf("summary = %q, want '+2 coalesced'", payloads[0].Summary)
	}
	if payloads[1].CoalescedCount != 0 {
		t.Errorf("payloads[1].CoalescedCount = %d, want 0 (uncoalesced)", payloads[1].CoalescedCount)
	}
	for _, id := range []string{"i1", "i2", "i3", "i4"} {
		if !handler.AlreadyInjected(id) {
			t.Errorf("expected %s to be marked seen after delivery", id)
		}
	}
}

func TestBurstCoalescerDrainAndBatchApplyAndActors(t *testing.T) {
	t0 := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	var delivered []DriftEvent
	coalescer := newBurstCoalescer(5*time.Second, 50, func(_ context.Context, e DriftEvent) error {
		delivered = append(delivered, e)
		return nil
	}, nil)

	events := []DriftEvent{
		// Drain across two namespaces -> 1 group
		makeBurstEvent("d1", "ad1", "ada@example.com", "ns-a", "pods", "p1", "eviction", "create", "kubectl/v1.32", t0),
		makeBurstEvent("d2", "ad2", "ada@example.com", "ns-b", "pods", "p2", "eviction", "create", "kubectl/v1.32", t0.Add(time.Second)),
		// kubectl apply with same verb across two kinds in same namespace -> 1 group
		makeBurstEvent("b1", "ab1", "ada@example.com", "app", "deployments", "api", "", "patch", "kubectl/v1.32", t0),
		makeBurstEvent("b2", "ab2", "ada@example.com", "app", "services", "api", "", "patch", "kubectl/v1.32", t0.Add(time.Second)),
		// delete stays separate from batch-apply
		makeBurstEvent("x1", "ax1", "ada@example.com", "app", "configmaps", "old", "", "delete", "kubectl/v1.32", t0.Add(time.Second)),
		// Different actor -> separate group
		makeBurstEvent("o1", "ao1", "grace@example.com", "app", "deployments", "api", "", "patch", "kubectl/v1.32", t0.Add(time.Second)),
	}
	for _, ev := range events {
		_ = coalescer.Handle(context.Background(), ev)
	}
	acked, nacked := coalescer.Flush(context.Background(), false)
	if len(nacked) != 0 || len(acked) != len(events) {
		t.Fatalf("acked=%v nacked=%v, want all %d acked", acked, nacked, len(events))
	}
	if len(delivered) != 4 {
		t.Fatalf("len(delivered) = %d, want 4 (drain, batch-apply, delete, other-actor)", len(delivered))
	}
}

func TestBurstCoalescerNacksAllOnFailureAndOnAbort(t *testing.T) {
	t0 := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	failing := newBurstCoalescer(5*time.Second, 2, func(context.Context, DriftEvent) error {
		return errors.New("daemon down")
	}, nil)
	_ = failing.Handle(context.Background(), makeBurstEvent("f1", "af1", "ada@example.com", "ns", "pods", "p1", "", "delete", "", t0))
	_ = failing.Handle(context.Background(), makeBurstEvent("f2", "af2", "ada@example.com", "ns", "pods", "p2", "", "delete", "", t0))
	acked, nacked := failing.Flush(context.Background(), false)
	if len(acked) != 0 || !reflect.DeepEqual(nacked, []string{"af1", "af2"}) {
		t.Errorf("acked=%v nacked=%v, want [] and [af1 af2]", acked, nacked)
	}

	called := 0
	aborting := newBurstCoalescer(5*time.Second, 10, func(context.Context, DriftEvent) error {
		called++
		return nil
	}, nil)
	_ = aborting.Handle(context.Background(), makeBurstEvent("s1", "as1", "ada@example.com", "ns", "pods", "p1", "", "delete", "", t0))
	acked, nacked = aborting.Flush(context.Background(), true)
	if called != 0 {
		t.Errorf("next called %d times on aborted flush, want 0", called)
	}
	if len(acked) != 0 || !reflect.DeepEqual(nacked, []string{"as1"}) {
		t.Errorf("acked=%v nacked=%v, want [] and [as1]", acked, nacked)
	}

	// window == 0 bypasses coalescing immediately.
	immediate := 0
	disabled := newBurstCoalescer(0, 10, func(context.Context, DriftEvent) error {
		immediate++
		return nil
	}, nil)
	if err := disabled.Handle(context.Background(), makeBurstEvent("z1", "az1", "ada@example.com", "ns", "pods", "p1", "", "delete", "", t0)); err != nil {
		t.Errorf("disabled Handle returned %v, want nil", err)
	}
	if immediate != 1 {
		t.Errorf("immediate = %d, want 1", immediate)
	}
}

func TestBurstCoalescerOrderDoesNotDuplicateOnReopen(t *testing.T) {
	t0 := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	var delivered int
	coalescer := newBurstCoalescer(5*time.Second, 2, func(context.Context, DriftEvent) error {
		delivered++
		return nil
	}, nil)

	for i := 0; i < 5; i++ {
		id := string(rune('a' + i))
		_ = coalescer.Handle(context.Background(), makeBurstEvent("ins-"+id, "ack-"+id, "ada@example.com", "prod", "pods", "p-"+id, "", "delete", "", t0))
	}
	if len(coalescer.order) != 1 {
		t.Fatalf("len(order) = %d after reopening same key on maxSize, want 1", len(coalescer.order))
	}
	if delivered != 2 {
		t.Fatalf("delivered = %d before Flush, want 2", delivered)
	}

	acked, nacked := coalescer.Flush(context.Background(), false)
	if len(nacked) != 0 || len(acked) != 5 {
		t.Fatalf("acked=%v nacked=%v, want 5 acked", acked, nacked)
	}
	if delivered != 3 {
		t.Fatalf("delivered = %d after Flush, want 3", delivered)
	}
	if len(coalescer.order) != 0 || len(coalescer.inOrder) != 0 {
		t.Fatalf("order=%d inOrder=%d after Flush, want both 0", len(coalescer.order), len(coalescer.inOrder))
	}
}

func TestParseFlagsReadsEnvAndAllowsFlagOverride(t *testing.T) {
	t.Setenv(automationPrincipalsEnv, "bot@example.com")
	t.Setenv(humanDomainsEnv, "corp.example,eng.example")
	t.Setenv(burstWindowEnv, "12s")

	f, err := parseFlags([]string{"--project", "example-project"})
	if err != nil {
		t.Fatalf("parseFlags: %v", err)
	}
	if f.automationPrincipals != "bot@example.com" {
		t.Errorf("automationPrincipals = %q, want bot@example.com", f.automationPrincipals)
	}
	if f.humanDomains != "corp.example,eng.example" {
		t.Errorf("humanDomains = %q, want corp.example,eng.example", f.humanDomains)
	}
	if f.burstWindow != 12*time.Second {
		t.Errorf("burstWindow = %s, want 12s", f.burstWindow)
	}

	// Explicit CLI flags override environment variables.
	overridden, err := parseFlags([]string{
		"--project", "example-project",
		"--automation-principals", "override@example.com",
		"--human-domains", "other.example",
		"--burst-window", "0s",
	})
	if err != nil {
		t.Fatalf("parseFlags override: %v", err)
	}
	if overridden.automationPrincipals != "override@example.com" || overridden.humanDomains != "other.example" || overridden.burstWindow != 0 {
		t.Errorf("unexpected override flags: %+v", overridden)
	}

	// Invalid burst window env fails cleanly.
	t.Setenv(burstWindowEnv, "not-a-duration")
	if _, err := parseFlags([]string{"--project", "example-project"}); err == nil {
		t.Error("expected error on invalid DRIFT_DETECTOR_BURST_WINDOW")
	}
}

func TestBurstKeySeparatesVerbReconciledOwnReleaseAndBacklog(t *testing.T) {
	t0 := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	base := makeBurstEvent("i1", "a1", "ada@example.com", "prod", "deployments", "api", "", "create", "kubectl/v1.32", t0)
	diffVerb := base
	diffVerb.Record.InsertID = "i2"
	diffVerb.Record.Verb = "delete"
	reconciled := base
	reconciled.Record.InsertID = "i3"
	reconciled.Reconciled = true
	ownStart := base
	ownStart.Record.InsertID = "i4"
	ownStart.Digest = true
	ownStart.OwnRelease = ownReleaseObject
	ownStart.ReleaseRevision = "5"
	ownRev6 := ownStart
	ownRev6.Record.InsertID = "i5"
	ownRev6.ReleaseRevision = "6"
	ownEnd := ownStart
	ownEnd.Record.InsertID = "i7"
	ownEnd.ReleaseRevisionEnd = "5"
	ownCRD := ownStart
	ownCRD.Record.InsertID = "i8"
	ownCRD.OwnRelease = ownReleaseCRD
	backlog := base
	backlog.Record.InsertID = "i6"
	backlog.Digest = true
	backlog.Record.Backlog = true

	var delivered []DriftEvent
	coalescer := newBurstCoalescer(5*time.Second, 50, func(_ context.Context, e DriftEvent) error {
		delivered = append(delivered, e)
		return nil
	}, nil)
	for _, ev := range []DriftEvent{base, diffVerb, reconciled, ownStart, ownRev6, ownEnd, ownCRD, backlog} {
		_ = coalescer.Handle(context.Background(), ev)
	}
	coalescer.Flush(context.Background(), false)
	if len(delivered) != 8 {
		t.Fatalf("len(delivered) = %d, want 8 distinct groups", len(delivered))
	}
}

func TestLogDriftEventPreservesCoalescedInsertIDsInLogOnlyMode(t *testing.T) {
	t0 := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	e1 := makeBurstEvent("ins-1", "a1", "ada@example.com", "prod", "deployments", "api", "", "patch", "kubectl/v1.32", t0)
	e2 := makeBurstEvent("ins-2", "a2", "ada@example.com", "prod", "deployments", "web", "", "patch", "kubectl/v1.32", t0.Add(time.Second))
	merged := mergeBurst([]DriftEvent{e1, e2})

	logs := captureLog(t)
	handler := newDriftInjectHandler(nil)
	if err := handler.Handle(context.Background(), merged); err != nil {
		t.Fatalf("log-only Handle: %v", err)
	}
	out := logs.String()
	for _, want := range []string{"insert_id=ins-1", "insert_id=ins-2", "coalesced_insert_ids=[ins-2]", "coalesced_into=ins-1", "prod/deployments/web"} {
		if !strings.Contains(out, want) {
			t.Errorf("log output missing %q:\n%s", want, out)
		}
	}
}

func TestNonRetryable4xxAcksAndExpiredJoinBudgetStillFlushes(t *testing.T) {
	daemon, url := newFakeDaemon(t)
	daemon.mu.Lock()
	daemon.injectStatus = http.StatusRequestEntityTooLarge
	daemon.mu.Unlock()

	handler := handlerAgainst(t, url)
	coalescer := newBurstCoalescer(5*time.Second, 50, handler.Handle, handler.AlreadyInjected)
	filter := newDriftFilter(NewClassifier("", ""), newJoiner(nil, nil, nil, handler.AlreadyInjected, coalescer.Handle).Handle, false)

	src := &fakeSource{}
	sub := newSubscriber(src, filter.Handle, defaultMaxMessages, defaultBatchJoinBudget)
	sub.flushBatch = coalescer.Flush

	t0 := time.Date(2026, 12, 19, 10, 0, 0, 0, time.UTC)
	msg := receivedMessage{
		AckID: "ack-413",
		Data:  auditJSON(t, "ins-413", "ada@example.com", "io.k8s.apps.v1.deployments.patch", "apps/v1/namespaces/prod/deployments/api", "kubectl/v1.32", t0),
	}
	sub.processBatch(context.Background(), []receivedMessage{msg})
	if !reflect.DeepEqual(src.acked, []string{"ack-413"}) || len(src.nacked) != 0 {
		t.Fatalf("413 acked=%v nacked=%v, want [ack-413] and empty nacked", src.acked, src.nacked)
	}

	// Exhausted handleCtx (tiny joinBudget) must still flush buffered groups using a fresh flushCtx.
	var flushCtxErr error
	src2 := &fakeSource{}
	c2 := newBurstCoalescer(5*time.Second, 1, func(ctx context.Context, _ DriftEvent) error {
		flushCtxErr = ctx.Err()
		return flushCtxErr
	}, nil)
	sub2 := newSubscriber(src2, func(ctx context.Context, rec AuditRecord) error {
		time.Sleep(15 * time.Millisecond)
		return c2.Handle(ctx, DriftEvent{Record: rec, Outcome: joinEnriched})
	}, defaultMaxMessages, 5*time.Millisecond)
	sub2.flushBatch = c2.Flush
	sub2.flushBudget = time.Second
	sub2.processBatch(context.Background(), []receivedMessage{
		{AckID: "ack-flush", Data: auditJSON(t, "ins-f", "ada@example.com", "io.k8s.apps.v1.deployments.patch", "apps/v1/namespaces/prod/deployments/api", "kubectl/v1.32", t0)},
	})
	if flushCtxErr != nil {
		t.Fatalf("flush received expired context: %v", flushCtxErr)
	}
	if !reflect.DeepEqual(src2.acked, []string{"ack-flush"}) || len(src2.nacked) != 0 {
		t.Fatalf("expired joinBudget acked=%v nacked=%v, want [ack-flush] and empty", src2.acked, src2.nacked)
	}
}
