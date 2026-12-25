package http

import (
	"encoding/json"
	"net/http"
	"net/url"
	"strconv"
	"strings"

	"github.com/maxuanquang/idm/internal/download"
	"github.com/maxuanquang/idm/internal/generated/grpc/idm"
	"github.com/maxuanquang/idm/internal/logic"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protojson"
)

type createTaskBody struct {
	DownloadType       string   `json:"downloadType"`
	URL                string   `json:"url"`
	MaxConnections     int      `json:"maxConnections"`
	MaxBytesPerSecond  int64    `json:"maxBytesPerSecond"`
	PreferHeight       int      `json:"preferHeight"`
	Proxy              string   `json:"proxy"`
	CookiesFromBrowser string   `json:"cookiesFromBrowser"`
	Referer            string   `json:"referer"`
	Cookie             string   `json:"cookie"`
	Username           string   `json:"username"`
	Password           string   `json:"password"`
	Mirrors            []string `json:"mirrors"`
}

var cookieBrowsers = map[string]struct{}{
	"firefox": {}, "chrome": {}, "edge": {}, "chromium": {},
	"brave": {}, "opera": {}, "vivaldi": {}, "safari": {},
}

func (s *server) createTask(w http.ResponseWriter, r *http.Request) {
	token, ok := authToken(r)
	if !ok {
		http.Error(w, "unauthenticated", http.StatusUnauthorized)
		return
	}
	var body createTaskBody
	if err := json.NewDecoder(r.Body).Decode(&body); err != nil {
		http.Error(w, "invalid json", http.StatusBadRequest)
		return
	}
	parsed, err := parseCreateTask(body)
	if err != nil {
		http.Error(w, err.Error(), http.StatusBadRequest)
		return
	}

	out, err := s.tasks.CreateDownloadTask(r.Context(), logic.CreateDownloadTaskInput{
		Token:              token,
		Type:               idm.DownloadType_HTTP,
		URL:                parsed.URL,
		MaxConnections:     parsed.MaxConnections,
		MaxBytesPerSecond:  parsed.MaxBytesPerSecond,
		PreferHeight:       parsed.PreferHeight,
		Proxy:              parsed.Proxy,
		CookiesFromBrowser: parsed.CookiesFromBrowser,
		Referer:            parsed.Referer,
		Cookie:             parsed.Cookie,
		Username:           parsed.Username,
		Password:           parsed.Password,
		Mirrors:            parsed.Mirrors,
	})
	if err != nil {
		writeAPIError(w, err)
		return
	}
	blob, err := protojson.Marshal(&idm.CreateDownloadTaskResponse{DownloadTask: &out.DownloadTask})
	if err != nil {
		http.Error(w, "failed to encode download task", http.StatusInternalServerError)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(http.StatusOK)
	_, _ = w.Write(blob)
}

type parsedCreateTask struct {
	URL                string
	MaxConnections     int
	MaxBytesPerSecond  int64
	PreferHeight       int
	Proxy              string
	CookiesFromBrowser string
	Referer            string
	Cookie             string
	Username           string
	Password           string
	Mirrors            []string
}

func parseCreateTask(body createTaskBody) (parsedCreateTask, error) {
	parsed, err := url.ParseRequestURI(strings.TrimSpace(body.URL))
	scheme := ""
	if err == nil {
		scheme = strings.ToLower(parsed.Scheme)
	}
	if err != nil || parsed.Host == "" || (scheme != "http" && scheme != "https" && scheme != "ftp" && scheme != "ftps") {
		return parsedCreateTask{}, errString("url must be http, https, ftp, or ftps")
	}
	if body.DownloadType != "" && body.DownloadType != "HTTP" {
		return parsedCreateTask{}, errString("only HTTP downloads are supported")
	}
	if body.MaxConnections < 0 || body.MaxConnections > 32 {
		return parsedCreateTask{}, errString("maxConnections must be from 1 to 32")
	}
	if body.MaxBytesPerSecond < 0 {
		return parsedCreateTask{}, errString("maxBytesPerSecond must be zero or positive")
	}
	if body.PreferHeight != 0 && (body.PreferHeight < 144 || body.PreferHeight > 4320) {
		return parsedCreateTask{}, errString("preferHeight must be 0 or from 144 to 4320")
	}
	proxy := strings.TrimSpace(body.Proxy)
	if proxy != "" {
		pu, perr := url.Parse(proxy)
		pscheme := ""
		if perr == nil {
			pscheme = strings.ToLower(pu.Scheme)
		}
		if perr != nil || pu.Host == "" || (pscheme != "http" && pscheme != "https" && pscheme != "socks5" && pscheme != "socks5h") {
			return parsedCreateTask{}, errString("proxy must be an http, https, socks5, or socks5h URL")
		}
		proxy = pu.String()
	}
	browser := strings.ToLower(strings.TrimSpace(body.CookiesFromBrowser))
	if browser != "" {
		if _, ok := cookieBrowsers[browser]; !ok {
			return parsedCreateTask{}, errString("cookiesFromBrowser is not a supported browser")
		}
	}
	referer := strings.TrimSpace(body.Referer)
	if referer != "" {
		ref, rerr := url.Parse(referer)
		rscheme := ""
		if rerr == nil {
			rscheme = strings.ToLower(ref.Scheme)
		}
		if rerr != nil || ref.Host == "" || (rscheme != "http" && rscheme != "https") || len(referer) > 2048 {
			return parsedCreateTask{}, errString("referer must be an http or https URL")
		}
	}
	if strings.ContainsAny(body.Username, "\r\n") || strings.ContainsAny(body.Password, "\r\n") || strings.ContainsAny(body.Referer, "\r\n") {
		return parsedCreateTask{}, errString("referer, username, or password contains a line break")
	}
	cookie := strings.TrimSpace(body.Cookie)
	username := strings.TrimSpace(body.Username)
	password := body.Password
	if strings.ContainsRune(cookie, 0) {
		return parsedCreateTask{}, errString("cookie contains an invalid character")
	}
	if download.LooksLikeNetscapeCookies(cookie) {
		if len(cookie) > 256*1024 {
			return parsedCreateTask{}, errString("cookie file is too long")
		}
		if !download.HasNetscapeCookieRows(cookie) {
			return parsedCreateTask{}, errString("cookie file has no usable cookies")
		}
	} else {
		if strings.ContainsAny(cookie, "\r\n") {
			return parsedCreateTask{}, errString("cookie contains a line break")
		}
		if len(cookie) > 8192 {
			return parsedCreateTask{}, errString("cookie is too long")
		}
	}
	if len(username) > 256 || len(password) > 256 {
		return parsedCreateTask{}, errString("username or password is too long")
	}
	if password != "" && username == "" {
		return parsedCreateTask{}, errString("password requires a username")
	}
	mirrors, err := parseMirrors(parsed.String(), body.Mirrors)
	if err != nil {
		return parsedCreateTask{}, err
	}
	return parsedCreateTask{
		URL:                parsed.String(),
		MaxConnections:     body.MaxConnections,
		MaxBytesPerSecond:  body.MaxBytesPerSecond,
		PreferHeight:       body.PreferHeight,
		Proxy:              proxy,
		CookiesFromBrowser: browser,
		Referer:            referer,
		Cookie:             cookie,
		Username:           username,
		Password:           password,
		Mirrors:            mirrors,
	}, nil
}

func parseDownloadURL(raw string) (string, error) {
	parsed, err := url.ParseRequestURI(strings.TrimSpace(raw))
	scheme := ""
	if err == nil {
		scheme = strings.ToLower(parsed.Scheme)
	}
	if err != nil || parsed.Host == "" || (scheme != "http" && scheme != "https" && scheme != "ftp" && scheme != "ftps") {
		return "", errString("url must be http, https, ftp, or ftps")
	}
	return parsed.String(), nil
}

func parseMirrors(primary string, raw []string) ([]string, error) {
	if len(raw) > 8 {
		return nil, errString("at most 8 backup urls")
	}
	out := make([]string, 0, len(raw))
	seen := map[string]struct{}{primary: {}}
	for _, item := range raw {
		item = strings.TrimSpace(item)
		if item == "" {
			continue
		}
		normalized, err := parseDownloadURL(item)
		if err != nil {
			return nil, errString("backup url must be http, https, ftp, or ftps")
		}
		if _, ok := seen[normalized]; ok {
			continue
		}
		seen[normalized] = struct{}{}
		out = append(out, normalized)
	}
	return out, nil
}

type errString string

func (e errString) Error() string { return string(e) }

func (s *server) queueStatus(w http.ResponseWriter, r *http.Request) {
	token, ok := authToken(r)
	if !ok {
		http.Error(w, "unauthenticated", http.StatusUnauthorized)
		return
	}
	snap, err := s.tasks.QueueStatus(r.Context(), token)
	if err != nil {
		writeAPIError(w, err)
		return
	}
	w.Header().Set("Content-Type", "application/json")
	_ = json.NewEncoder(w).Encode(struct {
		Active    int `json:"active"`
		MaxActive int `json:"maxActive"`
		Waiting   int `json:"waiting"`
	}{
		Active:    snap.Active,
		MaxActive: snap.MaxActive,
		Waiting:   snap.Waiting,
	})
}

func (s *server) pauseTask(w http.ResponseWriter, r *http.Request) {
	token, ok := authToken(r)
	if !ok {
		http.Error(w, "unauthenticated", http.StatusUnauthorized)
		return
	}
	taskID, err := strconv.ParseUint(r.PathValue("download_task_id"), 10, 64)
	if err != nil || taskID == 0 {
		http.Error(w, "invalid download task id", http.StatusBadRequest)
		return
	}
	err = s.tasks.PauseDownloadTask(r.Context(), logic.PauseDownloadTaskInput{
		Token:          token,
		DownloadTaskID: taskID,
	})
	if err != nil {
		writeAPIError(w, err)
		return
	}
	w.WriteHeader(http.StatusNoContent)
}

func authToken(r *http.Request) (string, bool) {
	cookie, err := r.Cookie(AuthCookieName)
	if err != nil || cookie.Value == "" {
		return "", false
	}
	return cookie.Value, true
}

func writeAPIError(w http.ResponseWriter, err error) {
	code := http.StatusInternalServerError
	message := err.Error()
	if st, ok := status.FromError(err); ok {
		message = st.Message()
		switch st.Code() {
		case codes.Unauthenticated:
			code = http.StatusUnauthorized
		case codes.PermissionDenied:
			code = http.StatusForbidden
		case codes.NotFound:
			code = http.StatusNotFound
		case codes.FailedPrecondition, codes.InvalidArgument:
			code = http.StatusBadRequest
		default:
			code = http.StatusInternalServerError
		}
	}
	http.Error(w, message, code)
}
