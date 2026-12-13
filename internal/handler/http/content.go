package http

import (
	"fmt"
	"io"
	"net/http"
	"net/url"
	"path"
	"strconv"
	"strings"

	"github.com/maxuanquang/idm/internal/logic"
	"go.uber.org/zap"
)

func (s *server) serveTaskContent(w http.ResponseWriter, r *http.Request) {
	taskID, err := strconv.ParseUint(r.PathValue("download_task_id"), 10, 64)
	if err != nil || taskID == 0 {
		http.Error(w, "invalid download task id", http.StatusBadRequest)
		return
	}

	cookie, err := r.Cookie(AuthCookieName)
	if err != nil || cookie.Value == "" {
		http.Error(w, "unauthenticated", http.StatusUnauthorized)
		return
	}

	file, err := s.tasks.GetDownloadTaskFile(r.Context(), logic.GetDownloadTaskFileInput{
		Token:          cookie.Value,
		DownloadTaskID: taskID,
	})
	if err != nil {
		http.Error(w, "file is not available", http.StatusNotFound)
		return
	}
	defer file.Reader.Close()

	name := attachmentName(file.FileName)
	contentType := file.ContentType
	if contentType == "" {
		contentType = "application/octet-stream"
	}
	w.Header().Set("Content-Type", contentType)
	w.Header().Set("Content-Disposition", fmt.Sprintf(
		"attachment; filename=\"%s\"; filename*=UTF-8''%s",
		name,
		url.PathEscape(name),
	))
	w.Header().Set("X-Content-Type-Options", "nosniff")
	if _, err = io.Copy(w, file.Reader); err != nil {
		s.logger.Warn("copy download task", zap.Uint64("download_task_id", taskID), zap.Error(err))
	}
}

// attachmentName keeps a download name safe to put in a Content-Disposition header.
func attachmentName(name string) string {
	name = path.Base(strings.ReplaceAll(name, "\\", "/"))
	name = strings.Map(func(r rune) rune {
		if r < 32 || r == '"' || r == ';' {
			return -1
		}
		return r
	}, name)
	name = strings.TrimSpace(name)
	if name == "" || name == "." || name == ".." {
		return "download"
	}
	return name
}
