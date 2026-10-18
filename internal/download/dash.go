package download

import (
	"encoding/xml"
	"fmt"
	"math"
	"net/url"
	"strconv"
	"strings"
	"time"
)

// ISO 8601 duration parsing for MPD (@mediaPresentationDuration, @duration).
func parseISODuration(s string) (time.Duration, error) {
	s = strings.TrimSpace(s)
	if s == "" {
		return 0, fmt.Errorf("dash: empty duration")
	}
	// Fast path: plain seconds.
	if d, err := time.ParseDuration(s); err == nil {
		return d, nil
	}
	if !strings.HasPrefix(s, "P") {
		return 0, fmt.Errorf("dash: unsupported duration %q", s)
	}

	negative := false
	rest := s[1:]
	// Years/months are ambiguous; DASH streams in the wild use D/H/M/S only.
	var total time.Duration
	num := strings.Builder{}
	inTime := false
	for i := 0; i < len(rest); i++ {
		c := rest[i]
		switch {
		case c >= '0' && c <= '9' || c == '.':
			num.WriteByte(c)
		case c == 'T':
			inTime = true
		case c == '-':
			negative = true
		default:
			f, err := strconv.ParseFloat(num.String(), 64)
			num.Reset()
			if err != nil {
				continue
			}
			switch c {
			case 'D':
				total += time.Duration(f * 24 * float64(time.Hour))
			case 'H':
				total += time.Duration(f * float64(time.Hour))
			case 'M':
				if inTime {
					total += time.Duration(f * float64(time.Minute))
				}
			case 'S':
				total += time.Duration(f * float64(time.Second))
			}
		}
	}
	if negative {
		total = -total
	}
	return total, nil
}

// MPD is a minimal but practical DASH manifest model: enough to enumerate
// segments for SegmentTemplate (number- and time-based) and SegmentList.
type MPD struct {
	XMLName                     xml.Name    `xml:"MPD"`
	MediaPresentationDuration   string      `xml:"mediaPresentationDuration,attr"`
	Type                        string      `xml:"type,attr"`
	Periods                     []MPDPeriod `xml:"Period"`
	BaseURL                     string      `xml:"BaseURL"`
	MediaPresentationDurationTS time.Duration
}

type MPDPeriod struct {
	ID               string             `xml:"id,attr"`
	Duration         string             `xml:"duration,attr"`
	AdaptationSets   []MPDAdaptationSet `xml:"AdaptationSet"`
	SegmentTemplate  *MPDSegmentTemplate `xml:"SegmentTemplate"`
	BaseURL          string             `xml:"BaseURL"`
}

type MPDAdaptationSet struct {
	MimeType        string              `xml:"mimeType,attr"`
	Codecs          string              `xml:"codecs,attr"`
	Lang            string              `xml:"lang,attr"`
	Width           int                 `xml:"width,attr"`
	Height          int                 `xml:"height,attr"`
	MaxWidth        int                 `xml:"maxWidth,attr"`
	MaxHeight       int                 `xml:"maxHeight,attr"`
	ContentType     string              `xml:"contentType,attr"`
	Representations []MPDRepresentation `xml:"Representation"`
	SegmentTemplate *MPDSegmentTemplate `xml:"SegmentTemplate"`
	BaseURL         string              `xml:"BaseURL"`
}

type MPDRepresentation struct {
	ID             string              `xml:"id,attr"`
	Bandwidth      int                 `xml:"bandwidth,attr"`
	Codecs         string              `xml:"codecs,attr"`
	MimeType       string              `xml:"mimeType,attr"`
	Width          int                 `xml:"width,attr"`
	Height         int                 `xml:"height,attr"`
	BaseURL        string              `xml:"BaseURL"`
	SegmentTemplate *MPDSegmentTemplate `xml:"SegmentTemplate"`
	SegmentList    *MPDSegmentList     `xml:"SegmentList"`
}

