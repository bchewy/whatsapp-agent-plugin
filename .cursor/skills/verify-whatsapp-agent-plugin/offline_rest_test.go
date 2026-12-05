package main

import (
	"context"
	"os"
	"os/signal"
	"syscall"
	"testing"

	"go.mau.fi/whatsmeow"
)

// This file is overlaid into the bridge package by verify.py. The client
// remains disconnected for the lifetime of the production REST server.
func TestServeOfflineREST(t *testing.T) {
	port := bridgePort()
	if port == 8080 || os.Getenv("WHATSAPP_MCP_STORE_DIR") == "" || os.Getenv("WHATSAPP_BRIDGE_SUPPRESS_QR") != "1" {
		t.Fatal("offline REST requires the verification store, port and QR suppression")
	}
	ctx, stop := signal.NotifyContext(context.Background(), os.Interrupt, syscall.SIGTERM)
	defer stop()

	store, err := NewMessageStore()
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()

	if err := startRESTServer(new(whatsmeow.Client), store, newHealthState(), port); err != nil {
		t.Fatal(err)
	}
	<-ctx.Done()
}
