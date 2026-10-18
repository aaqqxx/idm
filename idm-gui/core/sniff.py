"""Find playable stream URLs inside a web page.

The app cannot see browser traffic, so this is a heuristic: fetch the page's
HTML and look for HLS (``.m3u8``/``.m3u``) or DASH (``.mpd``) addresses --
direct links, ``<video>``/``<source>`` tags, or URLs embedded in JSON blobs.
That catches server-rendered pages and open player configs. Pages that
assemble their stream URLs in JavaScript at runtime need a real browser
extension's network sniffer, which this is not; the dialog says so.

Everything here is Qt-free and covered by tests.
"""

from __future__ import annotations

import re
import urllib.parse
import urllib.request

STREAM_SUFFIXES = (".m3u8", ".m3u", ".mpd")

# Absolute http(s) addresses ending in a stream suffix, with an optional
# trailing query string.
_ABSOLUTE_RE = re.compile(
    r"https?://[^\s\"'<>\\]+\.(?:m3u8|m3u|mpd)(?:\?[^\s\"'<>\\]*)?",
    re.IGNORECASE,
)

# Quoted relative paths ("/v/index.m3u8", "live.mpd?token=..").
_RELATIVE_RE = re.compile(
    r"""["']((?:/|\.?/)[^"'<>\s]*?\.(?:m3u8|m3u|mpd)(?:\?[^"'<>\s]*)?)["']""",
    re.IGNORECASE,
)

#: Characters a regex greedily eats that can never end a URL.
_TRAILING_JUNK = ".,;!?)]}"


def looks_like_stream_url(url: str) -> bool:
    """True when the path itself names an HLS or DASH resource."""
    try:
        path = urllib.parse.urlparse(url).path.lower()
    except Exception:
        return False
    return path.endswith(STREAM_SUFFIXES)


def _clean(url: str) -> str:
    url = url.strip()
    while url and url[-1] in _TRAILING_JUNK:
        url = url[:-1]
    return url


def find_stream_urls(html: str, base_url: str) -> list[str]:
    """Extract candidate stream URLs from page source.

    ``base_url`` is the page address; relative paths are resolved against it.
    Order follows first appearance and duplicates are dropped.
    """
    # Pages often embed JSON with escaped slashes ("https:\/\/..").
    text = html.replace("\\/", "/")
    found: list[str] = []

    for match in _ABSOLUTE_RE.finditer(text):
        url = _clean(match.group(0))
        if url and url not in found:
            found.append(url)

    for match in _RELATIVE_RE.finditer(text):
        raw = _clean(match.group(1))
        if not raw:
            continue
        url = urllib.parse.urljoin(base_url, raw)
        if url and url not in found:
            found.append(url)

    return found


def fetch_page(url: str, timeout: float, user_agent: str) -> str:
    """Download a page as text, raising a plain error message on failure."""
    request = urllib.request.Request(url)
    request.add_header("User-Agent", user_agent or "Mozilla/5.0")
    request.add_header("Accept", "text/html,*/*")
    request.add_header("Accept-Language", "zh-CN,zh;q=0.9")
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            raw = resp.read(2 * 1024 * 1024)
    except Exception as exc:  # noqa: BLE001
        raise ValueError(f"无法打开网页：{exc}") from exc
    for encoding in ("utf-8", "gbk", "gb2312", "latin-1"):
        try:
            return raw.decode(encoding)
        except (UnicodeDecodeError, LookupError):
            continue
    return raw.decode("utf-8", "replace")
