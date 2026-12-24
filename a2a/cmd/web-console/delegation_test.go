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
	script := pageJS(t, "runTurn", "runTurnPlain", "followReply", "readBody", "MESSAGES_POLL_MS", "REPLY_FOLLOW_MS", "HTTP_SERVER_ERROR") + `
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

// Fail the pre-turn cursor, not a later read of the resulting history.
type failingCursor struct {
	hermesTransport
	failures int
}

func (f *failingCursor) RoundTrip(req *http.Request) (*http.Response, error) {
	if req.Method == http.MethodGet && req.URL.Query().Get("limit") == "1" && f.failures > 0 {
		f.failures--
		rec := httptest.NewRecorder()
		hermesError(rec, http.StatusBadGateway, "cursor unavailable")
		return rec.Result(), nil
	}
	return f.hermesTransport.RoundTrip(req)
}

func TestDelegatedReplyRequiresKnownCursor(t *testing.T) {
	for _, tc := range []struct {
		name     string
		stream   bool
		failures int
	}{
		{"plain transient", false, 1}, {"plain persistent", false, 2},
		{"stream transient", true, 1}, {"stream persistent", true, 2},
	} {
		t.Run(tc.name, func(t *testing.T) {
			const sid = defaultTestSessionID
			fake := newFakeHermes()
			fake.seed(sid, "api_server", "Web console")
			fake.post(sid, roleUser, "old question")
			fake.postTool(sid, roleTool, toolKanbanCreate, `{"ok":true,"task_id":"t_old"}`)
			fake.post(sid, roleUser, "[kanban] Task t_old completed.\nResult: old report")
			fake.post(sid, roleAssistant, "old answer")
			s := newServer(config{HermesURL: "http://agent", APIServerKey: testKey})
			s.client.Transport = &failingCursor{hermesTransport{fake}, tc.failures}
			fake.reply = "new answer"
			req := chatReq(`{"message":"new question"}`)
			if tc.stream {
				req = streamReq(`{"message":"new question"}`)
				fake.stream = "event: assistant.completed\ndata: {\"content\":\"new answer\"}\n\nevent: done\ndata: {}\n\n"
				fake.onChat = func(id string) {
					fake.post(id, roleUser, "new question")
					fake.post(id, roleAssistant, "new answer")
				}
			}
			rec := serve(s.routes(), req)
			posts := len(fake.chats) + fake.streams
			if tc.failures > 1 {
				if rec.Code != http.StatusBadGateway || posts != 0 || fake.creates != 0 {
					t.Fatalf("unreadable cursor: status %d, %d posts, %d creates: %s", rec.Code, posts, fake.creates, rec.Body.String())
				}
				return
			}
			if posts != 1 || rec.Code != http.StatusOK {
				t.Fatalf("cursor recovery: status %d, %d posts", rec.Code, posts)
			}
			var data map[string]any
			if tc.stream {
				events := readRelay(t, rec.Body.String())
				data = events[len(events)-1].data
			} else {
				data = decode[map[string]any](t, rec)
			}
			if data["reply"] != "new answer" || data["before_id"] != float64(4) || data["reply_id"] != float64(fake.nextID) || data["pending"] == true {
				t.Fatalf("cursor recovery returned another turn: %+v", data)
			}
		})
	}
}

// Run two copies of the page's state and poller. The reader's storage event
// arrives before the sender's read-only continuation returns its answer.
func TestPageTwoTabsDeliverTheSendersAnswer(t *testing.T) {
	script := `const sid="web-console-0123456789abcdef0123456789abcdef";
