package http

import (
	"encoding/json"
	"net/http"
	"net/url"
	"strconv"
	"strings"

	"github.com/maxuanquang/idm/internal/generated/grpc/idm"
	"github.com/maxuanquang/idm/internal/logic"
	"google.golang.org/grpc/codes"
	"google.golang.org/grpc/status"
	"google.golang.org/protobuf/encoding/protojson"
)

type createTaskBody struct {
	DownloadType      string `json:"downloadType"`
	URL               string `json:"url"`
	MaxConnections    int    `json:"maxConnections"`
	MaxBytesPerSecond int64  `json:"maxBytesPerSecond"`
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
	parsed, err := url.ParseRequestURI(strings.TrimSpace(body.URL))
	scheme := ""
	if err == nil {
		scheme = strings.ToLower(parsed.Scheme)
	}
	if err != nil || parsed.Host == "" || (scheme != "http" && scheme != "https" && scheme != "ftp") {
		http.Error(w, "url must be http, https, or ftp", http.StatusBadRequest)
		return
	}
	if body.DownloadType != "" && body.DownloadType != "HTTP" {
		http.Error(w, "only HTTP downloads are supported", http.StatusBadRequest)
		return
	}
	if body.MaxConnections < 0 || body.MaxConnections > 32 {
		http.Error(w, "maxConnections must be from 1 to 32", http.StatusBadRequest)
		return
	}
	if body.MaxBytesPerSecond < 0 {
		http.Error(w, "maxBytesPerSecond must be zero or positive", http.StatusBadRequest)
		return
	}

	out, err := s.tasks.CreateDownloadTask(r.Context(), logic.CreateDownloadTaskInput{
		Token:             token,
		Type:              idm.DownloadType_HTTP,
		URL:               parsed.String(),
		MaxConnections:    body.MaxConnections,
		MaxBytesPerSecond: body.MaxBytesPerSecond,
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
