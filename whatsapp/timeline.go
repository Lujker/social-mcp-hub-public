package main

import (
	"database/sql"
	"errors"
	"os"
	"path/filepath"
	"time"

	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/types"
	"go.mau.fi/whatsmeow/types/events"
)

type timeline struct {
	*sql.DB
}

type event struct {
	Sequence    int64  `json:"sequence"`
	Kind        string `json:"kind"`
	MessageID   string `json:"message_id,omitempty"`
	Timestamp   int64  `json:"timestamp"`
	ReceiptType string `json:"receipt_type,omitempty"`
}

type message struct {
	ID        string `json:"id"`
	Text      string `json:"text"`
	Timestamp int64  `json:"timestamp"`
	Source    string `json:"source"`
	Truncated bool   `json:"truncated"`
}

type historyPage struct {
	Messages []message `json:"messages"`
}

type eventPage struct {
	Events []event `json:"events"`
	Cursor int64   `json:"cursor"`
	Gap    bool    `json:"gap"`
}

func openTimeline(dir string) (*timeline, error) {
	path := filepath.Join(dir, "timeline.db")
	file, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0600)
	if err != nil {
		return nil, err
	}
	err = file.Chmod(0600)
	_ = file.Close()
	if err != nil {
		return nil, err
	}
	dsn := sqliteURL(path, "_secure_delete=on")
	db, err := sql.Open("sqlite3", dsn.String())
	if err != nil {
		return nil, err
	}
	db.SetMaxOpenConns(1)
	_, err = db.Exec(`CREATE TABLE IF NOT EXISTS timeline (
		seq INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, ts INTEGER NOT NULL,
		message_id TEXT NOT NULL, body TEXT NOT NULL, truncated INTEGER NOT NULL, receipt TEXT NOT NULL);
		CREATE TRIGGER IF NOT EXISTS trim_timeline AFTER INSERT ON timeline BEGIN
			DELETE FROM timeline WHERE seq <= NEW.seq - 512;
		END;`)
	if err != nil {
		db.Close()
		return nil, err
	}
	return &timeline{db}, nil
}

func (t *timeline) record(kind string, ts time.Time, id, text, receipt string) error {
	runes := []rune(text)
	truncated := len(runes) > 4096
	if truncated {
		text = string(runes[:4096])
	}
	_, err := t.Exec("INSERT INTO timeline(kind,ts,message_id,body,truncated,receipt) VALUES(?,?,?,?,?,?)",
		kind, ts.Unix(), id, text, truncated, receipt)
	return err
}

func (t *timeline) history(limit int) (historyPage, error) {
	page := historyPage{Messages: []message{}}
	rows, err := t.Query(`SELECT message_id,body,ts,kind,truncated FROM (
		SELECT *, row_number() OVER (PARTITION BY message_id ORDER BY (kind='server_ack'),seq DESC) AS priority
		FROM timeline WHERE kind IN ('message_received','history_sync','server_ack')
	) WHERE priority=1 ORDER BY ts DESC,seq DESC LIMIT ?`, limit)
	if err != nil {
		return page, err
	}
	defer rows.Close()
	for rows.Next() {
		var m message
		if err := rows.Scan(&m.ID, &m.Text, &m.Timestamp, &m.Source, &m.Truncated); err != nil {
			return page, err
		}
		page.Messages = append(page.Messages, m)
	}
	return page, rows.Err()
}

func (t *timeline) events(after *int64, limit int) (eventPage, error) {
	page := eventPage{Events: []event{}}
	// A snapshot keeps gap detection and the returned cursor consistent during event capture.
	tx, err := t.Begin()
	if err != nil {
		return page, err
	}
	defer tx.Rollback()
	var first, last int64
	if err := tx.QueryRow("SELECT COALESCE(min(seq),0),COALESCE(max(seq),0) FROM timeline").Scan(&first, &last); err != nil {
		return page, err
	}
	start := max(int64(0), last-int64(limit))
	if after != nil {
		start = *after
		if start < 0 || start > last {
			return page, errors.New("invalid event cursor")
		}
		page.Gap = start < first-1
	}
	page.Cursor = start
	rows, err := tx.Query("SELECT seq,kind,ts,message_id,receipt FROM timeline WHERE seq>? ORDER BY seq LIMIT ?", start, limit)
	if err != nil {
		return page, err
	}
	defer rows.Close()
	for rows.Next() {
		var e event
		if err := rows.Scan(&e.Sequence, &e.Kind, &e.Timestamp, &e.MessageID, &e.ReceiptType); err != nil {
			return page, err
		}
		page.Events = append(page.Events, e)
		page.Cursor = e.Sequence
	}
	return page, rows.Err()
}

func selfChat(client *whatsmeow.Client, chat types.JID) bool {
	chat = chat.ToNonAD()
	return !chat.IsEmpty() && (chat == client.Store.GetJID().ToNonAD() || chat == client.Store.GetLID().ToNonAD())
}

func (t *timeline) recordMessage(client *whatsmeow.Client, m *events.Message, kind string) error {
	if !selfChat(client, m.Info.Chat) || m.Info.ID == "" || m.IsEphemeral || m.IsViewOnce || m.IsViewOnceV2 || m.IsViewOnceV2Extension {
		return nil
	}
	if meta := m.Info.DeviceSentMeta; meta != nil {
		destination, err := types.ParseJID(meta.DestinationJID)
		if err != nil || !selfChat(client, destination) {
			return nil
		}
	}
	body := m.Message.GetConversation()
	if body == "" {
		body = m.Message.GetExtendedTextMessage().GetText()
	}
	if body == "" {
		return nil
	}
	return t.record(kind, m.Info.Timestamp, m.Info.ID, body, "")
}

func (t *timeline) capture(client *whatsmeow.Client, evt any) error {
	switch e := evt.(type) {
	case *events.Connected:
		return t.record("connected", time.Now(), "", "", "")
	case *events.Disconnected:
		return t.record("disconnected", time.Now(), "", "", "")
	case *events.Message:
		return t.recordMessage(client, e, "message_received")
	case *events.HistorySync:
		for _, conv := range e.Data.GetConversations() {
			jid, err := types.ParseJID(conv.GetID())
			if err != nil || !selfChat(client, jid) {
				continue
			}
			for _, entry := range conv.GetMessages() {
				if m, err := client.ParseWebMessage(jid, entry.GetMessage()); err == nil {
					if err = t.recordMessage(client, m, "history_sync"); err != nil {
						return err
					}
				}
			}
		}
	case *events.Receipt:
		if !selfChat(client, e.Chat) {
			return nil
		}
		receipt := string(e.Type)
		if receipt == "" {
			receipt = "delivered"
		}
		for _, id := range e.MessageIDs {
			if err := t.record("receipt", e.Timestamp, id, "", receipt); err != nil {
				return err
			}
		}
	}
	return nil
}
