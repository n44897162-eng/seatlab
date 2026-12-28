"""Pure helpers for bounded Prometheus metrics."""

from __future__ import annotations

MAX_PATH_LABELS = 200
OTHER_PATH = "<other>"


def prom_escape(value: str) -> str:
    """Escape a Prometheus label value (backslash, quote, newline)."""
    return str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def route_label(route_path: str | None) -> str:
    """Return a bounded route template label for a request."""
    if not route_path or not isinstance(route_path, str):
        return OTHER_PATH
    if len(route_path) > 200:
        return OTHER_PATH
    return route_path


def bump_path(by_path: dict[str, int], label: str, *, max_labels: int = MAX_PATH_LABELS) -> None:
    """Increment a path counter while keeping the label set bounded."""
    key = route_label(label)
    if key not in by_path and len(by_path) >= max_labels:
        key = OTHER_PATH
    by_path[key] = by_path.get(key, 0) + 1
