package logic

import (
	"encoding/json"
	"reflect"
	"testing"

	"github.com/maxuanquang/idm/internal/configs"
	"github.com/maxuanquang/idm/internal/download"
)

func TestTaskOptionsRoundTrip(t *testing.T) {
	opt := taskOptions{MaxConnections: 4, MaxBytesPerSecond: 800000}
	if got := taskOptionsFromMetadata(opt.metadataJSON()); !reflect.DeepEqual(got, opt) {
		t.Fatalf("round trip = %+v", got)
	}
	if (taskOptions{}).metadataJSON() != "{}" {
		t.Fatal("empty options should stay an empty object")
	}
}

func TestMergeMetadataKeepsLimits(t *testing.T) {
	existing := taskOptions{MaxConnections: 2, MaxBytesPerSecond: 1000}.metadataJSON()
	merged := mergeMetadata(existing, map[string]any{"error": "boom", "completed": 10})
	var obj map[string]any
	if err := json.Unmarshal([]byte(merged), &obj); err != nil {
		t.Fatal(err)
	}
	if obj["error"] != "boom" || obj[metaKeyMaxConnections] != float64(2) || obj["completed"] != float64(10) {
		t.Fatalf("merged = %s", merged)
	}
}

func TestIsFTPURL(t *testing.T) {
	if !isFTPURL("ftp://files.example/a.bin") || !isFTPURL("FTPS://Files.Example/a.bin") {
		t.Fatal("ftp and ftps should route to the ftp engine")
	}
	if isFTPURL("https://example.com/a.m3u8") || isFTPURL("not a url") {
		t.Fatal("http and junk are not ftp")
	}
}

func TestApplyTaskOptionsKeepsDefaults(t *testing.T) {
	base := configs.DefaultEngine().Normalize()
	eng := taskOptions{
		PreferHeight:       720,
		Proxy:              "http://127.0.0.1:7890",
		CookiesFromBrowser: "Chrome",
	}.apply(base)
	if eng.PreferHeight != 720 || eng.Proxy != "http://127.0.0.1:7890" || eng.CookiesFromBrowser != "chrome" {
		t.Fatalf("applied = %+v", eng)
	}
	if eng.MaxConnections != base.MaxConnections {
		t.Fatalf("default connections changed: %d", eng.MaxConnections)
	}
}

func TestApplyTaskOptionsSendsRequestAuth(t *testing.T) {
	eng := taskOptions{
		Referer:  "https://example.com/page",
		Cookie:   "session=abc",
		Username: "alice",
		Password: "secret",
	}.apply(configs.DefaultEngine().Normalize())
	if eng.Referer != "https://example.com/page" || len(eng.Cookies) != 1 || eng.Cookies[0] != "session=abc" {
		t.Fatalf("request auth = %+v", eng)
	}
	if eng.Username != "alice" || eng.Password != "secret" {
		t.Fatalf("credentials = %s", eng.Username)
	}
}

func TestPublicMetadataHidesSecrets(t *testing.T) {
	raw := taskOptions{
		Referer:  "https://example.com/page",
		Cookie:   "session=abc",
		Username: "alice",
		Password: "secret",
	}.metadataJSON()
	shown := publicMetadata(raw)
	var obj map[string]any
	if err := json.Unmarshal([]byte(shown), &obj); err != nil {
		t.Fatal(err)
	}
	if _, ok := obj["cookie"]; ok {
		t.Fatalf("cookie leaked: %s", shown)
	}
	if _, ok := obj["password"]; ok {
		t.Fatalf("password leaked: %s", shown)
	}
	if obj["has-cookie"] != true || obj["has-password"] != true || obj["username"] != "alice" || obj["referer"] != "https://example.com/page" {
		t.Fatalf("public metadata = %s", shown)
	}
	kept := taskOptionsFromMetadata(raw)
	if kept.Cookie != "session=abc" || kept.Password != "secret" {
		t.Fatalf("stored metadata lost secrets: %+v", kept)
	}
}

func TestSnapshotMetadataStampsOptions(t *testing.T) {
	raw, err := snapshotMetadata(progressSnapshot(download.Progress{Completed: 10, Total: 100, BytesPerS: 5}), taskOptions{MaxConnections: 8})
	if err != nil {
		t.Fatal(err)
	}
	opt := taskOptionsFromMetadata(raw)
	if opt.MaxConnections != 8 {
		t.Fatalf("options = %+v raw=%s", opt, raw)
	}
}

func TestSnapshotMetadataKeepsRequestAuth(t *testing.T) {
	want := taskOptions{Referer: "https://example.com/page", Cookie: "session=abc", Username: "alice", Password: "secret"}
	raw, err := snapshotMetadata(progressSnapshot(download.Progress{Completed: 10, Total: 100, BytesPerS: 5}), want)
	if err != nil {
		t.Fatal(err)
	}
	if got := taskOptionsFromMetadata(raw); !reflect.DeepEqual(got, want) {
		t.Fatalf("options = %+v raw=%s", got, raw)
	}
}
