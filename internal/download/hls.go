package download

import (
	"bufio"
	"encoding/hex"
	"fmt"
	"net/url"
	"strconv"
	"strings"
)

// HLSVariant is one entry of an HLS master playlist.
type HLSVariant struct {
	Bandwidth  int
	Width      int
	Height     int
	Codecs     string
	AudioGroup string
	URI        string
}

// Resolution renders the variant's size for logs and selection output.
func (v HLSVariant) Resolution() string {
	if v.Width <= 0 || v.Height <= 0 {
		return ""
	}
	return fmt.Sprintf("%dx%d", v.Width, v.Height)
}

// ByteRange is an #EXT-X-BYTERANGE span, used when several segments share one
// physical resource.
type ByteRange struct {
	Length int64
	Offset int64
}

// HLSKey is the effective decryption key for a run of segments.
type HLSKey struct {
	Method string // "" or "NONE" means clear
	URI    string // absolute
	IV     []byte // 16 bytes, or nil to derive from the media sequence
}

// Encrypted reports whether segments under this key need decryption.
func (k *HLSKey) Encrypted() bool {
	return k != nil && k.Method != "" && !strings.EqualFold(k.Method, "NONE")
}

// HLSSegment is one media segment.
type HLSSegment struct {
	Index     int
	Sequence  int // media sequence number, used for IV derivation
	URI       string
	Duration  float64
	ByteRange *ByteRange
	Key       *HLSKey

	// Init marks the #EXT-X-MAP initialisation segment (fMP4). It carries no
	// duration and must be written first.
	Init bool
}

// HLSPlaylist is a parsed playlist. Either Variants (master) or Segments
// (media) is populated.
type HLSPlaylist struct {
	IsMaster       bool
	Variants       []HLSVariant
	Segments       []HLSSegment
	TargetDuration float64
	EndList        bool
	BaseURL        string
}

// LooksLikeHLS reports whether body starts with the HLS signature and is not an
// HTML error page that happens to mention m3u8.
func LooksLikeHLS(body []byte) bool {
	return strings.HasPrefix(strings.TrimSpace(string(body)), "#EXTM3U")
}

// ParseHLS parses an m3u8 document. baseURL resolves relative references.
func ParseHLS(body []byte, baseURL string) (*HLSPlaylist, error) {
	base, err := url.Parse(baseURL)
	if err != nil {
		return nil, fmt.Errorf("hls: bad base URL: %w", err)
	}

	p := &HLSPlaylist{BaseURL: baseURL}
	resolve := func(ref string) string {
		u, err := url.Parse(ref)
		if err != nil {
			return ref
		}
		return base.ResolveReference(u).String()
	}

	sc := bufio.NewScanner(strings.NewReader(string(body)))
	sc.Buffer(make([]byte, 0, 64*1024), 8*1024*1024)

	var (
		isMaster    bool
		mediaSeq    = 0
		pendingInf  *float64
		pendingRange *ByteRange
		curKey      *HLSKey
		segmentIdx  = 0
		sawStreamInf bool
	)

	for sc.Scan() {
		line := strings.TrimSpace(sc.Text())
		if line == "" {
			continue
		}

		switch {
		case strings.HasPrefix(line, "#EXTM3U"):
			continue

		case strings.HasPrefix(line, "#EXT-X-MEDIA-SEQUENCE:"):
			if v, err := strconv.Atoi(tagValue(line)); err == nil {
				mediaSeq = v
			}

		case strings.HasPrefix(line, "#EXT-X-TARGETDURATION:"):
			if v, err := strconv.ParseFloat(tagValue(line), 64); err == nil {
				p.TargetDuration = v
			}

		case strings.HasPrefix(line, "#EXT-X-ENDLIST"):
			p.EndList = true

		case strings.HasPrefix(line, "#EXT-X-STREAM-INF:"):
			isMaster = true
			sawStreamInf = true
			attrs := parseAttributeList(tagValue(line))
			v := HLSVariant{
				Codecs:     attrs["CODECS"],
				AudioGroup: attrs["AUDIO"],
			}
			if bw, err := strconv.Atoi(attrs["BANDWIDTH"]); err == nil {
				v.Bandwidth = bw
			}
			if res := attrs["RESOLUTION"]; res != "" {
				if w, h, ok := parseResolution(res); ok {
					v.Width, v.Height = w, h
				}
			}
			// The URI is on the following non-tag line.
			if sc.Scan() {
				uri := strings.TrimSpace(sc.Text())
				v.URI = resolve(uri)
				p.Variants = append(p.Variants, v)
			}

		case strings.HasPrefix(line, "#EXT-X-KEY:"):
			attrs := parseAttributeList(tagValue(line))
			k := &HLSKey{Method: strings.ToUpper(attrs["METHOD"])}
			if uri := attrs["URI"]; uri != "" {
				k.URI = resolve(uri)
			}
			if iv := attrs["IV"]; iv != "" {
				k.IV = parseHexIV(iv)
			}
			if !k.Encrypted() {
				curKey = nil
			} else {
				curKey = k
			}

		case strings.HasPrefix(line, "#EXT-X-MAP:"):
			attrs := parseAttributeList(tagValue(line))
			if uri := attrs["URI"]; uri != "" {
				seg := HLSSegment{
					Index: -1,
					URI:   resolve(uri),
					Init:  true,
					Key:   curKey,
				}
				if br := parseByteRange(attrs["BYTERANGE"]); br != nil {
					seg.ByteRange = br
				}
				p.Segments = append(p.Segments, seg)
			}

		case strings.HasPrefix(line, "#EXTINF:"):
			v := tagValue(line)
			if comma := strings.IndexByte(v, ','); comma >= 0 {
				v = v[:comma]
			}
			if d, err := strconv.ParseFloat(strings.TrimSpace(v), 64); err == nil {
				pendingInf = &d
			}

		case strings.HasPrefix(line, "#EXT-X-BYTERANGE:"):
			pendingRange = parseByteRange(tagValue(line))

		case strings.HasPrefix(line, "#"):
			// Unknown tags are ignored by design: the spec requires players to
			// skip tags they do not understand.

		default:
			// A URI line: a media segment in a media playlist.
			if sawStreamInf {
				// Already consumed as a variant URI.
				sawStreamInf = false
				continue
			}
			seg := HLSSegment{
				Index:    segmentIdx,
				Sequence: mediaSeq + segmentIdx,
				URI:      resolve(line),
				Key:      curKey,
			}
			if pendingInf != nil {
				seg.Duration = *pendingInf
			}
			if pendingRange != nil {
				seg.ByteRange = pendingRange
			}
			p.Segments = append(p.Segments, seg)
			segmentIdx++
			pendingInf = nil
			pendingRange = nil
		}
	}
	if err := sc.Err(); err != nil {
		return nil, fmt.Errorf("hls: read playlist: %w", err)
	}

	p.IsMaster = isMaster
	if !isMaster && len(p.Segments) == 0 {
		return nil, fmt.Errorf("hls: playlist has no segments")
	}
	return p, nil
}