type MPDSegmentTemplate struct {
	Media          string `xml:"media,attr"`
	Initialization string `xml:"initialization,attr"`
	Timescale      int64  `xml:"timescale,attr"`
	Duration       int64  `xml:"duration,attr"`
	StartNumber    int64  `xml:"startNumber,attr"`
	PresentationTimeOffset int64 `xml:"presentationTimeOffset,attr"`
	SegmentTimeline *MPDSegmentTimeline `xml:"SegmentTimeline"`
}

type MPDSegmentTimeline struct {
	S []MPDS `xml:"S"`
}

type MPDS struct {
	T int64 `xml:"t,attr"`
	D int64 `xml:"d,attr"`
	R int   `xml:"r,attr"`
}

type MPDSegmentList struct {
	Initialization *MPDURL `xml:"Initialization"`
	SegmentURLs    []MPDURL `xml:"SegmentURL"`
	Duration       int64   `xml:"duration,attr"`
	Timescale      int64   `xml:"timescale,attr"`
}

type MPDURL struct {
	Media      string `xml:"media,attr"`
	SourceURL  string `xml:"sourceURL,attr"`
	Range      string `xml:"range,attr"`
}

// DASHTrack is a resolved, downloadable rendition plus its segment plan.
type DASHTrack struct {
	ID           string
	Bandwidth    int
	Width        int
	Height       int
	MimeType     string
	Codecs       string
	InitURL      string
	SegmentURLs  []string
	TotalSeconds float64
}

// LooksLikeDASH reports whether body is an MPD document.
func LooksLikeDASH(body []byte) bool {
	s := strings.TrimSpace(string(body))
	return strings.HasPrefix(s, "<?xml") && strings.Contains(s, "<MPD")
}

// ParseDASH parses an MPD and enumerates a track's segments. manifestURL
// resolves relative references. preferHeight selects a video rendition; zero
// picks the highest bandwidth video track.
func ParseDASH(body []byte, manifestURL string, preferHeight int) (*DASHTrack, error) {
	var mpd MPD
	if err := xml.Unmarshal(body, &mpd); err != nil {
		return nil, fmt.Errorf("dash: parse MPD: %w", err)
	}
	if len(mpd.Periods) == 0 {
		return nil, fmt.Errorf("dash: MPD has no periods")
	}

	base, err := url.Parse(manifestURL)
	if err != nil {
		return nil, fmt.Errorf("dash: bad manifest URL: %w", err)
	}
	resolve := func(ref string) string {
		if ref == "" {
			return ""
		}
		u, err := url.Parse(ref)
		if err != nil {
			return ref
		}
		return base.ResolveReference(u).String()
	}

	pd, _ := parseISODuration(mpd.MediaPresentationDuration)

	// Collect candidate video tracks across all periods. Multi-period content
	// with identical tracks concatenates; per-period tracks are appended in
	// order, which is correct for the common case.
	type cand struct {
		track *DASHTrack
	}
	var cands []cand

	for pi := range mpd.Periods {
		period := &mpd.Periods[pi]
		periodDur := pd
		if period.Duration != "" {
			if d, derr := parseISODuration(period.Duration); derr == nil {
				periodDur = d
			}
		}
		periodBase := manifestURL
		if period.BaseURL != "" {
			periodBase = resolve(period.BaseURL)
			if pb, e := url.Parse(periodBase); e == nil {
				base = pb
			}
		}
		_ = periodBase

		for ai := range period.AdaptationSets {
			as := &period.AdaptationSets[ai]
			if !isVideoAdaptation(as) {
				continue
			}
			for ri := range as.Representations {
				rep := &as.Representations[ri]
				tmpl := rep.SegmentTemplate
				if tmpl == nil {
					tmpl = as.SegmentTemplate
				}
				if tmpl == nil {
					tmpl = period.SegmentTemplate
				}
				if tmpl == nil && rep.SegmentList == nil {
					continue
				}

				tr := &DASHTrack{
					ID:        rep.ID,
					Bandwidth: rep.Bandwidth,
					MimeType:  firstNonEmpty(rep.MimeType, as.MimeType),
					Codecs:    firstNonEmpty(rep.Codecs, as.Codecs),
				}
				tr.Width = firstPositive(rep.Width, as.Width, as.MaxWidth)
				tr.Height = firstPositive(rep.Height, as.Height, as.MaxHeight)

				repBase := periodBase
				if rep.BaseURL != "" {
					repBase = resolve(rep.BaseURL)
				}

				switch {
				case rep.SegmentList != nil:
					if err := fillFromSegmentList(tr, rep.SegmentList, repBase, resolve); err != nil {
						continue
					}
				default:
					if err := fillFromTemplate(tr, tmpl, rep, repBase, resolve, periodDur); err != nil {
						continue
					}
				}
				if len(tr.SegmentURLs) == 0 {
					continue
				}
				tr.TotalSeconds = periodDur.Seconds()
				cands = append(cands, cand{track: tr})
			}
		}
	}

	if len(cands) == 0 {
		return nil, fmt.Errorf("dash: no downloadable video track found")
	}

	// Pick by requested height, else the highest bandwidth.
	var chosen *DASHTrack
	if preferHeight > 0 {
		for _, c := range cands {
			t := c.track
			if t.Height <= 0 || t.Height > preferHeight {
				continue
			}
			if chosen == nil || t.Height > chosen.Height ||
				(t.Height == chosen.Height && t.Bandwidth > chosen.Bandwidth) {
				chosen = t
			}
		}
	}
	if chosen == nil {
		for _, c := range cands {
			if chosen == nil || c.track.Bandwidth > chosen.Bandwidth {
				chosen = c.track
			}
		}
	}
	return chosen, nil
}

