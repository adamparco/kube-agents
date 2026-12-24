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
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
	"testing/synctest"
	"time"
)

// The in-memory transport keeps the whole turn inside synctest's clock, so
// the real five and fifteen minute deadlines can expire without a sleep.
type hermesTransport struct{ *fakeHermes }

func (f hermesTransport) RoundTrip(req *http.Request) (*http.Response, error) {
	rec := httptest.NewRecorder()
	f.ServeHTTP(rec, req)
	return rec.Result(), nil
}

func TestDelegatedReplyOutlivesTheTurn(t *testing.T) {
	for _, stream := range []bool{false, true} {
		name := "plain"
		if stream {
			name = "stream"
		}
		t.Run(name, func(t *testing.T) {
			synctest.Test(t, func(t *testing.T) {
				fake := newFakeHermes()
				s := newServer(config{HermesURL: "http://agent", APIServerKey: testKey})
				s.client.Transport = hermesTransport{fake}
				s.delegationPollInterval = time.Minute
				h := s.routes()
				const sid = defaultTestSessionID
				const ack = "checking checkout."
				fake.reply, fake.toolName = ack, toolKanbanCreate
				fake.toolContent = `{"ok":true,"task_id":"t_check","other":"private tool output"}`
				req := chatReq(`{"message":"check checkout"}`)
				if stream {
					req = streamReq(`{"message":"check checkout"}`)
					fake.stream = "event: assistant.completed\ndata: {\"content\":\"checking checkout.\"}\n\nevent: done\ndata: {}\n\n"
					fake.onChat = func(id string) {
						fake.post(id, roleUser, "check checkout")
						fake.post(id, roleAssistant, nil)
						fake.postTool(id, roleTool, toolKanbanCreate, fake.toolContent)
						fake.post(id, roleAssistant, ack)
					}
				}
				rec := serve(h, req)
				if rec.Code != http.StatusOK || strings.Contains(rec.Body.String(), "private tool output") {
					t.Fatalf("POST status %d: %s", rec.Code, rec.Body.String())
				}
				var data map[string]any
				if stream {
					events := readRelay(t, rec.Body.String())
					for _, e := range events {
						if e.name == eventStep && e.data["state"] == stepStateFailed {
							t.Error("pending work shown as failed")
						}
					}
					last := events[len(events)-1]
					if last.name != eventReply {
						t.Fatalf("last frame = %+v", last)
					}
					data = last.data
				} else {
					data = decode[map[string]any](t, rec)
				}
				url, _ := data["poll_url"].(string)
				if data["pending"] != true || !strings.HasPrefix(url, "/api/sessions/"+sid+"/reply?") || data["reply"] != ack || data["reply_id"] != float64(4) || data["created"] != true {
					t.Fatalf("want pending ack and continuation, got %+v", data)
				}
				poll := func() map[string]any {
					t.Helper()
					rec := serve(h, httptest.NewRequest(http.MethodGet, "http://localhost:8080"+url, nil))
					if rec.Code != http.StatusOK || strings.Contains(rec.Body.String(), "private") {
						t.Fatalf("GET status %d: %s", rec.Code, rec.Body.String())
					}
					return decode[map[string]any](t, rec)
				}
				fake.post(sid, roleUser, "[kanban] Task t_other completed.\nResult: private unrelated work")
				fake.post(sid, roleAssistant, "unrelated answer")
				fake.post(sid, roleUser, "[kanban] Task t_check timed out; dispatcher will retry.")
				if got := poll(); got["pending"] != true || got["poll_url"] != url {
					t.Fatalf("unrelated or retrying work settled turn: %+v", got)
				}
				fake.post(sid, roleUser, "[kanban] Task t_check completed.\nResult: private draft")
				fake.post(sid, roleAssistant, "checkout is healthy.")
				fake.post(sid, roleUser, "another question")
				fake.post(sid, roleAssistant, "another answer")
				if got := poll(); got["pending"] == true || got["reply"] != "checkout is healthy." || got["reply_id"] != float64(9) {
					t.Fatalf("wrong delegated answer: %+v", got)
				}
				if len(fake.chats)+fake.streams != 1 {
					t.Fatal("resubmitted the original turn")
				}
			})
		})
	}
}