func tagValue(line string) string {
	if i := strings.IndexByte(line, ':'); i >= 0 {
		return strings.TrimSpace(line[i+1:])
	}
	return ""
}

func parseResolution(s string) (int, int, bool) {
	parts := strings.SplitN(strings.ToLower(s), "x", 2)
	if len(parts) != 2 {
		return 0, 0, false
	}
	w, err1 := strconv.Atoi(strings.TrimSpace(parts[0]))
	h, err2 := strconv.Atoi(strings.TrimSpace(parts[1]))
	if err1 != nil || err2 != nil {
		return 0, 0, false
	}
	return w, h, true
}

func parseByteRange(s string) *ByteRange {
	s = strings.TrimSpace(s)
	if s == "" {
		return nil
	}
	br := &ByteRange{}
	if at := strings.IndexByte(s, '@'); at >= 0 {
		n, err := strconv.ParseInt(strings.TrimSpace(s[:at]), 10, 64)
		if err != nil {
			return nil
		}
		off, err := strconv.ParseInt(strings.TrimSpace(s[at+1:]), 10, 64)
		if err != nil {
			return nil
		}
		br.Length, br.Offset = n, off
		return br
	}
	n, err := strconv.ParseInt(s, 10, 64)
	if err != nil {
		return nil
	}
	br.Length = n
	return br
}

func parseHexIV(s string) []byte {
	s = strings.TrimSpace(s)
	s = strings.TrimPrefix(strings.TrimPrefix(s, "0x"), "0X")
	if len(s)%2 == 1 {
		s = "0" + s
	}
	b, err := hex.DecodeString(s)
	if err != nil {
		return nil
	}
	// Normalise to 16 bytes, left-padded as the spec requires.
	if len(b) > 16 {
		return b[len(b)-16:]
	}
	if len(b) < 16 {
		padded := make([]byte, 16)
		copy(padded[16-len(b):], b)
		return padded
	}
	return b
}

// parseAttributeList parses NAME=VALUE,NAME="quoted,value" pairs.
func parseAttributeList(s string) map[string]string {
	out := make(map[string]string)
	var (
		key  strings.Builder
		val  strings.Builder
		inKV = false
	)
	flush := func() {
		k := strings.TrimSpace(key.String())
		if k != "" {
			out[strings.ToUpper(k)] = strings.TrimSpace(val.String())
		}
		key.Reset()
		val.Reset()
		inKV = false
	}

	for i := 0; i < len(s); i++ {
		c := s[i]
		switch {
		case c == '"':
			// Quoted value: copy verbatim until the closing quote.
			j := i + 1
			var q strings.Builder
			for j < len(s) && s[j] != '"' {
				q.WriteByte(s[j])
				j++
			}
			val.WriteString(q.String())
			i = j
			inKV = true
		case c == '=' && !inKV:
			inKV = true
		case c == ',' && inKV:
			flush()
		default:
			if inKV {
				val.WriteByte(c)
			} else {
				key.WriteByte(c)
			}
		}
	}
	flush()
	return out
}

// SelectVariant picks the variant by explicit height preference, else the
// highest bandwidth. An empty playlist returns a zero variant with an error.
func (p *HLSPlaylist) SelectVariant(preferHeight int) (HLSVariant, error) {
	if len(p.Variants) == 0 {
		return HLSVariant{}, fmt.Errorf("hls: master playlist has no variants")
	}

	if preferHeight > 0 {
		// Choose the variant whose height is closest to the request without
		// exceeding it, falling back to the smallest available.
		var best *HLSVariant
		for i := range p.Variants {
			v := &p.Variants[i]
			if v.Height <= 0 || v.Height > preferHeight {
				continue
			}
			if best == nil || v.Height > best.Height ||
				(v.Height == best.Height && v.Bandwidth > best.Bandwidth) {
				best = v
			}
		}
		if best != nil {
			return *best, nil
		}
		// Nothing fits: take the smallest.
		min := p.Variants[0]
		for _, v := range p.Variants[1:] {
			if v.Height > 0 && v.Height < min.Height {
				min = v
			}
		}
		return min, nil
	}

	best := p.Variants[0]
	for _, v := range p.Variants[1:] {
		if v.Bandwidth > best.Bandwidth {
			best = v
		}
	}
	return best, nil
}
