package http

import "testing"

func TestAttachmentName(t *testing.T) {
	cases := map[string]string{
		"":                     "download",
		".":                    "download",
		"..":                   "download",
		"report.pdf":           "report.pdf",
		`../../etc/passwd`:     "passwd",
		"quote\"name;.bin":     "quotename.bin",
		"line\nbreak.txt":      "linebreak.txt",
		`C:\Users\a\video.mp4`: "video.mp4",
	}
	for in, want := range cases {
		if got := attachmentName(in); got != want {
			t.Errorf("attachmentName(%q) = %q, want %q", in, got, want)
		}
	}
}
