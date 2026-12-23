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
	"strings"
	"time"
)

const (
	// defaultBurstWindow groups rapid writes from the same actor into one
	// coalesced drift event when they arrive inside this interval.
	defaultBurstWindow = 5 * time.Second

	// burstWindowCeiling caps --burst-window so buffering stays well inside the
	// subscription's ack deadline and batch join budget.
	burstWindowCeiling = 60 * time.Second

	// defaultBurstMaxSize bounds how many individual DriftEvents can merge into
	// a single coalesced payload before it is flushed immediately.
	defaultBurstMaxSize = 50

	// evictionSubresource is the Kubernetes subresource recorded by
	// `kubectl drain`. Evictions span namespaces on a node, so they coalesce
	// cluster-wide per actor rather than per namespace.
	evictionSubresource = "eviction"

	// Synthetic burst kind buckets for drain and multi-kind batch apply.
	burstKindEviction   = "eviction"
	burstKindBatchApply = "batch-apply"

	// User-agent prefixes/substrings associated with declarative multi-object
	// applies (for example `kubectl apply -f dir/` or `helm upgrade`).
	batchApplyAgentKubectl = "kubectl"
	batchApplyAgentHelm    = "helm"

	verbCreate = "create"
	verbUpdate = "update"
	verbPatch  = "patch"
	verbApply  = "apply"
)

type burstKey struct {
	project               string
	location              string
	cluster               string
	principal             string
	namespace             string
	kind                  string
	verb                  string
	reconciled            bool
	ownRelease            ownReleaseKind
	ownReleaseRevision    string
	ownReleaseRevisionEnd string
	backlog               bool
	digest                bool
	outOfScope            bool
}

type burstGroup struct {
	key     burstKey
	firstAt time.Time
	lastAt  time.Time
	events  []DriftEvent
	ackIDs  []string
}

func isBatchApply(record AuditRecord) bool {
	if record.Resource.Namespace == "" {
		return false
	}
	switch record.Verb {
	case verbCreate, verbUpdate, verbPatch, verbApply:
	default:
		return false
	}
	ua := strings.ToLower(record.UserAgent)
	return strings.Contains(ua, batchApplyAgentKubectl) || strings.Contains(ua, batchApplyAgentHelm)
}

func burstKeyFor(event DriftEvent) burstKey {
	record := event.Record
	key := burstKey{
		project:               record.Project,
		location:              record.Location,
		cluster:               record.Cluster,
		principal:             record.Principal,
		namespace:             record.Resource.Namespace,
		kind:                  record.Resource.Resource,
		verb:                  record.Verb,
		reconciled:            event.Reconciled,
		ownRelease:            event.OwnRelease,
		ownReleaseRevision:    event.ReleaseRevision,
		ownReleaseRevisionEnd: event.ReleaseRevisionEnd,
		backlog:               record.Backlog,
		digest:                event.Digest,
		outOfScope:            event.OutOfScope,
	}
	if record.Resource.Subresource == evictionSubresource {
		key.namespace = ""
		key.kind = burstKindEviction
		return key
	}
	if isBatchApply(record) {
		key.kind = burstKindBatchApply
	}
	return key
}

func mergeBurst(events []DriftEvent) DriftEvent {
	primary := events[0]
	if len(events) <= 1 {
		return primary
	}
	primary.Coalesced = append([]DriftEvent(nil), events[1:]...)
	return primary
}

// burstCoalescer buffers rapid DriftEvents sharing a burstKey inside one pull
// batch and flushes each group as a single coalesced DriftEvent, settling all
// member AckIDs together based on delivery success.
type burstCoalescer struct {
	window          time.Duration
	maxSize         int
	next            driftEventHandler
	alreadyInjected func(insertID string) bool
	now             func() time.Time

	groups       map[burstKey]*burstGroup
	inOrder      map[burstKey]bool
	order        []burstKey
	pendingFlush []*burstGroup
	settledAck   []string
	settledNack  []string
}

func newBurstCoalescer(
	window time.Duration,
	maxSize int,
	next driftEventHandler,
	alreadyInjected func(insertID string) bool,
) *burstCoalescer {
	if maxSize <= 0 {
		maxSize = defaultBurstMaxSize
	}
	return &burstCoalescer{
		window:          window,
		maxSize:         maxSize,
		next:            next,
		alreadyInjected: alreadyInjected,
		groups:          map[burstKey]*burstGroup{},
		inOrder:         map[burstKey]bool{},
	}
}

func (c *burstCoalescer) clock() time.Time {
	if c.now == nil {
		return time.Now()
	}
	return c.now()
}

// Handle buffers event under its burstKey and returns errDeferred, or forwards
// immediately when coalescing is disabled or the record was already injected.
func (c *burstCoalescer) Handle(ctx context.Context, event DriftEvent) error {
	if c.window <= 0 {
		return c.next(ctx, event)
	}
	if c.alreadyInjected != nil && event.Record.InsertID != "" && c.alreadyInjected(event.Record.InsertID) {
		return c.next(ctx, event)
	}
	ts := event.Record.Timestamp
	if ts.IsZero() {
		ts = c.clock()
	}
	key := burstKeyFor(event)
	group := c.groups[key]
	if group != nil && (ts.Sub(group.firstAt) > c.window || group.firstAt.Sub(ts) > c.window) {
		if ctx.Err() != nil {
			c.pendingFlush = append(c.pendingFlush, group)
		} else {
			c.flushGroup(ctx, group, false)
		}
		delete(c.groups, key)
		group = nil
	}
	if group == nil {
		group = &burstGroup{key: key, firstAt: ts, lastAt: ts}
		c.groups[key] = group
		if !c.inOrder[key] {
			c.order = append(c.order, key)
			c.inOrder[key] = true
		}
	}
	group.events = append(group.events, event)
	if event.Record.AckID != "" {
		group.ackIDs = append(group.ackIDs, event.Record.AckID)
	}
	if ts.After(group.lastAt) {
		group.lastAt = ts
	}
	if len(group.events) >= c.maxSize {
		if ctx.Err() != nil {
			c.pendingFlush = append(c.pendingFlush, group)
		} else {
			c.flushGroup(ctx, group, false)
		}
		delete(c.groups, key)
	}
	return errDeferred
}

// Flush delivers every remaining buffered group (unless aborted is true, in
// which case all buffered AckIDs are returned as nacked without invoking next)
// and returns all AckIDs settled during the batch.
func (c *burstCoalescer) Flush(ctx context.Context, aborted bool) (acked []string, nacked []string) {
	for _, group := range c.pendingFlush {
		c.flushGroup(ctx, group, aborted)
	}
	c.pendingFlush = nil
	for _, key := range c.order {
		if group, ok := c.groups[key]; ok {
			c.flushGroup(ctx, group, aborted)
			delete(c.groups, key)
		}
		delete(c.inOrder, key)
	}
	c.order = nil
	acked = c.settledAck
	nacked = c.settledNack
	c.settledAck = nil
	c.settledNack = nil
	return acked, nacked
}

func (c *burstCoalescer) flushGroup(ctx context.Context, group *burstGroup, aborted bool) {
	if len(group.events) == 0 {
		return
	}
	if aborted {
		c.settledNack = append(c.settledNack, group.ackIDs...)
		return
	}
	if err := c.next(ctx, mergeBurst(group.events)); err != nil {
		c.settledNack = append(c.settledNack, group.ackIDs...)
		return
	}
	c.settledAck = append(c.settledAck, group.ackIDs...)
}