const answer={id:5,role:"assistant",author:"agent",content:"healthy"};
let stored;
function tab() {
 const t={id:sid, mark:2, markKnown:true, title:"check", started:true};
 let threads=[t], view="thread", activeId=sid;
 const inflight={}, shown=[];
 const fetchNewMessages=async t=>({messages:[answer].filter(m=>m.id>t.mark),latest_id:5});
 const saveThreads=()=>{stored=JSON.stringify(threads)};
 const threadsChanged=()=>{}, noteMessageActivity=()=>{}, refreshDelegationPills=()=>{};
 const deliver=(t,text)=>shown.push(text);
` + pageJS(t, "SESSION_ID_RE", "MAX_THREADS", "nowSeconds", "onScreen", "findThread", "parseThreads", "cleanThread", "sharedMarks", "mergeStoredThreads", "advanceMark", "showUpdates", "pollThread", "deliverDelegatedReply") + `
 return {t,inflight,shown,pollThread,mergeStoredThreads,deliverDelegatedReply};
}
(async()=>{
 const sender=tab(),reader=tab();
 sender.inflight[sid]={text:"check"};
 await reader.pollThread(reader.t);
 sender.mergeStoredThreads(stored);
 const outcome={reply:"healthy",reply_id:5,report_ids:[4]};
 await sender.deliverDelegatedReply(sender.t,outcome,null,"check");
 delete sender.inflight[sid];
 await sender.pollThread(sender.t);
 console.log(JSON.stringify([reader.shown,sender.shown,sender.t.mark]));
})();`
	if got, want := runPageJS(t, script), `[["healthy"],["healthy"],5]`; got != want {
		t.Fatalf("reader, sender, sender cursor = %s, want %s", got, want)
	}
}

func TestPagePendingHandoffReleasesBothComposers(t *testing.T) {
	script := pageJS(t, "MESSAGES_POLL_MS", "REPLY_FOLLOW_MS", "HTTP_SERVER_ERROR", "CONSOLE_HEADER", "STATUS_SENDING", "nowSeconds", "findThread", "isThreadBusy", "startInflight", "followReply", "runTurn", "submitMessage", "sendFromSide", "pollPane", "pollThread", "advanceMark", "showUpdates") + `
let now=0, posts=0, reads=0, refreshes=0;
Date.now=()=>now;
const setTimeout=(fn,ms)=>{now+=ms;fn()};
const activeId="s",t={id:activeId,title:"check",mark:0},threads=[t];
const pane={mode:"post",id:"k8s-evt-0000000a"};
const inflight={}, pending={}, lastTurnMeta={}, shown=[];
const handleSlashCommand=()=>false,isLocalSlashCommand=()=>false,onScreen=()=>true;
const setStatus=()=>{},addStep=()=>{},threadsChanged=()=>{},saveThreads=()=>{},showPending=()=>{},clearStream=()=>{},updateSideComposer=()=>{},pollChannels=()=>{},refreshDelegationPills=()=>{};
const $=()=>({value:"check"});
const appendMessage=(role,text,tag)=>shown.push([role,text,tag]);
const appendTo=(body,role,text,tag)=>{appendMessage(role,text,tag);return {dataset:{}}};
const refreshPane=async()=>{refreshes++;return true};
const fetchNewMessages=async()=>({latest_id:4,messages:[{id:4,role:"assistant",content:"late answer"}]});
const deliver=(t,text)=>shown.push(["agent",text]);
const settleAfterReply=async()=>{},reconcileTurnErrorMark=async()=>{};
const readSSE=async (data,send)=>send("reply",data);
const poll=id=>({session_id:id,reply_id:2,reply:"checking.",pending:true,poll_url:"/api/sessions/"+id+"/reply?turn=1"});
const fetch=async(url,opts={})=>{
 if(opts.method==="POST"){
  posts++; const id=JSON.parse(opts.body).session_id;
  return {ok:true,headers:{get:()=>"text/event-stream"},body:poll(id)};
 }
 const id=url.split("/")[3];reads++;
 // A sentinel keeps the pre-fix loop finite. The foreground must have
 // given way to normal background polling long before this answer.
 return {ok:true,json:async()=>reads>60?{session_id:id,reply_id:99,reply:"too late"}:poll(id)};
};
(async()=>{
 await submitMessage("check");
 const centreBounded=reads>0 && reads<60 && now<=REPLY_FOLLOW_MS;
 await pollThread(t);
 reads=0;
 const start=now;
 await sendFromSide();
 const old=refreshes;
 pollPane();
 console.log(JSON.stringify([
   posts,centreBounded,reads>0 && reads<60 && now-start<=REPLY_FOLLOW_MS,
   isThreadBusy(t),!!inflight[pane.id],refreshes>old,
   shown.filter(r=>r[1]==="late answer").length,
   shown.some(r=>r[1]==="too late"||r[1]==="checking."),
   shown.filter(r=>r[2]==="note").length,
 ]));
})();`
	if got, want := runPageJS(t, script), `[2,true,true,false,false,true,1,false,2]`; got != want {
		t.Fatalf("[posts, bounded centre, bounded side, centre busy, side busy, resumed side, late answers, false completion, notes] = %s, want %s", got, want)
	}
}

// After the foreground wait ends, another tab can see the report first.
// Its storage event must not let the sender skip a row it has never drawn.
func TestPageTwoTabsDeliverAfterForegroundWait(t *testing.T) {
	script := `const sid="web-console-0123456789abcdef0123456789abcdef";
