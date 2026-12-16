// The panel starts login, the gateway owns serve, and logout runs after serve stops.
package main

import (
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"net/url"
	"os"
	"os/signal"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	_ "github.com/mattn/go-sqlite3"
	"github.com/modelcontextprotocol/go-sdk/mcp"
	"go.mau.fi/whatsmeow"
	"go.mau.fi/whatsmeow/store"
	"go.mau.fi/whatsmeow/store/sqlstore"
)

func sqliteURL(path, query string) url.URL {
	path = filepath.ToSlash(path)
	if !strings.HasPrefix(path, "/") {
		path = "/" + path
	}
	return url.URL{Scheme: "file", Path: path, RawQuery: query}
}

func openStore(ctx context.Context, dir string, pairing bool) (*sqlstore.Container, error) {
	if !filepath.IsAbs(dir) {
		return nil, errors.New("account directory must be absolute")
	}
	db := filepath.Join(dir, "session.db")
	if pairing {
		if err := os.MkdirAll(dir, 0700); err != nil {
			return nil, err
		}
	} else if _, err := os.Stat(db); err != nil {
		return nil, errors.New("saved WhatsApp session missing")
	}
	dsn := sqliteURL(db, "_foreign_keys=on")
	return sqlstore.New(ctx, "sqlite3", dsn.String(), nil)
}

func pair(ctx context.Context, client *whatsmeow.Client) error {
	if client.Store.ID != nil {
		return errors.New("device already paired")
	}
	qrs, err := client.GetQRChannel(ctx)
	if err != nil {
		return err
	}
	if err = client.ConnectContext(ctx); err != nil {
		return err
	}
	output := json.NewEncoder(os.Stdout)
	for item := range qrs {
		switch item.Event {
		case whatsmeow.QRChannelEventCode:
			if err := output.Encode(map[string]string{"qr": item.Code}); err != nil {
				return err
			}
		case whatsmeow.QRChannelSuccess.Event:
			// PairSuccess follows the durable save and remote pairing handshake. The gateway reconnects.
			if client.Store.ID != nil {
				return nil
			}
			return errors.New("paired device did not connect")
		default:
			return errors.New("pairing did not complete")
		}
	}
	return errors.New("QR expired")
}

type profile struct {
	ID string `json:"id"`
}

func run(ctx context.Context, action, dir string) error {
	if action != "login" && action != "serve" && action != "logout" {
		return errors.New("unknown action")
	}
	store, err := openStore(ctx, dir, action == "login")
	if err != nil {
		return err
	}
	defer store.Close()
	device, err := store.GetFirstDevice(ctx)
	if err != nil {
		return err
	}
	client := whatsmeow.NewClient(device, nil)
	defer client.Disconnect()
	if action == "login" {
		return pair(ctx, client)
	}
	if device.ID == nil {
		if action == "logout" {
			// A confirmed logout deletes the stored device before the gateway saves its config.
			return nil
		}
		return errors.New("device requires pairing")
	}
	var messages *timeline
	if action == "serve" {
		messages, err = openTimeline(dir)
		if err != nil {
			return err
		}
		defer messages.Close()
		handler := client.AddEventHandler(func(evt any) {
			if err := messages.capture(client, evt); err != nil {
				fmt.Fprintln(os.Stderr, "WhatsApp timeline event could not be saved")
			}
		})
		defer client.RemoveEventHandler(handler)
	}
	if err := client.ConnectContext(ctx); err != nil {
		return err
	}
	if !client.WaitForConnection(25 * time.Second) {
		return errors.New("saved WhatsApp device did not connect")
	}
	if action == "logout" {
		timeout, cancel := context.WithTimeout(ctx, 20*time.Second)
		defer cancel()
		return client.Logout(timeout)
	}
	id := device.ID.ToNonAD().String()
	server := mcp.NewServer(&mcp.Implementation{Name: "whatsapp", Version: "1.0.0"}, nil)
	mcp.AddTool(server, &mcp.Tool{Name: "get_me", Description: "Get the connected WhatsApp account ID.",
		Annotations: &mcp.ToolAnnotations{ReadOnlyHint: true}}, func(ctx context.Context, req *mcp.CallToolRequest, input struct{}) (*mcp.CallToolResult, profile, error) {
		if !client.IsConnected() || !client.IsLoggedIn() {
			return nil, profile{}, errors.New("WhatsApp session disconnected")
		}
		return nil, profile{ID: id}, nil
	})
	registerMessaging(server, client, messages, os.Getenv("WHATSAPP_SELF_SEND") == "1")
	return server.Run(ctx, &mcp.StdioTransport{})
}

func main() {
	protectNewFiles()
	store.SetOSInfo("Social MCP Hub", [3]uint32{1, 0, 0})
	if len(os.Args) != 3 {
		fmt.Fprintln(os.Stderr, "usage: social-whatsapp login|serve|logout /path/to/whatsapp")
		os.Exit(2)
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()
	if err := run(ctx, os.Args[1], os.Args[2]); err != nil {
		// Network and library errors may contain device identifiers.
		fmt.Fprintln(os.Stderr, "WhatsApp operation failed")
		os.Exit(1)
	}
}
