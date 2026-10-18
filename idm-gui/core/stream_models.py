"""Shared stream data types and small helpers."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

from .downloader import DownloadError

_IV_RE = re.compile(r"IV\s*=\s*0[xX]([0-9a-fA-F]+)")


@dataclass
class StreamSegment:
    """One segment of a stream, in playlist order."""

    url: str
    byte_range: Optional[tuple] = None  # (offset, length); offset None = continue
    key_uri: str = ""
    key_iv: Optional[bytes] = None
    sequence: int = 0
    is_init: bool = False


@dataclass
class Variant:
    """One rendition offered by a stream manifest."""

    url: str
    bandwidth: int = 0
    height: int = 0
    width: int = 0


def looks_like_stream(text: str) -> str:
    """Return ``"hls"``, ``"dash"`` or ``""`` by inspecting the manifest body.

    Detection is by content rather than by URL extension because signed CDN
    URLs routinely hide it.
    """
    head = text[:2048]
    if "<MPD" in head:
        return "dash"
    if head.lstrip().startswith("#EXTM3U"):
        return "hls"
    return ""


def parse_attrs(text: str) -> dict:
    """Parse ``KEY=VALUE,KEY="quoted,value"`` attribute lists."""
    out: dict = {}
    pattern = re.compile(r'([A-Za-z0-9_-]+)=("[^"]*"|[^,]*)')
    for match in pattern.finditer(text):
        out[match.group(1).upper()] = match.group(2).strip('"')
    return out


def parse_iv(text: str) -> Optional[bytes]:
    """Extract a 16-byte IV from an HLS ``IV=0x...`` attribute."""
    match = _IV_RE.search(text)
    if not match:
        return None
    return bytes.fromhex(match.group(1).zfill(32)[-32:])


def iso_duration(text: str) -> float:
    """Parse an ISO-8601 duration like ``PT12S`` into seconds."""
    if not text:
        return 0.0
    match = re.match(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:([\d.]+)S)?)?", text)
    if not match:
        return 0.0
    days, hours, minutes, seconds = match.groups()
    return (
        int(days or 0) * 86400
        + int(hours or 0) * 3600
        + int(minutes or 0) * 60
        + float(seconds or 0)
    )


def select_variant(variants: list[Variant], prefer_height: int) -> Variant:
    """Pick a rendition: the largest that fits, else the best available."""
    if not variants:
        raise DownloadError("流清单中没有可用的清晰度")
    if prefer_height > 0:
        fitting = [v for v in variants if 0 < v.height <= prefer_height]
        if fitting:
            return max(fitting, key=lambda v: (v.height, v.bandwidth))
        sized = [v for v in variants if v.height > 0]
        if sized:
            return min(sized, key=lambda v: v.height)
    return max(variants, key=lambda v: (v.bandwidth, v.height))