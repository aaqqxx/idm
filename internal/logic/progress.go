package logic

import "github.com/maxuanquang/idm/internal/download"

// ProgressSnapshot is the metadata written while a transfer is in flight so
// the task list can show percent, speed and ETA without waiting for completion.
type ProgressSnapshot struct {
	Completed  int64   `json:"completed"`
	Total      int64   `json:"total"`
	Percent    float64 `json:"percent"`
	SpeedBps   int64   `json:"speed-bps"`
	ETASeconds int64   `json:"eta-seconds"`
	Active     int     `json:"active"`
	Segments   int     `json:"segments"`
	RemoteName string  `json:"remote-name,omitempty"`
	Stage      string  `json:"stage,omitempty"`
}

func progressSnapshot(p download.Progress) ProgressSnapshot {
	var pct float64
	if p.Total > 0 {
		pct = float64(p.Completed) / float64(p.Total) * 100
		if pct > 100 {
			pct = 100
		}
	}
	var eta int64
	if p.BytesPerS > 0 && p.Total > p.Completed {
		eta = (p.Total - p.Completed) / p.BytesPerS
	}
	return ProgressSnapshot{
		Completed:  p.Completed,
		Total:      p.Total,
		Percent:    pct,
		SpeedBps:   p.BytesPerS,
		ETASeconds: eta,
		Active:     p.Active,
		Segments:   p.Segments,
		RemoteName: p.Name,
		Stage:      p.Stage,
	}
}