func isVideoAdaptation(as *MPDAdaptationSet) bool {
	if strings.EqualFold(as.ContentType, "video") {
		return true
	}
	mt := strings.ToLower(as.MimeType)
	if strings.HasPrefix(mt, "video/") {
		return true
	}
	// Some manifests omit both and rely on the representation mime type.
	for _, r := range as.Representations {
		if strings.HasPrefix(strings.ToLower(r.MimeType), "video/") {
			return true
		}
	}
	return false
}

func fillFromSegmentList(tr *DASHTrack, sl *MPDSegmentList, base string, resolve func(string) string) error {
	if sl.Initialization != nil {
		ref := firstNonEmpty(sl.Initialization.SourceURL, sl.Initialization.Media)
		if ref != "" {
			tr.InitURL = resolve(joinURL(base, ref))
		}
	}
	for _, s := range sl.SegmentURLs {
		ref := firstNonEmpty(s.Media, s.SourceURL)
		if ref == "" {
			continue
		}
		tr.SegmentURLs = append(tr.SegmentURLs, resolve(joinURL(base, ref)))
	}
	return nil
}

func fillFromTemplate(tr *DASHTrack, tmpl *MPDSegmentTemplate, rep *MPDRepresentation,
	base string, resolve func(string) string, periodDur time.Duration) error {
	tokens := map[string]string{
		"$RepresentationID$": rep.ID,
		"$Bandwidth$":        strconv.Itoa(rep.Bandwidth),
	}

	if tmpl.Initialization != "" {
		tr.InitURL = resolve(joinURL(base, expandTemplate(tmpl.Initialization, tokens, 0, 0)))
	}

	timescale := tmpl.Timescale
	if timescale <= 0 {
		timescale = 1
	}
	startNumber := tmpl.StartNumber
	if startNumber <= 0 {
		startNumber = 1
	}

	// Timeline-based templates enumerate explicit segment runs.
	if tmpl.SegmentTimeline != nil && len(tmpl.SegmentTimeline.S) > 0 {
		var (
			cur   int64
			number = startNumber
		)
		for _, s := range tmpl.SegmentTimeline.S {
			if s.T > 0 {
				cur = s.T
			}
			repeat := s.R
			if repeat < 0 {
				// Unbounded repeats: fill to the period duration.
				if periodDur > 0 && s.D > 0 {
					remaining := periodDur.Seconds()*float64(timescale) - float64(cur)
					repeat = int(math.Ceil(remaining/float64(s.D))) - 1
					if repeat < 0 {
						repeat = 0
					}
				} else {
					repeat = 0
				}
			}
			for i := 0; i <= repeat; i++ {
				ref := expandTemplate(tmpl.Media, tokens, number, cur)
				if ref != "" {
					tr.SegmentURLs = append(tr.SegmentURLs, resolve(joinURL(base, ref)))
				}
				number++
				cur += s.D
			}
		}
		return nil
	}

	// Number-based templates: count comes from duration/timescale.
	if tmpl.Duration <= 0 || periodDur <= 0 {
		return fmt.Errorf("dash: template without timeline needs @duration and a period duration")
	}
	segDur := float64(tmpl.Duration) / float64(timescale)
	count := int(math.Ceil(periodDur.Seconds() / segDur))
	for i := 0; i < count; i++ {
		number := startNumber + int64(i)
		timeVal := tmpl.PresentationTimeOffset + int64(i)*tmpl.Duration
		ref := expandTemplate(tmpl.Media, tokens, number, timeVal)
		if ref == "" {
			continue
		}
		tr.SegmentURLs = append(tr.SegmentURLs, resolve(joinURL(base, ref)))
	}
	return nil
}