func TestDelegatedSummaryUsesTheReportsOwnCursor(t *testing.T) {
	fake, s := setupServer(t)
	fake.reply = "checking checkout."
	fake.toolName = toolKanbanCreate
	fake.toolContent = `{"ok":true,"task_id":"t_check"}`
	fake.onChat = func(sid string) {
		fake.mu.Lock()
		defer fake.mu.Unlock()
		fake.post(sid, roleUser, "[kanban] Task t_check completed.\nResult: checkout is healthy.\n\nThis is an automatic task-status notification.")
		fake.post(sid, roleAssistant, "[SILENT]")
		fake.post(sid, roleUser, "[kanban] Task t_other completed.\nResult: unrelated update")
		fake.post(sid, roleAssistant, "unrelated answer")
	}
	got := decode[chatResponse](t, serve(s.routes(), chatReq(`{"message":"check checkout"}`)))
	if got.Reply != "checkout is healthy." || got.ReplyID != 5 {
		t.Fatalf("want the summary with the notification's ID, got %+v", got)
	}
}

func TestPageFollowsPendingReplyWithoutReposting(t *testing.T) {
	script := pageJS(t, "runTurn", "runTurnPlain", "followReply", "readBody", "MESSAGES_POLL_MS", "HTTP_SERVER_ERROR") + `
const CONSOLE_HEADER = "X-Test";
const setStatus = () => {}, addStep = () => {}, unreachableText = () => "connection lost: ";
const setTimeout = fn => fn();
const readSSE = async (data, send) => send("reply", data);
const pending = { session_id:"s", reply:"checking.", pending:true, poll_url:"/api/sessions/s/reply?turn=3" };
let mode, requests, reads;
const fetch = async (url, options = {}) => {
 requests.push((options.method || "GET") + " " + url);
 if(url === "/api/chat/stream") {
  if (mode === "lost") throw new Error("connection lost");
  if (mode === "plain") return { status:405, text:async()=>"" };
  return {ok:true, headers:{get:()=>"text/event-stream"}, body:pending};
 }
 const data = url === "/api/chat" || !reads++ ? pending : {session_id:"s", reply:"healthy", reply_id:5};
 return {ok:true, text:async()=>JSON.stringify(data), json:async()=>data};
};
(async()=>{
 for(mode of ["stream", "plain", "lost"]) {
  requests=[]; reads=0;
  const got=await runTurn("s","check");
  console.log([got.error ? "error" : got.reply,...requests].join(" "));
 }
})();`
	const polls = " GET /api/sessions/s/reply?turn=3 GET /api/sessions/s/reply?turn=3"
	want := "healthy POST /api/chat/stream" + polls + "\nhealthy POST /api/chat/stream POST /api/chat" + polls + "\nerror POST /api/chat/stream"
	if got := runPageJS(t, script); got != want {
		t.Fatalf("browser delivery:\n%s\nwant:\n%s", got, want)
	}
}

