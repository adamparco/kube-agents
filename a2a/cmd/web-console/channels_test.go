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
	"fmt"
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

type channelList struct {
	Channel string          `json:"channel"`
	Posts   []recentSession `json:"posts"`
}

func channelReq(name string) *http.Request {
	return httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/channels/"+name+"/posts", nil)
}

func TestChannelsListTheirOwnKindOnly(t *testing.T) {
	fake, h := setup(t)
	fake.seed("k8s-evt-00000001", "api_server", "Triage k8s-evt-00000001")
	fake.seed("cron-sweep-20261006", "api_server", "Triage cron-sweep-20261006")
	fake.seed("slack-1", "slack", "Triage k8s-evt-00000002")
	fake.mu.Lock()
	fake.post("k8s-evt-00000001", "user", "Pod web-7 is crashlooping.\nDetail")
	fake.post("k8s-evt-00000001", "assistant", "Filed card t_1.")
	fake.post("k8s-evt-00000001", "user", "[kanban] card completed")
	fake.post("k8s-evt-00000001", "assistant", nil)
	fake.post("k8s-evt-00000001", "assistant", "Fixed: the image tag was wrong.")
	fake.post("slack-1", "user", "private question")
	fake.mu.Unlock()

	rec := serve(h, channelReq("alerts"))
	if rec.Code != http.StatusOK {
		t.Fatalf("status %d: %s", rec.Code, rec.Body.String())
	}
	if strings.Contains(rec.Body.String(), "private") {
		t.Errorf("a chat session reached a channel: %s", rec.Body.String())
	}
	got := decode[channelList](t, rec)
	posts := map[string]recentSession{}
	for _, p := range got.Posts {
		if p.Kind != kindEventTriage {
			t.Errorf("post %s has kind %s in #alerts", p.ID, p.Kind)
		}
		posts[p.ID] = p
	}
	if _, has := posts["slack-1"]; has || got.Channel != "alerts" {
		t.Fatalf("alerts = %+v, want no chat session", got)
	}
	sum := posts["k8s-evt-00000001"].Summary
	if sum == nil || sum.Latest != "Fixed: the image tag was wrong." || sum.Replies != 2 {
		t.Errorf("summary = %+v, want the newest reply and a count of 2", sum)
	}
	if n := fake.gets("slack-1"); n != 0 {
		t.Errorf("the console read a chat session %d times", n)
	}
	fake.mu.Lock()
	query := fake.lastListQuery
	fake.mu.Unlock()
	if !strings.Contains(query, "source="+sourceAPIServer) || !strings.Contains(query, fmt.Sprintf("limit=%d", channelListLimit)) {
		t.Errorf("list query = %q, want the gateway source and the channel limit", query)
	}

	sched := decode[channelList](t, serve(h, channelReq("scheduled")))
	if len(sched.Posts) != 1 || sched.Posts[0].ID != "cron-sweep-20261006" || sched.Posts[0].Kind != kindScheduled {
		t.Errorf("scheduled = %+v, want only cron-sweep-20261006", sched)
	}
}

func TestAlertSilentHandoffKeepsActivityNotAReply(t *testing.T) {
	// A drift alert can have four rows but no answer: prompt, tool call,
	// successful delegation and a silent planning turn.
	const id = "k8s-evt-685ea526"
	const subject = "Triage out-of-band change to qa/services/checkout on demo"
	const notice = "Sent to a specialist. No result is shown here. Reply in this thread for an update."
	fake, h := setup(t)
	fake.seed(id, "api_server", "Triage "+id)
	fake.mu.Lock()
	fake.post(id, "user", "- `title`: `"+subject+"`")
	fake.post(id, "assistant", nil)
	fake.postTool(id, "tool", "kanban_create", `{"ok":true,"task_id":"t_68ca84fd"}`)
	last := fake.post(id, "assistant", "[SILENT]")
	fake.mu.Unlock()

	posts := postsByID(decode[channelList](t, serve(h, channelReq("alerts"))))
	if sum := posts[id].Summary; sum == nil || sum.Subject != subject || sum.Latest != notice || sum.Replies != 0 {
		t.Errorf("alerts[%s] summary = %+v, want the subject, %q and no reply", id, sum, notice)
	}
	tr := decode[transcriptResponse](t, serve(h, transcriptReq(id)))
	if len(tr.Messages) != 2 || tr.LatestID != last {
		t.Fatalf("transcript(%s) = %+v, want prompt and handoff through %d", id, tr, last)
	}
	if m := tr.Messages[1]; m.Content != notice || len(m.Steps) != 1 || m.Steps[0].TaskID != "t_68ca84fd" {
		t.Errorf("transcript(%s) handoff = %+v, want the delegation step with %q", id, m, notice)
	}
}

