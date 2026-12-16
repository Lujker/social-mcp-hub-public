package main

import (
	"os"
	"path/filepath"
	"runtime"
	"testing"
	"time"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

func TestTimelineScopesEvidenceAndSurvivesRestart(t *testing.T) {
	dir := t.TempDir()
	cache, err := openTimeline(dir)
	if err != nil {
		t.Fatal(err)
	}
	own := types.NewJID("111", types.DefaultUserServer)
	lid := types.NewJID("444", types.HiddenUserServer)
	other := types.NewJID("222", types.DefaultUserServer)
	c := &whatsmeow.Client{Store: &store.Device{ID: &own, LID: lid}}
	stamp := time.Unix(100, 0)
	m := &events.Message{Message: &waE2E.Message{Conversation: new("fixture")}, Info: types.MessageInfo{
		ID: "sample", Timestamp: stamp, MessageSource: types.MessageSource{Chat: other}}}
	must := func(err error) {
		t.Helper()
		if err != nil {
			t.Fatal(err)
		}
	}
	must(cache.capture(c, m))
	m.Info.Chat = lid
	m.Info.DeviceSentMeta = &types.DeviceSentMeta{DestinationJID: other.String()}
	must(cache.capture(c, m))
	m.Info.DeviceSentMeta = nil
	m.IsEphemeral = true
	must(cache.capture(c, m))
	m.IsEphemeral = false
	must(cache.capture(c, m))
	must(cache.record("server_ack", stamp, "sample", "fixture", ""))
	r := &events.Receipt{MessageSource: types.MessageSource{Chat: other}, MessageIDs: []string{"sample"}, Timestamp: stamp}
	must(cache.capture(c, r))
	r.Chat = own
	must(cache.capture(c, r))
	must(cache.Close())
	cache, err = openTimeline(dir)
	must(err)
	defer cache.Close()
	info, err := os.Stat(filepath.Join(dir, "timeline.db"))
	must(err)
	if runtime.GOOS != "windows" && info.Mode().Perm() != 0600 {
		t.Fatal("cache file mode")
	}
	h, err := cache.history(10)
	must(err)
	if len(h.Messages) != 1 || h.Messages[0].Source != "message_received" || h.Messages[0].ID != "sample" {
		t.Fatalf("history: %+v", h)
	}
	first, err := cache.events(new(int64(0)), 1)
	must(err)
	next, err := cache.events(&first.Cursor, 2)
	must(err)
	if first.Cursor != 1 || next.Cursor != 3 || len(next.Events) != 2 || next.Events[0].Kind != "server_ack" || next.Events[1].ReceiptType != "delivered" {
		t.Fatalf("events: %+v %+v", first, next)
	}
	_, err = cache.Exec(`WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM n WHERE i<514)
		INSERT INTO timeline(kind,ts,message_id,body,truncated,receipt) SELECT 'connected',100,'','',0,'' FROM n`)
	must(err)
	page, err := cache.events(&next.Cursor, 1)
	must(err)
	if !page.Gap {
		t.Fatal("expired cursor must expose eviction")
	}
}

func TestContactsBoundedAndSendPermission(t *testing.T) {
	contacts := map[types.JID]types.ContactInfo{
		types.NewJID("100", types.DefaultUserServer): {FullName: "Alice"},
		types.NewJID("101", types.HiddenUserServer):  {FirstName: "Alice B."},
		types.NewJID("102", types.GroupServer):       {PushName: "Alice group"}}
	page := filterContacts(contacts, "ALICE", 1)
	if page.Matched != 2 || len(page.Contacts) != 1 || page.Contacts[0].Name != "Alice" {
		t.Fatalf("%+v", page)
	}
	for _, allowSend := range []bool{false, true} {
		server := mcp.NewServer(&mcp.Implementation{Name: "fixture", Version: "1"}, nil)
		registerMessaging(server, nil, nil, allowSend)
		left, right := mcp.NewInMemoryTransports()
		ss, err := server.Connect(t.Context(), left, nil)
		if err != nil {
			t.Fatal(err)
		}
		client := mcp.NewClient(&mcp.Implementation{Name: "test", Version: "1"}, nil)
		cs, err := client.Connect(t.Context(), right, nil)
		if err != nil {
			t.Fatal(err)
		}
		catalog, err := cs.ListTools(t.Context(), nil)
		if err != nil {
			t.Fatal(err)
		}
		found := false
		for _, tool := range catalog.Tools {
			if tool.Name == "send_to_self" {
				found = true
			}
		}
		if found != allowSend {
			t.Fatal("write permission mismatch")
		}
		if allowSend {
			result, err := cs.CallTool(t.Context(), &mcp.CallToolParams{Name: "send_to_self", Arguments: map[string]any{"text": "fixture", "to": "other@example.invalid"}})
			if err == nil && !result.IsError {
				t.Fatal("accepted explicit recipient")
			}
		}
		cs.Close()
		ss.Close()
	}
}
