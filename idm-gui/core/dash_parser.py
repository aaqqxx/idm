"""DASH MPD parsing."""

from __future__ import annotations

import re
import urllib.parse
import xml.etree.ElementTree as ET

from .downloader import DownloadError
from .stream_models import StreamSegment, iso_duration


def _localname(tag: str) -> str:
    """Strip any XML namespace from a tag.

    MPDs in the wild are inconsistent: some declare the MPEG-DASH namespace,
    many do not. Matching on the local name handles both.
    """
    return tag.rsplit("}", 1)[-1]


def _iter(node, name: str):
    """Yield every descendant whose local tag name matches ``name``."""
    for child in node.iter():
        if _localname(child.tag) == name:
            yield child


def _child(node, name: str):
    """Return the first direct child whose local tag name matches ``name``."""
    for child in node:
        if _localname(child.tag) == name:
            return child
    return None


def parse_mpd(text: str, base_url: str, prefer_height: int) -> list[StreamSegment]:
    """Extract the media segments of the best video representation in an MPD."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise DownloadError(f"DASH manifest parse failed: {exc}") from exc

    duration = iso_duration(root.get("mediaPresentationDuration", ""))
    if duration <= 0:
        for period in _iter(root, "Period"):
            duration = iso_duration(period.get("duration", ""))
            break

    best = None
    best_key = (-1, -1)
    for representation in _iter(root, "Representation"):
        height = int(representation.get("height", 0) or 0)
        if prefer_height > 0 and height > prefer_height:
            continue
        bandwidth = int(representation.get("bandwidth", 0) or 0)

        # A SegmentTemplate may sit on the Representation or be inherited from
        # an ancestor AdaptationSet.
        template = _child(representation, "SegmentTemplate")
        if template is None:
            for adaptation in _iter(root, "AdaptationSet"):
                if representation in list(adaptation):
                    template = _child(adaptation, "SegmentTemplate")
                    break
        if template is None:
            continue

        if (height, bandwidth) > best_key:
            base = _child(representation, "BaseURL")
            base_text = (base.text or "").strip() if base is not None else ""
            best_key = (height, bandwidth)
            best = (template, base_text, representation.get("id", ""))

    if best is None:
        raise DownloadError("DASH manifest has no usable video track")

    template, base_text, rid = best
    media = template.get("media", "")
    init = template.get("initialization", "")
    timescale = int(template.get("timescale", "1") or 1)
    seg_duration = int(template.get("duration", "0") or 0)
    start_number = int(template.get("startNumber", "1") or 1)
    timeline = _child(template, "SegmentTimeline")

    root_base = base_text or base_url
    segments: list[StreamSegment] = []

    def expand(text: str, number: int, time_val: int) -> str:
        out = text.replace("$RepresentationID$", rid)
        out = out.replace("$Number$", str(number)).replace("$Time$", str(time_val))
        # Handle the printf width form, e.g. $Number%05d$.
        return re.sub(
            r"\$Number%0(\d+)d\$",
            lambda m: str(number).zfill(int(m.group(1))),
            out,
        )

    if init:
        segments.append(
            StreamSegment(
                url=urllib.parse.urljoin(root_base, expand(init, 0, 0)), is_init=True
            )
        )

    if timeline is not None:
        current_time = 0
        number = start_number
        for entry in _iter(timeline, "S"):
            t = int(entry.get("t", current_time) or current_time)
            if t:
                current_time = t
            d = int(entry.get("d", seg_duration) or seg_duration)
            repeat = int(entry.get("r", 0) or 0)
            if repeat < 0 and duration > 0 and d > 0:
                # A negative r means "repeat until the period ends".
                repeat = int((duration - current_time / timescale) / (d / timescale))
            for _ in range(max(1, repeat + 1)):
                segments.append(
                    StreamSegment(
                        url=urllib.parse.urljoin(
                            root_base, expand(media, number, current_time)
                        )
                    )
                )
                number += 1
                current_time += d
    elif seg_duration > 0 and duration > 0:
        for i in range(int(duration / (seg_duration / timescale))):
            segments.append(
                StreamSegment(
                    url=urllib.parse.urljoin(
                        root_base, expand(media, start_number + i, i * seg_duration)
                    )
                )
            )
    else:
        raise DownloadError("DASH manifest has no usable segment information")

    return segments
