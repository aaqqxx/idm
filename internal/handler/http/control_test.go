package http

import "testing"

func TestParseCreateTaskAcceptsProtocolsAndOptions(t *testing.T) {
	got, err := parseCreateTask(createTaskBody{
		URL:                "FTPS://files.example/a.bin",
		PreferHeight:       1080,
		Proxy:              "socks5://127.0.0.1:1080",
		CookiesFromBrowser: "Chrome",
		MaxConnections:     4,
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
}

func TestParseCreateTaskRejects(t *testing.T) {
	cases := []createTaskBody{
		{URL: "sftp://files.example/a"},
		{URL: "https://example.com/a", PreferHeight: 10},
		{URL: "https://example.com/a", Proxy: "file:///tmp/x"},
		{URL: "https://example.com/a", CookiesFromBrowser: "lynx"},
		{URL: "https://example.com/a", MaxConnections: 33},
	}
	for _, body := range cases {
		if _, err := parseCreateTask(body); err == nil {
			t.Fatalf("accepted %+v", body)
		}
	}
}