func TestAlertWithoutReportDirectsReadersToChat(t *testing.T) {
	const id = "k8s-evt-748e46f1"
	const ack = "checking checkout-c648fc85-zwp8v."
	const receipt = `{"ok":true,"task_id":"t_1ebd0a38"}`
	const notice = "Sent to a specialist. No result is shown here. Check the original Slack thread."
	for _, tc := range []struct{ name, toolResult, text, want string }{
		{"ack", receipt, ack, notice},
		{"drift", receipt, "checking qa/deployments/checkout on demo.", notice},
		{"silent", receipt, "[SILENT]", notice},
		{"failed", `{"ok":false}`, ack, ack},
		{"answer", receipt, "The checkout pod can't mount its ConfigMap.", "The checkout pod can't mount its ConfigMap."},
	} {
		t.Run(tc.name, func(t *testing.T) {
			fake, s := setupServer(t)
			s.cfg.ChatPlatform = "Slack"
			h := s.routes()
			fake.seed(id, "api_server", "Triage "+id)
			fake.mu.Lock()
			fake.post(id, "user", "Triage the checkout pod")
			fake.post(id, "assistant", nil)
			fake.postTool(id, "tool", "kanban_create", tc.toolResult)
			fake.post(id, "assistant", tc.text)
			fake.mu.Unlock()

			posts := postsByID(decode[channelList](t, serve(h, channelReq("alerts"))))
			if sum := posts[id].Summary; sum == nil || sum.Latest != tc.want {
				t.Errorf("alerts[%s] for %q = %+v, want latest %q", id, tc.text, sum, tc.want)
			}
			tr := decode[transcriptResponse](t, serve(h, transcriptReq(id)))
			if len(tr.Messages) != 2 || tr.Messages[1].Content != tc.want {
				t.Errorf("transcript(%s) for %q = %+v, want %q after the prompt", id, tc.text, tr.Messages, tc.want)
			}
		})
	}
}

func TestAlertShowsSpecialistReportUntilSynthesis(t *testing.T) {
	const id = "k8s-evt-df026331"
	const ack = "checking qa/deployments/checkout on demo."
	const result = "The checkout pod can't mount its ConfigMap."
	fake, h := setup(t)
	fake.seed(id, "api_server", "Triage "+id)
	fake.mu.Lock()
	fake.post(id, "user", "Triage checkout")
	fake.postTool(id, "tool", "kanban_create", `{"ok":true,"task_id":"t_f1180a0e"}`)
	fake.post(id, "assistant", ack)
	fake.post(id, "user", "[kanban] Task t_other completed.\nResult: Unrelated result")
	fake.mu.Unlock()
	posts := postsByID(decode[channelList](t, serve(h, channelReq("alerts"))))
	if sum := posts[id].Summary; sum == nil || sum.Latest != ack || sum.Replies != 1 {
		t.Errorf("pending alerts[%s] summary = %+v, want only the acknowledgement", id, sum)
	}

	fake.mu.Lock()
	fake.post(id, "user", "[kanban] Task t_f1180a0e completed.\nAssignee: @platform\nResult: "+result+"\nDetails")
	last := fake.post(id, "assistant", " [silent]\n")
	fake.mu.Unlock()
	posts = postsByID(decode[channelList](t, serve(h, channelReq("alerts"))))
	if sum := posts[id].Summary; sum == nil || sum.Latest != result || sum.Replies != 2 {
		t.Errorf("completed alerts[%s] summary = %+v, want acknowledgement and report, latest %q", id, sum, result)
	}
	tr := decode[transcriptResponse](t, serve(h, transcriptReq(id)))
	if tr.LatestID != last || len(tr.Messages) != 4 || tr.Messages[3].Author != authorKanban {
		t.Errorf("transcript(%s) = %+v, want report last and cursor %d", id, tr, last)
	}

	const answer = "Restore the missing ConfigMap."
	fake.mu.Lock()
	fake.post(id, "assistant", answer)
	fake.post(id, "assistant", "[SILENT]")
	fake.mu.Unlock()
	posts = postsByID(decode[channelList](t, serve(h, channelReq("alerts"))))
	if sum := posts[id].Summary; sum == nil || sum.Latest != answer || sum.Replies != 3 {
		t.Errorf("final alerts[%s] summary = %+v, want latest %q and 3 replies", id, sum, answer)
	}
}

