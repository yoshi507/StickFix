"""Persistent drift-measurement history (GTK-free, unit-testable).

Every completed resting-drift test and centre calibration is appended to
a small JSON file under the user's data directory, so the history graph
can show whether a stick is getting worse over weeks instead of only
reporting today's number. The file is local-only, capped, and written
atomically; a corrupt file is treated as empty history rather than
crashing the app (the next successful save replaces it).
"""
from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone

FORMAT = "stickfix-drift-history-v1"
MAX_ENTRIES = 500


def default_history_path(environ=None) -> str:
    """XDG data dir location, honouring Flatpak's per-app data dir."""
    environ = os.environ if environ is None else environ
    base = environ.get("XDG_DATA_HOME") or os.path.join(
        environ.get("HOME") or os.path.expanduser("~"), ".local", "share")
    return os.path.join(base, "stickfix", "drift-history.json")


def _clean_entry(entry):
    """Validate/normalise one entry; return None if it is unusable."""
    if not isinstance(entry, dict):
        return None
    try:
        left = float(entry["left_offset_percent"])
    except (KeyError, TypeError, ValueError):
        return None
    right = entry.get("right_offset_percent")
    try:
        right = None if right is None else float(right)
    except (TypeError, ValueError):
        right = None
    timestamp = entry.get("timestamp")
    if not isinstance(timestamp, str) or not timestamp:
        return None
    return {
        "timestamp": timestamp,
        "device_name": entry.get("device_name") if isinstance(entry.get("device_name"), str) else None,
        "source": entry.get("source") if entry.get("source") in ("drift_test", "centre_calibration") else "drift_test",
        "left_offset_percent": round(max(0.0, min(100.0, left)), 2),
        "right_offset_percent": None if right is None else round(max(0.0, min(100.0, right)), 2),
        "left_centre": _clean_pair(entry.get("left_centre")),
        "right_centre": _clean_pair(entry.get("right_centre")),
        "sample_count": entry.get("sample_count") if isinstance(entry.get("sample_count"), int) else None,
        "duration_seconds": entry.get("duration_seconds") if isinstance(entry.get("duration_seconds"), (int, float)) else None,
    }


def _clean_pair(value):
    if (isinstance(value, (list, tuple)) and len(value) == 2
            and all(isinstance(v, (int, float)) for v in value)):
        return [round(float(value[0]), 4), round(float(value[1]), 4)]
    return None


class DriftHistory:
    """Append-only (capped) JSON store of drift measurements."""

    def __init__(self, path=None, max_entries=MAX_ENTRIES):
        self.path = path or default_history_path()
        self.max_entries = max(1, int(max_entries))
        self.entries = self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            return []
        raw = data.get("entries") if isinstance(data, dict) else data
        if not isinstance(raw, list):
            return []
        entries = [e for e in (_clean_entry(item) for item in raw) if e]
        entries.sort(key=lambda e: e["timestamp"])
        return entries[-self.max_entries:]

    def _save(self):
        directory = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(directory, exist_ok=True)
        payload = {"format": FORMAT, "entries": self.entries}
        fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".drift-history-", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, indent=2)
                handle.write("\n")
            os.replace(tmp_path, self.path)
        except BaseException:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            raise

    def record(self, left_offset_percent, right_offset_percent=None,
               device_name=None, source="drift_test",
               left_centre=None, right_centre=None,
               sample_count=None, duration_seconds=None, timestamp=None):
        """Append one measurement, persist it, and return the entry."""
        entry = _clean_entry({
            "timestamp": timestamp or datetime.now(timezone.utc).isoformat(),
            "device_name": device_name,
            "source": source,
            "left_offset_percent": left_offset_percent,
            "right_offset_percent": right_offset_percent,
            "left_centre": left_centre,
            "right_centre": right_centre,
            "sample_count": sample_count,
            "duration_seconds": duration_seconds,
        })
        if entry is None:
            raise ValueError("Invalid drift-history entry.")
        self.entries.append(entry)
        self.entries.sort(key=lambda e: e["timestamp"])
        self.entries = self.entries[-self.max_entries:]
        self._save()
        return entry

    def clear(self):
        self.entries = []
        self._save()

    def for_device(self, device_name):
        """Entries for one controller, falling back to all entries.

        Falling back keeps the graph useful when the same pad reports a
        slightly different name over USB vs Bluetooth, or before any
        controller is connected.
        """
        if device_name:
            matching = [e for e in self.entries if e["device_name"] == device_name]
            if matching:
                return matching
        return list(self.entries)

    def summary(self, device_name=None):
        entries = self.for_device(device_name)
        if not entries:
            return {"count": 0, "latest": None, "previous": None,
                    "left_delta": None, "right_delta": None,
                    "left_min": None, "left_max": None, "left_mean": None}
        latest = entries[-1]
        previous = entries[-2] if len(entries) > 1 else None
        left_values = [e["left_offset_percent"] for e in entries]

        def delta(key):
            if previous is None or latest[key] is None or previous[key] is None:
                return None
            return round(latest[key] - previous[key], 2)

        return {
            "count": len(entries),
            "latest": latest,
            "previous": previous,
            "left_delta": delta("left_offset_percent"),
            "right_delta": delta("right_offset_percent"),
            "left_min": min(left_values),
            "left_max": max(left_values),
            "left_mean": round(sum(left_values) / len(left_values), 2),
        }


def graph_series(entries):
    """Normalised (x, left, right) points for drawing, x in 0..1.

    A single entry is centred; missing right-stick values stay None so
    the graph can break that line instead of inventing data.
    """
    entries = list(entries)
    if not entries:
        return []
    if len(entries) == 1:
        entry = entries[0]
        return [(0.5, entry["left_offset_percent"], entry["right_offset_percent"])]
    last = len(entries) - 1
    return [
        (index / last, entry["left_offset_percent"], entry["right_offset_percent"])
        for index, entry in enumerate(entries)
    ]


def graph_y_max(entries, minimum=10.0):
    """Y-axis ceiling: at least ``minimum`` %, rounded up to a tidy step."""
    values = [e["left_offset_percent"] for e in entries]
    values += [e["right_offset_percent"] for e in entries
               if e["right_offset_percent"] is not None]
    peak = max(values) if values else 0.0
    ceiling = max(float(minimum), peak * 1.15)
    for step in (10.0, 25.0, 50.0, 100.0):
        if ceiling <= step:
            return step
    return 100.0
