package http

import (
	"strings"
	"testing"
)

func TestParseCreateTaskAcceptsProtocolsAndOptions(t *testing.T) {
	got, err := parseCreateTask(createTaskBody{
		URL:                "FTPS://files.example/a.bin",
		PreferHeight:       1080,
		Proxy:              "socks5://127.0.0.1:1080",
		CookiesFromBrowser: "Chrome",
		MaxConnections:     4,
		Referer:            "https://example.com/page",
		Cookie:             "session=abc",
		Username:           "alice",
		Password:           "secret",
	})
	if err != nil {
		t.Fatal(err)
	}
	if got.URL != "ftps://files.example/a.bin" && got.URL != "FTPS://files.example/a.bin" {
		t.Fatalf("url = %s", got.URL)
	}
	if got.PreferHeight != 1080 || got.CookiesFromBrowser != "chrome" || got.MaxConnections != 4 {
		t.Fatalf("parsed = %+v", got)
	}
	if got.Proxy != "socks5://127.0.0.1:1080" {
		t.Fatalf("proxy = %s", got.Proxy)
	}
	if got.Referer != "https://example.com/page" || got.Cookie != "session=abc" || got.Username != "alice" || got.Password != "secret" {
		t.Fatalf("auth = %+v", got)
	}

	netscape := "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tabc\n"
	fileTask, err := parseCreateTask(createTaskBody{
		URL:    "https://www.youtube.com/watch?v=abc",
		Cookie: netscape,
	})
	if err != nil {
		t.Fatal(err)
	}
	if fileTask.Cookie != strings.TrimSpace(netscape) {
		t.Fatalf("netscape cookie = %q", fileTask.Cookie)
	}

	mirrored, err := parseCreateTask(createTaskBody{
		URL:     "https://a.example/file.bin",
		Mirrors: []string{"https://a.example/file.bin", " https://b.example/file.bin ", "ftp://c.example/file.bin"},
	})
	if err != nil {
		t.Fatal(err)
	}
	if len(mirrored.Mirrors) != 2 || mirrored.Mirrors[0] != "https://b.example/file.bin" || mirrored.Mirrors[1] != "ftp://c.example/file.bin" {
		t.Fatalf("mirrors = %#v", mirrored.Mirrors)
	}
}

func TestParseCreateTaskRejects(t *testing.T) {
	cases := []createTaskBody{
		{URL: "sftp://files.example/a"},
		{URL: "https://example.com/a", PreferHeight: 10},
		{URL: "https://example.com/a", Proxy: "file:///tmp/x"},
		{URL: "https://example.com/a", CookiesFromBrowser: "lynx"},
		{URL: "https://example.com/a", MaxConnections: 33},
		{URL: "https://example.com/a", Referer: "ftp://example.com/page"},
		{URL: "https://example.com/a", Cookie: "session=abc\r\nX-Injected: 1"},
		{URL: "https://example.com/a", Cookie: "# Netscape HTTP Cookie File\n"},
		{URL: "https://example.com/a", Password: "secret"},
		{URL: "https://example.com/a", Username: "alice\n", Password: "secret"},
		{URL: "https://example.com/a", Mirrors: []string{"sftp://files.example/a"}},
		{URL: "https://example.com/a", Mirrors: []string{"https://b.example/1", "https://b.example/2", "https://b.example/3", "https://b.example/4", "https://b.example/5", "https://b.example/6", "https://b.example/7", "https://b.example/8", "https://b.example/9"}},
	}
	for _, body := range cases {
		if _, err := parseCreateTask(body); err == nil {
			t.Fatalf("accepted %+v", body)
		}
	}
}
