"""Persistent user settings.

Everything the user can tune -- engine options, how many tasks may run at
once, the default download folder and the window geometry -- is kept in one
small JSON file so the app reopens exactly as it was left. A missing or
corrupt file falls back to defaults instead of failing to start.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass, field, fields
from typing import Optional

from .downloader import DownloadOptions

SETTINGS_VERSION = 1


@dataclass
class Settings:
    """Everything restored the next time the app starts."""

    options: DownloadOptions = field(default_factory=DownloadOptions)
    concurrency: int = 4
    default_save_dir: str = ""
    last_filter: str = "全部任务"
    window_geometry: bytes = b""
    window_state: bytes = b""
    max_tasks_default: int = 4

    # -- persistence ----------------------------------------------------------

    @classmethod
    def load(cls, path: str) -> "Settings":
        """Read settings, falling back to defaults on anything unusable."""
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        if data.get("version") != SETTINGS_VERSION:
            return cls()
        return cls.from_dict(data)

    def save(self, path: str) -> None:
        payload = {"version": SETTINGS_VERSION, **asdict(self)}
        # Qt geometry/state are QByteArray values; JSON cannot encode raw
        # bytes, so store them as base64 text.
        import base64

        for key in ("window_geometry", "window_state"):
            raw = payload.get(key) or b""
            payload[key] = base64.b64encode(bytes(raw)).decode("ascii")
        tmp = path + ".tmp"
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, ensure_ascii=False, indent=2)
        os.replace(tmp, path)

    @classmethod
    def from_dict(cls, data: dict) -> "Settings":
        raw = data.get("options") or {}
        option_names = {f.name for f in fields(DownloadOptions)}
        # Only pass through known fields: a settings file written by a newer
        # build may carry extra keys this version does not know about.
        options = DownloadOptions(
            **{k: v for k, v in raw.items() if k in option_names}
        )
        known = {f.name for f in fields(cls)} - {"options"}
        payload = {k: v for k, v in data.items() if k in known}
        # geometry/state arrive as base64 strings from JSON.
        for key in ("window_geometry", "window_state"):
            raw_value = payload.get(key, b"")
            if isinstance(raw_value, str):
                import base64

                try:
                    payload[key] = base64.b64decode(raw_value)
                except Exception:
                    payload[key] = b""
            elif not isinstance(raw_value, bytes):
                payload[key] = b""
        settings = cls(options=options, **payload)
        # Guard against nonsense that would break the scheduler.
        settings.concurrency = max(1, min(int(settings.concurrency), 16))
        return settings


def settings_path(data_dir: str) -> str:
    return os.path.join(data_dir, "settings.json")