func TestPageShowsOneReportOnReloadAndLateSynthesis(t *testing.T) {
	script := `const rows=[];
const $ = () => ({});
function appendTo(container, role, text) {
 const row = {text, remove(){ rows.splice(rows.indexOf(row),1); }};
 rows.push(row); return row;
}
const saveThreads = () => {}, threadsChanged = () => {}, refreshSkillsBars = () => {}, noteMessageActivity = () => {}, clearStream = () => {}, gatewayDoor = () => false, refreshDelegationPills = () => {}, nowSeconds = () => 42, onScreen = () => true;
let activeId, view;
` + pageJS(t, "openReport", "appendMessage", "deliverDelegatedReply", "activateThread", "advanceMark", "deliver", "showUpdates", "CARD_DONE_STATUS", "CARD_BLOCKED_STATUS", "cardOutcomeState") + `
const ack={id:2,role:"assistant",author:"agent",content:"checking."};
const report={id:3,role:"user",author:"kanban",content:"private notification",card:{task_id:"t_one",status:"completed",summary:"healthy"}};
const answer={id:4,role:"assistant",author:"agent",content:"all healthy"};
const t={id:"s",title:"check",mark:0};
activateThread(t,{messages:[ack,report],latest_id:3});
console.log(rows.map(r=>r.text).join(","));
showUpdates(t,[answer]);
console.log(rows.map(r=>r.text).join(","));
rows.length=0;
activateThread(t,{messages:[ack,report,answer],latest_id:4});
console.log(rows.map(r=>r.text).join(","));
rows.length=0;
const nextUser={id:5,role:"user",author:"user",content:"other question"};
const nextAnswer={...answer,id:6,content:"other answer"};
activateThread(t,{messages:[ack,report],latest_id:3});
showUpdates(t,[nextUser,nextAnswer]);
console.log(rows.map(r=>r.text).join(","));
rows.length=0;
const fetchNewMessages=async()=>({messages:[
 {...report,id:1}, {...answer,id:2,content:"earlier update"},
 {id:3,role:"user",author:"user",content:"check"}, {...ack,id:4},
 {...report,id:5}, {...answer,id:6},
]});
const another={id:"s",title:"check",mark:0};
const outcome={reply:"healthy",reply_id:5,report_ids:[5]};
(async()=>{
 await deliverDelegatedReply(another,outcome,null,"check");
 console.log(rows.map(r=>r.text).join(","));
})();`
	want := "checking.,healthy\nchecking.,all healthy\nchecking.,all healthy\nchecking.,healthy,other answer\nearlier update,all healthy"
	if got := runPageJS(t, script); got != want {
		t.Fatalf("visible answers:\n%s\nwant:\n%s", got, want)
	}
}

func TestGetDelegatedReplyIsScopedToADispatch(t *testing.T) {
	fake, s := setupServer(t)
	fake.seed("slack-1", "slack", "chat")
	const sid = defaultTestSessionID
	fake.seed(sid, "api_server", "Web console")
	fake.mu.Lock()
	fake.post(sid, roleUser, "check checkout")
	fake.postTool(sid, roleTool, toolKanbanCreate, `{"ok":true,"task_id":"t_check"}`)
	fake.postTool(sid, roleTool, toolKanbanCreate, `{"ok":true,"task_id":"t_2"}`)
	fake.post(sid, roleAssistant, "checking checkout.")
	fake.post(sid, roleUser, "[kanban] Task t_2 completed.\nResult: partial")
	fake.post(sid, roleAssistant, "only one card done")
	fake.mu.Unlock()
	h := s.routes()
	get := func(id, turn string) *httptest.ResponseRecorder {
		return serve(h, httptest.NewRequest(http.MethodGet, "http://localhost:8080/api/sessions/"+id+"/reply?turn="+turn, nil))
	}
	if rec := get("slack-1", "2"); rec.Code != http.StatusForbidden || fake.gets("slack-1") != 0 {
		t.Errorf("foreign session: status %d, reads %d", rec.Code, fake.gets("slack-1"))
	}
	for _, turn := range []string{"0", "-1", "abc"} {
		if rec := get(sid, turn); rec.Code != http.StatusBadRequest {
			t.Errorf("turn=%q: got status %d", turn, rec.Code)
		}
	}
	if rec := get(sid, "1"); rec.Code != http.StatusNotFound {
		t.Errorf("turn naming the wrong row: status %d", rec.Code)
	}
	if rec := get(sid, "2"); rec.Code != http.StatusOK || decode[map[string]any](t, rec)["pending"] != true || strings.Contains(rec.Body.String(), "partial") {
		t.Errorf("partially complete turn: status %d, body %s", rec.Code, rec.Body.String())
	}
	s.door = &consoleDoor{}
	if rec := get(sid, "2"); rec.Code != http.StatusForbidden {
		t.Errorf("agent API through the gateway door: status %d", rec.Code)
	}
}
