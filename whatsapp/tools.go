package main

import (
	"cmp"
	"context"
	"errors"
	"slices"
	"strings"
	"unicode/utf8"

	"github.com/modelcontextprotocol/go-sdk/mcp"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/proto/waE2E"
	"go.mau.fi/whatsmeow/types"
)

type contact struct {
	ID   string `json:"id"`
	Name string `json:"name"`
}
type contactsPage struct {
	Contacts []contact `json:"contacts"`
	Matched  int       `json:"matched"`
}
type listInput struct {
	Limit int `json:"limit,omitempty"`
}
type contactsInput struct {
	Query string `json:"query,omitempty"`
	Limit int    `json:"limit,omitempty"`
}
type eventsInput struct {
	After *int64 `json:"after,omitempty"`
	Limit int    `json:"limit,omitempty"`
}
type sendResult struct {
	Status       string `json:"status"`
	ID           string `json:"id,omitempty"`
	Timestamp    int64  `json:"timestamp,omitempty"`
	HistorySaved bool   `json:"history_saved"`
}

func pageSize(input int) (int, error) {
	if input == 0 {
		return 20, nil
	}
	if input < 1 || input > 100 {
		return 0, errors.New("limit must be 1 through 100")
	}
	return input, nil
}

func filterContacts(contacts map[types.JID]types.ContactInfo, query string, limit int) contactsPage {
	query = strings.ToLower(strings.TrimSpace(query))
	matches := []contact{}
	for jid, c := range contacts {
		if jid.Server != types.DefaultUserServer && jid.Server != types.HiddenUserServer {
			continue
		}
		name := cmp.Or(c.FullName, c.FirstName, c.BusinessName, c.PushName)
		if strings.Contains(strings.ToLower(name), query) || strings.Contains(jid.String(), strings.TrimPrefix(query, "+")) {
			matches = append(matches, contact{jid.String(), name})
		}
	}
	slices.SortFunc(matches, func(a, b contact) int { return cmp.Or(strings.Compare(a.Name, b.Name), strings.Compare(a.ID, b.ID)) })
	return contactsPage{Contacts: matches[:min(len(matches), limit)], Matched: len(matches)}
}

func registerMessaging(server *mcp.Server, client *whatsmeow.Client, t *timeline, allowSend bool) {
	read := &mcp.ToolAnnotations{ReadOnlyHint: true}
	mcp.AddTool(server, &mcp.Tool{Name: "list_contacts", Description: "Search the linked device's synced contact cache by name or JID. Results can include known profiles outside the phone address book. Limit 1–100.", Annotations: read},
		func(ctx context.Context, _ *mcp.CallToolRequest, input contactsInput) (*mcp.CallToolResult, contactsPage, error) {
			limit, err := pageSize(input.Limit)
			if err != nil {
				return nil, contactsPage{}, err
			}
			contacts, err := client.Store.Contacts.GetAllContacts(ctx)
			if err != nil {
				return nil, contactsPage{}, errors.New("WhatsApp contact cache unavailable")
			}
			return nil, filterContacts(contacts, input.Query, limit), nil
		})
	mcp.AddTool(server, &mcp.Tool{Name: "get_history", Description: "Newest self-chat text messages from the linked device's bounded local timeline. source is history_sync, message_received or server_ack. server_ack stores outgoing text accepted by WhatsApp; other sources are received independently. Limit 1–100.", Annotations: read},
		func(_ context.Context, _ *mcp.CallToolRequest, input listInput) (*mcp.CallToolResult, historyPage, error) {
			limit, err := pageSize(input.Limit)
			if err != nil {
				return nil, historyPage{}, err
			}
			page, err := t.history(limit)
			return nil, page, err
		})
	mcp.AddTool(server, &mcp.Tool{Name: "get_events", Description: "Poll linked-device connection events, self-chat messages, receipts and send acknowledgements. Without after, returns latest events. Pass cursor as after for subsequent events. gap reports retention loss. Limit 1–100.", Annotations: read},
		func(_ context.Context, _ *mcp.CallToolRequest, input eventsInput) (*mcp.CallToolResult, eventPage, error) {
			limit, err := pageSize(input.Limit)
			if err != nil {
				return nil, eventPage{}, err
			}
			page, err := t.events(input.After, limit)
			return nil, page, err
		})
	if !allowSend {
		return
	}
	mcp.AddTool(server, &mcp.Tool{Name: "send_to_self", Description: "Send one plain text to the connected WhatsApp account's self-chat. No recipient argument. Unconfirmed delivery must be checked before retrying."},
		func(ctx context.Context, _ *mcp.CallToolRequest, input struct {
			Text string `json:"text"`
		}) (*mcp.CallToolResult, sendResult, error) {
			if strings.TrimSpace(input.Text) == "" || utf8.RuneCountInString(input.Text) > 4096 {
				return nil, sendResult{}, errors.New("text must contain 1–4096 characters")
			}
			own := client.Store.GetJID().ToNonAD()
			if own.IsEmpty() || own.Server != types.DefaultUserServer || !client.IsLoggedIn() {
				return nil, sendResult{}, errors.New("WhatsApp session unavailable")
			}
			resp, err := client.SendMessage(ctx, own, &waE2E.Message{Conversation: &input.Text})
			if err != nil {
				return nil, sendResult{Status: "unknown"}, nil
			}
			saved := t.record("server_ack", resp.Timestamp, resp.ID, input.Text, "") == nil
			return nil, sendResult{Status: "confirmed", ID: resp.ID, Timestamp: resp.Timestamp.Unix(), HistorySaved: saved}, nil
		})
}