func TestPollHidesOnlyStandaloneAssistantSilence(t *testing.T) {
	const id = "web-console-0123456789abcdef0123456789abcdef"
	fake, h := setup(t)
	fake.seed(id, "api_server", "Web console")
	fake.mu.Lock()
	fake.post(id, "user", "[SILENT]")
	fake.post(id, "assistant", "[SILENT] is a marker.")
	last := fake.post(id, "assistant", "[SILENT]")
	fake.mu.Unlock()

	poll := decode[sessionMessagesResponse](t, serve(h, messagesReq(id, "")))
	if poll.LatestID != last || len(poll.Messages) != 2 || poll.Messages[0].Content != "[SILENT]" || poll.Messages[1].Content != "[SILENT] is a marker." {
		t.Errorf("messages(%s) = %+v, want user text and explanation with cursor %d", id, poll, last)
	}
}

func TestChannelsCapThePosts(t *testing.T) {
	fake, h := setup(t)
	for i := range channelPostsLimit + 5 {
		id := fmt.Sprintf("k8s-evt-%08x", i)
		fake.seed(id, "api_server", "Triage "+id)
	}
	got := decode[channelList](t, serve(h, channelReq("alerts")))
	if len(got.Posts) != channelPostsLimit {
		t.Errorf("%d posts, want %d", len(got.Posts), channelPostsLimit)
	}
}

func TestUnknownChannelIs404(t *testing.T) {
	_, h := setup(t)
	for _, name := range []string{"chat", "console", "other", "ALERTS"} {
		if rec := serve(h, channelReq(name)); rec.Code != http.StatusNotFound {
			t.Errorf("%s: status %d, want 404", name, rec.Code)
		}
	}
}

func TestChannelReportsAnUnreachableGateway(t *testing.T) {
	s := newServer(config{HermesURL: "http://127.0.0.1:1"})
	if rec := serve(s.routes(), channelReq("alerts")); rec.Code != http.StatusBadGateway {
		t.Errorf("status %d, want 502", rec.Code)
	}
}

func TestSummaryCacheKeepsOtherListsUnderTheCap(t *testing.T) {
	fake, h := setup(t)
	fake.seed("k8s-evt-00000001", "api_server", "Triage k8s-evt-00000001")
	fake.seed("cron-sweep-20261006", "api_server", "Triage cron-sweep-20261006")
	fake.mu.Lock()
	fake.post("cron-sweep-20261006", "user", "Run the policy sweep")
	fake.post("cron-sweep-20261006", "assistant", "No violations.")
	fake.mu.Unlock()

	serve(h, channelReq("scheduled"))
	reads := fake.gets("cron-sweep-20261006")
	serve(h, channelReq("alerts"))
	serve(h, channelReq("scheduled"))
	if n := fake.gets("cron-sweep-20261006"); n != reads {
		t.Errorf("listing another channel evicted the cached summary: %d reads, want %d", n, reads)
	}
}