// expandTemplate substitutes $Number$/$Time$ plus fixed tokens and handles the
// printf-style width form ("$Number%05d$").
func expandTemplate(tmpl string, tokens map[string]string, number, timeVal int64) string {
	out := tmpl
	for k, v := range tokens {
		out = strings.ReplaceAll(out, k, v)
	}

	out = replaceNumberToken(out, "Number", number)
	out = replaceNumberToken(out, "Time", timeVal)
	out = replaceNumberToken(out, "Bandwidth", 0)
	return out
}

// replaceNumberToken handles "$Name$" and "$Name%0Nd$".
func replaceNumberToken(s, name string, value int64) string {
	for {
		open := strings.Index(s, "$"+name)
		if open < 0 {
			return s
		}
		closeIdx := strings.Index(s[open+1:], "$")
		if closeIdx < 0 {
			return s
		}
		closeIdx += open + 1
		spec := s[open+1 : closeIdx] // e.g. "Number%05d"

		rendered := strconv.FormatInt(value, 10)
		if pct := strings.IndexByte(spec, '%'); pct >= 0 {
			// Translate a printf-style width like %05d into a zero-padded value.
			rendered = fmt.Sprintf(spec[pct:], value)
		}
		s = s[:open] + rendered + s[closeIdx+1:]
	}
}

func firstNonEmpty(vals ...string) string {
	for _, v := range vals {
		if strings.TrimSpace(v) != "" {
			return v
		}
	}
	return ""
}

func firstPositive(vals ...int) int {
	for _, v := range vals {
		if v > 0 {
			return v
		}
	}
	return 0
}

// joinURL appends a relative reference to base, which may be either a
// directory URL or a full document URL. When base looks like a file (its last
// segment has an extension), the reference resolves against its directory,
// which is how DASH/HLS relative references actually work.
func joinURL(base, ref string) string {
	if ref == "" {
		return ""
	}
	if strings.HasPrefix(ref, "http://") || strings.HasPrefix(ref, "https://") {
		return ref
	}
	if base == "" {
		return strings.TrimPrefix(ref, "./")
	}
	ref = strings.TrimPrefix(ref, "./")

	// Treat base as a document if its final path segment looks like a file.
	lastSlash := strings.LastIndexByte(base, '/')
	if lastSlash > 0 {
		last := base[lastSlash+1:]
		if last != "" && strings.Contains(last, ".") {
			return base[:lastSlash+1] + ref
		}
	}
	if !strings.HasSuffix(base, "/") {
		base += "/"
	}
	return base + ref
}
