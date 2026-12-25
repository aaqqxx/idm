package download

import (
	"strconv"
	"strings"
	"testing"
	"time"
)

func TestLooksLikeNetscapeCookies(t *testing.T) {
	file := "# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t1999999999\tSID\tabc\n"
	if !LooksLikeNetscapeCookies(file) {
		t.Fatal("netscape header should be detected")
	}
	if LooksLikeNetscapeCookies("SID=abc; HSID=def") {
		t.Fatal("a Cookie header is not a cookies.txt file")
	}
}

func TestCookieHeaderForURLFiltersNetscape(t *testing.T) {
	future := time.Now().Add(24 * time.Hour).Unix()
	past := time.Now().Add(-24 * time.Hour).Unix()
	raw := strings.Join([]string{
		"# Netscape HTTP Cookie File",
		".youtube.com\tTRUE\t/\tTRUE\t" + strconv.FormatInt(future, 10) + "\tSID\tyoutube-sid",
		".youtube.com\tTRUE\t/\tTRUE\t" + strconv.FormatInt(past, 10) + "\tOLD\texpired",
		".example.com\tTRUE\t/\tFALSE\t" + strconv.FormatInt(future, 10) + "\tSID\tother-sid",
		"#HttpOnly_.youtube.com\tTRUE\t/\tTRUE\t" + strconv.FormatInt(future, 10) + "\tHSID\thttp-only",
	}, "\n")

	got := CookieHeaderForURL(raw, "https://www.youtube.com/watch?v=abc")
	if !strings.Contains(got, "SID=youtube-sid") || !strings.Contains(got, "HSID=http-only") {
		t.Fatalf("youtube cookies = %q", got)
	}
	if strings.Contains(got, "expired") || strings.Contains(got, "other-sid") {
		t.Fatalf("filtered cookies leaked: %q", got)
	}

	plain := CookieHeaderForURL("SID=abc", "https://www.youtube.com/watch?v=abc")
	if plain != "SID=abc" {
		t.Fatalf("header cookie = %q", plain)
	}
}
