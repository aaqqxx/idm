"""HLS playlist parsing."""

from __future__ import annotations

import urllib.parse
from typing import Optional

from .stream_models import StreamSegment, Variant, parse_attrs, parse_iv


def parse_m3u8(text: str, base_url: str):
    """Parse an m3u8 playlist into ``(is_master, variants, segments)``.

    A master playlist lists renditions; a media playlist lists segments.
    """
    variants: list[Variant] = []
    segments: list[StreamSegment] = []
    current_key = ""
    current_iv: Optional[bytes] = None
    pending_range: Optional[tuple] = None
    is_master = False

    lines = [ln.strip() for ln in text.splitlines()]
    for i, line in enumerate(lines):
        if not line or line.startswith("#EXTM3U"):
            continue

        if line.startswith("#EXT-X-STREAM-INF:"):
            is_master = True
            attrs = parse_attrs(line.split(":", 1)[1])
            variant = Variant(url="", bandwidth=int(attrs.get("BANDWIDTH", 0) or 0))
            res = attrs.get("RESOLUTION", "")
            if "x" in res:
                try:
                    variant.width, variant.height = (
                        int(v) for v in res.lower().split("x")
                    )
                except ValueError:
                    pass
            if i + 1 < len(lines):
                variant.url = urllib.parse.urljoin(base_url, lines[i + 1].strip())
            variants.append(variant)
            continue

        if line.startswith("#EXT-X-KEY:"):
            attrs = parse_attrs(line.split(":", 1)[1])
            method = attrs.get("METHOD", "").upper()
            current_key = (
                urllib.parse.urljoin(base_url, attrs.get("URI", ""))
                if method and method != "NONE"
                else ""
            )
            current_iv = parse_iv(line)
            continue

        if line.startswith("#EXT-X-MAP:"):
            attrs = parse_attrs(line.split(":", 1)[1])
            uri = attrs.get("URI")
            if uri:
                segments.append(
                    StreamSegment(
                        url=urllib.parse.urljoin(base_url, uri),
                        is_init=True,
                        key_uri=current_key,
                        key_iv=current_iv,
                    )
                )
            continue

        if line.startswith("#EXT-X-BYTERANGE:"):
            spec = line.split(":", 1)[1]
            if "@" in spec:
                length, offset = spec.split("@", 1)
                pending_range = (int(offset), int(length))
            else:
                # Without an explicit offset the range continues from the
                # previous segment's end; the caller resolves the start.
                pending_range = (None, int(spec))
            continue

        if line.startswith("#"):
            continue

        # A bare URI line: a media segment, or a variant URI already consumed.
        if not is_master:
            segments.append(
                StreamSegment(
                    url=urllib.parse.urljoin(base_url, line),
                    byte_range=pending_range,
                    key_uri=current_key,
                    key_iv=current_iv,
                    sequence=len(segments),
                )
            )
            pending_range = None
        elif variants and not variants[-1].url:
            variants[-1].url = urllib.parse.urljoin(base_url, line)

    return is_master, variants, segments