package logic

import "encoding/json"

// DownloadStatusPaused is a task that the user stopped. It is stored as 5 so
// the pending-task cron does not pick it up. The protobuf enum has no name
// for it; the list API therefore returns the number 5, and resume is a normal
// update back to Pending.
const DownloadStatusPaused uint16 = 5

const (
	metaKeyMaxConnections    = "max-connections"
	metaKeyMaxBytesPerSecond = "max-bytes-per-second"
)

// taskOptions are per-task limits captured at create time. Zero means "use
// the server default".
type taskOptions struct {
	MaxConnections    int   `json:"max-connections,omitempty"`
	MaxBytesPerSecond int64 `json:"max-bytes-per-second,omitempty"`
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
	return out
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
