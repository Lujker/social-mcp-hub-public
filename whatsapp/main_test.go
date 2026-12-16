package main

import (
	"bytes"
	"os"
	"path/filepath"
	"runtime"
	"testing"

	"go.mau.fi/whatsmeow/proto/waAdv"
	"go.mau.fi/whatsmeow/types"
)

// Reopen the real SQLite driver with fresh handles. The identity here is synthetic.
func TestReopenDevice(t *testing.T) {
	dir := filepath.Join(t.TempDir(), "whatsapp")
	if _, err := openStore(t.Context(), dir, false); err == nil {
		t.Fatal("serve must refuse an unpaired directory")
	}
	store, err := openStore(t.Context(), dir, true)
	if err != nil {
		t.Fatal(err)
	}
	device := store.NewDevice()
	id := types.NewJID("15550100101", types.DefaultUserServer)
	device.ID = &id
	device.Account = &waAdv.ADVSignedDeviceIdentity{
		Details: []byte{}, AccountSignature: make([]byte, 64), AccountSignatureKey: make([]byte, 32), DeviceSignature: make([]byte, 64),
	}
	if err = device.Save(t.Context()); err != nil {
		t.Fatal(err)
	}
	if err = store.Close(); err != nil {
		t.Fatal(err)
	}
	store, err = openStore(t.Context(), dir, false)
	if err != nil {
		t.Fatal(err)
	}
	defer store.Close()
	saved, err := store.GetFirstDevice(t.Context())
	if err != nil {
		t.Fatal(err)
	}
	if saved.ID == nil || *saved.ID != id || !bytes.Equal(saved.NoiseKey.Priv[:], device.NoiseKey.Priv[:]) {
		t.Fatal("device identity changed after reopen")
	}
	info, err := os.Stat(dir)
	if err != nil || (runtime.GOOS != "windows" && info.Mode().Perm() != 0700) {
		t.Fatal("account directory must be private")
	}
}
