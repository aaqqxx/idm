package logic

import (
	"encoding/json"
	"strings"

	"github.com/maxuanquang/idm/internal/configs"
)

// DownloadStatusPaused is a task that the user stopped. It is stored as 5 so
// the pending-task cron does not pick it up. The protobuf enum has no name
// for it; the list API therefore returns the number 5, and resume is a normal
// update back to Pending.
const DownloadStatusPaused uint16 = 5

const (
	metaKeyMaxConnections    = "max-connections"
	metaKeyMaxBytesPerSecond = "max-bytes-per-second"
)

// taskOptions are per-task limits captured at create time. Zero or empty
// means "use the server default".
type taskOptions struct {
	MaxConnections     int      `json:"max-connections,omitempty"`
	MaxBytesPerSecond  int64    `json:"max-bytes-per-second,omitempty"`
	PreferHeight       int      `json:"prefer-height,omitempty"`
	Proxy              string   `json:"proxy,omitempty"`
	CookiesFromBrowser string   `json:"cookies-from-browser,omitempty"`
	Referer            string   `json:"referer,omitempty"`
	Cookie             string   `json:"cookie,omitempty"`
	Username           string   `json:"username,omitempty"`
	Password           string   `json:"password,omitempty"`
	Mirrors            []string `json:"mirrors,omitempty"`
	MirrorNote         string   `json:"mirror-note,omitempty"`
}

func taskOptionsFromMetadata(raw string) taskOptions {
	var opt taskOptions
	if raw == "" {
		return opt
	}
	_ = json.Unmarshal([]byte(raw), &opt)
	return opt
}

func (o taskOptions) jsonObject() map[string]any {
	out := map[string]any{}
	if o.MaxConnections > 0 {
		out[metaKeyMaxConnections] = o.MaxConnections
	}
	if o.MaxBytesPerSecond > 0 {
		out[metaKeyMaxBytesPerSecond] = o.MaxBytesPerSecond
	}
	if o.PreferHeight > 0 {
		out["prefer-height"] = o.PreferHeight
	}
	if o.Proxy != "" {
		out["proxy"] = o.Proxy
	}
	if o.CookiesFromBrowser != "" {
		out["cookies-from-browser"] = o.CookiesFromBrowser
	}
	if o.Referer != "" {
		out["referer"] = o.Referer
	}
	if o.Cookie != "" {
		out["cookie"] = o.Cookie
	}
	if o.Username != "" {
		out["username"] = o.Username
	}
	if o.Password != "" {
		out["password"] = o.Password
	}
	if len(o.Mirrors) > 0 {
		out["mirrors"] = o.Mirrors
	}
	if o.MirrorNote != "" {
		out["mirror-note"] = o.MirrorNote
	}
	return out
}

// apply copies the limits the user set onto the engine config. Unset fields
// keep the server defaults already in eng.
func (o taskOptions) apply(eng configs.Engine) configs.Engine {
	if o.MaxConnections > 0 {
		eng.MaxConnections = o.MaxConnections
		if eng.HardCap > 0 && eng.MaxConnections > eng.HardCap {
			eng.MaxConnections = eng.HardCap
		}
	}
	if o.MaxBytesPerSecond > 0 {
		eng.MaxBytesPerSecond = o.MaxBytesPerSecond
	}
	if o.PreferHeight > 0 {
		eng.PreferHeight = o.PreferHeight
	}
	if proxy := strings.TrimSpace(o.Proxy); proxy != "" {
		eng.Proxy = proxy
	}
	if browser := strings.TrimSpace(o.CookiesFromBrowser); browser != "" {
		eng.CookiesFromBrowser = strings.ToLower(browser)
	}
	if referer := strings.TrimSpace(o.Referer); referer != "" {
		eng.Referer = referer
	}
	if cookie := strings.TrimSpace(o.Cookie); cookie != "" {
		eng.Cookies = []string{cookie}
	}
	if user := strings.TrimSpace(o.Username); user != "" {
		eng.Username = user
		eng.Password = o.Password
	}
	return eng
}

// publicMetadata removes secrets before a task is returned to the browser.
// The download worker still reads the stored metadata, including the cookie
// and password, so a retry can authenticate again.
func publicMetadata(raw string) string {
	if raw == "" {
		return raw
	}
	var obj map[string]any
	if err := json.Unmarshal([]byte(raw), &obj); err != nil || obj == nil {
		return raw
	}
	if cookie, _ := obj["cookie"].(string); cookie != "" {
		obj["has-cookie"] = true
	}
	if password, _ := obj["password"].(string); password != "" {
		obj["has-password"] = true
	}
	delete(obj, "cookie")
	delete(obj, "password")
	blob, err := json.Marshal(obj)
	if err != nil {
		return raw
	}
	return string(blob)
}

// isFTPURL reports ftp:// and ftps:// addresses. The download-type enum stays
// HTTP; the scheme picks the FTP engine.
func isFTPURL(raw string) bool {
	lower := strings.ToLower(strings.TrimSpace(raw))
	return strings.HasPrefix(lower, "ftp://") || strings.HasPrefix(lower, "ftps://")
}

func (o taskOptions) metadataJSON() string {
	extra := o.jsonObject()
	if len(extra) == 0 {
		return "{}"
	}
	blob, err := json.Marshal(extra)
	if err != nil {
		return "{}"
	}
	return string(blob)
}

// stampOptions copies per-task limits onto a metadata object so a progress
// snapshot does not forget the limits the user chose.
func stampOptions(dst map[string]any, opt taskOptions) {
	for k, v := range opt.jsonObject() {
		dst[k] = v
	}
}

func mergeMetadata(existing string, extra map[string]any) string {
	base := map[string]any{}
	if existing != "" {
		_ = json.Unmarshal([]byte(existing), &base)
	}
	if base == nil {
		base = map[string]any{}
	}
	for k, v := range extra {
		base[k] = v
	}
	blob, err := json.Marshal(base)
	if err != nil {
		return existing
	}
	return string(blob)
}

func snapshotMetadata(pSnapshot any, opt taskOptions) (string, error) {
	blob, err := json.Marshal(pSnapshot)
	if err != nil {
		return "", err
	}
	var obj map[string]any
	if err = json.Unmarshal(blob, &obj); err != nil {
		return "", err
	}
	stampOptions(obj, opt)
	out, err := json.Marshal(obj)
	if err != nil {
		return "", err
	}
	return string(out), nil
}