let stored, now=0, posts=0;
const localStorage={setItem:(key,raw)=>{stored=raw},getItem:()=>stored};
Date.now=()=>now;
const setTimeout=(fn,ms)=>{now+=ms;fn()};
const rows=[];
function tab() {
 const t={id:sid,mark:0,markKnown:true,title:"check",started:true};
 let threads=[t],view="thread",activeId=sid;
 const inflight={},pending={},shown=[],after=[];
 const handleSlashCommand=()=>false,showPending=()=>{},threadsChanged=()=>{};
 const noteMessageActivity=()=>{},refreshDelegationPills=()=>{},setStatus=()=>{};
 const appendMessage=()=>{},deliver=(t,text)=>shown.push(text);
 const readSSE=async (data,send)=>send("reply",data);
 const handoff={session_id:sid,reply_id:2,reply:"checking.",pending:true,poll_url:"/api/sessions/"+sid+"/reply?turn=1"};
 const fetch=async(url,opts={})=>{
   if(opts.method==="POST") {
     posts++;
     return {ok:true,headers:{get:()=>"text/event-stream"},body:handoff};
   }
   if(url===handoff.poll_url) return {ok:true,json:async()=>handoff};
   const mark=Number(new URL(url,"http://localhost").searchParams.get("after"));
   after.push(mark);
   return {ok:true,json:async()=>({latest_id:rows.at(-1).id,messages:rows.filter(m=>m.id>mark)})};
 };
` + pageJS(t, "SESSION_ID_RE", "MAX_THREADS", "THREADS_KEY", "MESSAGES_POLL_MS", "REPLY_FOLLOW_MS", "HTTP_SERVER_ERROR", "CONSOLE_HEADER", "STATUS_SENDING", "nowSeconds", "onScreen", "findThread", "parseThreads", "cleanThread", "saveThreads", "sharedMarks", "mergeStoredThreads", "isThreadBusy", "startInflight", "followReply", "runTurn", "submitMessage", "advanceMark", "showUpdates", "fetchNewMessages", "pollThread") + `
 return {t,shown,after,saveThreads,mergeStoredThreads,send:()=>submitMessage("check"),poll:()=>pollThread(t),busy:()=>isThreadBusy(t)};
}
(async()=>{
 const sender=tab(),reader=tab();
 await sender.send();
 const released=!sender.busy()&&sender.t.mark===2;
 reader.t.mark=2;
 rows.push({id:5,role:"assistant",author:"agent",content:"late answer"});
 await reader.poll();
 sender.mergeStoredThreads(stored);
 // A local save before the poll must not roll back the shared high-water mark.
 sender.saveThreads();
 const shared=JSON.parse(stored)[0].mark;
 await sender.poll();
 rows.push({id:6,role:"assistant",author:"agent",content:"follow-up"});
 await reader.poll();
 sender.mergeStoredThreads(stored);
 await sender.poll();
 await sender.poll();
 console.log(JSON.stringify([posts,released,shared,reader.shown,sender.after,sender.shown]));
})();`
	if got, want := runPageJS(t, script), `[1,true,5,["late answer","follow-up"],[2,5,6],["late answer","follow-up"]]`; got != want {
		t.Fatalf("[posts, released, shared cursor, reader, sender cursors, sender] = %s, want %s", got, want)
	}
}
